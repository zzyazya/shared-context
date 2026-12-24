from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from collections import Counter, deque
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Protocol, Sequence

from ..agent_identity import canonical_agent_name
from ..contracts.config import llm_budget_config, load_runtime_config
from ..contracts.models import ContextEvent, Identity, WorkspaceRecord
from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite_statements,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
    sqlite_schema_statements,
)
from ..contracts.utils import now_iso, sha256_text, stable_id, to_plain
from .conversation_models import (
    ResolverCoverage,
    SourceInventory,
    TranscriptChunk,
    TranscriptMessage,
    TranscriptSource,
)
from .conversation_identity import (
    CORRELATION_BASES,
    LOGICAL_CONVERSATION_CLUSTER_PREFIX,
    isolated_source_cluster_ref,
    logical_conversation_cluster_ref,
    validated_identity_refs,
)
from .conversation_inbox import INBOX_SCHEMA_VERSION
from .conversation_sources import (
    AgentHistoryResolverRegistry,
    HookInboxResolver,
    TranscriptRangeRequest,
    first_hook_retained_cursor,
    hook_conversation_identity_refs,
)
from .execution_fence import ExecutionFence, noop_execution_guard
from .lease_heartbeat import LeaseLostError, lease_heartbeat
from .state import LocalState


CONTROL_SCHEMA_VERSION = "conversation_governance.v8"
DEFAULT_LEASE_SECONDS = 300
HISTORY_DISCOVERY_PAGE_SIZE = 200
HISTORY_DISCOVERY_INTERVAL_SECONDS = 24 * 60 * 60
HISTORY_DISCOVERY_CONTINUATION_SECONDS = 60 * 60
HISTORY_TRIAGE_INITIAL_RETRY_SECONDS = 30
HISTORY_TRIAGE_MAX_RETRY_SECONDS = 15 * 60
SOURCE_SNAPSHOT_RETRY_SECONDS = 30


def normalize_window_selectors(
    origin_window_id_hash: str | None,
    excluded_origin_window_id_hashes: Sequence[str],
) -> tuple[str, tuple[str, ...]]:
    exact = str(origin_window_id_hash or "").strip()
    if origin_window_id_hash is not None and not exact:
        raise ValueError("origin_window_id_hash_invalid")
    if isinstance(excluded_origin_window_id_hashes, (str, bytes)):
        raise ValueError("excluded_origin_window_id_hashes_invalid")
    excluded = tuple(
        dict.fromkeys(str(item).strip() for item in excluded_origin_window_id_hashes)
    )
    if (
        any(not item for item in excluded)
        or len(excluded) > 128
        or (exact and exact in excluded)
    ):
        raise ValueError("excluded_origin_window_id_hashes_invalid")
    return exact, excluded


def history_triage_retry_at(
    attempts: int,
    *,
    current: datetime | None = None,
    reason: str = "",
) -> str:
    """Return the shared short exponential retry schedule for Route triage."""

    attempt = max(1, int(attempts))
    delay_seconds = min(
        HISTORY_TRIAGE_MAX_RETRY_SECONDS,
        HISTORY_TRIAGE_INITIAL_RETRY_SECONDS * (2 ** min(8, attempt - 1)),
    )
    if attempt >= 6 and history_triage_failure_code(reason).startswith("codex_cli_"):
        delay_seconds = min(6 * 3600, 1800 * 2 ** min(4, attempt - 6))
    retry_at = (current or datetime.now(timezone.utc)) + timedelta(
        seconds=delay_seconds
    )
    return retry_at.astimezone().isoformat(timespec="seconds")


def history_triage_failure_code(reason: str) -> str:
    """Expose only bounded diagnostic codes, never provider text or transcript data."""
    code = reason.rsplit(":", 1)[-1]
    if code in {
        "codex_cli_missing", "codex_cli_timeout", "codex_cli_invalid_output",
        "codex_cli_provider_key_missing", "codex_cli_provider_invalid",
        "codex_cli_auth_failed", "codex_cli_rate_limited", "codex_cli_model_unavailable",
        "codex_cli_spawn_failed", "codex_cli_failed", "llm_quota_exceeded",
        "llm_deadline_exceeded", "llm_provider_unavailable", "lease_expired_reclaimed",
        "plugin_llm_disabled_or_missing_api_key", "provider_structured_output_invalid",
    }:
        return code
    if re.fullmatch(r"codex_cli_exit_-?\d{1,10}", code):
        return "codex_cli_exit"
    if code in {"TimeoutError", "timeout", "timed_out"}:
        return "llm_deadline_exceeded"
    if "structured_output" in reason or re.fullmatch(
        r"(?:design_history|unified|user_history)_triage_(?:contract|result_count|decision|result)_invalid",
        code,
    ):
        return "provider_structured_output_invalid"
    return "other"


HISTORY_TRIAGE_PREVIEW_VERSION = "history-window-preview.v2"
HISTORY_TRIAGE_KINDS = frozenset(
    {
        "design_evolution",
        "owner_work_knowledge",
        "public_project_work_progress",
    }
)
HISTORY_TRIAGE_OWNER_CANDIDATE_LIMIT = 12
HISTORY_TRIAGE_OWNER_EXCERPT_CHARS = 220
PROGRESS_HISTORY_SAMPLE_POINT_LIMIT = 12
PROGRESS_HISTORY_SAMPLE_CURSOR_RADIUS = 8
PROGRESS_HISTORY_SAMPLE_READ_CHARS = 64_000
PROGRESS_HISTORY_SAMPLE_MESSAGE_CHARS = 600
QUOTA_RETRY_REASONS = frozenset(
    {"llm_quota_exceeded", "quota:llm_quota_exceeded"}
)
_PROJECTION_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_PROJECTION_CURSOR_RANGE = re.compile(r"^(0|[1-9][0-9]*):([1-9][0-9]*)$")
_INBOX_REF_ID = re.compile(r"^inbox_[0-9a-f]{20}$")
_CLAIMED_PROJECTION_REQUIRED_FIELDS = frozenset(
    {
        "processing_unit_id",
        "lease_token",
        "lease_expires_at_epoch",
        "source_ref_id",
        "source_generation",
        "source_range_class",
        "cursor_range",
        "projection_digest",
        "content_digest",
        "projection_version",
        "text",
        "actor_user_id",
        "speaker_role",
        "attribution_status",
        "authenticated_endpoint_id",
        "quoted_or_forwarded",
        "occurred_at",
        "cluster_id",
        "cluster_alias_refs",
        "coverage",
        "message_count",
        "explicit_owner_statement",
        "owner_authored",
        "artifact_candidate_refs",
        "governance_slice_id",
        "origin_window_id_hash",
        "activity_generation",
        "cursor_upper_bound",
        "work_episode_ref",
    }
)
_CLAIMED_PROJECTION_OPTIONAL_FIELDS = frozenset(
    {
        "projected_messages",
        "retention_expires_at_epoch",
        "retention_cursor_deadlines",
    }
)


@dataclass(frozen=True)
class ConversationProjectionProfile:
    profile_id: str
    message_mode: str
    deduplicate_content: bool
    preserve_message_roles: bool
    include_context_messages: bool = False
    history_triage_kind: str = ""

    def __post_init__(self) -> None:
        if not self.profile_id:
            raise ValueError("conversation_projection_profile_id_required")
        if self.message_mode not in {"authenticated_owner", "verified_dialogue"}:
            raise ValueError("conversation_projection_message_mode_invalid")
        if (
            self.history_triage_kind
            and self.history_triage_kind not in HISTORY_TRIAGE_KINDS
        ):
            raise ValueError("conversation_projection_history_triage_kind_invalid")


@dataclass(frozen=True)
class ConversationInventoryPlan:
    inventory: SourceInventory
    history_discovery_ran: bool
    next_history_discovery_cursor: str
    history_discovery_exhausted: bool


@dataclass(frozen=True)
class ClaimedProjectionEnvelope:
    source_generation: int
    cursor_from: int
    cursor_to: int
    adoption_epoch: int
    governance_slice_id: str
    origin_window_id_hash: str
    activity_generation: int
    cursor_upper_bound: int
    work_episode_ref: str


@dataclass(frozen=True)
class WindowGovernanceBoundary:
    """Producer-attested immutable upper bound for one quiet Agent window."""

    inbox_ref_id: str
    inbox_high_watermark: int
    window_id_hash: str
    activity_generation: int
    silence_period_id_hash: str


def validate_claimed_projection_envelope(
    projection: Mapping[str, Any],
    *,
    owner_user_id: str,
    workspace_id: str,
    endpoint_id: str,
    projection_version: str,
) -> ClaimedProjectionEnvelope:
    """Validate the route-neutral claimed Projection wire before side effects."""

    if any(not isinstance(key, str) for key in projection):
        raise ValueError("claimed_projection_field_names_invalid")
    fields = set(projection)
    missing = _CLAIMED_PROJECTION_REQUIRED_FIELDS - fields
    unknown = fields - (
        _CLAIMED_PROJECTION_REQUIRED_FIELDS
        | _CLAIMED_PROJECTION_OPTIONAL_FIELDS
    )
    if missing:
        raise ValueError(
            "claimed_projection_fields_missing:" + ",".join(sorted(missing))
        )
    if unknown:
        raise ValueError(
            "claimed_projection_unknown_fields:" + ",".join(sorted(unknown))
        )
    for field in (
        "processing_unit_id",
        "lease_token",
        "source_ref_id",
        "text",
        "occurred_at",
        "cluster_id",
        "governance_slice_id",
        "origin_window_id_hash",
        "work_episode_ref",
    ):
        if not isinstance(projection.get(field), str) or not str(
            projection[field]
        ):
            raise ValueError(f"claimed_projection_{field}_required")
    source_generation = projection.get("source_generation")
    lease_expires = projection.get("lease_expires_at_epoch")
    message_count = projection.get("message_count")
    activity_generation = projection.get("activity_generation")
    cursor_upper_bound = projection.get("cursor_upper_bound")
    if (
        isinstance(source_generation, bool)
        or not isinstance(source_generation, int)
        or source_generation < 1
    ):
        raise ValueError("claimed_projection_source_generation_invalid")
    if (
        isinstance(lease_expires, bool)
        or not isinstance(lease_expires, int)
        or lease_expires < 1
    ):
        raise ValueError("claimed_projection_lease_expiry_invalid")
    if (
        isinstance(message_count, bool)
        or not isinstance(message_count, int)
        or message_count < 1
    ):
        raise ValueError("claimed_projection_message_count_invalid")
    if (
        isinstance(activity_generation, bool)
        or not isinstance(activity_generation, int)
        or activity_generation < 0
    ):
        raise ValueError("claimed_projection_activity_generation_invalid")
    if (
        isinstance(cursor_upper_bound, bool)
        or not isinstance(cursor_upper_bound, int)
        or cursor_upper_bound < 1
    ):
        raise ValueError("claimed_projection_cursor_upper_bound_invalid")
    if projection.get("source_range_class") != "message_cursor_range":
        raise ValueError("claimed_projection_source_range_class_invalid")
    for field in ("projection_digest", "content_digest"):
        if _PROJECTION_DIGEST.fullmatch(str(projection.get(field, ""))) is None:
            raise ValueError(f"claimed_projection_{field}_invalid")
    match = _PROJECTION_CURSOR_RANGE.fullmatch(
        str(projection.get("cursor_range", ""))
    )
    if match is None:
        raise ValueError("claimed_projection_cursor_range_invalid")
    cursor_first = int(match.group(1))
    cursor_to = int(match.group(2))
    if cursor_first < 1 or cursor_to < cursor_first:
        raise ValueError("claimed_projection_cursor_range_invalid")
    if cursor_to > cursor_upper_bound:
        raise ValueError("claimed_projection_cursor_upper_bound_exceeded")
    if projection.get("projection_version") != projection_version:
        raise ValueError("claimed_projection_version_mismatch")
    if projection.get("actor_user_id") != owner_user_id:
        raise ValueError("claimed_projection_owner_mismatch")
    if projection.get("authenticated_endpoint_id") != endpoint_id:
        raise ValueError("claimed_projection_endpoint_mismatch")
    coverage = projection.get("coverage")
    if not isinstance(coverage, Mapping):
        raise ValueError("claimed_projection_coverage_invalid")
    if coverage.get("workspace_id") != workspace_id:
        raise ValueError("claimed_projection_workspace_mismatch")
    adoption_epoch = coverage.get("adoption_epoch")
    if (
        isinstance(adoption_epoch, bool)
        or not isinstance(adoption_epoch, int)
        or adoption_epoch < 1
    ):
        raise ValueError("claimed_projection_adoption_epoch_invalid")
    if (
        coverage.get("source_ref_is_opaque") is not True
        or coverage.get("opaque_source_only") is not True
    ):
        raise ValueError("claimed_projection_opaque_source_required")
    for field in (
        "quoted_or_forwarded",
        "explicit_owner_statement",
        "owner_authored",
    ):
        if not isinstance(projection.get(field), bool):
            raise ValueError(f"claimed_projection_{field}_boolean_required")
    if not isinstance(projection.get("cluster_alias_refs"), list):
        raise ValueError("claimed_projection_cluster_alias_refs_invalid")
    if not isinstance(projection.get("artifact_candidate_refs"), list):
        raise ValueError("claimed_projection_artifact_candidate_refs_invalid")
    if "projected_messages" in projection and not isinstance(
        projection["projected_messages"], list
    ):
        raise ValueError("claimed_projection_projected_messages_invalid")
    return ClaimedProjectionEnvelope(
        source_generation=source_generation,
        cursor_from=cursor_first - 1,
        cursor_to=cursor_to,
        adoption_epoch=adoption_epoch,
        governance_slice_id=str(projection["governance_slice_id"]),
        origin_window_id_hash=str(projection["origin_window_id_hash"]),
        activity_generation=activity_generation,
        cursor_upper_bound=cursor_upper_bound,
        work_episode_ref=str(projection["work_episode_ref"]),
    )


DESIGN_OWNER_DIALOGUE_PROFILE = ConversationProjectionProfile(
    profile_id="design-owner-dialogue.v1",
    message_mode="verified_dialogue",
    deduplicate_content=True,
    preserve_message_roles=True,
    history_triage_kind="design_evolution",
)
USER_WORK_ANCHOR_PROFILE = ConversationProjectionProfile(
    profile_id="user-work-anchor.v3",
    message_mode="authenticated_owner",
    deduplicate_content=False,
    preserve_message_roles=False,
    include_context_messages=True,
    history_triage_kind="owner_work_knowledge",
)
PUBLIC_PROJECT_WORK_PROGRESS_PROFILE = ConversationProjectionProfile(
    profile_id="public-project-work-progress.v2",
    message_mode="authenticated_owner",
    deduplicate_content=True,
    preserve_message_roles=True,
    include_context_messages=True,
    history_triage_kind="public_project_work_progress",
)


class ConversationGovernanceError(RuntimeError):
    pass


class ConversationLeaseConflict(ConversationGovernanceError):
    pass


class ConversationProcessingConflict(ConversationGovernanceError):
    pass


class ConversationArtifactObserver(Protocol):
    def __call__(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        source_ref_id: str,
        observations: list[dict[str, Any]],
        *,
        execution_guard: Callable[[], None],
    ) -> list[dict[str, Any]]: ...


class ConversationGovernanceRuntime:
    """Shared WAL control plane for route consumers of local conversations.

    Raw transcript locators live only in the protected locator vault. Tasks,
    route state and receipts contain opaque source refs and safe projections.
    Each Route owns an independent consumer binding and cursor.
    """

    def __init__(
        self,
        state: LocalState,
        *,
        resolvers: AgentHistoryResolverRegistry | None = None,
        hook_resolver: HookInboxResolver | None = None,
        projection_profiles: dict[str, ConversationProjectionProfile],
        artifact_observers: Mapping[str, ConversationArtifactObserver]
        | None = None,
        chunk_messages: int = 40,
        chunk_chars: int = 24_000,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> None:
        self.state = state
        self.paths = state.paths
        self.root = self.paths.runtime / "conversation-governance"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "control.db"
        self.vault_path = self.root / "locator-vault.db"
        self.resolvers = resolvers or AgentHistoryResolverRegistry()
        self.hook_resolver = hook_resolver or HookInboxResolver(
            self.paths.conversation_inbox,
            self.paths.conversation_inbox_index,
        )
        self.projection_profiles = dict(projection_profiles)
        if not self.projection_profiles:
            raise ValueError("conversation_projection_profiles_required")
        if any(not route_scope for route_scope in self.projection_profiles):
            raise ValueError("conversation_projection_route_scope_required")
        if any(
            not isinstance(profile, ConversationProjectionProfile)
            for profile in self.projection_profiles.values()
        ):
            raise TypeError("conversation_projection_profile_contract_required")
        self.artifact_observers = dict(artifact_observers or {})
        if set(self.artifact_observers) - set(self.projection_profiles):
            raise ValueError("conversation_artifact_observer_route_scope_invalid")
        self.chunk_messages = max(4, min(int(chunk_messages), 100))
        self.chunk_chars = max(2_000, min(int(chunk_chars), 64_000))
        self.lease_seconds = max(30, min(int(lease_seconds), 3_600))
        self._initialize()

    @contextmanager
    def transaction(
        self,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> Iterator[sqlite3.Connection]:
        guard = execution_guard or noop_execution_guard
        guard()
        with runtime_sqlite_transaction(
            self.db_path,
            foreign_keys=True,
        ) as connection:
            guard()
            yield connection
            guard()

    def composer_projection_candidates(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        origin_window_id_hash: str = "",
        limit: int = 4,
        now_epoch: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return current, bounded Conversation projections for handle issue.

        This is an authority-owned read of already materialized safe
        projections.  It never follows a locator or claims a processing lease,
        and therefore cannot race a Route consumer.  The caller must still
        seal the selected payload to a principal/project and enforce the
        projection retention deadline.
        """

        identity = self.state.get_identity()
        owner = str(owner_user_id).strip()
        workspace = str(workspace_id).strip()
        window_hash = str(origin_window_id_hash).strip()
        if identity is None or identity.user_id != owner:
            raise PermissionError("conversation_composer_projection_owner_required")
        if not workspace:
            raise ValueError("conversation_composer_projection_workspace_required")
        page_limit = max(1, min(int(limit), 16))
        current_epoch = int(time.time()) if now_epoch is None else int(now_epoch)
        params: list[Any] = [owner, workspace, current_epoch]
        window_clause = ""
        if window_hash:
            window_clause = " AND task.origin_window_id_hash=?"
            params.append(window_hash)
        params.append(page_limit * 4)
        with closing(self._connect(self.db_path)) as connection:
            rows = connection.execute(
                """
                SELECT task.*, governance_slice.origin_window_identity_reliable,
                       catalog.access_status AS catalog_access_status,
                       binding.access_status AS binding_access_status,
                       binding.status AS binding_status,
                       adoption.is_current AS adoption_is_current
                  FROM projection_tasks AS task
                  JOIN consumer_bindings AS binding
                    ON binding.binding_id=task.binding_id
                   AND binding.source_generation=task.source_generation
                  JOIN source_catalog AS catalog
                    ON catalog.source_ref_id=task.source_ref_id
                   AND catalog.source_generation=task.source_generation
                  JOIN adoptions AS adoption
                    ON adoption.adoption_id=binding.adoption_id
                  JOIN window_governance_slices AS governance_slice
                    ON governance_slice.governance_slice_id=
                       task.governance_slice_id
                   AND governance_slice.binding_id=task.binding_id
                   AND governance_slice.source_generation=
                       task.source_generation
                 WHERE task.owner_user_id=?
                   AND task.workspace_id=?
                   AND task.status IN ('pending','retryable')
                   AND task.projection_json<>'{}'
                   AND (
                        task.retention_expires_at_epoch=0
                        OR task.retention_expires_at_epoch>?
                   )
                   AND adoption.is_current=1
                   AND binding.status='active'
                   AND binding.access_status='readable'
                   AND catalog.access_status='readable'
                   AND governance_slice.status='open'
                   AND governance_slice.origin_window_identity_reliable=1
                """
                + window_clause
                + " ORDER BY task.cursor_to DESC, task.created_at DESC, "
                  "task.processing_unit_id LIMIT ?",
                tuple(params),
            ).fetchall()
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            try:
                projection = json.loads(str(row["projection_json"]))
            except (TypeError, ValueError) as exc:
                raise ConversationGovernanceError(
                    "conversation_composer_projection_storage_corrupt"
                ) from exc
            if not isinstance(projection, Mapping) or not projection:
                continue
            assert_no_locator(projection)
            projection_digest = str(row["projection_digest"])
            if not projection_digest or projection_digest in seen:
                continue
            seen.add(projection_digest)
            content = {
                "projection": json.loads(canonical_json(projection)),
                "source_ref_id": str(row["source_ref_id"]),
                "source_generation": int(row["source_generation"]),
                "projection_digest": projection_digest,
                "origin_window_id_hash": str(
                    row["origin_window_id_hash"]
                ),
                "coverage": {"workspace_id": workspace},
                "retention_expires_at_epoch": int(
                    row["retention_expires_at_epoch"]
                ),
            }
            assert_no_locator(content)
            result.append(
                {
                    "route_scope": str(row["route_scope"]),
                    "observed_at": str(row["created_at"]),
                    "version_fence": {
                        "source_ref_id": str(row["source_ref_id"]),
                        "source_generation": int(row["source_generation"]),
                        "cursor_from": int(row["cursor_from"]),
                        "cursor_to": int(row["cursor_to"]),
                        "origin_window_id_hash": str(
                            row["origin_window_id_hash"]
                        ),
                        "projection_digest": projection_digest,
                    },
                    "content": content,
                    "source_retention_expires_at_epoch": int(
                        row["retention_expires_at_epoch"]
                    ),
                }
            )
            if len(result) >= page_limit:
                break
        return result

    @contextmanager
    def _reconcile_transaction(
        self,
        execution_guard: Callable[[], None],
    ) -> Iterator[sqlite3.Connection]:
        """Atomically commit catalog, locator, binding, cursor and task writes."""

        execution_guard()
        with closing(self._connect(self.db_path)) as connection:
            connection.execute(
                "ATTACH DATABASE ? AS locator_vault",
                (str(self.vault_path),),
            )
            execution_guard()
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                execution_guard()
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()

    def ensure_adoption(
        self,
        *,
        route_scope: str,
        identity: Identity,
        workspace: WorkspaceRecord,
        lookback_days: int,
        policy_epoch: str,
        boundary_at: str,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        guard = execution_guard or noop_execution_guard
        guard()
        self._validate_context(route_scope, identity, workspace)
        if not policy_epoch:
            raise ValueError("conversation_policy_epoch_required")
        boundary_text = str(boundary_at or "").strip()
        if not boundary_text:
            raise ValueError("conversation_adoption_boundary_required")
        try:
            boundary = datetime.fromisoformat(
                boundary_text.replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ValueError(
                "conversation_adoption_boundary_invalid"
            ) from exc
        if boundary.tzinfo is None:
            boundary = boundary.replace(tzinfo=timezone.utc)
        normalized_boundary = boundary.isoformat(timespec="seconds")
        days = max(0, min(int(lookback_days), 365))
        created = False
        with self.transaction(execution_guard=guard) as connection:
            current = connection.execute(
                """
                SELECT * FROM adoptions
                WHERE route_scope=? AND owner_user_id=? AND workspace_id=? AND is_current=1
                """,
                (route_scope, identity.user_id, workspace.workspace_id),
            ).fetchone()
            if current and current["policy_epoch"] == policy_epoch:
                adoption = dict(current)
            else:
                replaced_at = now_iso()
                if current is not None:
                    previous_adoption_id = str(current["adoption_id"])
                    connection.execute(
                        """
                        UPDATE projection_tasks SET status='suspended', projection_json='{}',
                            route_stage_name='', route_stage_json='{}',
                            route_stage_digest='', route_stage_updated_at='',
                            lease_owner='', lease_token='', lease_expires_at_epoch=0,
                            last_error='policy_epoch_replaced', updated_at=?
                        WHERE binding_id IN (
                            SELECT binding_id FROM consumer_bindings WHERE adoption_id=?
                        ) AND status IN ('pending','retryable','running')
                        """,
                        (replaced_at, previous_adoption_id),
                    )
                    connection.execute(
                        """
                        UPDATE consumer_bindings SET status='suspended',
                            triage_status='suspended', triage_preview_json='{}',
                            triage_lease_owner='', triage_lease_token='',
                            triage_lease_expires_at_epoch=0, updated_at=?
                        WHERE adoption_id=? AND status!='complete'
                        """,
                        (replaced_at, previous_adoption_id),
                    )
                    connection.execute(
                        """
                        UPDATE window_governance_slices
                        SET status='suspended', updated_at=?, completed_at=?
                        WHERE adoption_id=? AND status='open'
                        """,
                        (
                            replaced_at,
                            replaced_at,
                            previous_adoption_id,
                        ),
                    )
                previous = connection.execute(
                    """
                    SELECT MAX(adoption_epoch) AS adoption_epoch FROM adoptions
                    WHERE route_scope=? AND owner_user_id=? AND workspace_id=?
                    """,
                    (route_scope, identity.user_id, workspace.workspace_id),
                ).fetchone()
                generation = int(previous["adoption_epoch"] or 0) + 1
                connection.execute(
                    "UPDATE adoptions SET is_current=0, closed_at=? WHERE route_scope=? AND owner_user_id=? AND workspace_id=? AND is_current=1",
                    (replaced_at, route_scope, identity.user_id, workspace.workspace_id),
                )
                history_since = boundary - timedelta(days=days)
                adoption_id = stable_id(
                    "adoption",
                    f"{route_scope}:{identity.user_id}:{workspace.workspace_id}:{generation}:{policy_epoch}",
                )
                connection.execute(
                    """
                    INSERT INTO adoptions(
                        adoption_id, route_scope, owner_user_id, endpoint_id, workspace_id,
                        adoption_epoch, policy_epoch, lookback_days, boundary_at,
                        history_since_at, workspace_generation, is_current, created_at, closed_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?, '')
                    """,
                    (
                        adoption_id,
                        route_scope,
                        identity.user_id,
                        identity.local_device_id,
                        workspace.workspace_id,
                        generation,
                        policy_epoch,
                        days,
                        normalized_boundary,
                        history_since.isoformat(timespec="seconds"),
                        workspace_generation(workspace),
                        1,
                        now_iso(),
                    ),
                )
                adoption = dict(
                    connection.execute("SELECT * FROM adoptions WHERE adoption_id=?", (adoption_id,)).fetchone()
                )
                created = True
        guard()
        guard()
        return {
            **public_adoption(adoption),
            "status": "created" if created else "current",
            "inventory_status": str(adoption["bootstrap_inventory_status"]),
            "reconcile": None,
        }

    def suspend_adoption(
        self,
        *,
        route_scope: str,
        identity: Identity,
        workspace: WorkspaceRecord,
        reason: str,
    ) -> dict[str, Any]:
        """Close the current policy epoch and make all of its work unclaimable."""

        self._validate_context(route_scope, identity, workspace)
        if not reason:
            raise ValueError("conversation_adoption_suspend_reason_required")
        closed_at = now_iso()
        with self.transaction() as connection:
            current = connection.execute(
                """
                SELECT * FROM adoptions
                WHERE route_scope=? AND owner_user_id=? AND workspace_id=? AND is_current=1
                """,
                (route_scope, identity.user_id, workspace.workspace_id),
            ).fetchone()
            if current is None:
                return {
                    "status": "already_suspended",
                    "route_scope": route_scope,
                    "workspace_id": workspace.workspace_id,
                }
            adoption_id = str(current["adoption_id"])
            connection.execute(
                "UPDATE adoptions SET is_current=0, closed_at=? WHERE adoption_id=? AND is_current=1",
                (closed_at, adoption_id),
            )
            connection.execute(
                """
                UPDATE consumer_bindings SET status='suspended',
                    triage_status='suspended', triage_preview_json='{}',
                    triage_lease_owner='', triage_lease_token='',
                    triage_lease_expires_at_epoch=0, updated_at=?
                WHERE adoption_id=? AND status!='complete'
                """,
                (closed_at, adoption_id),
            )
            connection.execute(
                """
                UPDATE window_governance_slices
                SET status='suspended', updated_at=?, completed_at=?
                WHERE adoption_id=? AND status='open'
                """,
                (closed_at, closed_at, adoption_id),
            )
            suspended_tasks = connection.execute(
                """
                UPDATE projection_tasks SET status='suspended',
                    projection_json='{}', route_stage_name='',
                    route_stage_json='{}', route_stage_digest='',
                    route_stage_updated_at='',
                    lease_owner='', lease_token='', lease_expires_at_epoch=0,
                    last_error=?, updated_at=?
                WHERE binding_id IN (
                    SELECT binding_id FROM consumer_bindings WHERE adoption_id=?
                ) AND status IN ('pending','retryable','running')
                """,
                (reason[:500], closed_at, adoption_id),
            ).rowcount
        return {
            "status": "suspended",
            "route_scope": route_scope,
            "workspace_id": workspace.workspace_id,
            "adoption_id": adoption_id,
            "adoption_epoch": int(current["adoption_epoch"]),
            "suspended_tasks": int(suspended_tasks),
            "reason": reason,
        }

    def adoption_reactivation_state(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
    ) -> dict[str, Any]:
        if not route_scope or not owner_user_id or not workspace_id:
            raise ValueError("conversation_adoption_identity_required")
        with closing(self._connect(self.db_path)) as connection:
            current = connection.execute(
                """SELECT adoption_id, adoption_epoch FROM adoptions
                   WHERE route_scope=? AND owner_user_id=? AND workspace_id=?
                     AND is_current=1""",
                (route_scope, owner_user_id, workspace_id),
            ).fetchone()
            if current is not None:
                return {
                    "status": "current",
                    "ever_adopted": True,
                    "boundary_at": "",
                    "adoption_id": str(current["adoption_id"]),
                    "adoption_epoch": int(current["adoption_epoch"]),
                }
            previous = connection.execute(
                """SELECT adoption_id, adoption_epoch, closed_at
                   FROM adoptions WHERE route_scope=? AND owner_user_id=?
                     AND workspace_id=? ORDER BY adoption_epoch DESC LIMIT 1""",
                (route_scope, owner_user_id, workspace_id),
            ).fetchone()
        if previous is None:
            return {
                "status": "first_adoption",
                "ever_adopted": False,
                "boundary_at": "",
                "adoption_id": "",
                "adoption_epoch": 0,
            }
        boundary_at = str(previous["closed_at"])
        if not boundary_at:
            raise ConversationGovernanceError(
                "conversation_closed_adoption_boundary_required"
            )
        return {
            "status": "reactivation",
            "ever_adopted": True,
            "boundary_at": boundary_at,
            "adoption_id": str(previous["adoption_id"]),
            "adoption_epoch": int(previous["adoption_epoch"]),
        }

    def is_route_backlog_caught_up(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
    ) -> bool:
        if not route_scope or not owner_user_id or not workspace_id:
            raise ValueError("conversation_adoption_identity_required")
        with closing(self._connect(self.db_path)) as connection:
            adoption = connection.execute(
                """SELECT adoption_id, bootstrap_inventory_status
                   FROM adoptions WHERE route_scope=? AND owner_user_id=?
                     AND workspace_id=? AND is_current=1""",
                (route_scope, owner_user_id, workspace_id),
            ).fetchone()
            if (
                adoption is None
                or str(adoption["bootstrap_inventory_status"]) != "closed"
            ):
                return False
            unsettled_binding = connection.execute(
                """SELECT 1 FROM consumer_bindings
                   WHERE adoption_id=? AND access_status='readable' AND (
                       triage_status IN ('pending','retryable','running')
                       OR (
                           triage_status IN ('not_required','relevant')
                           AND committed_cursor<discovered_high_watermark
                       )
                   ) LIMIT 1""",
                (str(adoption["adoption_id"]),),
            ).fetchone()
            if unsettled_binding is not None:
                return False
            unsettled_task = connection.execute(
                """SELECT 1 FROM projection_tasks task
                   JOIN consumer_bindings binding
                     ON binding.binding_id=task.binding_id
                   WHERE binding.adoption_id=?
                     AND task.status IN ('pending','retryable','running')
                   LIMIT 1""",
                (str(adoption["adoption_id"]),),
            ).fetchone()
        return unsettled_task is None

    def capture_event_marker(
        self,
        *,
        route_scope: str,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
    ) -> dict[str, Any]:
        self._validate_context(route_scope, identity, workspace)
        marker_payload = {
            "action": event.action,
            "source": event.source,
            "workspace_id": workspace.workspace_id,
            "created_at": event.created_at,
            "window_id_hash": str(event.payload.get("window_id_hash", "")),
            "inbox_ref_id": str(event.payload.get("inbox_ref_id", "")),
            "inbox_high_watermark": int(event.payload.get("inbox_high_watermark", 0) or 0),
            "activity_generation": int(
                event.payload.get("activity_generation", 0) or 0
            ),
            "silence_period_id_hash": str(
                event.payload.get("silence_period_id_hash", "")
            ),
        }
        marker_id = stable_id(
            "conversation-marker",
            f"{route_scope}:{identity.user_id}:{canonical_json(marker_payload)}",
        )
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO event_markers(marker_id, route_scope, owner_user_id, workspace_id, payload_json, created_at)
                VALUES(?,?,?,?,?,?) ON CONFLICT(marker_id) DO NOTHING
                """,
                (
                    marker_id,
                    route_scope,
                    identity.user_id,
                    workspace.workspace_id,
                    canonical_json(marker_payload),
                    now_iso(),
                ),
            )
        return {"marker_id": marker_id, "status": "recorded", "raw_text_persisted": False}

    def reconcile(
        self,
        *,
        route_scope: str,
        identity: Identity,
        workspace: WorkspaceRecord,
        governance_event: ContextEvent | None = None,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        self._validate_context(route_scope, identity, workspace)
        guard()
        adoption = self._current_adoption(route_scope, identity.user_id, workspace.workspace_id)
        guard()
        if adoption is None:
            return {
                "status": "no_adoption",
                "scheduled": 0,
                "coverage": [],
                "next_history_discovery_at_epoch": 0,
            }
        if (
            governance_event is not None
            and self._window_governance_slice_unavailable(
                governance_event,
                identity=identity,
                workspace=workspace,
            )
        ):
            return {
                "status": "no_conversation_slice",
                "scheduled": 0,
                "coverage": [
                    {
                        "source_kind": "hook_inbox",
                        "status": "no_captured_conversation_slice",
                        "window_id_hash": str(
                            governance_event.payload["window_id_hash"]
                        ),
                        "raw_text_included": False,
                    }
                ],
                "next_history_discovery_at_epoch": int(
                    adoption["next_history_discovery_at_epoch"] or 0
                ),
                "history_discovery_ran": False,
                "history_discovery_exhausted": False,
                "governance_mode": "window_slice_unavailable",
                "governance_slice_ids": [],
            }
        governance_boundary = (
            self._window_governance_boundary(
                governance_event,
                identity=identity,
                workspace=workspace,
            )
            if governance_event is not None
            else None
        )
        next_history_discovery_at_epoch = int(
            adoption["next_history_discovery_at_epoch"] or 0
        )
        inventory_plan = self._inventory(
            workspace,
            str(adoption["history_since_at"]),
            adoption=adoption,
            governance_boundary=governance_boundary,
            execution_guard=fence,
        )
        inventory = inventory_plan.inventory
        fence.force()
        source_by_ref: dict[str, TranscriptSource] = {}
        for source in inventory.sources:
            guard()
            source_by_ref[source.source_id] = source
        binding_rows: list[dict[str, Any]] = []
        scheduled = 0
        filtered = 0
        unavailable = 0
        cluster_aliases = sum(
            source.metadata.get("logical_conversation_cluster_primary") is False
            for source in inventory.sources
        )
        deferred_source_refs: set[str] = set()
        governance_slices: dict[str, dict[str, Any]] = {}
        inventory_deferred_count = sum(
            max(
                int(item.details.get("unreadable_files", 0) or 0),
                int(item.details.get("deferred_sources", 0) or 0),
            )
            for item in inventory.coverage
        )
        with self._reconcile_transaction(fence.force) as connection:
            guard()
            if not self._adoption_is_current_locked(
                connection,
                adoption=adoption,
                route_scope=route_scope,
                identity=identity,
                workspace=workspace,
            ):
                return {
                    "status": "stale_adoption",
                    "adoption_id": str(adoption["adoption_id"]),
                    "adoption_epoch": int(adoption["adoption_epoch"]),
                    "inventory_hash": inventory.inventory_hash,
                    "sources": len(inventory.sources),
                    "scheduled": 0,
                    "filtered": 0,
                    "unavailable": 0,
                    "next_history_discovery_at_epoch": (
                        next_history_discovery_at_epoch
                    ),
                    "coverage": [asdict(item) for item in inventory.coverage],
                }

            # BEGIN IMMEDIATE keeps the exact adoption current until this
            # transaction commits. The observer receives the same current-
            # adoption authority check, so its external registry writes can
            # never run for an adoption that was already replaced or closed.
            def current_adoption_guard() -> None:
                fence.force()
                if not self._adoption_is_current_locked(
                    connection,
                    adoption=adoption,
                    route_scope=route_scope,
                    identity=identity,
                    workspace=workspace,
                ):
                    raise ConversationProcessingConflict(
                        "conversation_adoption_not_current"
                    )

            artifact_observer = self.artifact_observers.get(route_scope)
            if artifact_observer:
                for source in inventory.sources:
                    guard()
                    if source.access_status != "readable":
                        continue
                    observed = source.metadata.get("artifact_observations", [])
                    if not isinstance(observed, list) or not observed:
                        continue
                    safe_observations: list[dict[str, Any]] = []
                    for item in observed:
                        guard()
                        if isinstance(item, dict):
                            safe_observations.append(item)
                    current_adoption_guard()
                    source.metadata["artifact_candidate_refs"] = artifact_observer(
                        identity,
                        workspace,
                        source.source_id,
                        safe_observations,
                        execution_guard=current_adoption_guard,
                    )[:20]
                    current_adoption_guard()

            # Reconcile is itself the recovery entrypoint: retire retention-
            # expired work before binding snapshots are rebuilt, so a fresh
            # tail can be reread and scheduled in this same transaction.
            self._expire_projection_payloads_locked(
                connection,
                int(time.time()),
            )
            self._reclaim_expired_locked(connection)
            for source in inventory.sources:
                guard()
                generation = self._upsert_source_locked(
                    connection,
                    source,
                    execution_guard=guard,
                )
                guard()
                binding = self._upsert_binding_locked(
                    connection,
                    adoption=adoption,
                    source=source,
                    source_generation=generation,
                    execution_guard=guard,
                )
                binding_rows.append(binding)
                governance_slice = self._ensure_window_governance_slice_locked(
                    connection,
                    binding=binding,
                    source=source,
                    governance_boundary=governance_boundary,
                    execution_guard=guard,
                )
                if governance_slice is not None:
                    governance_slices[str(binding["binding_id"])] = (
                        governance_slice
                    )
                if (
                    str(binding.get("triage_status", "")) == "retryable"
                    and str(binding.get("triage_preview_json", "")) in {"", "{}"}
                    and _is_history_source_snapshot_change_text(
                        str(binding.get("triage_last_error", ""))
                    )
                ):
                    deferred_source_refs.add(source.source_id)
                if source.access_status != "readable":
                    unavailable += 1
                guard()
            if (
                self._projection_profile(route_scope).profile_id
                == USER_WORK_ANCHOR_PROFILE.profile_id
            ):
                self._record_logical_cluster_repairs_locked(
                    connection,
                    route_scope=route_scope,
                    owner_user_id=identity.user_id,
                    workspace_id=workspace.workspace_id,
                    sources=inventory.sources,
                    execution_guard=guard,
                )
            coverage_rows: list[dict[str, Any]] = []
            for item in inventory.coverage:
                guard()
                coverage_rows.append(asdict(item))
            guard()
            coverage_json = canonical_json(coverage_rows)
            guard()
            reconciled_at = now_iso()
            if inventory_plan.history_discovery_ran:
                progress_bootstrap_closed = bool(
                    self._projection_profile(route_scope).profile_id
                    == PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
                    and inventory_plan.history_discovery_exhausted
                )
                continuation_delay = (
                    HISTORY_DISCOVERY_INTERVAL_SECONDS
                    if inventory_plan.history_discovery_exhausted
                    else HISTORY_DISCOVERY_CONTINUATION_SECONDS
                )
                bootstrap_inventory_status = (
                    "closed"
                    if inventory_plan.history_discovery_exhausted
                    else "pending"
                )
                connection.execute(
                    """
                    UPDATE adoptions SET inventory_hash=?, coverage_json=?,
                        last_reconciled_at=?, bootstrap_inventory_status=?,
                        bootstrap_closed_at=CASE
                            WHEN ?='closed' AND bootstrap_closed_at=''
                            THEN ? ELSE bootstrap_closed_at END,
                        history_discovery_cursor=?, next_history_discovery_at_epoch=?,
                        last_history_discovery_at=?
                    WHERE adoption_id=?
                    """,
                    (
                        inventory.inventory_hash,
                        coverage_json,
                        reconciled_at,
                        bootstrap_inventory_status,
                        bootstrap_inventory_status,
                        reconciled_at,
                        inventory_plan.next_history_discovery_cursor,
                        (
                            0
                            if progress_bootstrap_closed
                            else int(time.time()) + continuation_delay
                        ),
                        reconciled_at,
                        adoption["adoption_id"],
                    ),
                )
            else:
                connection.execute(
                    "UPDATE adoptions SET inventory_hash=?, coverage_json=?, last_reconciled_at=? WHERE adoption_id=?",
                    (
                        inventory.inventory_hash,
                        coverage_json,
                        reconciled_at,
                        adoption["adoption_id"],
                    ),
                )
            guard()
            for binding in binding_rows:
                guard()
                source = source_by_ref.get(str(binding["source_ref_id"]))
                if (
                    source is None
                    or source.access_status != "readable"
                    or str(binding["status"]) in {"complete", "unavailable"}
                ):
                    continue
                if str(binding.get("triage_status", "")) == "cluster_alias":
                    continue
                governance_slice = governance_slices.get(
                    str(binding["binding_id"])
                )
                if governance_slice is None:
                    continue
                if (
                    str(binding.get("triage_status", "")) == "retryable"
                    and str(binding.get("triage_preview_json", "")) in {"", "{}"}
                ):
                    deferred_source_refs.add(source.source_id)
                    continue
                try:
                    outcome = self._schedule_next_projection_locked(
                        connection,
                        route_scope,
                        identity,
                        binding,
                        source,
                        governance_slice=governance_slice,
                        execution_guard=guard,
                    )
                except (OSError, UnicodeError, json.JSONDecodeError, PermissionError) as exc:
                    guard()
                    if _is_history_source_snapshot_change(exc):
                        self._mark_binding_source_deferred_locked(
                            connection,
                            str(binding["binding_id"]),
                            exc,
                            execution_guard=guard,
                        )
                        deferred_source_refs.add(source.source_id)
                    else:
                        self._mark_binding_unavailable_locked(
                            connection,
                            str(binding["binding_id"]),
                            type(exc).__name__,
                            execution_guard=guard,
                        )
                        unavailable += 1
                    continue
                guard()
                scheduled += int(outcome == "scheduled")
                filtered += int(outcome == "filtered")
            deferred = max(inventory_deferred_count, len(deferred_source_refs))
            if deferred:
                inventory.coverage.append(
                    ResolverCoverage(
                        "conversation-source-snapshot",
                        "partial",
                        source_count=0,
                        unavailable_reason="active_history_source_deferred",
                        details={
                            "inventory_mode": "per_source_snapshot_isolation",
                            "deferred_sources": deferred,
                            "retry_mode": "next_reconcile",
                            "stable_sources_blocked": False,
                        },
                    )
                )
                retry_epoch = int(time.time()) + SOURCE_SNAPSHOT_RETRY_SECONDS
                connection.execute(
                    """
                    UPDATE adoptions SET coverage_json=?,
                        next_history_discovery_at_epoch=CASE
                            WHEN next_history_discovery_at_epoch=0
                              OR next_history_discovery_at_epoch>?
                            THEN ? ELSE next_history_discovery_at_epoch END
                    WHERE adoption_id=?
                    """,
                    (
                        canonical_json([asdict(item) for item in inventory.coverage]),
                        retry_epoch,
                        retry_epoch,
                        adoption["adoption_id"],
                    ),
                )
            elif (
                self._projection_profile(route_scope).profile_id
                == PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
                and (
                    str(adoption["bootstrap_inventory_status"]) == "closed"
                    or inventory_plan.history_discovery_exhausted
                )
            ):
                connection.execute(
                    "UPDATE adoptions SET next_history_discovery_at_epoch=0 "
                    "WHERE adoption_id=?",
                    (adoption["adoption_id"],),
                )
            discovery_schedule = connection.execute(
                "SELECT next_history_discovery_at_epoch FROM adoptions "
                "WHERE adoption_id=?",
                (adoption["adoption_id"],),
            ).fetchone()
            if discovery_schedule is None:
                raise ConversationProcessingConflict(
                    "conversation_adoption_missing"
                )
            next_history_discovery_at_epoch = int(discovery_schedule[0] or 0)
            guard()
        fence.force()
        return {
            "status": "ok",
            "adoption_id": adoption["adoption_id"],
            "adoption_epoch": int(adoption["adoption_epoch"]),
            "inventory_hash": inventory.inventory_hash,
            "sources": len(inventory.sources),
            "scheduled": scheduled,
            "filtered": filtered,
            "unavailable": unavailable,
            "deferred": max(inventory_deferred_count, len(deferred_source_refs)),
            "cluster_aliases": cluster_aliases,
            "bootstrap_inventory_status": (
                "closed"
                if inventory_plan.history_discovery_exhausted
                else "pending"
            )
            if inventory_plan.history_discovery_ran
            else str(adoption["bootstrap_inventory_status"]),
            "history_discovery_ran": inventory_plan.history_discovery_ran,
            "history_discovery_exhausted": inventory_plan.history_discovery_exhausted,
            "next_history_discovery_at_epoch": (
                next_history_discovery_at_epoch
            ),
            "coverage": [asdict(item) for item in inventory.coverage],
            "governance_mode": (
                "window_slice" if governance_boundary is not None else "inventory"
            ),
            "governance_slice_ids": sorted(
                str(item["governance_slice_id"])
                for item in governance_slices.values()
            ),
        }

    def claim_projection_batch(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        limit: int,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        exact_window, excluded_windows = normalize_window_selectors(
            origin_window_id_hash,
            excluded_origin_window_id_hashes,
        )
        batch_limit = max(1, min(int(limit), 100))
        now_epoch = int(time.time())
        release_quota_retries = self._release_quota_retries()
        worker_id = f"worker_{uuid.uuid4().hex}"
        claimed: list[dict[str, Any]] = []
        with self.transaction() as connection:
            self._expire_projection_payloads_locked(connection, now_epoch)
            self._reclaim_expired_locked(connection, now_epoch)
            excluded_sql = (
                " AND NOT (task.activity_generation>0 "
                "AND task.origin_window_id_hash IN ("
                + ",".join("?" for _ in excluded_windows)
                + "))"
                if excluded_windows
                else ""
            )
            rows = connection.execute(
                f"""
                SELECT task.* FROM projection_tasks task
                JOIN consumer_bindings binding ON binding.binding_id=task.binding_id
                JOIN adoptions adoption ON adoption.adoption_id=binding.adoption_id
                JOIN source_catalog catalog
                  ON catalog.source_ref_id=binding.source_ref_id
                JOIN window_governance_slices governance_slice
                  ON governance_slice.governance_slice_id=task.governance_slice_id
                WHERE task.route_scope=? AND task.owner_user_id=? AND task.workspace_id=?
                  AND adoption.is_current=1
                  AND task.source_generation=binding.source_generation
                  AND binding.source_generation=catalog.source_generation
                  AND binding.access_status='readable'
                  AND catalog.access_status='readable'
                  AND binding.triage_status IN ('not_required','relevant')
                  AND task.status IN ('pending','retryable')
                  AND (
                    task.retry_at_epoch<=?
                    OR (
                      ?=1 AND task.status='retryable'
                      AND task.last_error IN (
                        'llm_quota_exceeded',
                        'quota:llm_quota_exceeded'
                      )
                    )
                  )
                  AND task.cursor_from=binding.committed_cursor
                  AND governance_slice.status='open'
                  AND governance_slice.binding_id=task.binding_id
                  AND governance_slice.source_generation=task.source_generation
                  AND governance_slice.origin_window_id_hash=task.origin_window_id_hash
                  AND governance_slice.activity_generation=task.activity_generation
                  AND governance_slice.cursor_high_watermark=task.cursor_upper_bound
                  AND (?='' OR task.origin_window_id_hash=?)
                  {excluded_sql}
                ORDER BY task.created_at, task.processing_unit_id
                LIMIT ?
                """,
                (
                    route_scope,
                    owner_user_id,
                    workspace_id,
                    now_epoch,
                    int(release_quota_retries),
                    exact_window,
                    exact_window,
                    *excluded_windows,
                    batch_limit,
                ),
            ).fetchall()
            for row in rows:
                lease_token = uuid.uuid4().hex
                expires = now_epoch + self.lease_seconds
                changed = connection.execute(
                    """
                    UPDATE projection_tasks
                    SET status='running', lease_owner=?, lease_token=?, acquired_at_epoch=?,
                        heartbeat_at_epoch=?, lease_expires_at_epoch=?, attempts=attempts+1,
                        retry_at_epoch=0, last_error='', updated_at=?
                    WHERE processing_unit_id=? AND status IN ('pending','retryable')
                    """,
                    (
                        worker_id,
                        lease_token,
                        now_epoch,
                        now_epoch,
                        expires,
                        now_iso(),
                        row["processing_unit_id"],
                    ),
                ).rowcount
                if not changed:
                    continue
                payload = json.loads(row["projection_json"])
                payload["lease_token"] = lease_token
                payload["lease_expires_at_epoch"] = expires
                claimed.append(payload)
        return claimed

    def design_extraction_counts(self, owner_user_id: str) -> dict[str, Any]:
        """Summarize current design bindings and their retained processing receipts."""
        with closing(self._connect(self.db_path)) as connection:
            bindings = connection.execute(
                """
                SELECT binding.triage_status, COUNT(*) AS total
                FROM consumer_bindings binding
                JOIN adoptions adoption ON adoption.adoption_id=binding.adoption_id
                JOIN source_catalog catalog ON catalog.source_ref_id=binding.source_ref_id
                WHERE binding.route_scope='design_thinking' AND binding.owner_user_id=?
                  AND adoption.is_current=1 AND binding.source_generation=catalog.source_generation
                  AND binding.access_status='readable' AND catalog.access_status='readable'
                GROUP BY binding.triage_status
                """,
                (owner_user_id,),
            ).fetchall()
            results = connection.execute(
                """
                SELECT COUNT(DISTINCT task.processing_unit_id) AS completed,
                       COALESCE(SUM(json_array_length(receipt.payload_json, '$.resource_ids')), 0) AS notes,
                       COALESCE(SUM(json_array_length(receipt.payload_json, '$.generated_proposal_ids')), 0) AS proposals,
                       COALESCE(SUM(json_extract(receipt.payload_json, '$.effect_counts.WriteDesignNegativeCache')), 0) AS rejected,
                       COALESCE(SUM(json_extract(receipt.payload_json, '$.effect_counts.RetainDesignCandidate')), 0) AS low_confidence,
                       COALESCE(SUM(json_array_length(receipt.payload_json, '$.unbound_candidate_ids')), 0) AS unbound,
                       COALESCE(SUM(json_array_length(receipt.payload_json, '$.unchanged_object_keys')), 0) AS unchanged
                FROM projection_tasks task
                JOIN consumer_bindings binding ON binding.binding_id=task.binding_id
                JOIN adoptions adoption ON adoption.adoption_id=binding.adoption_id
                JOIN source_catalog catalog ON catalog.source_ref_id=binding.source_ref_id
                JOIN effect_receipts receipt ON receipt.processing_unit_id=task.processing_unit_id
                WHERE task.route_scope='design_thinking' AND task.owner_user_id=?
                  AND adoption.is_current=1 AND binding.source_generation=catalog.source_generation
                  AND binding.access_status='readable' AND catalog.access_status='readable'
                  AND task.status='completed' AND json_extract(receipt.payload_json, '$.effect')='projection_governed'
                """,
                (owner_user_id,),
            ).fetchone()
        triage = {row["triage_status"]: row["total"] for row in bindings}
        return {"discovered": sum(triage.values()), "triage": triage, "projections": dict(results)}

    def due_history_triage_work(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        now_epoch: int | None = None,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Inspect safe native-history previews waiting for Route triage."""

        exact_window, excluded_windows = normalize_window_selectors(
            origin_window_id_hash,
            excluded_origin_window_id_hashes,
        )
        current_epoch = int(time.time()) if now_epoch is None else int(now_epoch)
        with self.transaction() as connection:
            self._reclaim_expired_locked(connection, current_epoch)
            excluded_sql = (
                " AND NOT (governance_slice.activity_generation>0 "
                "AND governance_slice.origin_window_id_hash IN ("
                + ",".join("?" for _ in excluded_windows)
                + "))"
                if excluded_windows
                else ""
            )
            rows = connection.execute(
                f"""
                SELECT binding.triage_status, binding.triage_retry_at_epoch,
                       binding.triage_attempts, binding.triage_last_error
                FROM consumer_bindings binding
                JOIN adoptions adoption ON adoption.adoption_id=binding.adoption_id
                JOIN source_catalog catalog
                  ON catalog.source_ref_id=binding.source_ref_id
                WHERE binding.route_scope=? AND binding.owner_user_id=?
                  AND binding.workspace_id=? AND adoption.is_current=1
                  AND binding.source_generation=catalog.source_generation
                  AND binding.access_status='readable'
                  AND catalog.access_status='readable'
                  AND binding.triage_status IN ('pending','retryable')
                  AND binding.triage_preview_digest!=''
                  AND binding.triage_preview_json NOT IN ('','{{}}')
                  AND EXISTS(
                    SELECT 1 FROM window_governance_slices governance_slice
                    WHERE governance_slice.binding_id=binding.binding_id
                      AND governance_slice.status='open'
                      AND governance_slice.cursor_from<binding.triage_cursor_to
                      AND governance_slice.cursor_high_watermark>=binding.triage_cursor_to
                      AND (?='' OR governance_slice.origin_window_id_hash=?)
                      {excluded_sql}
                  )
                ORDER BY binding.triage_retry_at_epoch, binding.created_at,
                         binding.binding_id
                """,
                (
                    route_scope,
                    owner_user_id,
                    workspace_id,
                    exact_window,
                    exact_window,
                    *excluded_windows,
                ),
            ).fetchall()
        due = [
            row
            for row in rows
            if int(row["triage_retry_at_epoch"] or 0) <= current_epoch
        ]
        retries = [row for row in rows if row["triage_status"] == "retryable"]
        return {
            "status": "due" if due else "idle",
            "route_scope": route_scope,
            "owner_user_id": owner_user_id,
            "workspace_id": workspace_id,
            "due_count": len(due),
            "pending_count": len(rows),
            "retryable_count": len(retries),
            "max_attempts": max((int(row["triage_attempts"]) for row in retries), default=0),
            "retry_reasons": dict(Counter(
                history_triage_failure_code(row["triage_last_error"]) for row in retries
            )),
            "next_due_at_epoch": min(
                (int(row["triage_retry_at_epoch"] or 0) for row in rows),
                default=0,
            ),
        }

    def claim_history_triage_batch(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        limit: int,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        """Lease multiple safe previews for one batched LLM screening call."""

        profile = self.projection_profiles.get(route_scope)
        if profile is None or not profile.history_triage_kind:
            return []
        exact_window, excluded_windows = normalize_window_selectors(
            origin_window_id_hash,
            excluded_origin_window_id_hashes,
        )
        batch_limit = max(1, min(int(limit), 32))
        current_epoch = int(time.time())
        worker_id = f"triage_worker_{uuid.uuid4().hex}"
        claimed: list[dict[str, Any]] = []
        with self.transaction() as connection:
            self._reclaim_expired_locked(connection, current_epoch)
            excluded_sql = (
                " AND NOT (governance_slice.activity_generation>0 "
                "AND governance_slice.origin_window_id_hash IN ("
                + ",".join("?" for _ in excluded_windows)
                + "))"
                if excluded_windows
                else ""
            )
            rows = connection.execute(
                f"""
                SELECT binding.* FROM consumer_bindings binding
                JOIN adoptions adoption ON adoption.adoption_id=binding.adoption_id
                JOIN source_catalog catalog
                  ON catalog.source_ref_id=binding.source_ref_id
                WHERE binding.route_scope=? AND binding.owner_user_id=?
                  AND binding.workspace_id=? AND adoption.is_current=1
                  AND binding.source_generation=catalog.source_generation
                  AND binding.access_status='readable'
                  AND catalog.access_status='readable'
                  AND binding.triage_status IN ('pending','retryable')
                  AND binding.triage_preview_digest!=''
                  AND binding.triage_preview_json NOT IN ('','{{}}')
                  AND binding.triage_retry_at_epoch<=?
                  AND EXISTS(
                    SELECT 1 FROM window_governance_slices governance_slice
                    WHERE governance_slice.binding_id=binding.binding_id
                      AND governance_slice.status='open'
                      AND governance_slice.cursor_from<binding.triage_cursor_to
                      AND governance_slice.cursor_high_watermark>=binding.triage_cursor_to
                      AND (?='' OR governance_slice.origin_window_id_hash=?)
                      {excluded_sql}
                  )
                ORDER BY binding.created_at, binding.binding_id
                LIMIT ?
                """,
                (
                    route_scope,
                    owner_user_id,
                    workspace_id,
                    current_epoch,
                    exact_window,
                    exact_window,
                    *excluded_windows,
                    batch_limit,
                ),
            ).fetchall()
            for row in rows:
                lease_token = uuid.uuid4().hex
                lease_expires = current_epoch + self.lease_seconds
                changed = connection.execute(
                    """
                    UPDATE consumer_bindings
                    SET triage_status='running', triage_lease_owner=?,
                        triage_lease_token=?, triage_lease_expires_at_epoch=?,
                        triage_attempts=triage_attempts+1,
                        triage_retry_at_epoch=0, triage_last_error='',
                        updated_at=?
                    WHERE binding_id=?
                      AND triage_status IN ('pending','retryable')
                    """,
                    (
                        worker_id,
                        lease_token,
                        lease_expires,
                        now_iso(),
                        row["binding_id"],
                    ),
                ).rowcount
                if not changed:
                    continue
                preview = json.loads(str(row["triage_preview_json"]))
                assert_no_locator(preview)
                governance_slice = self._governance_slice_for_binding_locked(
                    connection,
                    binding_id=str(row["binding_id"]),
                    cursor_to=int(row["triage_cursor_to"]),
                )
                claimed.append(
                    {
                        "binding_id": str(row["binding_id"]),
                        "source_ref_id": str(row["source_ref_id"]),
                        "source_generation": int(row["source_generation"]),
                        "preview_digest": str(row["triage_preview_digest"]),
                        "preview": preview,
                        "lease_token": lease_token,
                        "lease_expires_at_epoch": lease_expires,
                        "triage_attempts": int(row["triage_attempts"]) + 1,
                        "governance_slice_id": str(
                            governance_slice["governance_slice_id"]
                        ),
                        "origin_window_id_hash": str(
                            governance_slice["origin_window_id_hash"]
                        ),
                        "activity_generation": int(
                            governance_slice["activity_generation"]
                        ),
                        "cursor_upper_bound": int(
                            governance_slice["cursor_high_watermark"]
                        ),
                        "work_episode_ref": str(
                            governance_slice["work_episode_ref"]
                        ),
                    }
                )
        return claimed

    def commit_history_triage(
        self,
        *,
        route_scope: str,
        binding_id: str,
        lease_token: str,
        preview_digest: str,
        decision: str,
        work_package_affinity_ids: Sequence[str] = (),
        catalog_proposal_candidate: bool = False,
        reason: str,
    ) -> dict[str, Any]:
        """Commit screening and discard an irrelevant window without Projection LLMs."""

        normalized = str(decision).strip().lower()
        if normalized not in {"relevant", "uncertain", "rejected"}:
            raise ValueError("history_triage_decision_invalid")
        affinity_ids = [str(item).strip() for item in work_package_affinity_ids]
        if (
            any(not item for item in affinity_ids)
            or len(set(affinity_ids)) != len(affinity_ids)
            or len(affinity_ids) > 24
        ):
            raise ValueError("history_triage_work_package_affinity_invalid")
        progress_triage = route_scope == "public_project_work_progress"
        if not isinstance(catalog_proposal_candidate, bool):
            raise ValueError("history_triage_catalog_candidate_invalid")
        if (
            progress_triage
            and normalized == "rejected"
            and (affinity_ids or catalog_proposal_candidate)
        ):
            raise ValueError("history_triage_rejected_affinity_forbidden")
        if (
            progress_triage
            and normalized in {"relevant", "uncertain"}
            and not affinity_ids
            and not catalog_proposal_candidate
        ):
            raise ValueError("history_triage_work_package_affinity_required")
        with self.transaction() as connection:
            row = connection.execute(
                """
                SELECT binding.*, adoption.is_current,
                       adoption.endpoint_id AS adoption_endpoint_id,
                       catalog.source_generation AS catalog_generation
                FROM consumer_bindings binding
                JOIN adoptions adoption ON adoption.adoption_id=binding.adoption_id
                JOIN source_catalog catalog
                  ON catalog.source_ref_id=binding.source_ref_id
                WHERE binding.binding_id=? AND binding.route_scope=?
                """,
                (binding_id, route_scope),
            ).fetchone()
            if row is None:
                raise KeyError("history_triage_binding_not_found")
            if (
                str(row["triage_status"]) != "running"
                or not lease_token
                or str(row["triage_lease_token"]) != lease_token
                or int(row["triage_lease_expires_at_epoch"]) < int(time.time())
            ):
                raise ConversationLeaseConflict("history_triage_lease_not_owned")
            if (
                int(row["is_current"]) != 1
                or int(row["source_generation"])
                != int(row["catalog_generation"])
            ):
                raise ConversationProcessingConflict(
                    "history_triage_source_not_current"
                )
            if str(row["triage_preview_digest"]) != str(preview_digest):
                connection.execute(
                    """
                    UPDATE consumer_bindings
                    SET triage_status='pending', triage_retry_at_epoch=0,
                        triage_lease_owner='', triage_lease_token='',
                        triage_lease_expires_at_epoch=0,
                        triage_last_error='preview_changed_during_triage',
                        updated_at=? WHERE binding_id=?
                    """,
                    (now_iso(), binding_id),
                )
                return {"status": "stale_preview", "binding_id": binding_id}

            safe_reason = scrub_conversation_projection_text(str(reason))[:1000]
            result_json = canonical_json(
                {
                    "decision": normalized,
                    "work_package_affinity_ids": affinity_ids,
                    "catalog_proposal_candidate": (
                        catalog_proposal_candidate
                    ),
                    "reason": safe_reason,
                    "preview_digest": preview_digest,
                    "completed_at": now_iso(),
                }
            )
            if normalized in {"relevant", "uncertain"}:
                profile = self.projection_profiles.get(route_scope)
                if (
                    profile is not None
                    and profile.profile_id
                    == PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
                ):
                    return self._commit_progress_history_triage_locked(
                        connection,
                        row=row,
                        preview_digest=preview_digest,
                        decision=normalized,
                        work_package_affinity_ids=affinity_ids,
                        catalog_proposal_candidate=(
                            catalog_proposal_candidate
                        ),
                        result_json=result_json,
                    )
                connection.execute(
                    """
                    UPDATE consumer_bindings
                    SET triage_status='relevant', triage_result_json=?,
                        triage_preview_json='{}', triage_lease_owner='',
                        triage_lease_token='', triage_lease_expires_at_epoch=0,
                        triage_last_error='', updated_at=?
                    WHERE binding_id=?
                    """,
                    (result_json, now_iso(), binding_id),
                )
                return {
                    "status": "relevant",
                    "binding_id": binding_id,
                    "decision": normalized,
                }

            cursor_to = int(row["triage_cursor_to"])
            if cursor_to < int(row["committed_cursor"]):
                raise ConversationProcessingConflict(
                    "history_triage_cursor_regressed"
                )
            terminal_at = now_iso()
            connection.execute(
                """
                UPDATE projection_tasks
                SET status='triage_rejected', projection_json='{}',
                    route_stage_name='', route_stage_json='{}',
                    route_stage_digest='', route_stage_updated_at='',
                    lease_owner='', lease_token='', lease_expires_at_epoch=0,
                    last_error='history_window_irrelevant', updated_at=?
                WHERE binding_id=?
                  AND status IN ('pending','retryable')
                  AND cursor_to<=?
                """,
                (terminal_at, binding_id, cursor_to),
            )
            binding_status = (
                "complete"
                if cursor_to >= int(row["discovered_high_watermark"])
                else "active"
            )
            connection.execute(
                """
                UPDATE consumer_bindings
                SET committed_cursor=?, stage_cursor=?, status=?,
                    triage_status='rejected', triage_result_json=?,
                    triage_preview_json='{}', triage_lease_owner='',
                    triage_lease_token='', triage_lease_expires_at_epoch=0,
                    triage_last_error='', updated_at=?
                WHERE binding_id=? AND committed_cursor<=?
                """,
                (
                    cursor_to,
                    cursor_to,
                    binding_status,
                    result_json,
                    terminal_at,
                    binding_id,
                    cursor_to,
                ),
            )
            self._complete_governance_slices_through_locked(
                connection,
                binding_id=binding_id,
                committed_cursor=cursor_to,
            )
            return {
                "status": "rejected",
                "binding_id": binding_id,
                "committed_cursor": cursor_to,
            }

    def _commit_progress_history_triage_locked(
        self,
        connection: sqlite3.Connection,
        *,
        row: sqlite3.Row,
        preview_digest: str,
        decision: str,
        work_package_affinity_ids: Sequence[str],
        catalog_proposal_candidate: bool,
        result_json: str,
    ) -> dict[str, Any]:
        """Commit the final single bounded history-preview processing unit."""

        raw_preview = json.loads(str(row["triage_preview_json"]))
        if not isinstance(raw_preview, Mapping):
            raise ConversationProcessingConflict(
                "progress_history_preview_mapping_required"
            )
        preview = dict(raw_preview)
        raw_sampling = preview.get("sampling")
        range_count = (
            raw_sampling.get("resolver_range_count")
            if isinstance(raw_sampling, Mapping)
            else None
        )
        if (
            preview.get("triage_kind")
            != "public_project_work_progress"
            or preview.get("bounded_sampling") is not True
            or not isinstance(raw_sampling, Mapping)
            or raw_sampling.get(
                "full_window_materialized_in_preview"
            )
            is not False
            or raw_sampling.get("full_window_sent_to_llm")
            is not False
            or raw_sampling.get("cold_snapshot_parse_limit") != 1
            or raw_sampling.get("resolver_batch_calls") != 1
            or raw_sampling.get("resolver_batch_call_limit") != 1
            or raw_sampling.get("local_message_text_limit")
            != PROGRESS_HISTORY_SAMPLE_MESSAGE_CHARS
            or isinstance(range_count, bool)
            or not isinstance(range_count, int)
            or range_count < 1
            or range_count > PROGRESS_HISTORY_SAMPLE_POINT_LIMIT + 2
        ):
            raise ConversationProcessingConflict(
                "progress_history_bounded_preview_required"
            )

        cursor_from = int(row["committed_cursor"])
        cursor_to = int(row["triage_cursor_to"])
        if (
            cursor_to < cursor_from
            or int(preview.get("cursor_from", -1)) != cursor_from
            or int(preview.get("cursor_to", -1)) != cursor_to
            or str(preview.get("source_ref_id", ""))
            != str(row["source_ref_id"])
        ):
            raise ConversationProcessingConflict(
                "progress_history_preview_range_mismatch"
            )

        owner_turns: list[dict[str, Any]] = []
        seen_owner: set[tuple[int, str]] = set()
        raw_owner_turns = preview.get("owner_turn_candidates", [])
        if not isinstance(raw_owner_turns, list):
            raise ConversationProcessingConflict(
                "progress_history_owner_preview_invalid"
            )
        for raw in raw_owner_turns:
            if not isinstance(raw, Mapping):
                raise ConversationProcessingConflict(
                    "progress_history_owner_preview_invalid"
                )
            cursor = int(raw.get("cursor", 0) or 0)
            content_hash = str(raw.get("content_hash", ""))
            timestamp = str(raw.get("timestamp", ""))
            excerpt = scrub_conversation_projection_text(
                str(raw.get("excerpt", ""))
            )[:HISTORY_TRIAGE_OWNER_EXCERPT_CHARS]
            identity = (cursor, content_hash)
            if (
                cursor <= cursor_from
                or cursor > cursor_to
                or not content_hash
                or not timestamp
                or not excerpt.strip()
                or bool(raw.get("quoted_or_forwarded", False))
                or identity in seen_owner
            ):
                continue
            seen_owner.add(identity)
            owner_turns.append(
                {
                    "cursor": cursor,
                    "role": "user",
                    "text": excerpt,
                    "content_hash": content_hash,
                    "timestamp": timestamp,
                }
            )
        owner_turns.sort(
            key=lambda item: (int(item["cursor"]), str(item["content_hash"]))
        )
        owner_turns = owner_turns[:HISTORY_TRIAGE_OWNER_CANDIDATE_LIMIT]

        context_messages: list[dict[str, Any]] = []
        seen_context: set[tuple[int, str, str]] = set()
        for field in ("native_summaries", "first_turns", "latest_turns"):
            values = preview.get(field, [])
            if not isinstance(values, list):
                raise ConversationProcessingConflict(
                    "progress_history_context_preview_invalid"
                )
            for raw in values:
                if not isinstance(raw, Mapping):
                    raise ConversationProcessingConflict(
                        "progress_history_context_preview_invalid"
                    )
                role = str(raw.get("role", ""))
                if role not in {"assistant", "summary"}:
                    continue
                cursor = int(raw.get("cursor", 0) or 0)
                content_hash = str(raw.get("content_hash", ""))
                timestamp = str(raw.get("timestamp", ""))
                text = scrub_conversation_projection_text(
                    str(raw.get("text", ""))
                )[:600]
                identity = (cursor, role, content_hash)
                if (
                    cursor <= cursor_from
                    or cursor > cursor_to
                    or not content_hash
                    or not text.strip()
                    or identity in seen_context
                ):
                    continue
                seen_context.add(identity)
                context_messages.append(
                    {
                        "cursor": cursor,
                        "role": role,
                        "text": text,
                        "content_hash": content_hash,
                        "timestamp": timestamp,
                        "evidence_role": (
                            "agent_progress_report"
                            if role == "assistant"
                            else "context_only"
                        ),
                    }
                )
        context_messages.sort(
            key=lambda item: (int(item["cursor"]), str(item["content_hash"]))
        )
        context_messages = context_messages[:10]

        progress_messages = [
            {**dict(item), "evidence_role": "owner_statement"}
            for item in owner_turns
        ] + context_messages
        progress_messages.sort(
            key=lambda item: (int(item["cursor"]), str(item["content_hash"]))
        )
        factual_messages = [
            item
            for item in progress_messages
            if str(item["evidence_role"])
            in {"owner_statement", "agent_progress_report"}
        ]
        terminal_at = now_iso()
        if not factual_messages:
            no_evidence_result = json.loads(result_json)
            no_evidence_result["final_disposition"] = (
                "no_progress_evidence"
            )
            binding_status = (
                "complete"
                if cursor_to >= int(row["discovered_high_watermark"])
                else "active"
            )
            changed = connection.execute(
                """
                UPDATE consumer_bindings
                SET committed_cursor=?, stage_cursor=?, status=?,
                    triage_status='rejected', triage_result_json=?,
                    triage_preview_json='{}', triage_lease_owner='',
                    triage_lease_token='', triage_lease_expires_at_epoch=0,
                    triage_last_error='', updated_at=?
                WHERE binding_id=? AND committed_cursor=?
                """,
                (
                    cursor_to,
                    cursor_to,
                    binding_status,
                    canonical_json(no_evidence_result),
                    terminal_at,
                    str(row["binding_id"]),
                    cursor_from,
                ),
            ).rowcount
            if changed != 1:
                raise ConversationProcessingConflict(
                    "progress_history_preview_cursor_conflict"
                )
            self._complete_governance_slices_through_locked(
                connection,
                binding_id=str(row["binding_id"]),
                committed_cursor=cursor_to,
            )
            return {
                "status": "no_progress_evidence",
                "binding_id": str(row["binding_id"]),
                "decision": decision,
                "committed_cursor": cursor_to,
            }

        text_value = "\n\n".join(str(item["text"]) for item in owner_turns)
        content_digest = sha256_text(
            canonical_json(
                [
                    {
                        "role": str(item["role"]),
                        "content_hash": str(item["content_hash"]),
                        "evidence_role": str(item["evidence_role"]),
                    }
                    for item in progress_messages
                ]
            )
        )
        projection_digest = sha256_text(
            canonical_json(
                {
                    "profile": (
                        PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
                    ),
                    "source_ref_id": str(row["source_ref_id"]),
                    "source_generation": int(row["source_generation"]),
                    "cursor_from": cursor_from,
                    "cursor_to": cursor_to,
                    "preview_digest": preview_digest,
                    "owner_content_hashes": [
                        str(item["content_hash"]) for item in owner_turns
                    ],
                    "context_content_hashes": [
                        str(item["content_hash"])
                        for item in context_messages
                    ],
                    "work_package_affinity_ids": [
                        str(item) for item in work_package_affinity_ids
                    ],
                    "catalog_proposal_candidate": (
                        catalog_proposal_candidate
                    ),
                }
            )
        )
        cluster_id = stable_id(
            "evidence-cluster", str(row["source_ref_id"])
        )
        processing_unit_id = stable_id(
            "processing-unit",
            f"{row['binding_id']}:{cursor_from}:{cursor_to}:"
            f"{projection_digest}",
        )
        governance_slice = self._governance_slice_for_binding_locked(
            connection,
            binding_id=str(row["binding_id"]),
            cursor_to=cursor_to,
        )
        projection = {
            "processing_unit_id": processing_unit_id,
            "source_ref_id": str(row["source_ref_id"]),
            "source_generation": int(row["source_generation"]),
            "source_range_class": "message_cursor_range",
            "cursor_range": f"{cursor_from + 1}:{cursor_to}",
            "projection_digest": projection_digest,
            "content_digest": content_digest,
            "projection_version": (
                PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
            ),
            "text": text_value,
            "actor_user_id": str(row["owner_user_id"]),
            "speaker_role": "user" if owner_turns else "conversation",
            "attribution_status": (
                "authenticated_owner"
                if owner_turns
                else "verified_local_source"
            ),
            "authenticated_endpoint_id": str(
                row["adoption_endpoint_id"]
            ),
            "quoted_or_forwarded": False,
            "occurred_at": max(
                str(item["timestamp"]) for item in factual_messages
            ),
            "cluster_id": cluster_id,
            "cluster_alias_refs": [],
            "coverage": {
                "workspace_id": str(row["workspace_id"]),
                "adoption_epoch": int(row["adoption_epoch"]),
                "source_ref_is_opaque": True,
                "opaque_source_only": True,
                "history_projection_mode": "bounded_preview",
                "history_preview_digest": preview_digest,
                "history_cursor_from": cursor_from,
                "history_cursor_to": cursor_to,
                "work_package_affinity_ids": [
                    str(item) for item in work_package_affinity_ids
                ],
                "catalog_proposal_candidate": catalog_proposal_candidate,
                "full_history_replayed": False,
                "sampling": dict(preview["sampling"]),
            },
            "message_count": len(progress_messages),
            "explicit_owner_statement": False,
            "owner_authored": False,
            "artifact_candidate_refs": [],
            "projected_messages": progress_messages,
            "governance_slice_id": str(
                governance_slice["governance_slice_id"]
            ),
            "origin_window_id_hash": str(
                governance_slice["origin_window_id_hash"]
            ),
            "activity_generation": int(
                governance_slice["activity_generation"]
            ),
            "cursor_upper_bound": int(
                governance_slice["cursor_high_watermark"]
            ),
            "work_episode_ref": str(
                governance_slice["work_episode_ref"]
            ),
        }
        assert_no_locator(projection)
        payload = canonical_json(projection)
        connection.execute(
            """
            INSERT INTO projection_tasks(
                processing_unit_id, route_scope, owner_user_id, workspace_id,
                binding_id, source_ref_id, source_generation, cursor_from,
                cursor_to, governance_slice_id, origin_window_id_hash,
                activity_generation, cursor_upper_bound, work_episode_ref,
                projection_digest, content_digest,
                logical_cluster_ref, projection_json, route_stage_name,
                route_stage_json, route_stage_digest, route_stage_updated_at,
                status, retry_at_epoch, attempts, lease_owner, lease_token,
                acquired_at_epoch, heartbeat_at_epoch, lease_expires_at_epoch,
                receipt_set_digest, last_error, created_at, updated_at,
                completed_at, retention_expires_at_epoch
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'','{}','','','pending',0,0,
                     '','',0,0,0,'','',?,?,'',0)
            """,
            (
                processing_unit_id,
                str(row["route_scope"]),
                str(row["owner_user_id"]),
                str(row["workspace_id"]),
                str(row["binding_id"]),
                str(row["source_ref_id"]),
                int(row["source_generation"]),
                cursor_from,
                cursor_to,
                str(governance_slice["governance_slice_id"]),
                str(governance_slice["origin_window_id_hash"]),
                int(governance_slice["activity_generation"]),
                int(governance_slice["cursor_high_watermark"]),
                str(governance_slice["work_episode_ref"]),
                projection_digest,
                content_digest,
                cluster_id,
                payload,
                terminal_at,
                terminal_at,
            ),
        )
        changed = connection.execute(
            """
            UPDATE consumer_bindings
            SET stage_cursor=?, status='active', triage_status='relevant',
                triage_result_json=?, triage_preview_json='{}',
                triage_lease_owner='', triage_lease_token='',
                triage_lease_expires_at_epoch=0, triage_last_error='',
                updated_at=?
            WHERE binding_id=? AND committed_cursor=?
            """,
            (
                cursor_to,
                result_json,
                terminal_at,
                str(row["binding_id"]),
                cursor_from,
            ),
        ).rowcount
        if changed != 1:
            raise ConversationProcessingConflict(
                "progress_history_preview_cursor_conflict"
            )
        return {
            "status": "relevant",
            "binding_id": str(row["binding_id"]),
            "decision": decision,
            "processing_unit_id": processing_unit_id,
            "cursor_range": f"{cursor_from + 1}:{cursor_to}",
            "history_projection_mode": "bounded_preview",
        }

    def defer_history_triage(
        self,
        *,
        route_scope: str,
        binding_id: str,
        lease_token: str,
        reason: str,
        retry_at: str,
    ) -> None:
        retry_epoch = timestamp_epoch(retry_at)
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM consumer_bindings WHERE binding_id=? AND route_scope=?",
                (binding_id, route_scope),
            ).fetchone()
            if row is None:
                raise KeyError("history_triage_binding_not_found")
            if (
                str(row["triage_status"]) != "running"
                or str(row["triage_lease_token"]) != lease_token
                or int(row["triage_lease_expires_at_epoch"]) < int(time.time())
            ):
                raise ConversationLeaseConflict("history_triage_lease_not_owned")
            connection.execute(
                """
                UPDATE consumer_bindings
                SET triage_status='retryable', triage_retry_at_epoch=?,
                    triage_last_error=?, triage_lease_owner='',
                    triage_lease_token='', triage_lease_expires_at_epoch=0,
                    updated_at=? WHERE binding_id=?
                """,
                (retry_epoch, str(reason)[:500], now_iso(), binding_id),
            )

    def continue_history_triage(
        self,
        *,
        route_scope: str,
        binding_id: str,
        lease_token: str,
        retry_at: str,
    ) -> None:
        """Release a claimed triage window without recording a failure."""

        retry_epoch = timestamp_epoch(retry_at)
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM consumer_bindings "
                "WHERE binding_id=? AND route_scope=?",
                (binding_id, route_scope),
            ).fetchone()
            if row is None:
                raise KeyError("history_triage_binding_not_found")
            if (
                str(row["triage_status"]) != "running"
                or str(row["triage_lease_token"]) != lease_token
                or int(row["triage_lease_expires_at_epoch"])
                < int(time.time())
            ):
                raise ConversationLeaseConflict(
                    "history_triage_lease_not_owned"
                )
            connection.execute(
                """
                UPDATE consumer_bindings
                SET triage_status='pending', triage_retry_at_epoch=?,
                    triage_last_error='', triage_lease_owner='',
                    triage_lease_token='', triage_lease_expires_at_epoch=0,
                    updated_at=? WHERE binding_id=?
                """,
                (retry_epoch, now_iso(), binding_id),
            )

    def load_processing_stage(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
    ) -> dict[str, Any]:
        with closing(self._connect(self.db_path)) as connection:
            task = connection.execute(
                "SELECT * FROM projection_tasks WHERE processing_unit_id=? AND route_scope=?",
                (processing_unit_id, route_scope),
            ).fetchone()
            if task is None:
                raise KeyError("processing_unit_not_found")
            self._require_live_lease(task, lease_token)
            payload = json.loads(str(task["route_stage_json"]))
            assert_no_locator(payload)
            return {
                "stage_name": str(task["route_stage_name"]),
                "stage_digest": str(task["route_stage_digest"]),
                "stage_payload": payload,
                "stage_updated_at": str(task["route_stage_updated_at"]),
            }

    def save_processing_stage(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
        stage_name: str,
        stage_payload: Mapping[str, Any],
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        guard = execution_guard or noop_execution_guard
        if not stage_name:
            raise ValueError("processing_route_stage_name_required")
        payload = to_plain(stage_payload)
        assert_no_locator(payload)
        payload_json = canonical_json(payload)
        digest = sha256_text(payload_json)
        with self.transaction(execution_guard=guard) as connection:
            task = connection.execute(
                "SELECT * FROM projection_tasks WHERE processing_unit_id=? AND route_scope=?",
                (processing_unit_id, route_scope),
            ).fetchone()
            if task is None:
                raise KeyError("processing_unit_not_found")
            self._require_current_source_generation(connection, task)
            self._require_live_lease(task, lease_token)
            existing_name = str(task["route_stage_name"])
            existing_digest = str(task["route_stage_digest"])
            if existing_name:
                if existing_name != stage_name or existing_digest != digest:
                    raise ConversationProcessingConflict(
                        "processing_route_stage_conflict"
                    )
                return {
                    "status": "already_saved",
                    "stage_name": existing_name,
                    "stage_digest": existing_digest,
                }
            updated_at = now_iso()
            connection.execute(
                """
                UPDATE projection_tasks
                SET route_stage_name=?, route_stage_json=?,
                    route_stage_digest=?, route_stage_updated_at=?, updated_at=?
                WHERE processing_unit_id=?
                """,
                (
                    stage_name,
                    payload_json,
                    digest,
                    updated_at,
                    updated_at,
                    processing_unit_id,
                ),
            )
        return {
            "status": "saved",
            "stage_name": stage_name,
            "stage_digest": digest,
        }

    def validate_claimed_projection(
        self,
        projection: Mapping[str, Any],
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        endpoint_id: str,
        projection_version: str,
    ) -> ClaimedProjectionEnvelope:
        """Recheck a claimed wire against its durable task and live authority."""

        processing_unit_id = str(projection.get("processing_unit_id", ""))
        if not processing_unit_id:
            raise ValueError("claimed_projection_processing_unit_id_required")
        with closing(self._connect(self.db_path)) as connection:
            task = connection.execute(
                "SELECT * FROM projection_tasks WHERE processing_unit_id=?",
                (processing_unit_id,),
            ).fetchone()
            if task is None:
                raise ConversationProcessingConflict(
                    "claimed_projection_task_not_found"
                )
            claimed_projection = dict(projection)
            claimed_projection.setdefault("lease_token", str(task["lease_token"]))
            claimed_projection.setdefault(
                "lease_expires_at_epoch",
                int(task["lease_expires_at_epoch"]),
            )
            envelope = validate_claimed_projection_envelope(
                claimed_projection,
                owner_user_id=owner_user_id,
                workspace_id=workspace_id,
                endpoint_id=endpoint_id,
                projection_version=projection_version,
            )
            if (
                str(task["route_scope"]) != route_scope
                or str(task["owner_user_id"]) != owner_user_id
                or str(task["workspace_id"]) != workspace_id
                or str(task["source_ref_id"])
                != str(claimed_projection["source_ref_id"])
                or int(task["source_generation"])
                != envelope.source_generation
                or int(task["cursor_from"]) != envelope.cursor_from
                or int(task["cursor_to"]) != envelope.cursor_to
                or str(task["projection_digest"])
                != str(claimed_projection["projection_digest"])
                or str(task["content_digest"])
                != str(claimed_projection["content_digest"])
                or str(task["governance_slice_id"])
                != envelope.governance_slice_id
                or str(task["origin_window_id_hash"])
                != envelope.origin_window_id_hash
                or int(task["activity_generation"])
                != envelope.activity_generation
                or int(task["cursor_upper_bound"])
                != envelope.cursor_upper_bound
                or str(task["work_episode_ref"])
                != envelope.work_episode_ref
            ):
                raise ConversationProcessingConflict(
                    "claimed_projection_task_mismatch"
                )
            persisted = json.loads(str(task["projection_json"]))
            claimed_payload = {
                key: value
                for key, value in claimed_projection.items()
                if key not in {"lease_token", "lease_expires_at_epoch"}
            }
            if canonical_json(persisted) != canonical_json(claimed_payload):
                raise ConversationProcessingConflict(
                    "claimed_projection_payload_mismatch"
                )
            self._require_current_source_generation(connection, task)
            self._require_live_lease(task, str(claimed_projection["lease_token"]))
            adoption = connection.execute(
                """
                SELECT binding.adoption_epoch, adoption.is_current
                FROM consumer_bindings binding
                JOIN adoptions adoption
                  ON adoption.adoption_id=binding.adoption_id
                WHERE binding.binding_id=?
                """,
                (task["binding_id"],),
            ).fetchone()
            if (
                adoption is None
                or int(adoption["is_current"]) != 1
                or int(adoption["adoption_epoch"])
                != envelope.adoption_epoch
            ):
                raise ConversationProcessingConflict(
                    "claimed_projection_adoption_mismatch"
                )
        return envelope

    @contextmanager
    def projection_batch_lease(
        self,
        projections: list[dict[str, Any]],
        *,
        execution_guard: Callable[[], None] | None = None,
        heartbeat_interval_seconds: float | None = None,
    ) -> Iterator[Callable[[], None]]:
        if not projections:
            raise ValueError("conversation_projection_batch_required")
        authority_guard = execution_guard or noop_execution_guard
        lease_refs: list[tuple[str, str]] = []
        for projection in projections:
            processing_unit_id = str(projection.get("processing_unit_id", ""))
            lease_token = str(projection.get("lease_token", ""))
            if not processing_unit_id or not lease_token:
                raise ValueError("conversation_projection_lease_ref_required")
            lease_refs.append((processing_unit_id, lease_token))

        def renew_batch() -> bool:
            for processing_unit_id, lease_token in lease_refs:
                try:
                    self.heartbeat_processing_unit(
                        processing_unit_id=processing_unit_id,
                        lease_token=lease_token,
                    )
                except ConversationGovernanceError:
                    # One projection may have been completed, deliberately
                    # continued, deferred, superseded, or expired by this
                    # worker while slower siblings in the same batch are still
                    # using the shared heartbeat.  A fenced release is not a
                    # batch lease loss.  A reclaimed/stolen live lease is.
                    if self._processing_unit_lease_was_released(
                        processing_unit_id=processing_unit_id,
                        lease_token=lease_token,
                    ):
                        continue
                    return False
                # Do not translate transient SQLite busy/I/O failures into a
                # durable lease loss. lease_heartbeat retries those on its next
                # tick; the final fenced write still verifies the live token.
            return True

        authority_guard()
        if not renew_batch():
            raise LeaseLostError("conversation_projection_batch_lease_lost")
        interval = (
            min(30.0, max(0.1, self.lease_seconds / 3.0))
            if heartbeat_interval_seconds is None
            else max(0.1, float(heartbeat_interval_seconds))
        )
        with lease_heartbeat(
            renew_batch,
            interval_seconds=interval,
        ) as batch_lease:
            def assert_batch_owned() -> None:
                batch_lease.assert_owned()
                authority_guard()

            assert_batch_owned()
            yield assert_batch_owned
            assert_batch_owned()

    def heartbeat_processing_unit(
        self,
        *,
        processing_unit_id: str,
        lease_token: str,
    ) -> int:
        now_epoch = int(time.time())
        with self.transaction() as connection:
            self._expire_projection_payloads_locked(connection, now_epoch)
            changed = connection.execute(
                """
                UPDATE projection_tasks SET heartbeat_at_epoch=?, lease_expires_at_epoch=?, updated_at=?
                WHERE processing_unit_id=? AND status='running' AND lease_token=? AND lease_expires_at_epoch>=?
                  AND EXISTS(
                    SELECT 1 FROM consumer_bindings binding
                    JOIN source_catalog catalog
                      ON catalog.source_ref_id=binding.source_ref_id
                    JOIN adoptions adoption
                      ON adoption.adoption_id=binding.adoption_id
                    WHERE binding.binding_id=projection_tasks.binding_id
                      AND projection_tasks.source_generation=binding.source_generation
                      AND binding.source_generation=catalog.source_generation
                      AND binding.access_status='readable'
                      AND catalog.access_status='readable'
                      AND adoption.is_current=1
                      AND EXISTS(
                        SELECT 1 FROM window_governance_slices governance_slice
                        WHERE governance_slice.governance_slice_id=
                              projection_tasks.governance_slice_id
                          AND governance_slice.binding_id=
                              projection_tasks.binding_id
                          AND governance_slice.status='open'
                          AND governance_slice.origin_window_id_hash=
                              projection_tasks.origin_window_id_hash
                          AND governance_slice.activity_generation=
                              projection_tasks.activity_generation
                          AND governance_slice.cursor_high_watermark=
                              projection_tasks.cursor_upper_bound
                      )
                  )
                """,
                (
                    now_epoch,
                    now_epoch + self.lease_seconds,
                    now_iso(),
                    processing_unit_id,
                    lease_token,
                    now_epoch,
                ),
            ).rowcount
            if not changed:
                raise ConversationLeaseConflict("processing_unit_lease_not_owned")
        return now_epoch + self.lease_seconds

    def _processing_unit_lease_was_released(
        self,
        *,
        processing_unit_id: str,
        lease_token: str,
    ) -> bool:
        """Distinguish an owned terminal/release transition from lease theft."""

        with closing(self._connect(self.db_path)) as connection:
            row = connection.execute(
                """
                SELECT status, lease_owner, lease_token, lease_expires_at_epoch,
                    last_error
                FROM projection_tasks WHERE processing_unit_id=?
                """,
                (processing_unit_id,),
            ).fetchone()
        if row is None:
            return False
        if (
            str(row["status"]) == "running"
            or str(row["lease_owner"])
            or str(row["lease_token"])
            or int(row["lease_expires_at_epoch"]) != 0
        ):
            return False
        # Reclaim is the one token-clearing transition that proves the worker
        # did not release the task itself. All other non-running states are
        # already fenced and no longer need renewal by this batch.
        return str(row["last_error"]) != "lease_expired_reclaimed"

    def commit_processing_unit(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
        target_receipts: list[dict[str, Any]],
        execution_guard: Callable[[], None] | None = None,
    ) -> None:
        guard = execution_guard or noop_execution_guard
        guard()
        receipt_set_digest = sha256_text(canonical_json(target_receipts))
        guard()
        with self.transaction(execution_guard=guard) as connection:
            self._expire_projection_payloads_locked(connection, int(time.time()))
            task = connection.execute(
                "SELECT * FROM projection_tasks WHERE processing_unit_id=? AND route_scope=?",
                (processing_unit_id, route_scope),
            ).fetchone()
            if task is None:
                raise KeyError("processing_unit_not_found")
            self._require_current_source_generation(connection, task)
            if task["status"] == "completed":
                if task["receipt_set_digest"] != receipt_set_digest:
                    raise ConversationProcessingConflict("processing_unit_receipt_conflict")
                current = connection.execute(
                    """
                    SELECT adoption.is_current FROM consumer_bindings binding
                    JOIN adoptions adoption ON adoption.adoption_id=binding.adoption_id
                    WHERE binding.binding_id=?
                    """,
                    (task["binding_id"],),
                ).fetchone()
                if current is None or int(current["is_current"]) != 1:
                    raise ConversationProcessingConflict("conversation_adoption_not_current")
                return
            self._require_live_lease(task, lease_token)
            current = connection.execute(
                """
                SELECT adoption.is_current FROM consumer_bindings binding
                JOIN adoptions adoption ON adoption.adoption_id=binding.adoption_id
                WHERE binding.binding_id=?
                """,
                (task["binding_id"],),
            ).fetchone()
            if current is None or int(current["is_current"]) != 1:
                raise ConversationProcessingConflict("conversation_adoption_not_current")
            for receipt in target_receipts:
                guard()
                payload = canonical_json(receipt)
                digest = sha256_text(payload)
                guard()
                connection.execute(
                    """
                    INSERT INTO effect_receipts(processing_unit_id, receipt_digest, payload_json, created_at)
                    VALUES(?,?,?,?) ON CONFLICT(processing_unit_id, receipt_digest) DO NOTHING
                    """,
                    (processing_unit_id, digest, payload, now_iso()),
                )
            guard()
            binding = connection.execute(
                "SELECT * FROM consumer_bindings WHERE binding_id=?",
                (task["binding_id"],),
            ).fetchone()
            if binding is None or int(binding["committed_cursor"]) != int(task["cursor_from"]):
                raise ConversationProcessingConflict("consumer_cursor_conflict")
            new_cursor = int(task["cursor_to"])
            status = "complete" if new_cursor >= int(binding["discovered_high_watermark"]) else "active"
            guard()
            connection.execute(
                """
                UPDATE consumer_bindings SET committed_cursor=?, stage_cursor=?, status=?, updated_at=?
                WHERE binding_id=?
                """,
                (new_cursor, new_cursor, status, now_iso(), task["binding_id"]),
            )
            self._complete_governance_slices_through_locked(
                connection,
                binding_id=str(task["binding_id"]),
                committed_cursor=new_cursor,
            )
            guard()
            connection.execute(
                """
                UPDATE projection_tasks SET status='completed', receipt_set_digest=?, completed_at=?,
                    projection_json='{}', route_stage_name='',
                    route_stage_json='{}', route_stage_digest='',
                    route_stage_updated_at='', lease_owner='', lease_token='',
                    lease_expires_at_epoch=0, updated_at=?
                WHERE processing_unit_id=?
                """,
                (receipt_set_digest, now_iso(), now_iso(), processing_unit_id),
            )
            guard()
            try:
                self._schedule_successor_projection_locked(
                    connection,
                    route_scope=route_scope,
                    completed_task=task,
                    execution_guard=guard,
                )
            except (
                OSError,
                UnicodeError,
                json.JSONDecodeError,
                PermissionError,
            ) as exc:
                # The completed unit and its cursor are authoritative.  A
                # transient source snapshot problem must not roll them back
                # and rerun already-paid Route LLM work; normal reconcile can
                # refresh the bound source generation later.
                self._mark_binding_source_deferred_locked(
                    connection,
                    str(task["binding_id"]),
                    exc,
                    execution_guard=guard,
                )
            guard()

    def defer_processing_unit(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
        reason: str,
        retry_at: str,
    ) -> None:
        retry_epoch = timestamp_epoch(retry_at)
        with self.transaction() as connection:
            self._expire_projection_payloads_locked(connection, int(time.time()))
            task = connection.execute(
                "SELECT * FROM projection_tasks WHERE processing_unit_id=? AND route_scope=?",
                (processing_unit_id, route_scope),
            ).fetchone()
            if task is None:
                raise KeyError("processing_unit_not_found")
            self._require_current_source_generation(connection, task)
            self._require_live_lease(task, lease_token)
            connection.execute(
                """
                UPDATE projection_tasks SET status='retryable', retry_at_epoch=?, last_error=?,
                    lease_owner='', lease_token='', lease_expires_at_epoch=0, updated_at=?
                WHERE processing_unit_id=?
                """,
                (retry_epoch, reason[:500], now_iso(), processing_unit_id),
            )

    def continue_processing_unit(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
        retry_at: str,
    ) -> None:
        """Release bounded unfinished work without recording a failure."""

        retry_epoch = timestamp_epoch(retry_at)
        with self.transaction() as connection:
            self._expire_projection_payloads_locked(
                connection,
                int(time.time()),
            )
            task = connection.execute(
                "SELECT * FROM projection_tasks "
                "WHERE processing_unit_id=? AND route_scope=?",
                (processing_unit_id, route_scope),
            ).fetchone()
            if task is None:
                raise KeyError("processing_unit_not_found")
            self._require_current_source_generation(connection, task)
            self._require_live_lease(task, lease_token)
            connection.execute(
                """
                UPDATE projection_tasks
                SET status='pending', retry_at_epoch=?, last_error='',
                    lease_owner='', lease_token='',
                    lease_expires_at_epoch=0, updated_at=?
                WHERE processing_unit_id=?
                """,
                (retry_epoch, now_iso(), processing_unit_id),
            )

    def release_projection_batch(
        self,
        *,
        route_scope: str,
        projections: Sequence[Mapping[str, Any]],
        reason: str = "origin_window_became_active",
    ) -> dict[str, Any]:
        """Atomically return an owned batch without erasing durable stages."""

        if not route_scope or not projections:
            raise ValueError("conversation_projection_release_batch_required")
        safe_reason = str(reason).strip()
        if not safe_reason:
            raise ValueError("conversation_projection_release_reason_required")
        lease_refs: list[tuple[str, str]] = []
        for projection in projections:
            processing_unit_id = str(
                projection.get("processing_unit_id", "")
            ).strip()
            lease_token = str(projection.get("lease_token", "")).strip()
            if not processing_unit_id or not lease_token:
                raise ValueError("conversation_projection_lease_ref_required")
            lease_refs.append((processing_unit_id, lease_token))
        if len(set(lease_refs)) != len(lease_refs):
            raise ValueError("conversation_projection_lease_ref_duplicate")

        released_at = now_iso()
        with self.transaction() as connection:
            self._expire_projection_payloads_locked(
                connection,
                int(time.time()),
            )
            tasks: list[sqlite3.Row] = []
            for processing_unit_id, lease_token in lease_refs:
                task = connection.execute(
                    "SELECT * FROM projection_tasks "
                    "WHERE processing_unit_id=? AND route_scope=?",
                    (processing_unit_id, route_scope),
                ).fetchone()
                if task is None:
                    raise KeyError("processing_unit_not_found")
                self._require_current_source_generation(connection, task)
                self._require_live_lease(task, lease_token)
                tasks.append(task)
            for task in tasks:
                changed = connection.execute(
                    """
                    UPDATE projection_tasks
                    SET status='pending', retry_at_epoch=0, last_error='',
                        lease_owner='', lease_token='', acquired_at_epoch=0,
                        heartbeat_at_epoch=0, lease_expires_at_epoch=0,
                        updated_at=?
                    WHERE processing_unit_id=? AND status='running'
                      AND lease_token=?
                    """,
                    (
                        released_at,
                        str(task["processing_unit_id"]),
                        str(task["lease_token"]),
                    ),
                ).rowcount
                if changed != 1:
                    raise ConversationLeaseConflict(
                        "processing_unit_lease_not_owned"
                    )
        return {
            "status": "released",
            "route_scope": route_scope,
            "released_count": len(tasks),
            "reason": safe_reason[:200],
            "route_stages_preserved": True,
        }

    def pending_count(self, route_scope: str, owner_user_id: str, workspace_id: str) -> int:
        with closing(self._connect(self.db_path)) as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS count FROM projection_tasks
                WHERE route_scope=? AND owner_user_id=? AND workspace_id=?
                  AND status IN ('pending','retryable','running')
                """,
                (route_scope, owner_user_id, workspace_id),
            ).fetchone()
        return int(row["count"])

    def due_projection_work(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        now_epoch: int | None = None,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Inspect runnable durable projection work without rediscovering sources.

        The background maintenance loop uses this as a scheduling fact.  It is
        deliberately independent from ContextEvent admission and history
        discovery throttles: an already-created pending/retryable unit must be
        able to resume as soon as its durable ``retry_at_epoch`` is due.
        """

        exact_window, excluded_windows = normalize_window_selectors(
            origin_window_id_hash,
            excluded_origin_window_id_hashes,
        )
        current_epoch = int(time.time()) if now_epoch is None else int(now_epoch)
        release_quota_retries = self._release_quota_retries()
        with self.transaction() as connection:
            self._expire_projection_payloads_locked(connection, current_epoch)
            self._reclaim_expired_locked(connection, current_epoch)
            excluded_sql = (
                " AND NOT (task.activity_generation>0 "
                "AND task.origin_window_id_hash IN ("
                + ",".join("?" for _ in excluded_windows)
                + "))"
                if excluded_windows
                else ""
            )
            rows = connection.execute(
                f"""
                SELECT task.status, task.retry_at_epoch, task.last_error
                FROM projection_tasks task
                JOIN consumer_bindings binding ON binding.binding_id=task.binding_id
                JOIN adoptions adoption ON adoption.adoption_id=binding.adoption_id
                JOIN source_catalog catalog
                  ON catalog.source_ref_id=binding.source_ref_id
                JOIN window_governance_slices governance_slice
                  ON governance_slice.governance_slice_id=task.governance_slice_id
                WHERE task.route_scope=? AND task.owner_user_id=?
                  AND task.workspace_id=? AND adoption.is_current=1
                  AND task.source_generation=binding.source_generation
                  AND binding.source_generation=catalog.source_generation
                  AND binding.access_status='readable'
                  AND catalog.access_status='readable'
                  AND binding.triage_status IN ('not_required','relevant')
                  AND task.status IN ('pending','retryable')
                  AND task.cursor_from=binding.committed_cursor
                  AND governance_slice.status='open'
                  AND governance_slice.binding_id=task.binding_id
                  AND governance_slice.source_generation=task.source_generation
                  AND governance_slice.origin_window_id_hash=task.origin_window_id_hash
                  AND governance_slice.activity_generation=task.activity_generation
                  AND governance_slice.cursor_high_watermark=task.cursor_upper_bound
                  AND (?='' OR task.origin_window_id_hash=?)
                  {excluded_sql}
                ORDER BY task.retry_at_epoch, task.created_at,
                         task.processing_unit_id
                """,
                (
                    route_scope,
                    owner_user_id,
                    workspace_id,
                    exact_window,
                    exact_window,
                    *excluded_windows,
                ),
            ).fetchall()
        released_quota_retries = [
            row
            for row in rows
            if release_quota_retries
            and str(row["status"]) == "retryable"
            and str(row["last_error"]) in QUOTA_RETRY_REASONS
            and int(row["retry_at_epoch"]) > current_epoch
        ]
        due = [
            row
            for row in rows
            if int(row["retry_at_epoch"]) <= current_epoch
            or row in released_quota_retries
        ]
        next_due_epoch = min(
            (int(row["retry_at_epoch"]) for row in rows),
            default=0,
        )
        return {
            "status": "due" if due else "idle",
            "route_scope": route_scope,
            "owner_user_id": owner_user_id,
            "workspace_id": workspace_id,
            "due_count": len(due),
            "pending_count": len(rows),
            "due_pending_count": sum(
                1 for row in due if str(row["status"]) == "pending"
            ),
            "due_retryable_count": sum(
                1 for row in due if str(row["status"]) == "retryable"
            ),
            "released_quota_retry_count": len(released_quota_retries),
            "next_due_at_epoch": next_due_epoch,
        }

    def _release_quota_retries(self) -> bool:
        """Unlimited mode removes only quota backoff, never other retries."""

        return not bool(
            llm_budget_config(load_runtime_config(self.paths))["enabled"]
        )

    def pending_logical_cluster_repairs(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(int(limit), 1000))
        with self.transaction() as connection:
            rows = connection.execute(
                """
                SELECT repair_id, canonical_cluster_ref, alias_cluster_ref,
                       created_at
                FROM logical_cluster_repairs
                WHERE route_scope=? AND owner_user_id=? AND workspace_id=?
                  AND status='pending'
                ORDER BY created_at, repair_id LIMIT ?
                """,
                (
                    route_scope,
                    owner_user_id,
                    workspace_id,
                    bounded_limit,
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def complete_logical_cluster_repair(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        repair_id: str,
        canonical_cluster_ref: str,
        alias_cluster_ref: str,
    ) -> None:
        if not repair_id:
            raise ValueError("logical_cluster_repair_id_required")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM logical_cluster_repairs WHERE repair_id=?",
                (repair_id,),
            ).fetchone()
            if row is None:
                raise KeyError("logical_cluster_repair_not_found")
            expected = (
                route_scope,
                owner_user_id,
                workspace_id,
                canonical_cluster_ref,
                alias_cluster_ref,
            )
            actual = (
                str(row["route_scope"]),
                str(row["owner_user_id"]),
                str(row["workspace_id"]),
                str(row["canonical_cluster_ref"]),
                str(row["alias_cluster_ref"]),
            )
            if actual != expected:
                raise ConversationProcessingConflict(
                    "logical_cluster_repair_identity_conflict"
                )
            if str(row["status"]) == "completed":
                return
            connection.execute(
                """
                UPDATE logical_cluster_repairs
                SET status='completed', completed_at=?, updated_at=?
                WHERE repair_id=? AND status='pending'
                """,
                (now_iso(), now_iso(), repair_id),
            )

    def _record_logical_cluster_repairs_locked(
        self,
        connection: sqlite3.Connection,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        sources: list[TranscriptSource],
        execution_guard: Callable[[], None],
    ) -> None:
        for source in sources:
            execution_guard()
            canonical = str(
                source.metadata.get("logical_conversation_cluster_ref", "")
            )
            if not canonical.startswith(
                f"{LOGICAL_CONVERSATION_CLUSTER_PREFIX}_"
            ):
                raise ConversationGovernanceError(
                    "logical_conversation_cluster_ref_required"
                )
            aliases = sorted(
                {
                    str(item)
                    for item in source.metadata.get(
                        "logical_conversation_cluster_alias_refs",
                        [],
                    )
                    if str(item).startswith(
                        f"{LOGICAL_CONVERSATION_CLUSTER_PREFIX}_"
                    )
                    and str(item) != canonical
                }
            )
            for alias in aliases:
                execution_guard()
                repair_id = stable_id(
                    "cluster-repair",
                    (
                        f"{route_scope}:{owner_user_id}:{workspace_id}:"
                        f"{canonical}:{alias}"
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO logical_cluster_repairs(
                        repair_id, route_scope, owner_user_id, workspace_id,
                        canonical_cluster_ref, alias_cluster_ref, status,
                        created_at, updated_at, completed_at
                    ) VALUES(?,?,?,?,?,?,'pending',?,?,'')
                    ON CONFLICT(repair_id) DO NOTHING
                    """,
                    (
                        repair_id,
                        route_scope,
                        owner_user_id,
                        workspace_id,
                        canonical,
                        alias,
                        now_iso(),
                        now_iso(),
                    ),
                )
        execution_guard()

    def source_availability(
        self,
        *,
        source_ref_id: str,
        source_generation: int,
        source_cursor_from: int,
        source_cursor_to: int,
    ) -> str:
        """Resolve an opaque evidence source against the current catalog.

        Retention is represented by monotonic cursor facts from the resolver;
        no raw locator or transcript text crosses into the User ledger.
        """

        with closing(self._connect(self.db_path)) as connection:
            row = connection.execute(
                "SELECT source_generation, access_status, metadata_json "
                "FROM source_catalog WHERE source_ref_id=?",
                (source_ref_id,),
            ).fetchone()
        if row is None:
            return "missing"
        current_generation = int(row["source_generation"])
        if int(source_generation) < current_generation:
            return "pruned"
        if int(source_generation) > current_generation:
            return "missing"
        if str(row["access_status"]) == "missing":
            return "missing"
        if str(row["access_status"]) != "readable":
            return "permission_lost"
        metadata = json.loads(str(row["metadata_json"]))
        pruned_through = int(metadata.get("pruned_through_cursor", 0) or 0)
        if (
            int(source_cursor_to) > 0
            and int(source_cursor_from) < pruned_through
        ):
            return "pruned"
        return "readable"

    def _window_governance_boundary(
        self,
        event: ContextEvent,
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
    ) -> WindowGovernanceBoundary:
        """Validate the exact Producer-owned quiet-window source boundary."""

        if event.action != "agent_window_long_silence_observed":
            raise ValueError("window_governance_event_action_invalid")
        if event.source != "sidecar_window_activity_tracker":
            raise ValueError("window_governance_event_source_invalid")
        if event.actor_user_id != identity.user_id:
            raise ValueError("window_governance_event_owner_mismatch")
        payload = dict(event.payload)
        if str(payload.get("workspace_id", "")) != workspace.workspace_id:
            raise ValueError("window_governance_event_workspace_mismatch")
        if payload.get("conversation_slice_available") is not True:
            raise ValueError("window_governance_conversation_slice_unavailable")
        if payload.get("window_identity_reliable") is not True:
            raise ValueError("window_governance_window_identity_unreliable")
        raw_active_operation_count = payload.get("active_operation_count")
        if (
            isinstance(raw_active_operation_count, bool)
            or not isinstance(raw_active_operation_count, int)
            or raw_active_operation_count != 0
        ):
            raise ValueError("window_governance_window_not_quiet")
        inbox_ref_id = str(payload.get("inbox_ref_id", "")).strip()
        window_id_hash = str(payload.get("window_id_hash", "")).strip()
        silence_period_id_hash = str(
            payload.get("silence_period_id_hash", "")
        ).strip()
        raw_high_watermark = payload.get("inbox_high_watermark")
        raw_activity_generation = payload.get("activity_generation")
        if (
            _INBOX_REF_ID.fullmatch(inbox_ref_id) is None
            or not window_id_hash
            or not silence_period_id_hash
            or isinstance(raw_high_watermark, bool)
            or not isinstance(raw_high_watermark, int)
            or raw_high_watermark < 1
            or isinstance(raw_activity_generation, bool)
            or not isinstance(raw_activity_generation, int)
            or raw_activity_generation < 1
        ):
            raise ValueError("window_governance_event_boundary_invalid")
        return WindowGovernanceBoundary(
            inbox_ref_id=inbox_ref_id,
            inbox_high_watermark=raw_high_watermark,
            window_id_hash=window_id_hash,
            activity_generation=raw_activity_generation,
            silence_period_id_hash=silence_period_id_hash,
        )

    @staticmethod
    def _window_governance_slice_unavailable(
        event: ContextEvent,
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
    ) -> bool:
        """Validate and acknowledge a quiet window with no captured text.

        A long-silence event is Route-neutral, so Route 1 must still receive
        it even when the Conversation Inbox has no readable slice.  Chat
        Routes record explicit coverage and stop here; they must never fall
        back to a workspace-wide inventory for this window opportunity.
        """

        payload = dict(event.payload)
        if payload.get("conversation_slice_available") is not False:
            return False
        if event.action != "agent_window_long_silence_observed":
            raise ValueError("window_governance_event_action_invalid")
        if event.source != "sidecar_window_activity_tracker":
            raise ValueError("window_governance_event_source_invalid")
        if event.actor_user_id != identity.user_id:
            raise ValueError("window_governance_event_owner_mismatch")
        if str(payload.get("workspace_id", "")) != workspace.workspace_id:
            raise ValueError("window_governance_event_workspace_mismatch")
        raw_active_operation_count = payload.get("active_operation_count")
        raw_high_watermark = payload.get("inbox_high_watermark")
        raw_activity_generation = payload.get("activity_generation")
        if (
            payload.get("window_identity_reliable") is not True
            or not str(payload.get("window_id_hash", "")).strip()
            or not str(payload.get("silence_period_id_hash", "")).strip()
            or str(payload.get("inbox_ref_id", "")).strip()
            or isinstance(raw_high_watermark, bool)
            or not isinstance(raw_high_watermark, int)
            or raw_high_watermark != 0
            or isinstance(raw_activity_generation, bool)
            or not isinstance(raw_activity_generation, int)
            or raw_activity_generation < 1
            or isinstance(raw_active_operation_count, bool)
            or not isinstance(raw_active_operation_count, int)
            or raw_active_operation_count != 0
        ):
            raise ValueError("window_governance_unavailable_boundary_invalid")
        return True

    def _window_event_inventory(
        self,
        workspace: WorkspaceRecord,
        *,
        adoption: Mapping[str, Any],
        boundary: WindowGovernanceBoundary,
        execution_guard: Callable[[], None],
    ) -> ConversationInventoryPlan:
        """Load exactly the inbox named by the signed event; never its siblings."""

        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        with self.state.store.lock():
            guard()
            if not self.hook_resolver.index_path.exists():
                raise ConversationGovernanceError(
                    "window_governance_inbox_index_missing"
                )
            try:
                index = json.loads(
                    self.hook_resolver.index_path.read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError) as exc:
                raise ConversationGovernanceError(
                    "window_governance_inbox_index_unreadable"
                ) from exc
            guard()
            if index.get("schema_version") != INBOX_SCHEMA_VERSION:
                raise ConversationGovernanceError(
                    "window_governance_inbox_schema_reset_required"
                )
            raw_windows = index.get("windows", {})
            if not isinstance(raw_windows, Mapping):
                raise ConversationGovernanceError(
                    "window_governance_inbox_index_invalid"
                )
            raw_item = raw_windows.get(boundary.inbox_ref_id)
            if not isinstance(raw_item, Mapping):
                raise ConversationGovernanceError(
                    "window_governance_inbox_binding_not_found"
                )
            item = dict(raw_item)
            if (
                str(item.get("workspace_id", "")) != workspace.workspace_id
                or str(item.get("window_id_hash", ""))
                != boundary.window_id_hash
                or item.get("window_identity_reliable") is not True
            ):
                raise ConversationGovernanceError(
                    "window_governance_inbox_binding_mismatch"
                )
            index_high_watermark = int(item.get("high_watermark", 0) or 0)
            if index_high_watermark < boundary.inbox_high_watermark:
                raise ConversationGovernanceError(
                    "window_governance_inbox_boundary_not_captured"
                )
            path = self.hook_resolver.root / f"{boundary.inbox_ref_id}.jsonl"
            try:
                stat = path.stat()
                retained_from_cursor = max(
                    int(item.get("retained_from_cursor", 1) or 1),
                    int(
                        first_hook_retained_cursor(
                            path,
                            execution_guard=guard,
                        )
                        or 1
                    ),
                )
            except FileNotFoundError as exc:
                raise ConversationGovernanceError(
                    "window_governance_inbox_body_missing"
                ) from exc
            except PermissionError as exc:
                raise ConversationGovernanceError(
                    "window_governance_inbox_permission_lost"
                ) from exc
            guard()
            pruned_through_cursor = max(
                int(item.get("pruned_through_cursor", 0) or 0),
                retained_from_cursor - 1,
            )
            compaction_generation = int(
                item.get("retention_compaction_generation", 0) or 0
            )
            source = TranscriptSource(
                source_id=self.hook_resolver.source_id(
                    boundary.inbox_ref_id
                ),
                agent_name=self.hook_resolver.agent_name,
                locator=str(path.resolve()),
                workspace_id=workspace.workspace_id,
                end_cursor=boundary.inbox_high_watermark,
                binding_evidence=[
                    "hook_workspace_enabled_binding",
                    "hook_window_opaque_ref",
                    "producer_attested_window_boundary",
                ],
                modified_at_ns=int(stat.st_mtime_ns),
                size_bytes=int(stat.st_size),
                access_status="readable",
                metadata={
                    "format": "jsonl",
                    "current_os_user_only": True,
                    "projection_version": self.hook_resolver.projection_version,
                    "source_kind": "hook_inbox",
                    "cursor_semantics": "monotonic_retained_prefix",
                    "initial_phase": "incremental",
                    "inbox_ref_id": boundary.inbox_ref_id,
                    "original_agent_name": str(
                        item.get("agent_name", "unknown")
                    ),
                    "window_id_hash": boundary.window_id_hash,
                    "session_id_hash": str(item.get("session_id_hash", "")),
                    "session_identity_reliable": bool(
                        item.get("session_identity_reliable", False)
                    ),
                    "window_identity_reliable": True,
                    "native_transcript_ref_id": str(
                        item.get("native_transcript_ref_id", "")
                    ),
                    "logical_conversation_identity_refs": (
                        hook_conversation_identity_refs(item)
                    ),
                    "evidence_window_start": str(
                        item.get("first_observed_at", "")
                    ),
                    "evidence_window_end": str(
                        item.get("last_observed_at", "")
                    ),
                    "retention_days": int(item.get("retention_days", 14) or 14),
                    "retained_from_cursor": retained_from_cursor,
                    "pruned_through_cursor": pruned_through_cursor,
                    "retention_compaction_generation": compaction_generation,
                    "source_revision_proof": sha256_text(
                        f"{boundary.inbox_high_watermark}:{int(stat.st_size)}:"
                        f"{retained_from_cursor}:{compaction_generation}"
                    ),
                },
            )
        guard()
        persisted = self._persisted_logical_conversation_clusters(
            [source],
            adoption=adoption,
            execution_guard=guard,
        )
        assign_logical_conversation_clusters(
            [source],
            hook_resolver_name=self.hook_resolver.agent_name,
            persisted_cluster_refs=persisted,
            execution_guard=guard,
        )
        digest = sha256_text(
            f"{source.source_id}:{source.end_cursor}:"
            f"{source.metadata.get('source_revision_proof', '')}"
        )
        coverage = ResolverCoverage(
            self.hook_resolver.agent_name,
            "complete",
            source_count=1,
            details={
                "inventory_mode": "exact_window_governance_slice",
                "inbox_ref_id_is_opaque": True,
                "cursor_high_watermark": boundary.inbox_high_watermark,
                "sibling_windows_scanned": 0,
            },
        )
        fence.force()
        return ConversationInventoryPlan(
            SourceInventory([source], [coverage], digest),
            False,
            str(adoption.get("history_discovery_cursor", "") or ""),
            str(adoption.get("bootstrap_inventory_status", "")) == "closed",
        )

    def _ensure_window_governance_slice_locked(
        self,
        connection: sqlite3.Connection,
        *,
        binding: Mapping[str, Any],
        source: TranscriptSource,
        governance_boundary: WindowGovernanceBoundary | None,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any] | None:
        """Freeze one immutable source range before any Route projection."""

        execution_guard()
        cursor_from = int(binding["committed_cursor"])
        cursor_high_watermark = (
            governance_boundary.inbox_high_watermark
            if governance_boundary is not None
            else int(binding["discovered_high_watermark"])
        )
        if cursor_from >= cursor_high_watermark:
            return None
        logical_cluster_ref = str(binding["logical_cluster_ref"])
        if governance_boundary is not None:
            expected_source_ref = self.hook_resolver.source_id(
                governance_boundary.inbox_ref_id
            )
            if (
                source.source_id != expected_source_ref
                or str(source.metadata.get("window_id_hash", ""))
                != governance_boundary.window_id_hash
            ):
                raise ConversationGovernanceError(
                    "window_governance_slice_source_mismatch"
                )
            origin_window_id_hash = governance_boundary.window_id_hash
            origin_window_identity_reliable = 1
            activity_generation = governance_boundary.activity_generation
            silence_period_id_hash = (
                governance_boundary.silence_period_id_hash
            )
            slice_kind = "window_long_silence"
            work_episode_ref = stable_id(
                "work-episode",
                f"{binding['owner_user_id']}:{binding['workspace_id']}:"
                f"{logical_cluster_ref}:{origin_window_id_hash}:"
                f"{activity_generation}:{silence_period_id_hash}",
            )
        else:
            reliable_window = bool(
                source.metadata.get("window_identity_reliable", False)
            )
            source_window = str(source.metadata.get("window_id_hash", ""))
            origin_window_id_hash = (
                source_window
                if reliable_window and source_window
                else stable_id(
                    "detached-window",
                    f"{binding['workspace_id']}:{logical_cluster_ref}",
                )
            )
            origin_window_identity_reliable = int(
                reliable_window and bool(source_window)
            )
            activity_generation = 0
            silence_period_id_hash = stable_id(
                "history-slice-period",
                f"{logical_cluster_ref}:{binding['source_generation']}:"
                f"{cursor_high_watermark}",
            )
            slice_kind = "conservative_history"
            # All chunks and correlated source surfaces for one logical
            # transcript generation share an episode.  Chunk boundaries are
            # intentionally absent from this identity.
            work_episode_ref = stable_id(
                "work-episode",
                f"{binding['owner_user_id']}:{binding['workspace_id']}:"
                f"{logical_cluster_ref}:{binding['source_generation']}",
            )
        existing = connection.execute(
            """
            SELECT * FROM window_governance_slices
            WHERE binding_id=? AND activity_generation=?
              AND silence_period_id_hash=? AND cursor_high_watermark=?
            ORDER BY created_at, governance_slice_id LIMIT 1
            """,
            (
                str(binding["binding_id"]),
                activity_generation,
                silence_period_id_hash,
                cursor_high_watermark,
            ),
        ).fetchone()
        if existing is not None:
            if (
                str(existing["origin_window_id_hash"])
                != origin_window_id_hash
                or str(existing["logical_cluster_ref"])
                != logical_cluster_ref
                or str(existing["work_episode_ref"]) != work_episode_ref
                or str(existing["status"]) != "open"
            ):
                raise ConversationProcessingConflict(
                    "window_governance_slice_identity_conflict"
                )
            execution_guard()
            return dict(existing)
        facts = {
            "route_scope": str(binding["route_scope"]),
            "owner_user_id": str(binding["owner_user_id"]),
            "workspace_id": str(binding["workspace_id"]),
            "adoption_id": str(binding["adoption_id"]),
            "binding_id": str(binding["binding_id"]),
            "source_ref_id": str(binding["source_ref_id"]),
            "source_generation": int(binding["source_generation"]),
            "logical_cluster_ref": logical_cluster_ref,
            "origin_window_id_hash": origin_window_id_hash,
            "origin_window_identity_reliable": bool(
                origin_window_identity_reliable
            ),
            "activity_generation": activity_generation,
            "silence_period_id_hash": silence_period_id_hash,
            "work_episode_ref": work_episode_ref,
            "cursor_from": cursor_from,
            "cursor_high_watermark": cursor_high_watermark,
            "slice_kind": slice_kind,
        }
        facts_digest = sha256_text(canonical_json(facts))
        governance_slice_id = stable_id(
            "window-governance-slice", facts_digest
        )
        created_at = now_iso()
        connection.execute(
            """
            INSERT INTO window_governance_slices(
                governance_slice_id, route_scope, owner_user_id, workspace_id,
                adoption_id, binding_id, source_ref_id, source_generation,
                logical_cluster_ref, origin_window_id_hash,
                origin_window_identity_reliable, activity_generation,
                silence_period_id_hash, work_episode_ref, cursor_from,
                cursor_high_watermark, facts_digest, slice_kind, status,
                created_at, updated_at, completed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?,?,'')
            ON CONFLICT(governance_slice_id) DO NOTHING
            """,
            (
                governance_slice_id,
                str(binding["route_scope"]),
                str(binding["owner_user_id"]),
                str(binding["workspace_id"]),
                str(binding["adoption_id"]),
                str(binding["binding_id"]),
                str(binding["source_ref_id"]),
                int(binding["source_generation"]),
                logical_cluster_ref,
                origin_window_id_hash,
                origin_window_identity_reliable,
                activity_generation,
                silence_period_id_hash,
                work_episode_ref,
                cursor_from,
                cursor_high_watermark,
                facts_digest,
                slice_kind,
                created_at,
                created_at,
            ),
        )
        row = connection.execute(
            "SELECT * FROM window_governance_slices "
            "WHERE governance_slice_id=?",
            (governance_slice_id,),
        ).fetchone()
        if row is None or str(row["facts_digest"]) != facts_digest:
            raise ConversationProcessingConflict(
                "window_governance_slice_conflict"
            )
        execution_guard()
        return dict(row)

    def _complete_governance_slices_through_locked(
        self,
        connection: sqlite3.Connection,
        *,
        binding_id: str,
        committed_cursor: int,
    ) -> None:
        completed_at = now_iso()
        connection.execute(
            """
            UPDATE window_governance_slices
            SET status='completed', completed_at=?, updated_at=?
            WHERE binding_id=? AND status='open'
              AND cursor_high_watermark<=?
            """,
            (
                completed_at,
                completed_at,
                binding_id,
                int(committed_cursor),
            ),
        )

    def _governance_slice_for_binding_locked(
        self,
        connection: sqlite3.Connection,
        *,
        binding_id: str,
        cursor_to: int,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM window_governance_slices
            WHERE binding_id=? AND status='open'
              AND cursor_from<? AND cursor_high_watermark>=?
            ORDER BY cursor_high_watermark, created_at, governance_slice_id
            LIMIT 1
            """,
            (binding_id, int(cursor_to), int(cursor_to)),
        ).fetchone()
        if row is None:
            raise ConversationProcessingConflict(
                "window_governance_slice_required"
            )
        return row

    def _inventory(
        self,
        workspace: WorkspaceRecord,
        history_since_at: str,
        *,
        adoption: dict[str, Any],
        governance_boundary: WindowGovernanceBoundary | None = None,
        execution_guard: Callable[[], None],
    ) -> ConversationInventoryPlan:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        if governance_boundary is not None:
            return self._window_event_inventory(
                workspace,
                adoption=adoption,
                boundary=governance_boundary,
                execution_guard=fence,
            )
        guard = fence.checkpoint
        bound_sources = self._bound_history_sources(
            str(adoption["adoption_id"]),
            workspace,
            execution_guard=fence,
        )
        refreshed = (
            self.resolvers.refresh_sources(
                bound_sources,
                workspace,
                history_since_at=history_since_at,
                execution_guard=fence,
            )
            if bound_sources
            else SourceInventory()
        )
        fence.force()
        progress_bootstrap_closed = bool(
            self._projection_profile(str(adoption["route_scope"])).profile_id
            == PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
            and str(adoption["bootstrap_inventory_status"]) == "closed"
        )
        discovery_ran = bool(
            not progress_bootstrap_closed
            and int(adoption["next_history_discovery_at_epoch"] or 0)
            <= int(time.time())
        )
        discovery_exhausted = progress_bootstrap_closed
        next_cursor = str(adoption["history_discovery_cursor"] or "")
        history_sources: list[TranscriptSource] = list(refreshed.sources)
        history_coverage: list[ResolverCoverage] = list(refreshed.coverage)
        if discovery_ran:
            discovered = self.resolvers.inventory(
                workspace,
                history_since_at=history_since_at,
                execution_guard=fence,
                source_after=next_cursor,
                source_limit=HISTORY_DISCOVERY_PAGE_SIZE,
            )
            fence.force()
            page_coverage: ResolverCoverage | None = None
            for coverage_item in discovered.coverage:
                guard()
                if coverage_item.agent_name == "agent-history-page":
                    page_coverage = coverage_item
                    break
            if page_coverage is None:
                raise ConversationGovernanceError(
                    "history_discovery_page_coverage_required"
                )
            page_details = dict(page_coverage.details)
            discovery_exhausted = bool(page_details.get("exhausted", False))
            next_cursor = str(page_details.get("next_cursor", "") or "")
            if not discovery_exhausted and not next_cursor:
                raise ConversationGovernanceError(
                    "history_discovery_continuation_cursor_required"
                )
            if discovery_exhausted:
                next_cursor = ""
            history_sources.extend(discovered.sources)
            history_coverage.extend(discovered.coverage)
            history_coverage.append(
                ResolverCoverage(
                    "agent-history-discovery",
                    "complete" if discovery_exhausted else "partial",
                    source_count=len(discovered.sources),
                    unavailable_reason=(
                        "" if discovery_exhausted else "bounded_discovery_page_pending"
                    ),
                    details={
                        "inventory_mode": "bounded_history_discovery",
                        "page_size": HISTORY_DISCOVERY_PAGE_SIZE,
                        "discovered_in_page": len(discovered.sources),
                        "discovery_exhausted": discovery_exhausted,
                        "next_cursor_present": bool(next_cursor),
                    },
                )
            )
        else:
            preserved_coverage = json.loads(str(adoption.get("coverage_json", "[]")))
            bootstrap_coverage: list[ResolverCoverage] = []
            for item in preserved_coverage:
                guard()
                if not isinstance(item, dict):
                    continue
                agent_name = str(item.get("agent_name", ""))
                details = dict(item.get("details", {}))
                if (
                    not agent_name
                    or agent_name
                    in {
                        "hook-inbox",
                        "agent-history-discovery",
                        "agent-history-cache-validation",
                        "conversation-source-snapshot",
                    }
                    or details.get("inventory_mode") == "bound_source_refresh"
                ):
                    continue
                bootstrap_coverage.append(
                    ResolverCoverage(
                        agent_name=agent_name,
                        status=str(item.get("status", "complete")),
                        source_count=int(item.get("source_count", 0) or 0),
                        unavailable_reason=str(item.get("unavailable_reason", "")),
                        details=details,
                    )
                )
            history_coverage = [*bootstrap_coverage, *history_coverage]
            bootstrap_closed = (
                str(adoption["bootstrap_inventory_status"]) == "closed"
            )
            history_coverage.append(
                ResolverCoverage(
                    "agent-history-discovery",
                    "complete" if bootstrap_closed else "partial",
                    source_count=0,
                    unavailable_reason=(
                        ""
                        if bootstrap_closed
                        else "bounded_discovery_page_pending"
                    ),
                    details={
                        "inventory_mode": (
                            "closed_bound_sources_only"
                            if bootstrap_closed
                            else "pending_discovery_continuation"
                        ),
                        "bootstrap_inventory_closed": bootstrap_closed,
                        "next_cursor_present": bool(
                            adoption["history_discovery_cursor"]
                        ),
                    },
                )
            )
        fence.force()
        # Inbox body and index are a single local source snapshot. Capture and
        # retention use this same cross-process lock, so inventory can never
        # pair an old index with a newly appended or compacted body.
        with self.state.store.lock():
            hook_sources, hook_coverage = self.hook_resolver.inventory(
                workspace,
                history_since_at=history_since_at,
                execution_guard=fence,
            )
        fence.force()
        unique: dict[str, TranscriptSource] = {}
        for source in history_sources:
            guard()
            unique[source.source_id] = source
        for source in hook_sources:
            guard()
            unique[source.source_id] = source
        guard()
        ordered = sorted(
            unique.values(),
            key=lambda item: _guarded_source_sort_key(item, guard),
        )
        persisted_cluster_refs = self._persisted_logical_conversation_clusters(
            ordered,
            adoption=adoption,
            execution_guard=guard,
        )
        assign_logical_conversation_clusters(
            ordered,
            hook_resolver_name=self.hook_resolver.agent_name,
            persisted_cluster_refs=persisted_cluster_refs,
            execution_guard=guard,
        )
        guard()
        digest_rows: list[str] = []
        for source in ordered:
            guard()
            digest_rows.append(
                f"{source.source_id}:{source.end_cursor}:"
                f"{source.metadata.get('source_revision_proof', '')}"
            )
        guard()
        digest = sha256_text("\n".join(digest_rows))
        guard()
        coverage: list[ResolverCoverage] = []
        for item in history_coverage:
            guard()
            coverage.append(item)
        coverage.append(hook_coverage)
        fence.force()
        return ConversationInventoryPlan(
            SourceInventory(ordered, coverage, digest),
            discovery_ran,
            next_cursor,
            discovery_exhausted,
        )

    def _persisted_logical_conversation_clusters(
        self,
        sources: list[TranscriptSource],
        *,
        adoption: Mapping[str, Any],
        execution_guard: Callable[[], None],
    ) -> dict[str, list[str]]:
        """Read prior assignments only from this consumer adoption.

        ``source_catalog`` is shared by Route consumers.  A source ref that is
        merely present in the catalog must not lend an older owner/workspace's
        cluster metadata to a newly discovered consumer.  Existing bindings
        for this exact adoption are the authority for carrying an assignment
        forward; new sources deterministically establish their own cluster.
        """

        execution_guard()
        wanted = {source.source_id for source in sources}
        if not wanted:
            return {}
        with closing(self._connect(self.db_path)) as connection:
            rows = connection.execute(
                """
                SELECT binding.source_ref_id, binding.source_generation,
                       binding.logical_cluster_ref,
                       binding.logical_cluster_alias_refs_json,
                       binding.updated_at, binding.binding_id
                FROM consumer_bindings binding
                JOIN adoptions owner_adoption
                  ON owner_adoption.adoption_id=binding.adoption_id
                WHERE binding.adoption_id=?
                  AND binding.route_scope=?
                  AND binding.owner_user_id=?
                  AND binding.workspace_id=?
                  AND owner_adoption.is_current=1
                  AND owner_adoption.route_scope=?
                  AND owner_adoption.owner_user_id=?
                  AND owner_adoption.workspace_id=?
                  AND binding.logical_cluster_ref!=''
                ORDER BY binding.source_ref_id,
                         binding.source_generation DESC,
                         binding.updated_at DESC,
                         binding.binding_id
                """,
                (
                    str(adoption["adoption_id"]),
                    str(adoption["route_scope"]),
                    str(adoption["owner_user_id"]),
                    str(adoption["workspace_id"]),
                    str(adoption["route_scope"]),
                    str(adoption["owner_user_id"]),
                    str(adoption["workspace_id"]),
                ),
            ).fetchall()
        result: dict[str, list[str]] = {}
        for row in rows:
            execution_guard()
            source_ref_id = str(row["source_ref_id"])
            if source_ref_id not in wanted:
                continue
            canonical = str(row["logical_cluster_ref"])
            raw_aliases = json.loads(
                str(row["logical_cluster_alias_refs_json"])
            )
            if not isinstance(raw_aliases, list):
                raise ConversationGovernanceError(
                    "consumer_binding_cluster_aliases_invalid"
                )
            aliases = sorted(
                {
                    str(item)
                    for item in raw_aliases
                    if str(item).startswith(
                        f"{LOGICAL_CONVERSATION_CLUSTER_PREFIX}_"
                    )
                    and str(item) != canonical
                }
            )
            if canonical.startswith(
                f"{LOGICAL_CONVERSATION_CLUSTER_PREFIX}_"
            ):
                existing = result.setdefault(source_ref_id, [])
                for value in (canonical, *aliases):
                    if value not in existing:
                        existing.append(value)
        execution_guard()
        return result

    def _bound_history_sources(
        self,
        adoption_id: str,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None],
    ) -> list[TranscriptSource]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        with closing(self._connect(self.db_path)) as connection:
            rows = connection.execute(
                """
                SELECT catalog.*, binding.coverage_json, binding.source_generation,
                    binding.discovered_high_watermark AS binding_high_watermark
                FROM consumer_bindings binding
                JOIN source_catalog catalog
                  ON catalog.source_ref_id=binding.source_ref_id
                WHERE binding.adoption_id=? AND catalog.resolver_kind!='hook-inbox'
                ORDER BY binding.source_generation DESC, catalog.source_ref_id
                """,
                (adoption_id,),
            ).fetchall()
        fence.force()
        with closing(self._connect(self.vault_path)) as connection:
            locator_rows = connection.execute(
                "SELECT source_ref_id, locator FROM source_locators"
            ).fetchall()
        locators = {str(row["source_ref_id"]): str(row["locator"]) for row in locator_rows}
        result: list[TranscriptSource] = []
        seen: set[str] = set()
        for row in rows:
            fence.checkpoint()
            source_ref_id = str(row["source_ref_id"])
            if source_ref_id in seen or source_ref_id not in locators:
                continue
            seen.add(source_ref_id)
            metadata = json.loads(str(row["metadata_json"]))
            coverage = json.loads(str(row["coverage_json"]))
            binding_evidence = list(coverage.pop("binding_evidence", []))
            metadata.update(coverage)
            result.append(
                TranscriptSource(
                    source_id=source_ref_id,
                    agent_name=str(row["resolver_kind"]),
                    locator=locators[source_ref_id],
                    workspace_id=workspace.workspace_id,
                    end_cursor=int(row["binding_high_watermark"]),
                    binding_evidence=binding_evidence,
                    modified_at_ns=int(
                        metadata.get("source_stat_mtime_ns", 0) or 0
                    ),
                    size_bytes=int(
                        metadata.get("source_stat_size_bytes", 0) or 0
                    ),
                    access_status=str(row["access_status"]),
                    metadata=metadata,
                )
            )
        fence.force()
        return result

    def _schedule_successor_projection_locked(
        self,
        connection: sqlite3.Connection,
        *,
        route_scope: str,
        completed_task: Mapping[str, Any],
        execution_guard: Callable[[], None],
    ) -> str:
        """Immediately refill the same durable window slice after commit.

        This uses only the already-bound source snapshot and its persisted
        locator.  It neither inventories Agent history nor synthesizes an
        event, so Route work can drain page-by-page without waiting for the
        hourly source reconcile cadence.
        """

        execution_guard()
        adoption = connection.execute(
            """
            SELECT adoption.* FROM adoptions adoption
            JOIN consumer_bindings binding
              ON binding.adoption_id=adoption.adoption_id
            WHERE binding.binding_id=? AND adoption.is_current=1
              AND adoption.route_scope=?
            """,
            (str(completed_task["binding_id"]), route_scope),
        ).fetchone()
        if adoption is None:
            return "adoption_not_current"
        governance_slice = connection.execute(
            """
            SELECT * FROM window_governance_slices
            WHERE governance_slice_id=? AND status='open'
              AND route_scope=? AND binding_id=?
              AND source_generation=?
            """,
            (
                str(completed_task["governance_slice_id"]),
                route_scope,
                str(completed_task["binding_id"]),
                int(completed_task["source_generation"]),
            ),
        ).fetchone()
        if governance_slice is None:
            return "slice_complete"
        catalog = connection.execute(
            """
            SELECT catalog.* FROM source_catalog catalog
            JOIN consumer_bindings binding
              ON binding.source_ref_id=catalog.source_ref_id
             AND binding.source_generation=catalog.source_generation
            WHERE binding.binding_id=?
              AND binding.access_status='readable'
              AND catalog.access_status='readable'
            """,
            (str(completed_task["binding_id"]),),
        ).fetchone()
        if catalog is None:
            return "source_not_readable"
        with closing(self._connect(self.vault_path)) as vault:
            locator_row = vault.execute(
                "SELECT locator FROM source_locators WHERE source_ref_id=?",
                (str(catalog["source_ref_id"]),),
            ).fetchone()
        if locator_row is None or not str(locator_row["locator"]):
            return "source_locator_missing"

        identity = Identity(
            user_id=str(adoption["owner_user_id"]),
            local_device_id=str(adoption["endpoint_id"]),
        )
        last_outcome = "complete"
        while True:
            execution_guard()
            binding_row = connection.execute(
                "SELECT * FROM consumer_bindings WHERE binding_id=?",
                (str(completed_task["binding_id"]),),
            ).fetchone()
            slice_row = connection.execute(
                """
                SELECT * FROM window_governance_slices
                WHERE governance_slice_id=? AND status='open'
                """,
                (str(completed_task["governance_slice_id"]),),
            ).fetchone()
            if binding_row is None or slice_row is None:
                return last_outcome
            binding = dict(binding_row)
            if (
                str(binding.get("status", "")) in {"complete", "unavailable"}
                or str(binding.get("triage_status", ""))
                not in {"not_required", "relevant"}
                or str(binding.get("triage_status", "")) == "cluster_alias"
            ):
                return "binding_not_schedulable"
            metadata = json.loads(str(catalog["metadata_json"]))
            coverage = json.loads(str(binding["coverage_json"]))
            binding_evidence = list(coverage.pop("binding_evidence", []))
            metadata.update(coverage)
            source = TranscriptSource(
                source_id=str(catalog["source_ref_id"]),
                agent_name=str(catalog["resolver_kind"]),
                locator=str(locator_row["locator"]),
                workspace_id=str(binding["workspace_id"]),
                end_cursor=int(binding["discovered_high_watermark"]),
                binding_evidence=binding_evidence,
                modified_at_ns=int(
                    metadata.get("source_stat_mtime_ns", 0) or 0
                ),
                size_bytes=int(
                    metadata.get("source_stat_size_bytes", 0) or 0
                ),
                access_status=str(catalog["access_status"]),
                metadata=metadata,
            )
            last_outcome = self._schedule_next_projection_locked(
                connection,
                route_scope,
                identity,
                binding,
                source,
                governance_slice=dict(slice_row),
                execution_guard=execution_guard,
            )
            if last_outcome not in {
                "filtered",
                "deduplicated",
            }:
                return last_outcome

    def _schedule_next_projection_locked(
        self,
        connection: sqlite3.Connection,
        route_scope: str,
        identity: Identity,
        binding: dict[str, Any],
        source: TranscriptSource,
        *,
        governance_slice: Mapping[str, Any],
        execution_guard: Callable[[], None],
    ) -> str:
        execution_guard()
        profile = self._projection_profile(route_scope)
        if (
            profile.profile_id
            == PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
            and str(binding.get("triage_status", ""))
            in {"pending", "retryable", "running"}
        ):
            # Native Progress history is represented by the bounded preview
            # itself.  Do not construct (or cursor-advance through) an
            # intermediate forty-message task while that preview awaits
            # triage; commit_history_triage creates the sole processing unit
            # spanning the complete preview window.
            return "awaiting_history_triage"
        existing = connection.execute(
            """
            SELECT 1 FROM projection_tasks
            WHERE binding_id=? AND status IN ('pending','retryable','running') LIMIT 1
            """,
            (binding["binding_id"],),
        ).fetchone()
        execution_guard()
        if existing:
            return "already_pending"
        cursor_from = int(binding["committed_cursor"])
        high_watermark = min(
            int(binding["discovered_high_watermark"]),
            int(governance_slice["cursor_high_watermark"]),
        )
        if cursor_from >= high_watermark:
            return "complete"
        requested_to = min(high_watermark, cursor_from + self.chunk_messages)
        execution_guard()
        chunk = self._read_chunk(
            source,
            cursor_from,
            requested_to,
            execution_guard=execution_guard,
        )
        execution_guard()
        if not chunk.messages:
            # A lookback filter can create a cursor gap. Advancing the shared
            # consumer over that gap is deterministic and does not create Route evidence.
            next_cursor = requested_to
            self._advance_filtered_binding_locked(
                connection,
                str(binding["binding_id"]),
                cursor_from,
                next_cursor,
                execution_guard=execution_guard,
            )
            return "filtered"
        chunk, expired_through = self._trim_expired_hook_prefix(
            chunk,
            now_epoch=int(time.time()),
            execution_guard=execution_guard,
        )
        execution_guard()
        if expired_through > cursor_from:
            self._advance_filtered_binding_locked(
                connection,
                str(binding["binding_id"]),
                cursor_from,
                expired_through,
                execution_guard=execution_guard,
            )
            cursor_from = expired_through
        if chunk is None:
            return "filtered"
        projection = self._project_chunk(
            route_scope,
            identity,
            binding,
            chunk,
            execution_guard=execution_guard,
        )
        execution_guard()
        cursor_to = int(chunk.cursor_to)
        if projection is None:
            self._advance_filtered_binding_locked(
                connection,
                str(binding["binding_id"]),
                cursor_from,
                cursor_to,
                execution_guard=execution_guard,
            )
            return "filtered"
        duplicate = None
        if profile.deduplicate_content:
            execution_guard()
            duplicate = connection.execute(
                """
                SELECT status FROM projection_tasks
                WHERE route_scope=? AND owner_user_id=? AND workspace_id=? AND content_digest=?
                  AND status IN ('pending','retryable','running','completed')
                ORDER BY created_at LIMIT 1
                """,
                (
                    route_scope,
                    identity.user_id,
                    binding["workspace_id"],
                    projection["content_digest"],
                ),
            ).fetchone()
        elif profile.profile_id == USER_WORK_ANCHOR_PROFILE.profile_id:
            # User repetition is evidence only across logical conversations.
            # The same occurrence represented by native history and Hook Inbox
            # shares cluster+content and is therefore queued exactly once.
            execution_guard()
            duplicate = connection.execute(
                """
                SELECT status FROM projection_tasks
                WHERE route_scope=? AND owner_user_id=? AND workspace_id=?
                  AND logical_cluster_ref=? AND content_digest=?
                  AND status IN ('pending','retryable','running','completed')
                ORDER BY CASE status WHEN 'completed' THEN 0 ELSE 1 END,
                         created_at LIMIT 1
                """,
                (
                    route_scope,
                    identity.user_id,
                    binding["workspace_id"],
                    projection["cluster_id"],
                    projection["content_digest"],
                ),
            ).fetchone()
        if duplicate is not None:
            execution_guard()
            if str(duplicate["status"]) == "completed":
                self._advance_filtered_binding_locked(
                    connection,
                    str(binding["binding_id"]),
                    cursor_from,
                    cursor_to,
                    execution_guard=execution_guard,
                )
                return "deduplicated"
            return "duplicate_waiting"
        execution_guard()
        processing_unit_id = stable_id(
            "processing-unit",
            f"{binding['binding_id']}:{cursor_from}:{cursor_to}:{projection['projection_digest']}",
        )
        projection["processing_unit_id"] = processing_unit_id
        projection["cursor_range"] = f"{cursor_from + 1}:{cursor_to}"
        projection["governance_slice_id"] = str(
            governance_slice["governance_slice_id"]
        )
        projection["origin_window_id_hash"] = str(
            governance_slice["origin_window_id_hash"]
        )
        projection["activity_generation"] = int(
            governance_slice["activity_generation"]
        )
        projection["cursor_upper_bound"] = int(
            governance_slice["cursor_high_watermark"]
        )
        projection["work_episode_ref"] = str(
            governance_slice["work_episode_ref"]
        )
        execution_guard()
        assert_no_locator(projection)
        payload = canonical_json(projection)
        execution_guard()
        connection.execute(
            """
            INSERT INTO projection_tasks(
                processing_unit_id, route_scope, owner_user_id, workspace_id,
                binding_id, source_ref_id, source_generation, cursor_from, cursor_to,
                governance_slice_id, origin_window_id_hash,
                activity_generation, cursor_upper_bound, work_episode_ref,
                projection_digest, content_digest, logical_cluster_ref,
                projection_json, route_stage_name, route_stage_json,
                route_stage_digest, route_stage_updated_at,
                status, retry_at_epoch, attempts,
                lease_owner, lease_token, acquired_at_epoch, heartbeat_at_epoch,
                lease_expires_at_epoch, receipt_set_digest, last_error, created_at,
                updated_at, completed_at, retention_expires_at_epoch
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'','{}','','','pending',0,0,'','',0,0,0,'','',?,?,'',?)
            ON CONFLICT DO NOTHING
            """,
            (
                processing_unit_id,
                route_scope,
                identity.user_id,
                binding["workspace_id"],
                binding["binding_id"],
                source.source_id,
                int(binding["source_generation"]),
                cursor_from,
                cursor_to,
                str(governance_slice["governance_slice_id"]),
                str(governance_slice["origin_window_id_hash"]),
                int(governance_slice["activity_generation"]),
                int(governance_slice["cursor_high_watermark"]),
                str(governance_slice["work_episode_ref"]),
                projection["projection_digest"],
                projection["content_digest"],
                projection["cluster_id"],
                payload,
                now_iso(),
                now_iso(),
                int(projection.get("retention_expires_at_epoch", 0) or 0),
            ),
        )
        execution_guard()
        connection.execute(
            "UPDATE consumer_bindings SET stage_cursor=?, status='active', updated_at=? WHERE binding_id=?",
            (cursor_to, now_iso(), binding["binding_id"]),
        )
        execution_guard()
        return "scheduled"

    def _trim_expired_hook_prefix(
        self,
        chunk: TranscriptChunk,
        *,
        now_epoch: int,
        execution_guard: Callable[[], None],
    ) -> tuple[TranscriptChunk | None, int]:
        """Discard only the consecutive Hook cursor prefix already expired."""

        execution_guard()
        if str(chunk.source.metadata.get("source_kind", "")) != "hook_inbox":
            return chunk, int(chunk.cursor_from)
        retention_days = max(
            1,
            min(int(chunk.source.metadata.get("retention_days", 14) or 14), 365),
        )
        retention_seconds = retention_days * 24 * 60 * 60
        previous_cursor = int(chunk.cursor_from)
        previous_capture = 0
        expired_count = 0
        for index, message in enumerate(chunk.messages):
            execution_guard()
            cursor = int(message.cursor)
            captured_at = int(message.captured_at_epoch)
            if captured_at <= 0:
                raise ConversationGovernanceError(
                    "hook_inbox_capture_epoch_required"
                )
            if cursor <= previous_cursor:
                raise ConversationGovernanceError(
                    "hook_inbox_cursor_not_monotonic"
                )
            if previous_capture and captured_at < previous_capture:
                raise ConversationGovernanceError(
                    "hook_inbox_capture_epoch_not_monotonic"
                )
            previous_cursor = cursor
            previous_capture = captured_at
            if (
                index == expired_count
                and captured_at + retention_seconds <= int(now_epoch)
            ):
                expired_count += 1
        if not expired_count:
            return chunk, int(chunk.cursor_from)
        expired_through = int(chunk.messages[expired_count - 1].cursor)
        fresh_messages = list(chunk.messages[expired_count:])
        if not fresh_messages:
            return None, expired_through
        content_hash = sha256_text(
            "\n".join(message.content_hash for message in fresh_messages)
        )
        message_roles: set[str] = set()
        evidence_window_start = ""
        evidence_window_end = ""
        for message in fresh_messages:
            execution_guard()
            message_roles.add(message.role)
            if message.timestamp:
                evidence_window_start = min(
                    evidence_window_start or message.timestamp,
                    message.timestamp,
                )
                evidence_window_end = max(evidence_window_end, message.timestamp)
        coverage = {
            **dict(chunk.coverage),
            "message_count": len(fresh_messages),
            "message_roles": sorted(message_roles),
            "evidence_window_start": evidence_window_start,
            "evidence_window_end": evidence_window_end,
            "expired_prefix_through_cursor": expired_through,
        }
        execution_guard()
        return TranscriptChunk(
            source=chunk.source,
            cursor_from=expired_through,
            cursor_to=chunk.cursor_to,
            messages=fresh_messages,
            content_hash=content_hash,
            truncated=chunk.truncated,
            coverage=coverage,
        ), expired_through

    def _project_chunk(
        self,
        route_scope: str,
        identity: Identity,
        binding: dict[str, Any],
        chunk: TranscriptChunk,
        *,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any] | None:
        execution_guard()
        profile = self._projection_profile(route_scope)
        messages: list[TranscriptMessage] = []
        for message in chunk.messages:
            execution_guard()
            messages.append(message)
        hook_retention_seconds = 0
        retention_cursor_deadlines: list[dict[str, int]] = []
        if str(chunk.source.metadata.get("source_kind", "")) == "hook_inbox":
            retention_days = max(
                1,
                min(
                    int(chunk.source.metadata.get("retention_days", 14) or 14),
                    365,
                ),
            )
            hook_retention_seconds = retention_days * 24 * 60 * 60
            previous_cursor = int(chunk.cursor_from)
            previous_capture = 0
            for message in messages:
                execution_guard()
                cursor = int(message.cursor)
                captured_at = int(message.captured_at_epoch)
                if captured_at <= 0:
                    raise ConversationGovernanceError(
                        "hook_inbox_capture_epoch_required"
                    )
                if cursor <= previous_cursor:
                    raise ConversationGovernanceError(
                        "hook_inbox_cursor_not_monotonic"
                    )
                if previous_capture and captured_at < previous_capture:
                    raise ConversationGovernanceError(
                        "hook_inbox_capture_epoch_not_monotonic"
                    )
                retention_cursor_deadlines.append(
                    {
                        "cursor": cursor,
                        "retention_expires_at_epoch": (
                            captured_at + hook_retention_seconds
                        ),
                    }
                )
                previous_cursor = cursor
                previous_capture = captured_at
        original_messages = list(messages)
        owner_message_refs: set[tuple[int, str]] = set()
        if profile.message_mode == "authenticated_owner":
            owner_messages: list[TranscriptMessage] = []
            source_is_local_history = bool(chunk.source.metadata.get("current_os_user_only"))
            for message in messages:
                execution_guard()
                if message.role != "user" or message.quoted_or_forwarded:
                    continue
                explicit_attribution = (
                    message.actor_user_id == identity.user_id
                    and message.authenticated_endpoint_id in {"", identity.local_device_id}
                    and message.attribution_status in {"authenticated_owner", "verified_owner"}
                )
                if explicit_attribution or (source_is_local_history and not message.actor_user_id):
                    owner_messages.append(message)
                    owner_message_refs.add(
                        (int(message.cursor), message.content_hash)
                    )
            messages = owner_messages
        if not messages:
            return None
        text_rows: list[str] = []
        message_hashes: list[str] = []
        content_rows: list[dict[str, str]] = []
        occurred_at = ""
        for message in messages:
            execution_guard()
            safe_message_text = scrub_conversation_projection_text(
                message.text
            )
            text_rows.append(safe_message_text)
            message_hashes.append(message.content_hash)
            content_rows.append(
                {"role": message.role, "content_hash": message.content_hash}
            )
            if message.timestamp:
                occurred_at = max(occurred_at, message.timestamp)
        execution_guard()
        text = "\n\n".join(text_rows)
        if not text.strip():
            return None
        projection_digest = sha256_text(
            canonical_json(
                {
                    "profile": profile.profile_id,
                    "source_ref_id": chunk.source.source_id,
                    "source_generation": int(binding["source_generation"]),
                    "message_hashes": message_hashes,
                }
            )
        )
        execution_guard()
        content_digest = sha256_text(canonical_json(content_rows))
        execution_guard()
        artifact_candidate_refs: list[Any] = []
        for item in chunk.source.metadata.get("artifact_candidate_refs", []):
            execution_guard()
            if not isinstance(item, Mapping):
                continue
            candidate_ref = str(item.get("artifact_candidate_ref", ""))[:200]
            if not candidate_ref:
                continue
            artifact_candidate_refs.append(
                {
                    "artifact_candidate_ref": candidate_ref,
                    "display_role": str(item.get("display_role", ""))[:100],
                    "safe_excerpt": scrub_conversation_projection_text(
                        str(item.get("safe_excerpt", ""))
                    )[:8_000],
                    "authorship_basis": str(
                        item.get("authorship_basis", "")
                    )[:120],
                    "observed_change_kind": str(
                        item.get("observed_change_kind", "")
                    )[:40],
                    "provenance": str(item.get("provenance", ""))[:80],
                }
            )
            if len(artifact_candidate_refs) >= 20:
                break
        logical_cluster_ref = str(
            chunk.source.metadata.get("logical_conversation_cluster_ref", "")
        )
        logical_cluster_alias_refs = sorted(
            {
                str(item)
                for item in chunk.source.metadata.get(
                    "logical_conversation_cluster_alias_refs",
                    [],
                )
                if str(item).startswith(
                    f"{LOGICAL_CONVERSATION_CLUSTER_PREFIX}_"
                )
                and str(item) != logical_cluster_ref
            }
        )
        if profile.profile_id == USER_WORK_ANCHOR_PROFILE.profile_id:
            if not logical_cluster_ref.startswith(
                f"{LOGICAL_CONVERSATION_CLUSTER_PREFIX}_"
            ):
                raise ConversationGovernanceError(
                    "logical_conversation_cluster_ref_required"
                )
            evidence_cluster_id = logical_cluster_ref
        else:
            evidence_cluster_id = stable_id(
                "evidence-cluster",
                chunk.source.source_id,
            )
        work_package_affinity_ids: list[str] = []
        catalog_proposal_candidate = False
        if (
            profile.profile_id
            == PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
        ):
            raw_triage_result = json.loads(
                str(binding.get("triage_result_json", "{}") or "{}")
            )
            if not isinstance(raw_triage_result, Mapping):
                raise ConversationGovernanceError(
                    "progress_history_triage_result_invalid"
                )
            raw_affinity_ids = raw_triage_result.get(
                "work_package_affinity_ids", []
            )
            if not isinstance(raw_affinity_ids, list) or any(
                not isinstance(item, str) or not item.strip()
                for item in raw_affinity_ids
            ):
                raise ConversationGovernanceError(
                    "progress_history_triage_affinity_invalid"
                )
            work_package_affinity_ids = list(
                dict.fromkeys(str(item) for item in raw_affinity_ids)
            )
            if len(work_package_affinity_ids) != len(raw_affinity_ids):
                raise ConversationGovernanceError(
                    "progress_history_triage_affinity_duplicate"
                )
            catalog_proposal_candidate = raw_triage_result.get(
                "catalog_proposal_candidate", False
            )
            if not isinstance(catalog_proposal_candidate, bool):
                raise ConversationGovernanceError(
                    "progress_history_triage_catalog_candidate_invalid"
                )
            projection_digest = sha256_text(
                canonical_json(
                    {
                        "profile": profile.profile_id,
                        "source_ref_id": chunk.source.source_id,
                        "source_generation": int(
                            binding["source_generation"]
                        ),
                        "message_hashes": message_hashes,
                        "work_package_affinity_ids": (
                            work_package_affinity_ids
                        ),
                        "catalog_proposal_candidate": (
                            catalog_proposal_candidate
                        ),
                    }
                )
            )
        projection = {
            "source_ref_id": chunk.source.source_id,
            "source_generation": int(binding["source_generation"]),
            "source_range_class": "message_cursor_range",
            "projection_digest": projection_digest,
            "content_digest": content_digest,
            "projection_version": profile.profile_id,
            "text": text[: self.chunk_chars],
            "actor_user_id": identity.user_id,
            "speaker_role": "user" if profile.message_mode == "authenticated_owner" else "conversation",
            "attribution_status": "authenticated_owner" if profile.message_mode == "authenticated_owner" else "verified_local_source",
            "authenticated_endpoint_id": identity.local_device_id,
            "quoted_or_forwarded": False,
            "occurred_at": occurred_at or now_iso(),
            "cluster_id": evidence_cluster_id,
            "cluster_alias_refs": (
                logical_cluster_alias_refs
                if profile.profile_id == USER_WORK_ANCHOR_PROFILE.profile_id
                else []
            ),
            "coverage": {
                **dict(chunk.coverage),
                "workspace_id": binding["workspace_id"],
                "adoption_epoch": int(binding["adoption_epoch"]),
                "source_ref_is_opaque": True,
                "opaque_source_only": True,
                **(
                    {
                        "work_package_affinity_ids": (
                            work_package_affinity_ids
                        )
                    }
                    if work_package_affinity_ids
                    else {}
                ),
                **(
                    {
                        "catalog_proposal_candidate": True,
                    }
                    if catalog_proposal_candidate
                    else {}
                ),
            },
            "message_count": len(messages),
            "explicit_owner_statement": False,
            "owner_authored": False,
            "artifact_candidate_refs": artifact_candidate_refs,
        }
        if hook_retention_seconds:
            capture_epochs = [
                int(message.captured_at_epoch)
                for message in messages
                if int(message.captured_at_epoch) > 0
            ]
            if len(capture_epochs) != len(messages):
                raise ConversationGovernanceError("hook_inbox_capture_epoch_required")
            projection["retention_expires_at_epoch"] = (
                min(capture_epochs) + hook_retention_seconds
            )
            projection["retention_cursor_deadlines"] = retention_cursor_deadlines
        if profile.preserve_message_roles or profile.include_context_messages:
            projected_messages: list[dict[str, Any]] = []
            context_source = original_messages if profile.include_context_messages else messages
            for message in context_source:
                execution_guard()
                safe_text = scrub_conversation_projection_text(message.text)
                if not safe_text.strip():
                    continue
                projected_message = {
                    "cursor": int(message.cursor),
                    "role": message.role,
                    "text": safe_text,
                    "content_hash": message.content_hash,
                    "timestamp": message.timestamp,
                }
                if profile.include_context_messages:
                    owner_statement = bool(
                        message.role == "user"
                        and not message.quoted_or_forwarded
                        and (int(message.cursor), message.content_hash)
                        in owner_message_refs
                    )
                    projected_message["evidence_role"] = (
                        "owner_statement"
                        if owner_statement
                        else "agent_progress_report"
                        if (
                            profile.profile_id
                            == PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
                            and message.role == "assistant"
                        )
                        else "context_only"
                    )
                projected_messages.append(projected_message)
                if len(projected_messages) >= self.chunk_messages:
                    break
            projection["projected_messages"] = projected_messages
        execution_guard()
        return projection

    def _projection_profile(self, route_scope: str) -> ConversationProjectionProfile:
        profile = self.projection_profiles.get(route_scope)
        if profile is None:
            raise ConversationGovernanceError(
                f"conversation_projection_profile_not_registered:{route_scope}"
            )
        return profile

    def _read_chunk(
        self,
        source: TranscriptSource,
        cursor_from: int,
        cursor_to: int,
        *,
        execution_guard: Callable[[], None],
    ) -> TranscriptChunk:
        execution_guard()
        if source.agent_name == self.hook_resolver.agent_name:
            with self.state.store.lock():
                snapshot_stat = Path(source.locator).stat()
                if (
                    int(snapshot_stat.st_mtime_ns)
                    != int(source.modified_at_ns)
                    or int(snapshot_stat.st_size) != int(source.size_bytes)
                ):
                    raise ConversationProcessingConflict(
                        "hook_inbox_source_snapshot_changed"
                    )
                chunk = self.hook_resolver.read_chunk(
                    source,
                    cursor_from,
                    cursor_to,
                    self.chunk_messages,
                    self.chunk_chars,
                    execution_guard=execution_guard,
                )
        else:
            chunk = self.resolvers.read_chunk(
                source,
                cursor_from,
                cursor_to,
                self.chunk_messages,
                self.chunk_chars,
                execution_guard=execution_guard,
            )
        execution_guard()
        return chunk

    def _upsert_source_locked(
        self,
        connection: sqlite3.Connection,
        source: TranscriptSource,
        *,
        execution_guard: Callable[[], None],
    ) -> int:
        execution_guard()
        current = connection.execute(
            "SELECT * FROM source_catalog WHERE source_ref_id=?", (source.source_id,)
        ).fetchone()
        execution_guard()
        fingerprint = sha256_text(
            canonical_json(
                {
                    "agent_name": source.agent_name,
                    "projection_version": source.metadata.get("projection_version", ""),
                    "source_revision_proof": source.metadata.get(
                        "source_revision_proof",
                        "",
                    ),
                    "size_bytes": int(source.size_bytes),
                }
            )
        )
        execution_guard()
        incoming_high_watermark = int(source.end_cursor)
        generation = int(current["source_generation"]) if current else 1
        current_metadata = (
            json.loads(str(current["metadata_json"])) if current else {}
        )
        incoming_access_status = str(source.access_status)
        if incoming_access_status not in {
            "readable",
            "missing",
            "permission_lost",
        }:
            raise ConversationGovernanceError(
                "conversation_source_access_status_invalid"
            )
        reappeared_source = bool(
            current
            and str(current["access_status"]) != "readable"
            and incoming_access_status == "readable"
        )
        monotonic_hook_source = bool(
            not reappeared_source
            and current
            and source.agent_name == self.hook_resolver.agent_name
            and str(source.metadata.get("source_kind", "")) == "hook_inbox"
            and str(source.metadata.get("cursor_semantics", ""))
            == "monotonic_retained_prefix"
            and str(current["resolver_kind"]) == self.hook_resolver.agent_name
            and str(current_metadata.get("source_kind", "")) == "hook_inbox"
            and str(current_metadata.get("cursor_semantics", ""))
            == "monotonic_retained_prefix"
        )
        if incoming_access_status != "readable":
            replacement = False
            if current:
                fingerprint = str(current["source_fingerprint"])
                unavailable_at = now_iso()
                connection.execute(
                    """
                    UPDATE projection_tasks SET status='source_unavailable',
                        projection_json='{}', route_stage_name='',
                        route_stage_json='{}', route_stage_digest='',
                        route_stage_updated_at='', lease_owner='', lease_token='',
                        lease_expires_at_epoch=0,
                        retention_expires_at_epoch=0,
                        last_error=?, updated_at=?
                    WHERE binding_id IN (
                        SELECT binding_id FROM consumer_bindings
                        WHERE source_ref_id=? AND source_generation=?
                    ) AND status IN ('pending','retryable','running')
                    """,
                    (
                        f"source_{incoming_access_status}",
                        unavailable_at,
                        source.source_id,
                        generation,
                    ),
                )
                connection.execute(
                    """
                    UPDATE consumer_bindings SET access_status=?,
                        status='unavailable', stage_cursor=committed_cursor,
                        triage_status='unavailable', triage_preview_json='{}',
                        triage_lease_owner='', triage_lease_token='',
                        triage_lease_expires_at_epoch=0,
                        last_error=?, updated_at=?
                    WHERE source_ref_id=? AND source_generation=?
                    """,
                    (
                        incoming_access_status,
                        f"source_{incoming_access_status}",
                        unavailable_at,
                        source.source_id,
                        generation,
                    ),
                )
        elif reappeared_source:
            replacement = True
        elif monotonic_hook_source:
            current_high_watermark = int(current["last_high_watermark"])
            current_retained_from = int(
                current_metadata.get("retained_from_cursor", 1) or 1
            )
            incoming_retained_from = int(
                source.metadata.get("retained_from_cursor", 1) or 1
            )
            current_pruned_through = int(
                current_metadata.get("pruned_through_cursor", 0) or 0
            )
            incoming_pruned_through = int(
                source.metadata.get("pruned_through_cursor", 0) or 0
            )
            current_compaction_generation = int(
                current_metadata.get("retention_compaction_generation", 0)
                or 0
            )
            incoming_compaction_generation = int(
                source.metadata.get("retention_compaction_generation", 0)
                or 0
            )
            if (
                incoming_high_watermark < current_high_watermark
                or incoming_retained_from < current_retained_from
                or incoming_pruned_through < current_pruned_through
                or incoming_compaction_generation
                < current_compaction_generation
                or incoming_retained_from > incoming_high_watermark + 1
                or incoming_pruned_through >= incoming_retained_from
            ):
                raise ConversationGovernanceError(
                    "hook_inbox_monotonic_cursor_contract_violated"
                )
            monotonic_transition = bool(
                incoming_high_watermark > current_high_watermark
                or incoming_retained_from > current_retained_from
                or incoming_pruned_through > current_pruned_through
                or incoming_compaction_generation
                > current_compaction_generation
            )
            retention_cursor_changed = bool(
                incoming_retained_from > current_retained_from
                or incoming_pruned_through > current_pruned_through
            )
            controlled_retention_compaction = bool(
                incoming_compaction_generation
                > current_compaction_generation
            )
            if (
                fingerprint != str(current["source_fingerprint"])
                and not monotonic_transition
            ):
                raise ConversationGovernanceError(
                    "hook_inbox_revision_changed_without_cursor_transition"
                )
            replacement = bool(
                retention_cursor_changed
                and not controlled_retention_compaction
            )
        else:
            replacement = bool(
                current
                and fingerprint != str(current["source_fingerprint"])
                and incoming_high_watermark
                <= int(current["last_high_watermark"])
            )
        if replacement:
            generation += 1
            superseded_at = now_iso()
            connection.execute(
                """
                UPDATE projection_tasks SET status='superseded',
                    projection_json='{}', route_stage_name='',
                    route_stage_json='{}', route_stage_digest='',
                    route_stage_updated_at='', lease_owner='', lease_token='',
                    lease_expires_at_epoch=0,
                    last_error='source_generation_superseded', updated_at=?
                WHERE binding_id IN (
                    SELECT binding_id FROM consumer_bindings
                    WHERE source_ref_id=? AND source_generation<?
                ) AND status IN ('pending','retryable','running')
                """,
                (superseded_at, source.source_id, generation),
            )
            connection.execute(
                """
                UPDATE consumer_bindings SET status='superseded',
                    triage_status='superseded', triage_preview_json='{}',
                    triage_lease_owner='', triage_lease_token='',
                    triage_lease_expires_at_epoch=0,
                    last_error='source_generation_superseded', updated_at=?
                WHERE source_ref_id=? AND source_generation<?
                """,
                (superseded_at, source.source_id, generation),
            )
        safe_metadata = scrub_source_metadata(source.metadata)
        if current and incoming_access_status != "readable":
            safe_metadata = {**current_metadata, **safe_metadata}
            safe_metadata["source_unavailable_reason"] = str(
                source.unavailable_reason
                or source.metadata.get("source_unavailable_reason", "")
                or f"source_{incoming_access_status}"
            )
        safe_metadata["source_stat_mtime_ns"] = int(source.modified_at_ns or 0)
        safe_metadata["source_stat_size_bytes"] = int(source.size_bytes or 0)
        catalog_high_watermark = (
            incoming_high_watermark
            if not current or replacement
            else max(
                incoming_high_watermark,
                int(current["last_high_watermark"]),
            )
        )
        execution_guard()
        connection.execute(
            """
            INSERT INTO source_catalog(
                source_ref_id, resolver_kind, source_namespace_id, source_generation,
                source_fingerprint, last_high_watermark, access_status, metadata_json,
                created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(source_ref_id) DO UPDATE SET
                resolver_kind=excluded.resolver_kind,
                source_generation=excluded.source_generation,
                source_fingerprint=excluded.source_fingerprint,
                last_high_watermark=excluded.last_high_watermark,
                access_status=excluded.access_status,
                metadata_json=excluded.metadata_json,
                updated_at=excluded.updated_at
            """,
            (
                source.source_id,
                source.agent_name,
                stable_id("source-namespace", source.agent_name),
                generation,
                fingerprint,
                catalog_high_watermark,
                source.access_status,
                canonical_json(safe_metadata),
                str(current["created_at"]) if current else now_iso(),
                now_iso(),
            ),
        )
        execution_guard()
        self._write_locator_locked(
            connection,
            source,
            execution_guard=execution_guard,
        )
        execution_guard()
        return generation

    def _upsert_binding_locked(
        self,
        connection: sqlite3.Connection,
        *,
        adoption: dict[str, Any],
        source: TranscriptSource,
        source_generation: int,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        execution_guard()
        logical_cluster_ref = str(
            source.metadata.get("logical_conversation_cluster_ref", "")
        )
        if not logical_cluster_ref.startswith(
            f"{LOGICAL_CONVERSATION_CLUSTER_PREFIX}_"
        ):
            raise ConversationGovernanceError(
                "logical_conversation_cluster_ref_required"
            )
        logical_cluster_alias_refs = sorted(
            {
                str(item)
                for item in source.metadata.get(
                    "logical_conversation_cluster_alias_refs",
                    [],
                )
                if str(item).startswith(
                    f"{LOGICAL_CONVERSATION_CLUSTER_PREFIX}_"
                )
                and str(item) != logical_cluster_ref
            }
        )
        binding_id = stable_id(
            "consumer-binding",
            f"{adoption['adoption_id']}:{source.source_id}:{source_generation}",
        )
        current = connection.execute(
            "SELECT * FROM consumer_bindings WHERE binding_id=?", (binding_id,)
        ).fetchone()
        execution_guard()
        retained_from = max(1, int(source.metadata.get("retained_from_cursor", 1) or 1))
        start_cursor = retained_from - 1
        triage = self._history_triage_state(
            adoption=adoption,
            source=source,
            current=current,
            start_cursor=start_cursor,
            execution_guard=execution_guard,
        )
        if current:
            if int(current["committed_cursor"]) < start_cursor:
                pruned_at = now_iso()
                connection.execute(
                    """
                    UPDATE projection_tasks SET status='expired',
                        projection_json='{}', route_stage_name='',
                        route_stage_json='{}', route_stage_digest='',
                        route_stage_updated_at='', lease_owner='', lease_token='',
                        lease_expires_at_epoch=0,
                        last_error='source_retention_prefix_pruned', updated_at=?
                    WHERE binding_id=?
                      AND status IN ('pending','retryable','running')
                      AND cursor_from<?
                    """,
                    (pruned_at, binding_id, start_cursor),
                )
                connection.execute(
                    """
                    UPDATE consumer_bindings SET start_cursor=?,
                        committed_cursor=?, stage_cursor=?,
                        last_error='source_retention_prefix_pruned', updated_at=?
                    WHERE binding_id=? AND committed_cursor<?
                    """,
                    (
                        start_cursor,
                        start_cursor,
                        start_cursor,
                        pruned_at,
                        binding_id,
                        start_cursor,
                    ),
                )
                current = connection.execute(
                    "SELECT * FROM consumer_bindings WHERE binding_id=?",
                    (binding_id,),
                ).fetchone()
                if current is None:
                    raise KeyError("consumer_binding_not_found")
            high = max(int(current["discovered_high_watermark"]), int(source.end_cursor))
            status = (
                "unavailable"
                if source.access_status != "readable"
                else (
                    "complete"
                    if int(current["committed_cursor"]) >= high
                    else "active"
                )
            )
            connection.execute(
                """
                UPDATE consumer_bindings SET discovered_high_watermark=?, access_status=?,
                    coverage_json=?, logical_cluster_ref=?,
                    logical_cluster_alias_refs_json=?, triage_status=?,
                    triage_cursor_to=?, triage_preview_digest=?,
                    triage_preview_json=?, triage_result_json=?,
                    triage_retry_at_epoch=?, triage_attempts=?,
                    triage_lease_owner=?, triage_lease_token=?,
                    triage_lease_expires_at_epoch=?, triage_last_error=?,
                    status=?,
                    stage_cursor=CASE WHEN ?='unavailable'
                        THEN committed_cursor ELSE stage_cursor END,
                    updated_at=? WHERE binding_id=?
                """,
                (
                    high,
                    source.access_status,
                    canonical_json({"binding_evidence": source.binding_evidence, **scrub_source_metadata(source.metadata)}),
                    logical_cluster_ref,
                    canonical_json(logical_cluster_alias_refs),
                    triage["status"],
                    triage["cursor_to"],
                    triage["preview_digest"],
                    triage["preview_json"],
                    triage["result_json"],
                    triage["retry_at_epoch"],
                    triage["attempts"],
                    triage["lease_owner"],
                    triage["lease_token"],
                    triage["lease_expires_at_epoch"],
                    triage["last_error"],
                    status,
                    status,
                    now_iso(),
                    binding_id,
                ),
            )
        else:
            execution_guard()
            connection.execute(
                """
                INSERT INTO consumer_bindings(
                    binding_id, adoption_id, route_scope, owner_user_id, workspace_id,
                    adoption_epoch, source_ref_id, source_generation, start_cursor,
                    committed_cursor, stage_cursor, discovered_high_watermark,
                    access_status, coverage_json, logical_cluster_ref,
                    logical_cluster_alias_refs_json, triage_status,
                    triage_cursor_to, triage_preview_digest,
                    triage_preview_json, triage_result_json,
                    triage_retry_at_epoch, triage_attempts,
                    triage_lease_owner, triage_lease_token,
                    triage_lease_expires_at_epoch, triage_last_error,
                    status, created_at,
                    updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    binding_id,
                    adoption["adoption_id"],
                    adoption["route_scope"],
                    adoption["owner_user_id"],
                    adoption["workspace_id"],
                    int(adoption["adoption_epoch"]),
                    source.source_id,
                    source_generation,
                    start_cursor,
                    start_cursor,
                    start_cursor,
                    int(source.end_cursor),
                    source.access_status,
                    canonical_json({"binding_evidence": source.binding_evidence, **scrub_source_metadata(source.metadata)}),
                    logical_cluster_ref,
                    canonical_json(logical_cluster_alias_refs),
                    triage["status"],
                    triage["cursor_to"],
                    triage["preview_digest"],
                    triage["preview_json"],
                    triage["result_json"],
                    triage["retry_at_epoch"],
                    triage["attempts"],
                    triage["lease_owner"],
                    triage["lease_token"],
                    triage["lease_expires_at_epoch"],
                    triage["last_error"],
                    (
                        "unavailable"
                        if source.access_status != "readable"
                        else (
                            "complete"
                            if start_cursor >= int(source.end_cursor)
                            else "active"
                        )
                    ),
                    now_iso(),
                    now_iso(),
                ),
            )
        execution_guard()
        row = connection.execute(
            "SELECT * FROM consumer_bindings WHERE binding_id=?",
            (binding_id,),
        ).fetchone()
        execution_guard()
        return dict(row)

    def _history_triage_state(
        self,
        *,
        adoption: Mapping[str, Any],
        source: TranscriptSource,
        current: sqlite3.Row | None,
        start_cursor: int,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        """Build or preserve Route-owned screening over a shared safe preview."""

        route_scope = str(adoption.get("route_scope", ""))
        profile = self.projection_profiles.get(route_scope)
        required = bool(
            profile is not None
            and profile.history_triage_kind
            and source.access_status == "readable"
            and source.agent_name != self.hook_resolver.agent_name
            and str(source.metadata.get("source_kind", "")) != "hook_inbox"
            and int(source.end_cursor) > int(start_cursor)
        )
        empty = {
            "status": "not_required",
            "cursor_to": int(start_cursor),
            "preview_digest": "",
            "preview_json": "{}",
            "result_json": "{}",
            "retry_at_epoch": 0,
            "attempts": 0,
            "lease_owner": "",
            "lease_token": "",
            "lease_expires_at_epoch": 0,
            "last_error": "",
        }
        if not required:
            return empty
        if source.metadata.get("logical_conversation_cluster_primary") is False:
            return {
                **empty,
                "status": "cluster_alias",
                "cursor_to": int(source.end_cursor),
            }
        if bool(source.metadata.get("source_snapshot_deferred", False)):
            return {
                **empty,
                "status": "retryable",
                "cursor_to": int(source.end_cursor),
                "retry_at_epoch": int(time.time())
                + SOURCE_SNAPSHOT_RETRY_SECONDS,
                "last_error": str(
                    source.metadata.get(
                        "source_snapshot_deferred_reason",
                        "OSError:history_source_snapshot_changed",
                    )
                )[:300],
            }
        committed_cursor = (
            max(int(current["committed_cursor"]), int(start_cursor))
            if current is not None
            else int(start_cursor)
        )
        incoming_high = int(source.end_cursor)
        if (
            current is not None
            and str(current["triage_status"]) == "relevant"
            and (
                incoming_high <= int(current["triage_cursor_to"])
                or committed_cursor < int(current["triage_cursor_to"])
            )
        ):
            return {
                **empty,
                "status": "relevant",
                "cursor_to": int(current["triage_cursor_to"]),
                "result_json": str(current["triage_result_json"]),
                "attempts": int(current["triage_attempts"]),
            }
        if (
            current is not None
            and str(current["triage_status"])
            in {"pending", "retryable", "running"}
            and incoming_high == int(current["triage_cursor_to"])
            and str(current["triage_preview_json"]) not in {"", "{}"}
        ):
            return {
                "status": str(current["triage_status"]),
                "cursor_to": incoming_high,
                "preview_digest": str(current["triage_preview_digest"]),
                "preview_json": str(current["triage_preview_json"]),
                "result_json": str(current["triage_result_json"]),
                "retry_at_epoch": int(current["triage_retry_at_epoch"]),
                "attempts": int(current["triage_attempts"]),
                "lease_owner": str(current["triage_lease_owner"]),
                "lease_token": str(current["triage_lease_token"]),
                "lease_expires_at_epoch": int(
                    current["triage_lease_expires_at_epoch"]
                ),
                "last_error": str(current["triage_last_error"]),
            }
        if (
            current is not None
            and str(current["triage_status"]) == "rejected"
            and incoming_high <= int(current["triage_cursor_to"])
        ):
            return {
                **empty,
                "status": "rejected",
                "cursor_to": int(current["triage_cursor_to"]),
                "result_json": str(current["triage_result_json"]),
                "attempts": int(current["triage_attempts"]),
            }

        if (
            current is not None
            and profile.profile_id
            == PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
            and str(current["triage_status"])
            in {"relevant", "rejected", "not_required"}
            and committed_cursor >= int(current["triage_cursor_to"])
            and incoming_high > int(current["triage_cursor_to"])
        ):
            previous_result = json.loads(str(current["triage_result_json"]))
            if (
                not isinstance(previous_result, dict)
                or previous_result.get("decision")
                not in {"relevant", "uncertain", "rejected"}
            ):
                raise ConversationGovernanceError(
                    "progress_history_triage_terminal_result_invalid"
                )
            return {
                **empty,
                "status": "not_required",
                "cursor_to": int(current["triage_cursor_to"]),
                "result_json": str(current["triage_result_json"]),
                "attempts": int(current["triage_attempts"]),
            }

        try:
            preview = self._build_history_triage_preview(
                source,
                cursor_from=committed_cursor,
                cursor_to=incoming_high,
                triage_kind=str(profile.history_triage_kind),
                execution_guard=execution_guard,
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            if not _is_history_source_snapshot_change(exc):
                raise
            return {
                **empty,
                "status": "retryable",
                "cursor_to": incoming_high,
                "retry_at_epoch": int(time.time())
                + SOURCE_SNAPSHOT_RETRY_SECONDS,
                "attempts": (
                    int(current["triage_attempts"])
                    if current is not None
                    else 0
                ),
                "last_error": f"{type(exc).__name__}:{str(exc)}"[:300],
            }
        preview_json = canonical_json(preview)
        preview_digest = sha256_text(preview_json)
        if current is None:
            return {
                **empty,
                "status": "pending",
                "cursor_to": incoming_high,
                "preview_digest": preview_digest,
                "preview_json": preview_json,
            }

        previous_status = str(current["triage_status"])
        same_preview = str(current["triage_preview_digest"]) == preview_digest
        if same_preview and previous_status in {"pending", "retryable", "running"}:
            return {
                "status": previous_status,
                "cursor_to": incoming_high,
                "preview_digest": preview_digest,
                "preview_json": preview_json,
                "result_json": str(current["triage_result_json"]),
                "retry_at_epoch": int(current["triage_retry_at_epoch"]),
                "attempts": int(current["triage_attempts"]),
                "lease_owner": str(current["triage_lease_owner"]),
                "lease_token": str(current["triage_lease_token"]),
                "lease_expires_at_epoch": int(
                    current["triage_lease_expires_at_epoch"]
                ),
                "last_error": str(current["triage_last_error"]),
            }
        if previous_status == "running":
            return {
                "status": "running",
                "cursor_to": incoming_high,
                "preview_digest": preview_digest,
                "preview_json": preview_json,
                "result_json": str(current["triage_result_json"]),
                "retry_at_epoch": 0,
                "attempts": int(current["triage_attempts"]),
                "lease_owner": str(current["triage_lease_owner"]),
                "lease_token": str(current["triage_lease_token"]),
                "lease_expires_at_epoch": int(
                    current["triage_lease_expires_at_epoch"]
                ),
                "last_error": "preview_changed_during_triage",
            }
        return {
            **empty,
            "status": "pending",
            "cursor_to": incoming_high,
            "preview_digest": preview_digest,
            "preview_json": preview_json,
            "attempts": int(current["triage_attempts"]),
        }

    def _build_history_triage_preview(
        self,
        source: TranscriptSource,
        *,
        cursor_from: int,
        cursor_to: int,
        triage_kind: str,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        """Build a bounded local screening view without retaining a transcript."""

        if triage_kind == "public_project_work_progress":
            return self._build_progress_history_triage_preview(
                source,
                cursor_from=cursor_from,
                cursor_to=cursor_to,
                triage_kind=triage_kind,
                execution_guard=execution_guard,
            )

        summaries: deque[dict[str, Any]] = deque(maxlen=3)
        first_turns: list[dict[str, Any]] = []
        latest_turns: deque[dict[str, Any]] = deque(maxlen=4)
        owner_turn_candidates: list[dict[str, Any]] = []
        role_counts: dict[str, int] = {}
        scan_cursor = int(cursor_from)
        while scan_cursor < int(cursor_to):
            execution_guard()
            requested_to = min(int(cursor_to), scan_cursor + 100)
            chunk = self.resolvers.read_chunk(
                source,
                scan_cursor,
                requested_to,
                100,
                64_000,
                execution_guard=execution_guard,
            )
            for message in chunk.messages:
                execution_guard()
                item = {
                    "cursor": int(message.cursor),
                    "role": str(message.role),
                    "text": scrub_conversation_projection_text(
                        message.text
                    )[:600],
                }
                role_counts[message.role] = role_counts.get(message.role, 0) + 1
                if message.role == "summary":
                    summaries.append(item)
                if message.role == "user":
                    owner_turn_candidates.append(
                        {
                            "cursor": int(message.cursor),
                            "excerpt": scrub_conversation_projection_text(
                                message.text
                            )[:HISTORY_TRIAGE_OWNER_EXCERPT_CHARS],
                        }
                    )
                if message.role in {"user", "assistant", "summary"}:
                    if len(first_turns) < 3:
                        first_turns.append(item)
                    latest_turns.append(item)
            next_cursor = int(chunk.cursor_to)
            scan_cursor = next_cursor if next_cursor > scan_cursor else requested_to

        artifact_hints: list[dict[str, Any]] = []
        for item in source.metadata.get("artifact_candidate_refs", []):
            execution_guard()
            if not isinstance(item, Mapping):
                continue
            ref = str(item.get("artifact_candidate_ref", ""))[:200]
            if not ref:
                continue
            artifact_hints.append(
                {
                    "artifact_candidate_ref": ref,
                    "display_role": str(item.get("display_role", ""))[:100],
                    "owner_authored_material": bool(
                        item.get("safe_excerpt")
                        and item.get("authorship_basis")
                    ),
                }
            )
            if len(artifact_hints) >= 8:
                break
        preview = {
            "preview_version": HISTORY_TRIAGE_PREVIEW_VERSION,
            "triage_kind": triage_kind,
            "source_ref_id": source.source_id,
            "agent_name": source.agent_name,
            "cursor_from": int(cursor_from),
            "cursor_to": int(cursor_to),
            "native_summaries": list(summaries),
            "first_turns": first_turns,
            "latest_turns": list(latest_turns),
            "artifact_hints": artifact_hints,
            "role_counts": role_counts,
            "raw_transcript_persisted": False,
            "screening_only": True,
        }
        if triage_kind == "owner_work_knowledge":
            preview["owner_turn_candidates"] = evenly_sample_history_items(
                owner_turn_candidates,
                HISTORY_TRIAGE_OWNER_CANDIDATE_LIMIT,
            )
        assert_no_locator(preview)
        return preview

    def _build_progress_history_triage_preview(
        self,
        source: TranscriptSource,
        *,
        cursor_from: int,
        cursor_to: int,
        triage_kind: str,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        """Build length-independent Progress preview and provider material.

        A cold resolver may parse the local immutable snapshot once, then it
        extracts the head, tail and fixed cursor-centred slices through one
        batch call.  Only those bounded slices enter the safe preview or any
        provider request.  The same preview builds the sole historical
        processing unit after triage, so a relevant window is never replayed
        in forty-message chunks.
        """

        execution_guard()
        if int(cursor_to) <= int(cursor_from):
            raise ConversationGovernanceError(
                "progress_history_preview_cursor_range_invalid"
            )

        range_requests = [
            TranscriptRangeRequest(
                cursor_from=int(cursor_from),
                cursor_to=int(cursor_to),
                max_messages=3,
                max_chars=PROGRESS_HISTORY_SAMPLE_READ_CHARS,
                max_message_chars=PROGRESS_HISTORY_SAMPLE_MESSAGE_CHARS,
            )
        ]
        tail_span = max(64, PROGRESS_HISTORY_SAMPLE_CURSOR_RADIUS * 4)
        range_requests.append(
            TranscriptRangeRequest(
                cursor_from=max(
                    int(cursor_from),
                    int(cursor_to) - tail_span,
                ),
                cursor_to=int(cursor_to),
                max_messages=tail_span,
                max_chars=PROGRESS_HISTORY_SAMPLE_READ_CHARS,
                max_message_chars=PROGRESS_HISTORY_SAMPLE_MESSAGE_CHARS,
            )
        )
        sampled_ranges: set[tuple[int, int]] = set()
        for anchor in evenly_spaced_history_cursors(
            int(cursor_from) + 1,
            int(cursor_to),
            PROGRESS_HISTORY_SAMPLE_POINT_LIMIT,
        ):
            execution_guard()
            sample_from = max(
                int(cursor_from),
                int(anchor) - PROGRESS_HISTORY_SAMPLE_CURSOR_RADIUS - 1,
            )
            sample_to = min(
                int(cursor_to),
                int(anchor) + PROGRESS_HISTORY_SAMPLE_CURSOR_RADIUS,
            )
            sample_range = (sample_from, sample_to)
            if sample_range in sampled_ranges:
                continue
            sampled_ranges.add(sample_range)
            range_requests.append(
                TranscriptRangeRequest(
                    cursor_from=sample_from,
                    cursor_to=sample_to,
                    max_messages=(
                        PROGRESS_HISTORY_SAMPLE_CURSOR_RADIUS * 2 + 1
                    ),
                    max_chars=PROGRESS_HISTORY_SAMPLE_READ_CHARS,
                    max_message_chars=(
                        PROGRESS_HISTORY_SAMPLE_MESSAGE_CHARS
                    ),
                )
            )

        execution_guard()
        sampled_chunks = self.resolvers.read_sampled_ranges(
            source,
            range_requests,
            execution_guard=execution_guard,
        )
        execution_guard()
        first_messages = list(sampled_chunks[0].messages)
        latest_messages = list(sampled_chunks[1].messages)
        sampled: dict[tuple[int, str, str], TranscriptMessage] = {}
        for chunk in sampled_chunks:
            execution_guard()
            for message in chunk.messages:
                execution_guard()
                key = (
                    int(message.cursor),
                    str(message.role),
                    str(message.content_hash),
                )
                sampled[key] = message

        ordered = sorted(
            sampled.values(),
            key=lambda item: (int(item.cursor), str(item.content_hash)),
        )

        def safe_turn(
            message: TranscriptMessage,
            *,
            text_limit: int,
            owner_excerpt: bool = False,
        ) -> dict[str, Any]:
            safe_text = scrub_conversation_projection_text(
                message.text
            )[: max(1, int(text_limit))]
            value: dict[str, Any] = {
                "cursor": int(message.cursor),
                "role": str(message.role),
                "content_hash": str(message.content_hash),
                "timestamp": str(message.timestamp),
                "quoted_or_forwarded": bool(
                    message.quoted_or_forwarded
                ),
            }
            value["excerpt" if owner_excerpt else "text"] = safe_text
            return value

        first_turns = [
            safe_turn(message, text_limit=600)
            for message in first_messages
            if message.role in {"assistant", "summary"}
            and scrub_conversation_projection_text(message.text).strip()
        ][:3]
        latest_turns = [
            safe_turn(message, text_limit=600)
            for message in latest_messages
            if message.role in {"assistant", "summary"}
            and scrub_conversation_projection_text(message.text).strip()
        ][-4:]
        summary_candidates = [
            safe_turn(message, text_limit=600)
            for message in ordered
            if message.role == "summary"
            and scrub_conversation_projection_text(message.text).strip()
        ]
        owner_candidates = [
            safe_turn(
                message,
                text_limit=HISTORY_TRIAGE_OWNER_EXCERPT_CHARS,
                owner_excerpt=True,
            )
            for message in ordered
            if message.role == "user"
            and not message.quoted_or_forwarded
            and str(message.timestamp)
            and scrub_conversation_projection_text(message.text).strip()
        ]
        role_counts: dict[str, int] = {}
        for message in ordered:
            execution_guard()
            role = str(message.role)
            role_counts[role] = role_counts.get(role, 0) + 1

        artifact_hints: list[dict[str, Any]] = []
        for item in source.metadata.get("artifact_candidate_refs", []):
            execution_guard()
            if not isinstance(item, Mapping):
                continue
            ref = str(item.get("artifact_candidate_ref", ""))[:200]
            if not ref:
                continue
            artifact_hints.append(
                {
                    "artifact_candidate_ref": ref,
                    "display_role": str(item.get("display_role", ""))[
                        :100
                    ],
                    "owner_authored_material": bool(
                        item.get("safe_excerpt")
                        and item.get("authorship_basis")
                    ),
                }
            )
            if len(artifact_hints) >= 8:
                break

        preview = {
            "preview_version": HISTORY_TRIAGE_PREVIEW_VERSION,
            "triage_kind": triage_kind,
            "source_ref_id": source.source_id,
            "agent_name": source.agent_name,
            "cursor_from": int(cursor_from),
            "cursor_to": int(cursor_to),
            "native_summaries": evenly_sample_history_items(
                summary_candidates,
                3,
            ),
            "first_turns": first_turns,
            "latest_turns": latest_turns,
            "artifact_hints": artifact_hints,
            "role_counts": role_counts,
            "role_counts_complete": False,
            "owner_turn_candidates": evenly_sample_history_items(
                owner_candidates,
                HISTORY_TRIAGE_OWNER_CANDIDATE_LIMIT,
            ),
            "bounded_sampling": True,
            "sampling": {
                "mode": "head_tail_uniform_cursor_slices",
                "full_window_materialized_in_preview": False,
                "full_window_sent_to_llm": False,
                "cold_snapshot_parse_limit": 1,
                "resolver_batch_calls": 1,
                "resolver_batch_call_limit": 1,
                "resolver_range_count": len(range_requests),
                "resolver_range_limit": (
                    PROGRESS_HISTORY_SAMPLE_POINT_LIMIT + 2
                ),
                "uniform_cursor_point_limit": (
                    PROGRESS_HISTORY_SAMPLE_POINT_LIMIT
                ),
                "cursor_radius": PROGRESS_HISTORY_SAMPLE_CURSOR_RADIUS,
                "local_message_text_limit": (
                    PROGRESS_HISTORY_SAMPLE_MESSAGE_CHARS
                ),
                "sampled_message_count": len(ordered),
            },
            "raw_transcript_persisted": False,
            "screening_only": True,
        }
        assert_no_locator(preview)
        return preview

    def _advance_filtered_binding_locked(
        self,
        connection: sqlite3.Connection,
        binding_id: str,
        expected_cursor: int,
        cursor_to: int,
        *,
        execution_guard: Callable[[], None],
    ) -> None:
        execution_guard()
        binding = connection.execute(
            "SELECT * FROM consumer_bindings WHERE binding_id=?", (binding_id,)
        ).fetchone()
        execution_guard()
        if binding is None:
            raise KeyError("consumer_binding_not_found")
        if int(binding["committed_cursor"]) != int(expected_cursor):
            raise ConversationProcessingConflict("consumer_cursor_conflict")
        status = "complete" if int(cursor_to) >= int(binding["discovered_high_watermark"]) else "active"
        execution_guard()
        connection.execute(
            """
            UPDATE consumer_bindings SET committed_cursor=?, stage_cursor=?, status=?, updated_at=?
            WHERE binding_id=?
            """,
            (int(cursor_to), int(cursor_to), status, now_iso(), binding_id),
        )
        self._complete_governance_slices_through_locked(
            connection,
            binding_id=binding_id,
            committed_cursor=int(cursor_to),
        )
        execution_guard()

    def _mark_binding_unavailable_locked(
        self,
        connection: sqlite3.Connection,
        binding_id: str,
        reason: str,
        *,
        execution_guard: Callable[[], None],
    ) -> None:
        execution_guard()
        connection.execute(
            "UPDATE consumer_bindings SET access_status='unavailable', last_error=?, updated_at=? WHERE binding_id=?",
            (reason[:300], now_iso(), binding_id),
        )
        execution_guard()

    def _mark_binding_source_deferred_locked(
        self,
        connection: sqlite3.Connection,
        binding_id: str,
        error: BaseException,
        *,
        execution_guard: Callable[[], None],
    ) -> None:
        """Defer an actively appended transcript without treating it as lost."""

        execution_guard()
        connection.execute(
            """
            UPDATE consumer_bindings SET status='active',
                triage_status=CASE
                    WHEN triage_status IN ('not_required','relevant','rejected')
                    THEN triage_status ELSE 'retryable' END,
                triage_retry_at_epoch=?,
                triage_lease_owner='', triage_lease_token='',
                triage_lease_expires_at_epoch=0,
                triage_last_error=?, last_error=?, updated_at=?
            WHERE binding_id=?
            """,
            (
                int(time.time()) + SOURCE_SNAPSHOT_RETRY_SECONDS,
                f"{type(error).__name__}:{str(error)}"[:300],
                f"{type(error).__name__}:{str(error)}"[:300],
                now_iso(),
                binding_id,
            ),
        )
        execution_guard()

    def _write_locator_locked(
        self,
        connection: sqlite3.Connection,
        source: TranscriptSource,
        *,
        execution_guard: Callable[[], None],
    ) -> None:
        execution_guard()
        if not source.locator:
            raise ValueError("conversation_source_locator_required")
        connection.execute(
            """
            INSERT INTO locator_vault.source_locators(source_ref_id, resolver_kind, locator, updated_at)
            VALUES(?,?,?,?) ON CONFLICT(source_ref_id) DO UPDATE SET
                resolver_kind=excluded.resolver_kind, locator=excluded.locator, updated_at=excluded.updated_at
            """,
            (source.source_id, source.agent_name, source.locator, now_iso()),
        )
        execution_guard()

    def _current_adoption(self, route_scope: str, owner_user_id: str, workspace_id: str) -> dict[str, Any] | None:
        with closing(self._connect(self.db_path)) as connection:
            row = connection.execute(
                """
                SELECT * FROM adoptions WHERE route_scope=? AND owner_user_id=? AND workspace_id=? AND is_current=1
                """,
                (route_scope, owner_user_id, workspace_id),
            ).fetchone()
        return dict(row) if row else None

    def _adoption_is_current_locked(
        self,
        connection: sqlite3.Connection,
        *,
        adoption: Mapping[str, Any],
        route_scope: str,
        identity: Identity,
        workspace: WorkspaceRecord,
    ) -> bool:
        """Verify the exact reconcile snapshot while holding the write lock."""

        if (
            str(adoption.get("route_scope", "")) != route_scope
            or str(adoption.get("owner_user_id", "")) != identity.user_id
            or str(adoption.get("workspace_id", "")) != workspace.workspace_id
        ):
            return False
        row = connection.execute(
            """
            SELECT 1 FROM adoptions
            WHERE adoption_id=? AND route_scope=? AND owner_user_id=?
              AND workspace_id=? AND adoption_epoch=? AND policy_epoch=?
              AND is_current=1
            """,
            (
                str(adoption["adoption_id"]),
                route_scope,
                identity.user_id,
                workspace.workspace_id,
                int(adoption["adoption_epoch"]),
                str(adoption["policy_epoch"]),
            ),
        ).fetchone()
        return row is not None

    def _reclaim_expired_locked(self, connection: sqlite3.Connection, now_epoch: int | None = None) -> None:
        current = int(time.time()) if now_epoch is None else int(now_epoch)
        connection.execute(
            """
            UPDATE projection_tasks SET status='retryable', retry_at_epoch=?,
                lease_owner='', lease_token='', lease_expires_at_epoch=0,
                last_error='lease_expired_reclaimed', updated_at=?
            WHERE status='running' AND lease_expires_at_epoch<?
            """,
            (current, now_iso(), current),
        )
        connection.execute(
            """
            UPDATE consumer_bindings
            SET triage_status='retryable', triage_retry_at_epoch=?,
                triage_lease_owner='', triage_lease_token='',
                triage_lease_expires_at_epoch=0,
                triage_last_error='lease_expired_reclaimed', updated_at=?
            WHERE triage_status='running'
              AND triage_lease_expires_at_epoch<?
            """,
            (current, now_iso(), current),
        )

    def prune_expired_projection_payloads(
        self,
        *,
        now_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Delete queued hook text at the same deadline as its source inbox."""

        current = int(time.time()) if now_epoch is None else int(now_epoch)
        with self.transaction() as connection:
            expired = self._expire_projection_payloads_locked(connection, current)
        return {
            "status": "ok",
            "expired_projection_payloads": expired,
            "checked_at_epoch": current,
        }

    def _expire_projection_payloads_locked(
        self,
        connection: sqlite3.Connection,
        now_epoch: int,
    ) -> int:
        rows = connection.execute(
            """
            SELECT task.processing_unit_id, task.binding_id, task.cursor_from,
                task.cursor_to, task.projection_json, binding.committed_cursor,
                binding.discovered_high_watermark
            FROM projection_tasks task
            JOIN consumer_bindings binding ON binding.binding_id=task.binding_id
            WHERE task.status IN ('pending','retryable','running')
              AND task.retention_expires_at_epoch>0
              AND task.retention_expires_at_epoch<=?
            ORDER BY task.retention_expires_at_epoch, task.processing_unit_id
            """,
            (int(now_epoch),),
        ).fetchall()
        expired = 0
        updated_at = now_iso()
        for row in rows:
            changed = connection.execute(
                """
                UPDATE projection_tasks SET status='expired', projection_json='{}',
                    route_stage_name='', route_stage_json='{}',
                    route_stage_digest='', route_stage_updated_at='',
                    lease_owner='', lease_token='', lease_expires_at_epoch=0,
                    last_error='source_retention_expired', updated_at=?
                WHERE processing_unit_id=?
                  AND status IN ('pending','retryable','running')
                  AND retention_expires_at_epoch>0
                  AND retention_expires_at_epoch<=?
                """,
                (updated_at, row["processing_unit_id"], int(now_epoch)),
            ).rowcount
            if not changed:
                continue
            expired += 1
            try:
                payload = json.loads(str(row["projection_json"]))
                expired_through = self._expired_retention_prefix(
                    payload,
                    cursor_from=int(row["cursor_from"]),
                    cursor_to=int(row["cursor_to"]),
                    now_epoch=int(now_epoch),
                )
            except Exception:
                # Retention is fail-closed: the body and lease are already
                # gone. Without trusted cursor metadata we never guess how
                # far to advance; reset staging so reconcile can reread the
                # source from the last committed cursor.
                connection.execute(
                    """
                    UPDATE consumer_bindings SET stage_cursor=committed_cursor,
                        status=CASE
                            WHEN committed_cursor>=discovered_high_watermark
                            THEN 'complete' ELSE 'active' END,
                        last_error='retention_metadata_invalid_replay_from_source',
                        updated_at=?
                    WHERE binding_id=?
                    """,
                    (updated_at, row["binding_id"]),
                )
                continue
            if int(row["committed_cursor"]) != int(row["cursor_from"]):
                continue
            binding_status = (
                "complete"
                if expired_through >= int(row["discovered_high_watermark"])
                else "active"
            )
            connection.execute(
                """
                UPDATE consumer_bindings SET committed_cursor=?, stage_cursor=?,
                    status=?, last_error='source_retention_expired', updated_at=?
                WHERE binding_id=? AND committed_cursor=?
                """,
                (
                    expired_through,
                    expired_through,
                    binding_status,
                    updated_at,
                    row["binding_id"],
                    int(row["cursor_from"]),
                ),
            )
        return expired

    def _expired_retention_prefix(
        self,
        projection: Mapping[str, Any],
        *,
        cursor_from: int,
        cursor_to: int,
        now_epoch: int,
    ) -> int:
        """Return the last cursor in the continuous expired metadata prefix."""

        values = projection.get("retention_cursor_deadlines")
        if not isinstance(values, list) or not values:
            raise ConversationGovernanceError(
                "hook_projection_retention_metadata_required"
            )
        previous_cursor = int(cursor_from)
        previous_deadline = 0
        expired_through = int(cursor_from)
        fresh_seen = False
        for value in values:
            if not isinstance(value, dict):
                raise ConversationGovernanceError(
                    "hook_projection_retention_metadata_invalid"
                )
            cursor = int(value.get("cursor", 0) or 0)
            deadline = int(value.get("retention_expires_at_epoch", 0) or 0)
            if (
                cursor <= previous_cursor
                or cursor > int(cursor_to)
                or deadline <= 0
                or (previous_deadline and deadline < previous_deadline)
            ):
                raise ConversationGovernanceError(
                    "hook_projection_retention_metadata_invalid"
                )
            if deadline <= int(now_epoch):
                if fresh_seen:
                    raise ConversationGovernanceError(
                        "hook_projection_retention_metadata_invalid"
                    )
                expired_through = cursor
            else:
                fresh_seen = True
            previous_cursor = cursor
            previous_deadline = deadline
        if previous_cursor != int(cursor_to) or expired_through <= int(cursor_from):
            raise ConversationGovernanceError(
                "hook_projection_retention_metadata_inconsistent"
            )
        return expired_through

    @staticmethod
    def _require_current_source_generation(
        connection: sqlite3.Connection,
        task: sqlite3.Row,
    ) -> None:
        current = connection.execute(
            """
            SELECT binding.source_generation AS binding_generation,
                catalog.source_generation AS catalog_generation,
                binding.access_status AS binding_access_status,
                catalog.access_status AS catalog_access_status,
                governance_slice.binding_id AS slice_binding_id,
                governance_slice.source_generation AS slice_source_generation,
                governance_slice.origin_window_id_hash AS slice_window_id_hash,
                governance_slice.activity_generation AS slice_activity_generation,
                governance_slice.cursor_high_watermark AS slice_cursor_upper_bound,
                governance_slice.work_episode_ref AS slice_work_episode_ref,
                governance_slice.status AS slice_status
            FROM consumer_bindings binding
            JOIN source_catalog catalog
              ON catalog.source_ref_id=binding.source_ref_id
            LEFT JOIN window_governance_slices governance_slice
              ON governance_slice.governance_slice_id=?
            WHERE binding.binding_id=?
            """,
            (task["governance_slice_id"], task["binding_id"]),
        ).fetchone()
        if (
            current is None
            or int(task["source_generation"])
            != int(current["binding_generation"])
            or int(current["binding_generation"])
            != int(current["catalog_generation"])
        ):
            raise ConversationProcessingConflict(
                "conversation_source_generation_not_current"
            )
        if (
            str(current["binding_access_status"]) != "readable"
            or str(current["catalog_access_status"]) != "readable"
        ):
            raise ConversationProcessingConflict(
                "conversation_source_not_readable"
            )
        if (
            current["slice_binding_id"] is None
            or str(current["slice_binding_id"]) != str(task["binding_id"])
            or int(current["slice_source_generation"])
            != int(task["source_generation"])
            or str(current["slice_window_id_hash"])
            != str(task["origin_window_id_hash"])
            or int(current["slice_activity_generation"])
            != int(task["activity_generation"])
            or int(current["slice_cursor_upper_bound"])
            != int(task["cursor_upper_bound"])
            or int(task["cursor_to"]) > int(task["cursor_upper_bound"])
            or str(current["slice_work_episode_ref"])
            != str(task["work_episode_ref"])
            or str(current["slice_status"])
            not in {"open", "completed", "suspended"}
        ):
            raise ConversationProcessingConflict(
                "window_governance_slice_not_current"
            )

    def _require_live_lease(self, task: sqlite3.Row, lease_token: str) -> None:
        if (
            task["status"] != "running"
            or not lease_token
            or task["lease_token"] != lease_token
            or int(task["lease_expires_at_epoch"]) < int(time.time())
        ):
            raise ConversationLeaseConflict("processing_unit_lease_not_owned")

    def _validate_context(self, route_scope: str, identity: Identity, workspace: WorkspaceRecord) -> None:
        if not route_scope or not identity.user_id or not identity.local_device_id or not identity.team_id:
            raise ValueError("conversation_authenticated_context_required")
        if not workspace.enabled or not workspace.workspace_id:
            raise ValueError("conversation_enabled_workspace_required")

    def _connect(self, path: Path) -> sqlite3.Connection:
        return open_runtime_sqlite(path, foreign_keys=True)

    def _initialize(self) -> None:
        initialize_runtime_sqlite_statements(
            self.db_path,
            schema_statements=sqlite_schema_statements(CONTROL_SCHEMA),
            foreign_keys=True,
        )
        with closing(self._connect(self.db_path)) as connection:
            schema = connection.execute("SELECT schema_version FROM schema_meta").fetchone()
            if schema is None or str(schema["schema_version"]) != CONTROL_SCHEMA_VERSION:
                raise ConversationGovernanceError("conversation_governance_schema_reset_required")
        initialize_runtime_sqlite_statements(
            self.vault_path,
            schema_statements=sqlite_schema_statements(LOCATOR_SCHEMA),
            foreign_keys=True,
        )
        try:
            os.chmod(self.vault_path, 0o600)
        except OSError:
            pass


def public_adoption(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "adoption_id": value["adoption_id"],
        "route_scope": value["route_scope"],
        "owner_user_id": value["owner_user_id"],
        "workspace_id": value["workspace_id"],
        "adoption_epoch": int(value["adoption_epoch"]),
        "policy_epoch": value["policy_epoch"],
        "lookback_days": int(value["lookback_days"]),
        "boundary_at": value["boundary_at"],
        "history_since_at": value["history_since_at"],
        "bootstrap_inventory_status": value["bootstrap_inventory_status"],
        "bootstrap_closed_at": value["bootstrap_closed_at"],
        "next_history_discovery_at_epoch": int(
            value["next_history_discovery_at_epoch"]
        ),
    }


def workspace_generation(workspace: WorkspaceRecord) -> str:
    return sha256_text(
        canonical_json(
            {
                "workspace_id": workspace.workspace_id,
                "root_path": workspace.root_path,
                "enabled": workspace.enabled,
                "updated_at": workspace.updated_at,
            }
        )
    )


def timestamp_epoch(value: str) -> int:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid_retry_timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def canonical_json(value: Any) -> str:
    return json.dumps(to_plain(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _is_history_source_snapshot_change(error: BaseException) -> bool:
    return isinstance(error, OSError) and _is_history_source_snapshot_change_text(
        str(error)
    )


def _is_history_source_snapshot_change_text(value: str) -> bool:
    normalized = str(value).casefold()
    return any(
        marker in normalized
        for marker in (
            "history_source_snapshot_changed",
            "history_source_changed_during_projection",
            "history_source_changed_during_inspection",
            "history_source_refresh_deferred",
        )
    )


def _guarded_source_sort_key(
    source: TranscriptSource,
    execution_guard: Callable[[], None],
) -> tuple[int, str, str]:
    execution_guard()
    return (-int(source.modified_at_ns or 0), source.agent_name, source.source_id)


def assert_no_locator(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in {"locator", "transcript_path", "absolute_path"}:
                raise ValueError("conversation_projection_contains_locator")
            assert_no_locator(item)
        return
    if isinstance(value, list):
        for item in value:
            assert_no_locator(item)
        return
    if isinstance(value, str):
        lowered = value.lower()
        if "\\users\\" in lowered or lowered.startswith("/home/") or lowered.startswith("file://"):
            raise ValueError("conversation_projection_contains_locator")


_WINDOWS_USER_LOCATOR = re.compile(
    r"(?i)(?:file:/+)?(?:[a-z]:)?(?:\\+|/+)users(?:\\+|/+)[^\s`\"']+"
)
_UNIX_HOME_LOCATOR = re.compile(
    r"(?i)(?:file:/+)?/home/[^\s`\"']+"
)
_GENERIC_FILE_URI = re.compile(r"(?i)file://[^\s`\"']+")


def scrub_conversation_projection_text(value: str) -> str:
    """Redact local user-home locators without dropping the whole projection."""

    text = str(value)
    text = _WINDOWS_USER_LOCATOR.sub("[opaque-local-ref]", text)
    text = _UNIX_HOME_LOCATOR.sub("[opaque-local-ref]", text)
    text = _GENERIC_FILE_URI.sub("[opaque-local-ref]", text)
    return text


def assign_logical_conversation_clusters(
    sources: list[TranscriptSource],
    *,
    hook_resolver_name: str,
    persisted_cluster_refs: Mapping[str, list[str]] | None = None,
    execution_guard: Callable[[], None] | None = None,
) -> None:
    """Assign User evidence clusters from verified conversation identities.

    Native snapshots and Hook sources are joined only by equality of closed
    opaque transcript/session/window refs. Text, content hashes and timestamps
    never participate, so equal wording in two real tasks remains independent.
    """

    guard = execution_guard or noop_execution_guard
    persisted = persisted_cluster_refs or {}
    guard()
    if not sources:
        return

    descriptors: list[dict[str, Any]] = []
    for index, source in enumerate(sources):
        guard()
        is_hook = bool(
            source.agent_name == hook_resolver_name
            and str(source.metadata.get("source_kind", "")) == "hook_inbox"
        )
        agent_name = canonical_agent_name(
            str(source.metadata.get("original_agent_name", ""))
            if is_hook
            else source.agent_name
        )
        persisted_values = [
            str(item)
            for item in persisted.get(source.source_id, [])
            if str(item).startswith(
                f"{LOGICAL_CONVERSATION_CLUSTER_PREFIX}_"
            )
        ]
        descriptors.append(
            {
                "index": index,
                "source": source,
                "agent_name": agent_name,
                "is_hook": is_hook,
                "refs": validated_identity_refs(
                    source.metadata.get("logical_conversation_identity_refs", {})
                ),
                "persisted_clusters": sorted(
                    set(persisted_values)
                ),
                "persisted_canonical": (
                    persisted_values[0] if persisted_values else ""
                ),
            }
        )

    parents = list(range(len(descriptors)))

    def find(value: int) -> int:
        while parents[value] != value:
            parents[value] = parents[parents[value]]
            value = parents[value]
        return value

    def union(left: int, right: int) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parents[right_root] = left_root

    by_ref: dict[tuple[str, str, str], list[int]] = {}
    for descriptor in descriptors:
        guard()
        for basis, ref in descriptor["refs"].items():
            guard()
            by_ref.setdefault(
                (descriptor["agent_name"], basis, ref),
                [],
            ).append(int(descriptor["index"]))

    for members in by_ref.values():
        guard()
        if len(members) < 2:
            continue
        first = members[0]
        for index in members[1:]:
            guard()
            union(first, index)

    components: dict[int, list[int]] = {}
    for index in range(len(descriptors)):
        guard()
        components.setdefault(find(index), []).append(index)

    for members in components.values():
        guard()
        member_set = set(members)
        shared_correlations: list[tuple[int, str, str, str]] = []
        for (agent_name, basis, ref), ref_members in by_ref.items():
            guard()
            participating = [
                index for index in ref_members if index in member_set
            ]
            if len(participating) < 2:
                continue
            shared_correlations.append(
                (CORRELATION_BASES.index(basis), agent_name, basis, ref)
            )

        if shared_correlations:
            _, agent_name, basis, ref = min(shared_correlations)
            cross_surface_verified = bool(
                any(descriptors[index]["is_hook"] for index in members)
                and any(
                    not descriptors[index]["is_hook"]
                    for index in members
                )
            )
            persisted_canonicals = sorted(
                {
                    str(descriptors[index]["persisted_canonical"])
                    for index in members
                    if str(descriptors[index]["persisted_canonical"])
                }
            )
            cluster_ref = (
                persisted_canonicals[0]
                if persisted_canonicals
                else logical_conversation_cluster_ref(
                    agent_name,
                    basis,
                    ref,
                )
            )
            aliases = sorted(
                {
                    item
                    for index in members
                    for item in descriptors[index]["persisted_clusters"]
                    if item != cluster_ref
                }
            )
            for index in members:
                guard()
                source = descriptors[index]["source"]
                source.metadata["logical_conversation_cluster_ref"] = cluster_ref
                source.metadata["logical_conversation_cluster_basis"] = basis
                source.metadata[
                    "logical_conversation_cross_surface_verified"
                ] = cross_surface_verified
                source.metadata[
                    "logical_conversation_cluster_alias_refs"
                ] = aliases
            continue

        for index in members:
            guard()
            descriptor = descriptors[index]
            refs = descriptor["refs"]
            selected = next(
                (
                    (basis, refs[basis])
                    for basis in CORRELATION_BASES
                    if basis in refs
                ),
                None,
            )
            persisted_canonical = str(
                descriptor["persisted_canonical"]
            )
            if persisted_canonical:
                basis = str(
                    descriptor["source"].metadata.get(
                        "logical_conversation_cluster_basis",
                        "persisted_source",
                    )
                )
                cluster_ref = persisted_canonical
            elif selected is None:
                basis = "isolated_source"
                cluster_ref = isolated_source_cluster_ref(
                    descriptor["source"].source_id
                )
            else:
                basis, ref = selected
                cluster_ref = logical_conversation_cluster_ref(
                    descriptor["agent_name"],
                    basis,
                    ref,
                )
            source = descriptor["source"]
            source.metadata["logical_conversation_cluster_ref"] = cluster_ref
            source.metadata["logical_conversation_cluster_basis"] = basis
            source.metadata[
                "logical_conversation_cross_surface_verified"
            ] = False
            source.metadata["logical_conversation_cluster_alias_refs"] = sorted(
                {
                    item
                    for item in descriptor["persisted_clusters"]
                    if item != cluster_ref
                }
            )
    by_cluster: dict[str, list[int]] = {}
    for index, descriptor in enumerate(descriptors):
        guard()
        cluster_ref = str(
            descriptor["source"].metadata.get(
                "logical_conversation_cluster_ref",
                "",
            )
        )
        if not cluster_ref:
            raise ConversationGovernanceError(
                "logical_conversation_cluster_ref_required"
            )
        by_cluster.setdefault(cluster_ref, []).append(index)
    for cluster_members in by_cluster.values():
        guard()

        def primary_rank(index: int) -> tuple[int, int, int, int, int, str]:
            guard()
            descriptor = descriptors[index]
            source = descriptor["source"]
            return (
                int(source.access_status == "readable"),
                int(not bool(source.metadata.get("source_snapshot_deferred", False))),
                int(not descriptor["is_hook"]),
                int(source.end_cursor),
                int(source.modified_at_ns or 0),
                source.source_id,
            )

        primary_index = max(cluster_members, key=primary_rank)
        for index in cluster_members:
            guard()
            source = descriptors[index]["source"]
            source.metadata["logical_conversation_cluster_primary"] = (
                index == primary_index
            )
            source.metadata["logical_conversation_cluster_member_count"] = len(
                cluster_members
            )
    guard()


def scrub_source_metadata(value: Any) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if "path" in lowered or "locator" in lowered or lowered in {"artifact_observations"}:
                continue
            result[str(key)] = scrub_source_metadata(item)
        return result
    if isinstance(value, list):
        return [scrub_source_metadata(item) for item in value]
    if isinstance(value, str):
        lowered = value.lower()
        if "\\users\\" in lowered or lowered.startswith("/home/") or lowered.startswith("file://"):
            return "[opaque-local-ref]"
    return value


def evenly_sample_history_items(
    values: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    """Keep bounded coverage across an entire history window, not just its head."""

    maximum = max(1, int(limit))
    if len(values) <= maximum:
        return [dict(item) for item in values]
    if maximum == 1:
        return [dict(values[-1])]
    indexes = {
        round(index * (len(values) - 1) / (maximum - 1))
        for index in range(maximum)
    }
    return [dict(values[index]) for index in sorted(indexes)]


def evenly_spaced_history_cursors(
    cursor_first: int,
    cursor_last: int,
    limit: int,
) -> list[int]:
    """Return deterministic cursor anchors with a fixed cardinality bound."""

    first = int(cursor_first)
    last = int(cursor_last)
    maximum = max(1, int(limit))
    if last < first:
        return []
    count = last - first + 1
    if count <= maximum:
        return list(range(first, last + 1))
    if maximum == 1:
        return [last]
    return sorted(
        {
            first + round(index * (count - 1) / (maximum - 1))
            for index in range(maximum)
        }
    )


CONTROL_SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS schema_meta(schema_version TEXT NOT NULL);
INSERT INTO schema_meta(schema_version)
SELECT 'conversation_governance.v8' WHERE NOT EXISTS(SELECT 1 FROM schema_meta);
CREATE TABLE IF NOT EXISTS adoptions(
    adoption_id TEXT PRIMARY KEY,
    route_scope TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    endpoint_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    adoption_epoch INTEGER NOT NULL,
    policy_epoch TEXT NOT NULL,
    lookback_days INTEGER NOT NULL,
    boundary_at TEXT NOT NULL,
    history_since_at TEXT NOT NULL,
    workspace_generation TEXT NOT NULL,
    inventory_hash TEXT NOT NULL DEFAULT '',
    coverage_json TEXT NOT NULL DEFAULT '[]',
    last_reconciled_at TEXT NOT NULL DEFAULT '',
    bootstrap_inventory_status TEXT NOT NULL DEFAULT 'pending',
    bootstrap_closed_at TEXT NOT NULL DEFAULT '',
    history_discovery_cursor TEXT NOT NULL DEFAULT '',
    next_history_discovery_at_epoch INTEGER NOT NULL DEFAULT 0,
    last_history_discovery_at TEXT NOT NULL DEFAULT '',
    is_current INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    closed_at TEXT NOT NULL,
    UNIQUE(route_scope, owner_user_id, workspace_id, adoption_epoch)
);
CREATE UNIQUE INDEX IF NOT EXISTS adoptions_current
ON adoptions(route_scope, owner_user_id, workspace_id) WHERE is_current=1;
CREATE TABLE IF NOT EXISTS source_catalog(
    source_ref_id TEXT PRIMARY KEY,
    resolver_kind TEXT NOT NULL,
    source_namespace_id TEXT NOT NULL,
    source_generation INTEGER NOT NULL,
    source_fingerprint TEXT NOT NULL,
    last_high_watermark INTEGER NOT NULL,
    access_status TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS consumer_bindings(
    binding_id TEXT PRIMARY KEY,
    adoption_id TEXT NOT NULL REFERENCES adoptions(adoption_id),
    route_scope TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    adoption_epoch INTEGER NOT NULL,
    source_ref_id TEXT NOT NULL REFERENCES source_catalog(source_ref_id),
    source_generation INTEGER NOT NULL,
    start_cursor INTEGER NOT NULL,
    committed_cursor INTEGER NOT NULL,
    stage_cursor INTEGER NOT NULL,
    discovered_high_watermark INTEGER NOT NULL,
    access_status TEXT NOT NULL,
    coverage_json TEXT NOT NULL,
    logical_cluster_ref TEXT NOT NULL,
    logical_cluster_alias_refs_json TEXT NOT NULL,
    triage_status TEXT NOT NULL,
    triage_cursor_to INTEGER NOT NULL,
    triage_preview_digest TEXT NOT NULL,
    triage_preview_json TEXT NOT NULL,
    triage_result_json TEXT NOT NULL,
    triage_retry_at_epoch INTEGER NOT NULL,
    triage_attempts INTEGER NOT NULL,
    triage_lease_owner TEXT NOT NULL,
    triage_lease_token TEXT NOT NULL,
    triage_lease_expires_at_epoch INTEGER NOT NULL,
    triage_last_error TEXT NOT NULL,
    status TEXT NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(adoption_id, source_ref_id, source_generation)
);
CREATE TABLE IF NOT EXISTS window_governance_slices(
    governance_slice_id TEXT PRIMARY KEY,
    route_scope TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    adoption_id TEXT NOT NULL REFERENCES adoptions(adoption_id),
    binding_id TEXT NOT NULL REFERENCES consumer_bindings(binding_id),
    source_ref_id TEXT NOT NULL,
    source_generation INTEGER NOT NULL,
    logical_cluster_ref TEXT NOT NULL,
    origin_window_id_hash TEXT NOT NULL,
    origin_window_identity_reliable INTEGER NOT NULL,
    activity_generation INTEGER NOT NULL,
    silence_period_id_hash TEXT NOT NULL,
    work_episode_ref TEXT NOT NULL,
    cursor_from INTEGER NOT NULL,
    cursor_high_watermark INTEGER NOT NULL,
    facts_digest TEXT NOT NULL UNIQUE,
    slice_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    UNIQUE(
        route_scope, owner_user_id, workspace_id, binding_id,
        activity_generation, silence_period_id_hash,
        cursor_high_watermark
    )
);
CREATE INDEX IF NOT EXISTS window_governance_slices_due
ON window_governance_slices(
    route_scope, owner_user_id, workspace_id,
    origin_window_id_hash, status, created_at
);
CREATE TABLE IF NOT EXISTS projection_tasks(
    processing_unit_id TEXT PRIMARY KEY,
    route_scope TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    binding_id TEXT NOT NULL REFERENCES consumer_bindings(binding_id),
    source_ref_id TEXT NOT NULL,
    source_generation INTEGER NOT NULL,
    cursor_from INTEGER NOT NULL,
    cursor_to INTEGER NOT NULL,
    governance_slice_id TEXT NOT NULL
        REFERENCES window_governance_slices(governance_slice_id),
    origin_window_id_hash TEXT NOT NULL,
    activity_generation INTEGER NOT NULL,
    cursor_upper_bound INTEGER NOT NULL,
    work_episode_ref TEXT NOT NULL,
    projection_digest TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    logical_cluster_ref TEXT NOT NULL,
    projection_json TEXT NOT NULL,
    route_stage_name TEXT NOT NULL,
    route_stage_json TEXT NOT NULL,
    route_stage_digest TEXT NOT NULL,
    route_stage_updated_at TEXT NOT NULL,
    status TEXT NOT NULL,
    retry_at_epoch INTEGER NOT NULL,
    attempts INTEGER NOT NULL,
    lease_owner TEXT NOT NULL,
    lease_token TEXT NOT NULL,
    acquired_at_epoch INTEGER NOT NULL,
    heartbeat_at_epoch INTEGER NOT NULL,
    lease_expires_at_epoch INTEGER NOT NULL,
    receipt_set_digest TEXT NOT NULL,
    last_error TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    retention_expires_at_epoch INTEGER NOT NULL,
    UNIQUE(binding_id, cursor_from, cursor_to, projection_digest)
);
CREATE INDEX IF NOT EXISTS projection_tasks_content
ON projection_tasks(route_scope, owner_user_id, workspace_id, content_digest, status);
CREATE INDEX IF NOT EXISTS projection_tasks_logical_occurrence
ON projection_tasks(
    route_scope, owner_user_id, workspace_id,
    logical_cluster_ref, content_digest, status
);
CREATE INDEX IF NOT EXISTS consumer_bindings_triage_due
ON consumer_bindings(
    route_scope, owner_user_id, workspace_id,
    triage_status, triage_retry_at_epoch, created_at
);
CREATE TABLE IF NOT EXISTS logical_cluster_repairs(
    repair_id TEXT PRIMARY KEY,
    route_scope TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    canonical_cluster_ref TEXT NOT NULL,
    alias_cluster_ref TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    UNIQUE(
        route_scope, owner_user_id, workspace_id,
        canonical_cluster_ref, alias_cluster_ref
    )
);
CREATE INDEX IF NOT EXISTS logical_cluster_repairs_pending
ON logical_cluster_repairs(
    route_scope, owner_user_id, workspace_id, status, created_at
);
CREATE TABLE IF NOT EXISTS effect_receipts(
    processing_unit_id TEXT NOT NULL REFERENCES projection_tasks(processing_unit_id),
    receipt_digest TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(processing_unit_id, receipt_digest)
);
CREATE TABLE IF NOT EXISTS event_markers(
    marker_id TEXT PRIMARY KEY,
    route_scope TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


LOCATOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_locators(
    source_ref_id TEXT PRIMARY KEY,
    resolver_kind TEXT NOT NULL,
    locator TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""
