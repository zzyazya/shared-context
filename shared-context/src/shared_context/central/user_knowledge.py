from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    attest_scopes,
)
from ..contracts.config import llm_budget_config, load_runtime_config
from ..contracts.paths import ContextPaths
from ..contracts.query import sparse_search_document_terms
from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite_statements,
    open_runtime_sqlite,
    secure_checkpoint_runtime_sqlite,
    sqlite_schema_statements,
)
from ..contracts.text_quality import require_clean_canonical_text
from ..contracts.utils import now_iso, sha256_text
from ..contracts.user_knowledge import (
    CARD_TYPES,
    EVIDENCE_MODES,
    USER_SCOPE_APPLICATION_LIMIT,
    WORK_DOMAINS,
)
from .generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedRouteDecision,
    GeneratedRouteStrategy,
)
from .user_route_permissions import UserDistillationRoutePermissionStore
from ..contracts.llm_transport import is_truthy_env
from .steward_llm import (
    CentralStewardLLMInvalidResponse,
    central_user_knowledge_input_upper_bound,
    central_user_knowledge_json,
)


USER_ROUTE_SCOPE = "user_distillation"
USER_PROPOSAL_SCHEMA = "user_knowledge_change.v2"
USER_DECISIONS = {
    "new",
    "evolve",
    "duplicate",
    "new_sense",
    "conflict",
    "supersede",
    "reclassify",
}
USER_CARD_QUERY_INTENTS = {
    "user_lexicon_entry": "interpret_expression",
    "user_judgment_lens": "understand_judgment",
    "user_method_playbook": "apply_method",
    "user_collaboration_protocol": "collaborate_with",
}
CENTRAL_REPLAY_RESULT_RETENTION_DAYS = 14
CENTRAL_REPLAY_RELATION_KINDS = frozenset(
    {
        "proposal_id",
        "proposal_payload_hash",
        "local_resource_revision",
        "canonical_resource_id",
        "evidence_attestation_ref",
        "evidence_claim_id",
    }
)
FORBIDDEN_PROPOSAL_KEYS = {
    "raw_chat",
    "prompt",
    "response",
    "reasoning",
    "transcript_ref",
    "source_ref_id",
    "source_hmac_digest",
    "source_range",
    "window_id",
    "session_id",
    "absolute_path",
    "locator",
    "source_workspace_ids",
    "tool_count",
    "message_count",
    "efficiency",
    "performance",
    "owner_text",
    "structured_patch_or_owner_text",
}

# User proposals cross the raw-conversation boundary.  Their schema is closed
# at every semantic object boundary so that a renamed or nested raw field can
# never be persisted in pending storage or forwarded to the central steward.
USER_PROPOSAL_FIELDS = frozenset(
    {
        "proposal_id",
        "proposal_payload_hash",
        "route_scope",
        "resource_type",
        "owner_user_id",
        "origin_endpoint_id",
        "local_resource_id",
        "local_revision",
        "local_content_hash",
        "canonical_resource_id",
        "base_canonical_revision",
        "base_canonical_content_hash",
        "proposed_content_body",
        "route_payload",
        "source_fingerprints",
        "governance_run_id",
        "submitted_at",
    }
)
USER_ROUTE_PAYLOAD_FIELDS = frozenset(
    {
        "schema_version",
        "manifest",
        "acl_partition",
        "change_kind",
        "claim_basis",
        "proposed_maintenance_state",
        "owner_action",
        "candidate_match_keys",
        "scope_application_attestations",
        "coverage_digest",
        "evidence_count",
        "evidence_mode",
        "relation_refs",
        "method_component_refs",
    }
)
USER_MANIFEST_FIELDS = frozenset(
    {
        "route_scope",
        "resource_type",
        "title",
        "summary",
        "person_specific_delta",
        "work_domain",
        "candidate_anchor",
        "governed_scope_applications",
        "domain_tags",
        "transferable_application_contexts",
        "origin_examples",
        "problem_types",
        "question_types",
        "future_use_questions",
        "relation_refs",
        "claim_basis",
        "confirmation_state",
        "maintenance_state",
        "lifecycle_status",
        "lifecycle_epoch",
    }
)
USER_SCOPE_APPLICATION_FIELDS = frozenset(
    {"scope_ref", "scope_role", "transfer_basis", "safety_generalization_hash"}
)
USER_SCOPE_ATTESTATION_FIELDS = frozenset(
    {
        "scope_ref",
        "scope_role",
        "transfer_basis",
        "safety_generalization_hash",
        "expected_acl_version",
        "observed_scope_lifecycle_epoch",
        "coverage_digest",
        "evidence_count",
        "evidence_mode",
    }
)
USER_COMPONENT_FIELDS = frozenset(
    {
        "component_ref_id",
        "component_target",
        "step_key",
        "component_slot_key",
        "component_role",
        "component_kind",
        "requiredness",
        "purpose",
        "input_contract",
        "output_contract",
        "quality_contract",
        "substitution_contract",
        "expected_canonical_artifact_record_revision",
        "expected_full_content_digest",
        "content_strategy",
        "binding_generation",
    }
)
USER_PROPOSAL_MAX_BYTES = 256_000
USER_CONTENT_MAX_CHARS = 24_000
USER_CONTENT_MAX_BYTES = 96_000
USER_FIELD_MAX_BYTES = 4_096
USER_CANONICAL_FULL_CANDIDATE_LIMIT = 2
USER_CANONICAL_CANDIDATE_EXCERPT_BYTES = 6_000
USER_CANONICAL_MIN_COMPLETION_TOKENS = 2_000
USER_CANONICAL_MAX_COMPLETION_TOKENS = 32_000
USER_CANONICAL_OUTPUT_ENVELOPE_TOKENS = 1_024
USER_RELATION_TYPES = frozenset(
    {
        "lexicon_explains_lens",
        "lens_guides_method",
        "method_uses_term",
        "method_uses_component",
        "method_variant_of",
        "protocol_clarifies_term",
        "card_supported_by_artifact",
        "card_supersedes_card",
    }
)
SHA256_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")


def central_user_budget_limits(
    paths: ContextPaths | None = None,
) -> dict[str, int | bool]:
    if paths is not None:
        budget = llm_budget_config(load_runtime_config(paths))
        return {
            "budget_enabled": bool(budget["enabled"]),
            "max_calls": int(budget["central_user_daily_calls"]),
            "max_input_tokens": int(budget["central_user_daily_input_tokens"]),
            "max_output_tokens": int(budget["central_user_daily_output_tokens"]),
        }
    return {
        "budget_enabled": True,
        "max_calls": max(
            1,
            int(os.environ.get("SHARED_CONTEXT_CENTRAL_USER_DAILY_CALLS", "32")),
        ),
        "max_input_tokens": max(
            1_000,
            int(
                os.environ.get(
                    "SHARED_CONTEXT_CENTRAL_USER_DAILY_INPUT_TOKENS",
                    "320000",
                )
            ),
        ),
        "max_output_tokens": max(
            1_000,
            int(
                os.environ.get(
                    "SHARED_CONTEXT_CENTRAL_USER_DAILY_OUTPUT_TOKENS",
                    "80000",
                )
            ),
        ),
    }


def user_knowledge_completion_token_limit(
    proposal: Mapping[str, Any],
    current: Mapping[str, Any] | None,
    candidates: list[Mapping[str, Any]],
) -> int:
    """Reserve enough output for one complete merged card without flat 32K billing.

    UTF-8 bytes are a conservative upper bound for visible output tokens.  A
    semantic merge can contain the proposal plus one complete target, but the
    accepted canonical body is still bounded by ``USER_CONTENT_MAX_BYTES``.
    """

    proposal_bytes = len(
        str(proposal.get("proposed_content_body", "")).encode("utf-8")
    )
    complete_target_bytes = max(
        (
            len(str(item.get("content", "")).encode("utf-8"))
            for item in [current, *candidates]
            if item is not None and item.get("content_complete") is True
        ),
        default=0,
    )
    visible_output_upper_bound = min(
        USER_CONTENT_MAX_BYTES,
        proposal_bytes + complete_target_bytes,
    )
    return min(
        USER_CANONICAL_MAX_COMPLETION_TOKENS,
        max(
            USER_CANONICAL_MIN_COMPLETION_TOKENS,
            visible_output_upper_bound
            + USER_CANONICAL_OUTPUT_ENVELOPE_TOKENS,
        ),
    )


def user_analysis_operation_id(
    proposal: Mapping[str, Any],
    payload: Mapping[str, Any],
) -> str:
    """Key replay by both immutable Proposal and exact semantic input."""

    semantic_input_hash = sha256_text(canonical_json(payload))
    return sha256_text(
        f"central-user-proposal:{proposal.get('proposal_id', '')}:"
        f"{proposal.get('proposal_payload_hash', '')}:"
        f"{semantic_input_hash}"
    )


class CentralUserBudgetStateError(RuntimeError):
    pass


class CentralUserQuotaExceeded(RuntimeError):
    pass


class CentralUserReplayInvalidated(CentralUserBudgetStateError):
    pass


class CentralUserReplayCleanupError(OSError):
    pass


class CentralUserBudgetLedger:
    """Owner-day budget aggregated across every endpoint."""

    def __init__(self, paths: ContextPaths | Path) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.root = self.paths.team_root / "runtime" / "user-distillation"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "central-budget.db"
        initialize_runtime_sqlite_statements(
            self.db_path,
            schema_statements=sqlite_schema_statements(
                """
                CREATE TABLE IF NOT EXISTS reservations(
                    reservation_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    budget_day TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    reserved_input_tokens INTEGER NOT NULL,
                    reserved_output_tokens INTEGER NOT NULL,
                    actual_input_tokens INTEGER NOT NULL,
                    actual_output_tokens INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    result_hash TEXT NOT NULL,
                    result_state TEXT NOT NULL,
                    compacted_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reservation_relations(
                    reservation_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    relation_kind TEXT NOT NULL,
                    relation_ref TEXT NOT NULL,
                    PRIMARY KEY(reservation_id, relation_kind, relation_ref)
                );
                CREATE INDEX IF NOT EXISTS reservation_relations_lookup
                    ON reservation_relations(owner_user_id, relation_kind, relation_ref);
                CREATE TABLE IF NOT EXISTS invalidated_replay_relations(
                    owner_user_id TEXT NOT NULL,
                    relation_kind TEXT NOT NULL,
                    relation_ref TEXT NOT NULL,
                    invalidation_reason TEXT NOT NULL,
                    invalidated_at TEXT NOT NULL,
                    PRIMARY KEY(owner_user_id, relation_kind, relation_ref)
                );
                """
            ),
        )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def reserve(
        self,
        *,
        reservation_id: str,
        owner_user_id: str,
        operation: str,
        input_tokens: int,
        output_tokens: int,
        max_calls: int = 32,
        max_input_tokens: int = 320_000,
        max_output_tokens: int = 80_000,
        budget_enabled: bool | None = None,
        replay_relations: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        day = datetime.now(timezone.utc).date().isoformat()
        relations = normalize_replay_relations(replay_relations)
        with self.transaction() as connection:
            self._assert_relations_not_invalidated(
                connection,
                owner_user_id,
                relations,
            )
            existing = connection.execute(
                "SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,)
            ).fetchone()
            if existing:
                if (
                    existing["owner_user_id"] != owner_user_id
                    or existing["operation"] != operation
                    or int(existing["reserved_input_tokens"]) != max(0, int(input_tokens))
                    or int(existing["reserved_output_tokens"]) != max(0, int(output_tokens))
                ):
                    raise CentralUserBudgetStateError("central_budget_reservation_conflict")
                stored_relations = self._reservation_relations(
                    connection,
                    reservation_id,
                )
                if stored_relations != relations:
                    raise CentralUserBudgetStateError(
                        "central_budget_reservation_relations_conflict"
                    )
                return dict(existing)
            usage = connection.execute(
                """
                SELECT COUNT(*) calls,
                       COALESCE(SUM(
                           CASE WHEN state='settled' THEN actual_input_tokens
                                ELSE reserved_input_tokens END
                       ),0) input_tokens,
                       COALESCE(SUM(
                           CASE WHEN state='settled' THEN actual_output_tokens
                                ELSE reserved_output_tokens END
                       ),0) output_tokens
                FROM reservations
                WHERE owner_user_id=? AND budget_day=?
                  AND state IN ('reserved','inflight','settled','unknown')
                """,
                (owner_user_id, day),
            ).fetchone()
            limits_enabled = (
                bool(budget_enabled)
                if budget_enabled is not None
                else bool(
                    llm_budget_config(load_runtime_config(self.paths))["enabled"]
                )
            )
            if limits_enabled and (
                int(usage["calls"]) + 1 > max_calls
                or int(usage["input_tokens"]) + input_tokens > max_input_tokens
                or int(usage["output_tokens"]) + output_tokens > max_output_tokens
            ):
                raise CentralUserQuotaExceeded("central_owner_day_quota_exhausted")
            connection.execute(
                """
                INSERT INTO reservations(
                    reservation_id, owner_user_id, budget_day, operation,
                    reserved_input_tokens, reserved_output_tokens,
                    actual_input_tokens, actual_output_tokens, state,
                    result_json, result_hash, result_state, compacted_at,
                    created_at, updated_at
                ) VALUES(?,?,?,?,?,?,0,0,'reserved','','','none','',?,?)
                """,
                (
                    reservation_id,
                    owner_user_id,
                    day,
                    operation,
                    max(0, input_tokens),
                    max(0, output_tokens),
                    now_iso(),
                    now_iso(),
                ),
            )
            connection.executemany(
                """
                INSERT INTO reservation_relations(
                    reservation_id, owner_user_id, relation_kind, relation_ref
                ) VALUES(?,?,?,?)
                """,
                [
                    (reservation_id, owner_user_id, relation_kind, relation_ref)
                    for relation_kind, relation_ref in relations
                ],
            )
            return dict(
                connection.execute(
                    "SELECT * FROM reservations WHERE reservation_id=?",
                    (reservation_id,),
                ).fetchone()
            )

    def mark_inflight(self, reservation_id: str) -> None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT state FROM reservations WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
            if not row:
                raise KeyError("central_budget_reservation_not_found")
            if row["state"] == "inflight":
                return
            if row["state"] != "reserved":
                raise CentralUserBudgetStateError(
                    "central_budget_reservation_already_closed"
                )
            connection.execute(
                "UPDATE reservations SET state='inflight', updated_at=? WHERE reservation_id=?",
                (now_iso(), reservation_id),
            )

    def settle(
        self,
        reservation_id: str,
        *,
        input_tokens: int,
        output_tokens: int,
        state: str,
        result: Mapping[str, Any] | None = None,
    ) -> None:
        if state not in {"settled", "unknown", "cancelled"}:
            raise ValueError("central_budget_settlement_invalid")
        actual_input = 0 if state == "cancelled" else max(0, int(input_tokens))
        actual_output = 0 if state == "cancelled" else max(0, int(output_tokens))
        result_json = canonical_json(dict(result)) if result is not None else ""
        result_hash = sha256_text(result_json) if result_json else ""
        if state == "settled" and not result_json:
            raise ValueError("central_budget_settled_result_required")
        if state != "settled" and result_json:
            raise ValueError("central_budget_terminal_result_forbidden")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,)
            ).fetchone()
            if not row:
                raise KeyError("central_budget_reservation_not_found")
            if (
                actual_input > int(row["reserved_input_tokens"])
                or actual_output > int(row["reserved_output_tokens"])
            ):
                raise CentralUserBudgetStateError(
                    "central_budget_settlement_exceeds_reservation"
                )
            if row["state"] not in {"reserved", "inflight"}:
                if (
                    row["state"] == state
                    and int(row["actual_input_tokens"]) == actual_input
                    and int(row["actual_output_tokens"]) == actual_output
                    and str(row["result_hash"]) == result_hash
                ):
                    return
                raise CentralUserBudgetStateError(
                    "central_budget_settlement_conflict"
                )
            connection.execute(
                """
                UPDATE reservations SET actual_input_tokens=?, actual_output_tokens=?,
                    state=?, result_json=?, result_hash=?, result_state=?, updated_at=?
                WHERE reservation_id=?
                """,
                (
                    actual_input,
                    actual_output,
                    state,
                    result_json,
                    result_hash,
                    "replayable" if state == "settled" else "none",
                    now_iso(),
                    reservation_id,
                ),
            )

    def compact_settled_result(
        self,
        reservation_id: str,
        *,
        owner_user_id: str,
    ) -> dict[str, Any]:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM reservations WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
            if row is None:
                raise KeyError("central_budget_reservation_not_found")
            if row["owner_user_id"] != owner_user_id:
                raise PermissionError("central_budget_reservation_owner_mismatch")
            if row["state"] != "settled" or not row["result_hash"]:
                raise CentralUserBudgetStateError(
                    "central_budget_settled_result_required"
                )
            if row["result_state"] == "replayable":
                connection.execute(
                    """
                    UPDATE reservations SET result_json='', result_state='compacted',
                        compacted_at=?, updated_at=? WHERE reservation_id=?
                    """,
                    (now_iso(), now_iso(), reservation_id),
                )
            elif row["result_state"] != "compacted":
                raise CentralUserBudgetStateError(
                    "central_budget_result_state_invalid"
                )
        secure_checkpoint_runtime_sqlite(self.db_path)
        return self.get(reservation_id) or {}

    def prune_replay_results(
        self,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        current = now or datetime.now(timezone.utc)
        cutoff = (
            current - timedelta(days=CENTRAL_REPLAY_RESULT_RETENTION_DAYS)
        ).isoformat(timespec="seconds")
        compacted_at = current.isoformat(timespec="seconds")
        with self.transaction() as connection:
            changed = connection.execute(
                """
                UPDATE reservations SET result_json='', result_state='compacted',
                    compacted_at=?, updated_at=?
                WHERE state='settled' AND result_state='replayable' AND created_at<?
                """,
                (compacted_at, compacted_at, cutoff),
            ).rowcount
        if changed:
            secure_checkpoint_runtime_sqlite(self.db_path)
        return {
            "status": "ok",
            "compacted_results": int(changed),
            "retention_days": CENTRAL_REPLAY_RESULT_RETENTION_DAYS,
        }

    def invalidate_replay_relations(
        self,
        *,
        owner_user_id: str,
        replay_relations: Mapping[str, Any],
        reason: str,
    ) -> dict[str, Any]:
        """Fence deleted semantic subjects and securely erase replay results.

        The relation tombstones and reservation state transition share the same
        IMMEDIATE transaction.  A racing reserve is therefore either included
        in this cleanup or observes the tombstone and is rejected before an LLM
        dispatch.  The checkpoint is intentionally retried even for an
        idempotent call so a crash after COMMIT but before WAL truncation can be
        repaired without recreating semantic payload.
        """

        owner = str(owner_user_id).strip()
        if not owner:
            raise ValueError("central_budget_replay_owner_required")
        relations = normalize_replay_relations(replay_relations)
        if not relations:
            raise ValueError("central_budget_replay_relations_required")
        invalidation_reason = str(reason).strip()
        if (
            not invalidation_reason
            or len(invalidation_reason.encode("utf-8")) > 256
            or any(ord(character) < 32 for character in invalidation_reason)
        ):
            raise ValueError("central_budget_replay_invalidation_reason_invalid")
        timestamp = now_iso()
        matched_ids: list[str] = []
        newly_invalidated = 0
        replay_results_compacted = 0
        with self.transaction() as connection:
            connection.execute(
                """
                CREATE TEMP TABLE current_replay_invalidations(
                    relation_kind TEXT NOT NULL,
                    relation_ref TEXT NOT NULL,
                    PRIMARY KEY(relation_kind, relation_ref)
                ) WITHOUT ROWID
                """
            )
            connection.executemany(
                """
                INSERT INTO current_replay_invalidations(
                    relation_kind, relation_ref
                ) VALUES(?,?)
                """,
                relations,
            )
            for relation_kind, relation_ref in relations:
                inserted = connection.execute(
                    """
                    INSERT OR IGNORE INTO invalidated_replay_relations(
                        owner_user_id, relation_kind, relation_ref,
                        invalidation_reason, invalidated_at
                    ) VALUES(?,?,?,?,?)
                    """,
                    (
                        owner,
                        relation_kind,
                        relation_ref,
                        invalidation_reason,
                        timestamp,
                    ),
                ).rowcount
                newly_invalidated += int(inserted)
            rows = connection.execute(
                """
                SELECT DISTINCT reservation.reservation_id
                FROM reservation_relations AS reservation
                JOIN current_replay_invalidations AS invalidation
                  ON invalidation.relation_kind=reservation.relation_kind
                 AND invalidation.relation_ref=reservation.relation_ref
                WHERE reservation.owner_user_id=?
                ORDER BY reservation.reservation_id
                """,
                (owner,),
            ).fetchall()
            matched_ids = [str(row["reservation_id"]) for row in rows]
            for reservation_id in matched_ids:
                reservation = connection.execute(
                    "SELECT * FROM reservations WHERE reservation_id=?",
                    (reservation_id,),
                ).fetchone()
                if reservation is None or reservation["owner_user_id"] != owner:
                    raise CentralUserBudgetStateError(
                        "central_budget_replay_relation_owner_conflict"
                    )
                had_replay_result = bool(reservation["result_json"]) or (
                    reservation["result_state"] == "replayable"
                )
                next_state = str(reservation["state"])
                actual_input = int(reservation["actual_input_tokens"])
                actual_output = int(reservation["actual_output_tokens"])
                if next_state == "reserved":
                    next_state = "cancelled"
                    actual_input = 0
                    actual_output = 0
                elif next_state == "inflight":
                    next_state = "unknown"
                    actual_input = int(reservation["reserved_input_tokens"])
                    actual_output = int(reservation["reserved_output_tokens"])
                next_result_state = (
                    "compacted"
                    if reservation["state"] == "settled"
                    and reservation["result_hash"]
                    else "none"
                )
                compacted_at = (
                    str(reservation["compacted_at"])
                    or (timestamp if had_replay_result else "")
                )
                connection.execute(
                    """
                    UPDATE reservations SET state=?, actual_input_tokens=?,
                        actual_output_tokens=?, result_json='', result_state=?,
                        compacted_at=?, updated_at=? WHERE reservation_id=?
                    """,
                    (
                        next_state,
                        actual_input,
                        actual_output,
                        next_result_state,
                        compacted_at,
                        timestamp,
                        reservation_id,
                    ),
                )
                replay_results_compacted += int(had_replay_result)
        try:
            secure_checkpoint_runtime_sqlite(self.db_path)
        except Exception as exc:
            raise CentralUserReplayCleanupError(
                "central_budget_replay_secure_checkpoint_failed"
            ) from exc
        return {
            "status": "ok",
            "matched_reservations": len(matched_ids),
            "replay_results_compacted": replay_results_compacted,
            "newly_invalidated_relations": newly_invalidated,
        }

    @staticmethod
    def _reservation_relations(
        connection: sqlite3.Connection,
        reservation_id: str,
    ) -> tuple[tuple[str, str], ...]:
        rows = connection.execute(
            """
            SELECT relation_kind, relation_ref FROM reservation_relations
            WHERE reservation_id=? ORDER BY relation_kind, relation_ref
            """,
            (reservation_id,),
        ).fetchall()
        return tuple(
            (str(row["relation_kind"]), str(row["relation_ref"]))
            for row in rows
        )

    @staticmethod
    def _assert_relations_not_invalidated(
        connection: sqlite3.Connection,
        owner_user_id: str,
        relations: tuple[tuple[str, str], ...],
    ) -> None:
        for relation_kind, relation_ref in relations:
            invalidated = connection.execute(
                """
                SELECT 1 FROM invalidated_replay_relations
                WHERE owner_user_id=? AND relation_kind=? AND relation_ref=?
                """,
                (owner_user_id, relation_kind, relation_ref),
            ).fetchone()
            if invalidated is not None:
                raise CentralUserReplayInvalidated(
                    "central_budget_replay_relation_invalidated"
                )

    def get(self, reservation_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM reservations WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
        return dict(row) if row else None

    def _connect(self) -> sqlite3.Connection:
        connection = open_runtime_sqlite(self.db_path)
        connection.isolation_level = None
        return connection


UserStewardCallable = Callable[[dict[str, Any], int], dict[str, Any]]


class UserKnowledgeGeneratedStrategy(GeneratedRouteStrategy):
    route_scope = USER_ROUTE_SCOPE
    supported_resource_types = CARD_TYPES

    def __init__(
        self,
        repository: CentralGeneratedAssetRepository,
        *,
        scope_directory: GovernedScopeDirectory,
        route_permissions: UserDistillationRoutePermissionStore | None = None,
        analyzer: UserStewardCallable | None = None,
        budget: CentralUserBudgetLedger | None = None,
        top_k: int = 8,
    ) -> None:
        self.repository = repository
        self.scope_directory = scope_directory
        self.route_permissions = route_permissions or (
            UserDistillationRoutePermissionStore(repository.paths)
        )
        self.analyzer = analyzer
        self.budget = budget or CentralUserBudgetLedger(repository.paths)
        self.top_k = max(1, min(int(top_k), 20))

    def validate_proposal(
        self,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> None:
        validate_user_proposal_shape(proposal)
        if proposal.get("route_scope") != self.route_scope:
            raise ValueError("user_proposal_route_scope_invalid")
        if proposal.get("owner_user_id") != principal.user_id:
            raise PermissionError("user_proposal_owner_mismatch")
        if proposal.get("origin_endpoint_id") != principal.endpoint_id:
            raise PermissionError("user_proposal_endpoint_mismatch")
        if proposal.get("resource_type") not in CARD_TYPES:
            raise ValueError("user_proposal_card_type_invalid")
        route_payload = dict(proposal.get("route_payload", {}))
        if route_payload.get("schema_version") != USER_PROPOSAL_SCHEMA:
            raise ValueError("user_proposal_schema_invalid")
        manifest = safe_user_manifest(route_payload.get("manifest", {}))
        if manifest.get("work_domain") not in WORK_DOMAINS:
            raise ValueError("user_proposal_work_domain_invalid")
        if manifest.get("confirmation_state", "inferred") != "inferred":
            raise ValueError("user_proposal_cannot_assert_confirmation")
        if not manifest.get("future_use_questions") or not manifest.get("candidate_anchor"):
            raise ValueError("user_proposal_future_use_contract_incomplete")
        if len(str(manifest.get("person_specific_delta", "")).strip()) < 8:
            raise ValueError("user_proposal_person_specific_delta_required")
        expected_intent = USER_CARD_QUERY_INTENTS[str(proposal["resource_type"])]
        if expected_intent not in set(manifest.get("question_types", [])):
            raise ValueError("user_proposal_query_intent_required")
        if route_payload.get("owner_action") not in {"none", "teach", "correct"}:
            raise ValueError("user_proposal_owner_action_invalid")
        if route_payload.get("change_kind") == "supersede" and not (
            route_payload.get("owner_action") == "correct"
            and route_payload.get("claim_basis") in {"owner_correction", "explicit_owner_statement"}
        ):
            raise PermissionError("user_supersede_requires_verified_owner_correction")
        acl_partition = dict(route_payload.get("acl_partition", {}))
        if acl_partition.get("kind") != "project":
            raise PermissionError("user_proposal_team_partition_required")
        coverage_digest = str(route_payload.get("coverage_digest", ""))
        if not SHA256_PATTERN.fullmatch(coverage_digest):
            raise ValueError("user_proposal_coverage_digest_invalid")
        if int(route_payload.get("evidence_count", 0) or 0) < 1:
            raise ValueError("user_proposal_evidence_count_invalid")
        if str(route_payload.get("evidence_mode", "")) not in EVIDENCE_MODES:
            raise ValueError("user_proposal_evidence_mode_invalid")
        assert_no_forbidden_user_fields(proposal)
        attestations = route_payload.get("scope_application_attestations", [])
        if not isinstance(attestations, list):
            raise ValueError("user_scope_attestations_required")
        validate_scope_application_contract(manifest, attestations)
        validate_canonical_scope_expansion(self.repository, proposal, manifest)
        attest_scopes(self.scope_directory, principal, attestations, "propose")
        primary_scope_ref = next(
            str(item.get("scope_ref", ""))
            for item in attestations
            if isinstance(item, Mapping)
            and item.get("scope_role") == "primary"
        )
        primary_scope = self.scope_directory.get_governed_scope(
            primary_scope_ref
        )
        if (
            primary_scope is None
            or primary_scope.scope_type != "owner_team_handbook"
            or primary_scope.subject_id != principal.user_id
            or set(primary_scope.access_principals)
            != {f"team:{principal.team_id}"}
        ):
            raise PermissionError(
                "user_proposal_owner_team_handbook_scope_required"
            )
        if (
            acl_partition.get("scope_ref") != primary_scope.scope_ref
            or int(acl_partition.get("acl_version", 0) or 0)
            != int(primary_scope.acl_version)
            or int(acl_partition.get("lifecycle_epoch", 0) or 0)
            != int(primary_scope.lifecycle_epoch)
        ):
            raise PermissionError(
                "user_proposal_team_partition_scope_mismatch"
            )
        components = route_payload.get("method_component_refs", [])
        validate_canonical_component_refs(components)

    def partition_key(
        self,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> str:
        route_payload = dict(proposal.get("route_payload", {}))
        manifest = dict(route_payload.get("manifest", {}))
        return sha256_text(
            canonical_json(
                {
                    "owner_user_id": principal.user_id,
                    "card_type": proposal.get("resource_type", ""),
                    "work_domain": manifest.get("work_domain", ""),
                    "scope_refs": sorted(
                        str(item.get("scope_ref", ""))
                        for item in route_payload.get("scope_application_attestations", [])
                        if isinstance(item, dict)
                    ),
                }
            )
        )

    def candidate_ids(
        self,
        repository: CentralGeneratedAssetRepository,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> list[str]:
        route_payload = dict(proposal.get("route_payload", {}))
        desired_manifest = dict(route_payload.get("manifest", {}))
        anchor = normalize_anchor(str(desired_manifest.get("candidate_anchor", "")))
        domain = str(desired_manifest.get("work_domain", ""))
        requested_id = str(proposal.get("canonical_resource_id", ""))
        desired_terms = reuse_terms(desired_manifest)
        scored: list[tuple[int, str]] = []
        for candidate in repository.candidate_manifests(principal, proposal):
            if candidate.get("owner_user_id") != principal.user_id:
                continue
            candidate_id = str(candidate.get("canonical_resource_id", ""))
            candidate_anchor = normalize_anchor(str(candidate.get("candidate_anchor", "")))
            score = 100 if candidate_id == requested_id and requested_id else 0
            if anchor and candidate_anchor == anchor:
                score += 50
            elif anchor and candidate_anchor and (anchor in candidate_anchor or candidate_anchor in anchor):
                score += 20
            same_domain = bool(domain and candidate.get("work_domain") == domain)
            if desired_terms:
                terms = reuse_terms(candidate)
                common = len(terms & desired_terms)
                if common >= 3:
                    score += round(32 * common / len(terms | desired_terms))
            if set(candidate.get("problem_types", [])) & set(desired_manifest.get("problem_types", [])):
                score += 5
            if set(candidate.get("transferable_application_contexts", [])) & set(
                desired_manifest.get("transferable_application_contexts", [])
            ):
                score += 8
            if set(candidate.get("future_use_questions", [])) & set(
                desired_manifest.get("future_use_questions", [])
            ):
                score += 8
            if score:
                scored.append((score + (10 if same_domain else 0), candidate_id))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [item[1] for item in scored[: self.top_k]]

    def _refresh_candidate_snapshots(
        self,
        proposal: Mapping[str, Any],
        current: Mapping[str, Any] | None,
        candidates: list[Mapping[str, Any]],
        principal: AuthenticatedPrincipal,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        allowed = {
            str(item.get("canonical_resource_id", "")): dict(item)
            for item in self.repository.candidate_manifests(principal, proposal)
            if item.get("canonical_resource_id")
        }

        def refresh(item: Mapping[str, Any]) -> dict[str, Any]:
            resource_id = str(item.get("canonical_resource_id", ""))
            if not resource_id or resource_id not in allowed:
                raise PermissionError("user_central_candidate_partition_mismatch")
            return dict(allowed[resource_id])

        refreshed_current = refresh(current) if current is not None else None
        refreshed_candidates: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in candidates:
            refreshed = refresh(item)
            resource_id = str(refreshed["canonical_resource_id"])
            if resource_id in seen:
                continue
            seen.add(resource_id)
            refreshed_candidates.append(refreshed)
        return refreshed_current, refreshed_candidates

    def _hydrate_steward_candidate(
        self,
        principal: AuthenticatedPrincipal,
        manifest: Mapping[str, Any],
        *,
        content_complete: bool,
    ) -> dict[str, Any]:
        resource_id = str(manifest.get("canonical_resource_id", ""))
        ref, scope_ref, grant_id = self._candidate_head(manifest)
        revision = int(ref.get("canonical_revision", 0) or 0)
        content_hash = str(ref.get("canonical_content_hash", ""))
        if (
            not resource_id
            or revision < 1
            or not SHA256_PATTERN.fullmatch(content_hash)
        ):
            raise ValueError("user_central_candidate_head_invalid")
        read = self.repository.read(
            principal,
            resource_id,
            exact_revision=revision,
            operation="full_text",
            scope_ref=scope_ref,
            grant_id=grant_id,
        )
        if str(read.get("content_hash", "")) != content_hash:
            raise ValueError("user_central_candidate_head_hash_mismatch")
        content = str(read.get("content", ""))
        hydrated = compact_candidate(manifest)
        hydrated.update(
            {
                "canonical_revision": revision,
                "canonical_content_hash": content_hash,
                "content": (
                    content
                    if content_complete
                    else utf8_prefix(
                        content,
                        USER_CANONICAL_CANDIDATE_EXCERPT_BYTES,
                    )
                ),
                "content_complete": content_complete,
            }
        )
        return hydrated

    @staticmethod
    def _candidate_head(
        candidate: Mapping[str, Any],
    ) -> tuple[dict[str, Any], str, str]:
        """Resolve the sole current Route 3 publication for stewardship."""

        partition = dict(candidate.get("acl_partition", {}))
        scope_ref = str(partition.get("scope_ref", ""))
        if partition.get("kind") != "project" or not scope_ref:
            return {}, "", ""
        heads = dict(candidate.get("heads", {}))
        if (
            heads.get("latest_owner") is not None
            or heads.get("latest_owner_confirmed") is not None
        ):
            return {}, "", ""
        shared_heads = dict(heads.get("latest_shared") or {})
        matches: list[tuple[str, dict[str, Any]]] = []
        for grant_id, raw in sorted(shared_heads.items()):
            if (
                not isinstance(raw, Mapping)
                or raw.get("state") != "active"
                or str(raw.get("grant_id", "")) != str(grant_id)
                or str(raw.get("scope_ref", "")) != scope_ref
                or int(raw.get("acl_version", 0) or 0)
                != int(partition.get("acl_version", 0) or 0)
                or int(raw.get("scope_lifecycle_epoch", 0) or 0)
                != int(partition.get("lifecycle_epoch", 0) or 0)
            ):
                continue
            matches.append((str(grant_id), dict(raw)))
        if len(matches) != 1:
            return {}, "", ""
        grant_id, ref = matches[0]
        return ref, scope_ref, grant_id

    def _hydrate_steward_candidates(
        self,
        current: Mapping[str, Any] | None,
        candidates: list[Mapping[str, Any]],
        principal: AuthenticatedPrincipal,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        hydrated_by_id: dict[str, dict[str, Any]] = {}
        full_count = 0
        hydrated_current: dict[str, Any] | None = None
        if current is not None:
            hydrated_current = self._hydrate_steward_candidate(
                principal,
                current,
                content_complete=True,
            )
            hydrated_by_id[str(current["canonical_resource_id"])] = hydrated_current
            full_count = 1

        hydrated_candidates: list[dict[str, Any]] = []
        for candidate in candidates:
            resource_id = str(candidate["canonical_resource_id"])
            hydrated = hydrated_by_id.get(resource_id)
            if hydrated is None:
                complete = full_count < USER_CANONICAL_FULL_CANDIDATE_LIMIT
                hydrated = self._hydrate_steward_candidate(
                    principal,
                    candidate,
                    content_complete=complete,
                )
                hydrated_by_id[resource_id] = hydrated
                if complete:
                    full_count += 1
            hydrated_candidates.append(hydrated)
        return hydrated_current, hydrated_candidates

    def decide(
        self,
        proposal: Mapping[str, Any],
        current: Mapping[str, Any] | None,
        candidates: list[Mapping[str, Any]],
        principal: AuthenticatedPrincipal,
    ) -> GeneratedRouteDecision:
        current, candidates = self._refresh_candidate_snapshots(
            proposal,
            current,
            candidates,
            principal,
        )
        route_payload = dict(proposal.get("route_payload", {}))
        manifest = dict(route_payload.get("manifest", {}))
        proposed_hash = str(proposal.get("local_content_hash", ""))
        if current:
            current_ref, _, _ = self._candidate_head(current)
            if current_ref.get("canonical_content_hash") == proposed_hash:
                return self._same_content_decision(
                    proposal,
                    current,
                    engine_action="noop",
                )
        for candidate in candidates:
            ref, _, _ = self._candidate_head(candidate)
            if ref.get("canonical_content_hash") == proposed_hash:
                return self._same_content_decision(
                    proposal,
                    candidate,
                    engine_action="bind_existing",
                )
        if not current and len(candidates) == 1:
            candidate = candidates[0]
            if (
                normalize_anchor(str(candidate.get("candidate_anchor", "")))
                == normalize_anchor(str(manifest.get("candidate_anchor", "")))
                and candidate.get("work_domain") == manifest.get("work_domain")
            ):
                current = candidate

        if (
            current is None
            and not candidates
            and self.analyzer is None
            and is_truthy_env(
                "SHARED_CONTEXT_CENTRAL_USER_ZERO_CANDIDATE_FAST_PATH",
                default=False,
            )
        ):
            proposed_body = str(proposal.get("proposed_content_body", "")).strip()
            title = str(manifest.get("title", "")).strip()
            summary = str(manifest.get("summary", "")).strip()
            delta = str(manifest.get("person_specific_delta", "")).strip()
            questions = [
                str(item).strip()
                for item in manifest.get("future_use_questions", [])
                if str(item).strip()
            ]
            contexts = [
                str(item).strip()
                for item in manifest.get("transferable_application_contexts", [])
                if str(item).strip()
            ]
            if (
                proposed_body
                and title
                and summary
                and len(delta) >= 8
                and questions
                and contexts
            ):
                fast_projection = {
                    "title": title[:160],
                    "summary": summary[:600],
                    "person_specific_delta": delta[:600],
                    "domain_tags": list(
                        dict.fromkeys(
                            str(item) for item in manifest.get("domain_tags", []) if str(item).strip()
                        )
                    )[:20],
                    "transferable_application_contexts": list(
                        dict.fromkeys(contexts)
                    )[:12],
                    "origin_examples": list(
                        dict.fromkeys(
                            str(item) for item in manifest.get("origin_examples", []) if str(item).strip()
                        )
                    )[:12],
                    "problem_types": list(
                        dict.fromkeys(
                            str(item) for item in manifest.get("problem_types", []) if str(item).strip()
                        )
                    )[:20],
                    "question_types": list(
                        dict.fromkeys(
                            str(item) for item in manifest.get("question_types", []) if str(item).strip()
                        )
                    )[:20],
                    "future_use_questions": list(dict.fromkeys(questions))[:10],
                }
                return self._decision(
                    "new",
                    proposal,
                    None,
                    content=str(proposal.get("proposed_content_body", "")),
                    reason="zero_candidate_fast_path_first_canonical_card",
                    canonical_projection=fast_projection,
                )

        hydrated_current, hydrated_candidates = self._hydrate_steward_candidates(
            current,
            candidates,
            principal,
        )
        response = self._analyze(
            proposal,
            hydrated_current,
            hydrated_candidates,
            principal,
        )
        code = str(response.get("decision", ""))
        candidate_by_id = {
            str(item.get("canonical_resource_id", "")): item
            for item in candidates
        }
        if current:
            candidate_by_id[str(current.get("canonical_resource_id", ""))] = current
        selected_id = str(response.get("candidate_canonical_resource_id", ""))
        if code == "supersede" and not (
            route_payload.get("owner_action") == "correct"
            and route_payload.get("change_kind") == "supersede"
        ):
            raise PermissionError("user_central_supersede_not_owner_explicit")
        projection = dict(response.get("canonical_projection", {}))
        content = str(response.get("canonical_content", ""))
        if code not in {"duplicate", "reclassify"} and not content:
            content = str(proposal.get("proposed_content_body", ""))
        reason = str(response.get("reason", ""))
        if code == "reclassify":
            return self._decision(
                "reclassify",
                proposal,
                None,
                engine_action="no_commit",
                reason=reason,
                canonical_projection=projection,
            )
        if code == "new":
            return self._decision(
                "new",
                proposal,
                None,
                content=content,
                reason=reason,
                canonical_projection=projection,
            )
        if code == "duplicate":
            return self._decision(
                "duplicate",
                proposal,
                candidate_by_id[selected_id],
                engine_action="bind_existing",
                reason=reason,
                canonical_projection=projection,
            )
        if code == "conflict":
            return self._decision(
                "conflict",
                proposal,
                candidate_by_id[selected_id],
                content=content,
                stale_base_action="review",
                reason=reason,
                canonical_projection=projection,
            )
        if code == "new_sense":
            return self._decision(
                "new_sense",
                proposal,
                None,
                content=content,
                reason=reason,
                canonical_projection=projection,
            )
        return self._decision(
            code,
            proposal,
            candidate_by_id[selected_id],
            content=content,
            stale_base_action="rebase" if code in {"evolve", "supersede"} else "conflict",
            reason=reason,
            canonical_projection=projection,
        )

    def _same_content_decision(
        self,
        proposal: Mapping[str, Any],
        candidate: Mapping[str, Any],
        *,
        engine_action: str,
    ) -> GeneratedRouteDecision:
        duplicate = self._decision(
            "duplicate",
            proposal,
            candidate,
            engine_action=engine_action,
        )
        # Evidence and scope-attestation updates are binding/catalog metadata:
        # they must be merged into the current manifest, but must not create a
        # new immutable card revision when the canonical body is unchanged.
        # Other normalized fields (including method components) are revision
        # material and therefore deliberately promote this same-body proposal
        # to an explicit metadata-only revision.
        if normalized_user_revision_material(candidate) == (
            normalized_user_revision_material(duplicate.manifest)
        ):
            return duplicate
        return self._decision(
            "evolve",
            proposal,
            candidate,
            content=str(proposal.get("proposed_content_body", "")),
            stale_base_action="rebase",
            reason="same_content_canonical_metadata_changed",
        )

    def finalize_commit(
        self,
        proposal: Mapping[str, Any],
        receipt: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> None:
        del receipt
        proposal_id = str(proposal.get("proposal_id", ""))
        proposal_payload_hash = str(proposal.get("proposal_payload_hash", ""))
        if not proposal_id or not proposal_payload_hash:
            raise ValueError("central_budget_terminal_proposal_identity_required")
        self.budget.invalidate_replay_relations(
            owner_user_id=principal.user_id,
            replay_relations={
                "proposal_id": [proposal_id],
                "proposal_payload_hash": [proposal_payload_hash],
            },
            reason="proposal_terminal",
        )

    def _analysis_payload(
        self,
        proposal: Mapping[str, Any],
        current: Mapping[str, Any] | None,
        candidates: list[Mapping[str, Any]],
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        compact_candidates = [
            compact_candidate(item)
            for item in candidates[: self.top_k]
        ]
        return {
            "task": "user_knowledge_canonical_maintenance",
            "allowed_decisions": sorted(USER_DECISIONS),
            "proposal": safe_steward_proposal(proposal),
            "current": compact_candidate(current) if current else None,
            "candidates": compact_candidates,
            "rules": {
                "same_owner_only": principal.user_id,
                "reuse_review_required": True,
                "candidate_ids_must_come_from_input": True,
                "cannot_confirm_or_share": True,
                "cannot_expand_scope": True,
                "cannot_read_component_content": True,
            },
            "limits": {
                "candidate_count": len(compact_candidates),
                "full_candidate_count": sum(
                    1
                    for item in compact_candidates
                    if item.get("content_complete")
                ),
                "canonical_content_max_chars": USER_CONTENT_MAX_CHARS,
                "canonical_content_max_bytes": USER_CONTENT_MAX_BYTES,
            },
        }

    def _validate_analysis_result(
        self,
        result: Any,
        current: Mapping[str, Any] | None,
        candidates: list[Mapping[str, Any]],
    ) -> dict[str, Any]:
        if not isinstance(result, dict):
            raise ValueError("user_central_json_object_required")
        required = {
            "decision",
            "route_classification",
            "candidate_canonical_resource_id",
            "canonical_content",
            "canonical_projection",
            "reason",
        }
        if set(result) != required:
            unknown = sorted(set(result) - required)
            missing = sorted(required - set(result))
            detail = unknown[0] if unknown else missing[0]
            raise ValueError(f"user_central_decision_fields_invalid:{detail}")
        if not all(
            isinstance(result[field], str)
            for field in required - {"canonical_projection"}
        ) or not isinstance(result["canonical_projection"], Mapping):
            raise ValueError("user_central_decision_string_fields_required")
        try:
            require_clean_canonical_text(
                result,
                error_prefix="user_central_invalid_text_quality",
            )
        except ValueError as exc:
            raise CentralStewardLLMInvalidResponse(str(exc)) from exc

        code = result["decision"]
        if code not in USER_DECISIONS:
            raise ValueError("user_central_decision_invalid")
        route_classification = result["route_classification"]
        if route_classification not in {
            "person_knowledge",
            "project_or_route_knowledge",
            "generic_knowledge",
        }:
            raise ValueError("user_central_route_classification_invalid")
        if code == "reclassify":
            if route_classification == "person_knowledge":
                raise ValueError("user_central_reclassify_person_forbidden")
        elif route_classification != "person_knowledge":
            raise ValueError("user_central_person_decision_required")
        selected_id = result["candidate_canonical_resource_id"]
        available = {
            str(item.get("canonical_resource_id", "")): item
            for item in [current, *candidates]
            if item is not None and item.get("canonical_resource_id")
        }
        if code in {"new", "new_sense", "reclassify"}:
            selected_id = ""
        elif not selected_id or selected_id not in available:
            raise ValueError("user_central_candidate_outside_top_k")

        content = result["canonical_content"]
        if code in {"duplicate", "reclassify"} and content:
            raise ValueError("user_central_duplicate_content_forbidden")
        if code in {"new", "new_sense", "evolve", "supersede"} and not content:
            raise ValueError("user_central_complete_content_required")
        if (
            len(content) > USER_CONTENT_MAX_CHARS
            or len(content.encode("utf-8")) > USER_CONTENT_MAX_BYTES
        ):
            raise ValueError("user_central_content_limit_exceeded")
        if code in {"evolve", "supersede"} and not bool(
            available[selected_id].get("content_complete")
        ):
            raise ValueError("user_central_merge_target_content_incomplete")

        projection = dict(result["canonical_projection"])
        projection_fields = {
            "title",
            "summary",
            "person_specific_delta",
            "domain_tags",
            "transferable_application_contexts",
            "origin_examples",
            "problem_types",
            "question_types",
            "future_use_questions",
        }
        if set(projection) != projection_fields:
            raise ValueError("user_central_projection_fields_invalid")
        for field in ("title", "summary", "person_specific_delta"):
            if not isinstance(projection[field], str):
                raise ValueError("user_central_projection_scalar_invalid")
        for field in projection_fields - {
            "title",
            "summary",
            "person_specific_delta",
        }:
            if not isinstance(projection[field], list) or any(
                not isinstance(item, str) for item in projection[field]
            ):
                raise ValueError("user_central_projection_array_invalid")
        if code != "reclassify" and (
            not projection["title"].strip()
            or not projection["summary"].strip()
            or len(projection["person_specific_delta"].strip()) < 8
            or not any(question.strip() for question in projection["future_use_questions"])
        ):
            raise CentralStewardLLMInvalidResponse("user_central_person_projection_incomplete")
        projection = {
            "title": projection["title"].strip()[:160],
            "summary": projection["summary"].strip()[:600],
            "person_specific_delta": projection[
                "person_specific_delta"
            ].strip()[:600],
            "domain_tags": list(dict.fromkeys(projection["domain_tags"]))[:20],
            "transferable_application_contexts": list(
                dict.fromkeys(projection["transferable_application_contexts"])
            )[:12],
            "origin_examples": list(
                dict.fromkeys(projection["origin_examples"])
            )[:12],
            "problem_types": list(dict.fromkeys(projection["problem_types"]))[:20],
            "question_types": list(dict.fromkeys(projection["question_types"]))[:20],
            "future_use_questions": list(
                dict.fromkeys(projection["future_use_questions"])
            )[:10],
        }

        reason = result["reason"].strip()
        if not reason:
            raise ValueError("user_central_reason_required")
        if len(reason.encode("utf-8")) > USER_FIELD_MAX_BYTES:
            raise ValueError("user_central_reason_limit_exceeded")
        return {
            "decision": code,
            "route_classification": route_classification,
            "candidate_canonical_resource_id": selected_id,
            "canonical_content": content,
            "canonical_projection": projection,
            "reason": reason,
        }

    def _analyze(
        self,
        proposal: Mapping[str, Any],
        current: Mapping[str, Any] | None,
        candidates: list[Mapping[str, Any]],
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        payload = self._analysis_payload(
            proposal,
            current,
            candidates,
            principal,
        )
        operation_id = user_analysis_operation_id(proposal, payload)
        input_tokens = central_user_knowledge_input_upper_bound(payload)
        output_tokens = user_knowledge_completion_token_limit(
            proposal,
            current,
            candidates,
        )
        limits = central_user_budget_limits(self.budget.paths)
        replay_relations = user_budget_replay_relations(
            proposal,
            current,
            candidates,
        )
        attempt = 0
        while True:
            reservation_id = sha256_text(
                f"{operation_id}:attempt:{attempt}"
            )
            existing = self.budget.get(reservation_id)
            if existing is None:
                self.budget.reserve(
                    reservation_id=reservation_id,
                    owner_user_id=principal.user_id,
                    operation="canonical_maintenance",
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    replay_relations=replay_relations,
                    **limits,
                )
                break
            if (
                existing["owner_user_id"] != principal.user_id
                or existing["operation"] != "canonical_maintenance"
                or int(existing["reserved_input_tokens"]) != input_tokens
                or int(existing["reserved_output_tokens"]) != output_tokens
            ):
                raise CentralUserBudgetStateError(
                    "central_budget_reservation_conflict"
                )
            if existing["state"] == "settled":
                if existing.get("result_state") == "compacted":
                    attempt += 1
                    continue
                if existing.get("result_state") != "replayable":
                    raise CentralUserBudgetStateError("central_budget_result_state_invalid")
                result = json.loads(str(existing["result_json"]) or "{}")
                if not isinstance(result, dict) or not result:
                    raise CentralUserBudgetStateError(
                        "central_budget_settled_result_missing"
                    )
                return self._validate_analysis_result(
                    result,
                    current,
                    candidates,
                )
            if existing["state"] == "reserved":
                self.budget.settle(
                    reservation_id,
                    input_tokens=0,
                    output_tokens=0,
                    state="cancelled",
                )
            elif existing["state"] == "inflight":
                self.budget.settle(
                    reservation_id,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    state="unknown",
                )
            attempt += 1
        reservation = self.budget.get(reservation_id)
        if reservation is None or reservation["state"] != "reserved":
            raise CentralUserBudgetStateError(
                "central_budget_reservation_not_dispatchable"
            )
        completion_limit = int(reservation["reserved_output_tokens"])
        if completion_limit <= 0:
            raise CentralUserBudgetStateError(
                "central_budget_output_reservation_required"
            )
        try:
            self.budget.mark_inflight(reservation_id)
            result = (
                self.analyzer(payload, completion_limit)
                if self.analyzer
                else central_user_knowledge_json(
                    payload,
                    max_completion_tokens=completion_limit,
                )
            )
            result = self._validate_analysis_result(
                result,
                current,
                candidates,
            )
            self.budget.settle(
                reservation_id,
                input_tokens=input_tokens,
                output_tokens=completion_limit,
                state="settled",
                result=result,
            )
            return result
        except Exception:
            current_budget = self.budget.get(reservation_id)
            if current_budget and current_budget["state"] == "inflight":
                self.budget.settle(
                    reservation_id,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    state="unknown",
                )
            elif current_budget and current_budget["state"] == "reserved":
                self.budget.settle(
                    reservation_id,
                    input_tokens=0,
                    output_tokens=0,
                    state="cancelled",
                )
            raise

    def _decision(
        self,
        code: str,
        proposal: Mapping[str, Any],
        candidate: Mapping[str, Any] | None,
        *,
        engine_action: str = "create_revision",
        content: str = "",
        stale_base_action: str = "conflict",
        reason: str = "",
        canonical_projection: Mapping[str, Any] | None = None,
    ) -> GeneratedRouteDecision:
        route_payload = dict(proposal.get("route_payload", {}))
        manifest = safe_user_manifest(route_payload.get("manifest", {}))
        if canonical_projection:
            projection = dict(canonical_projection)
            for field in (
                "title",
                "summary",
                "person_specific_delta",
                "domain_tags",
                "transferable_application_contexts",
                "origin_examples",
                "problem_types",
                "question_types",
                "future_use_questions",
            ):
                if field in projection:
                    manifest[field] = json.loads(
                        json.dumps(projection[field], ensure_ascii=False)
                    )
        candidate_id = str((candidate or {}).get("canonical_resource_id", ""))
        target_bearing = code in {"duplicate", "evolve", "supersede"}
        observed_target_revision = 0
        observed_target_content_hash = ""
        if target_bearing:
            if not candidate_id:
                raise ValueError("user_central_target_candidate_required")
            observed_ref, _, _ = self._candidate_head(candidate or {})
            observed_target_revision = int(
                observed_ref.get("canonical_revision", 0) or 0
            )
            observed_target_content_hash = str(
                observed_ref.get("canonical_content_hash", "")
            )
            if (
                observed_target_revision < 1
                or not SHA256_PATTERN.fullmatch(observed_target_content_hash)
            ):
                raise ValueError("user_central_target_candidate_head_invalid")
        existing_attestations = [
            dict(item)
            for item in (candidate or {}).get("evidence_attestations", [])
            if isinstance(item, dict)
        ]
        coverage_digest = str(route_payload.get("coverage_digest", ""))
        attestation_ref = sha256_text(
            f"user-evidence-attestation.v1:{proposal.get('owner_user_id', '')}:"
            f"{proposal.get('origin_endpoint_id', '')}:{coverage_digest}"
        )
        existing_attestations = [
            item for item in existing_attestations if item.get("attestation_ref") != attestation_ref
        ]
        existing_attestations.append(
            {
                "attestation_ref": attestation_ref,
                "endpoint_subject_hash": sha256_text(
                    f"{proposal.get('owner_user_id', '')}:{proposal.get('origin_endpoint_id', '')}"
                ),
                "coverage_digest": coverage_digest,
                "evidence_count": int(route_payload.get("evidence_count", 0) or 0),
                "evidence_mode": str(route_payload.get("evidence_mode", "")),
                "state": "active",
            }
        )
        manifest["scope_application_attestations"] = [
            json.loads(json.dumps(item, ensure_ascii=False))
            for item in route_payload.get("scope_application_attestations", [])
        ]
        manifest.update(
            {
                "confirmation_state": "inferred",
                "candidate_anchor": manifest.get("candidate_anchor", ""),
                "work_domain": manifest.get("work_domain", ""),
                "problem_types": list(manifest.get("problem_types", []))[:20],
                "question_types": list(manifest.get("question_types", []))[:20],
                "future_use_questions": list(manifest.get("future_use_questions", []))[:10],
                "maintenance_state": manifest.get("maintenance_state", "clean"),
                "relation_refs": list(route_payload.get("relation_refs", []))[:20],
                "method_component_refs": list(route_payload.get("method_component_refs", []))[:20],
                "evidence_attestations": existing_attestations[-100:],
            }
        )
        search_projection = {
            "owner_user_id": proposal.get("owner_user_id", ""),
            "resource_type": proposal.get("resource_type", ""),
            "title": manifest.get("title", ""),
            "summary": manifest.get("summary", ""),
            "work_domain": manifest.get("work_domain", ""),
            "candidate_anchor": manifest.get("candidate_anchor", ""),
            "person_specific_delta": manifest.get(
                "person_specific_delta", ""
            ),
            "transferable_application_contexts": manifest.get(
                "transferable_application_contexts", []
            ),
            "origin_examples": manifest.get("origin_examples", []),
            "problem_types": manifest.get("problem_types", []),
            "question_types": manifest.get("question_types", []),
            "future_use_questions": manifest.get(
                "future_use_questions", []
            ),
            "confirmation_state": "inferred",
            "maintenance_state": manifest.get("maintenance_state", "clean"),
        }
        try:
            require_clean_canonical_text(
                {
                    "canonical_content": content
                    or str(proposal.get("proposed_content_body", "")),
                    "canonical_manifest": manifest,
                    "search_projection": search_projection,
                    "reason": reason,
                },
                error_prefix="user_central_commit_text_quality_invalid",
            )
        except ValueError as exc:
            raise CentralStewardLLMInvalidResponse(str(exc)) from exc
        return GeneratedRouteDecision(
            route_decision_code=code,
            engine_action=engine_action,
            canonical_resource_id=candidate_id,
            content=content or str(proposal.get("proposed_content_body", "")),
            manifest=manifest,
            search_projection=search_projection,
            head_name="latest_shared",
            stale_base_action=stale_base_action,
            reason=reason,
            actual_candidate_id=candidate_id if target_bearing else "",
            observed_target_revision=observed_target_revision,
            observed_target_content_hash=observed_target_content_hash,
        )


def normalized_user_revision_metadata(
    manifest: Mapping[str, Any],
) -> dict[str, Any]:
    """Canonical User metadata whose change requires an immutable revision.

    Transport bindings, generated heads, confirmation access state, timestamps,
    and catalog fields are intentionally excluded.  The remaining fields are
    the semantic/evidence contract materialized into an exact User revision.
    """

    scalar_defaults = {
        "title": "",
        "summary": "",
        "person_specific_delta": "",
        "work_domain": "",
        "candidate_anchor": "",
        "claim_basis": "observed_pattern",
        "maintenance_state": "clean",
        "lifecycle_status": "active",
    }
    result: dict[str, Any] = {
        field: str(manifest.get(field, default) or default)
        for field, default in scalar_defaults.items()
    }
    for field in (
        "domain_tags",
        "transferable_application_contexts",
        "origin_examples",
        "problem_types",
        "question_types",
        "future_use_questions",
    ):
        raw = manifest.get(field, [])
        values = raw if isinstance(raw, list) else []
        result[field] = sorted(
            {
                str(item)
                for item in values
                if str(item)
            }
        )
    for field in (
        "governed_scope_applications",
        "scope_application_attestations",
        "relation_refs",
        "method_component_refs",
        "evidence_attestations",
    ):
        raw = manifest.get(field, [])
        items = raw if isinstance(raw, list) else []
        values = [
            json.loads(canonical_json(item))
            for item in items
            if isinstance(item, Mapping)
        ]
        result[field] = sorted(values, key=canonical_json)
    return result


def normalized_user_revision_material(
    manifest: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the immutable semantic part of a User revision.

    ``evidence_attestations`` and ``scope_application_attestations`` describe
    the observations and current publication fence supporting a card.  They
    are intentionally refreshed on the existing exact revision for a
    same-body duplicate.  Structured method components and the remaining
    manifest fields are part of the card's exact meaning and must advance the
    revision when they change.
    """

    result = normalized_user_revision_metadata(manifest)
    result.pop("evidence_attestations", None)
    result.pop("scope_application_attestations", None)
    return result


def safe_steward_proposal(proposal: Mapping[str, Any]) -> dict[str, Any]:
    route_payload = dict(proposal.get("route_payload", {}))
    return {
        "proposal_id": proposal.get("proposal_id", ""),
        "resource_type": proposal.get("resource_type", ""),
        "proposed_content_body": str(proposal.get("proposed_content_body", "")),
        "base_canonical_revision": int(proposal.get("base_canonical_revision", 0) or 0),
        "base_canonical_content_hash": proposal.get("base_canonical_content_hash", ""),
        "manifest": safe_user_manifest(route_payload.get("manifest", {})),
        "evidence_count": int(route_payload.get("evidence_count", 0)),
        "candidate_match_keys": safe_candidate_match_keys(
            route_payload.get("candidate_match_keys", {})
        ),
        "change_kind": route_payload.get("change_kind", ""),
        "owner_action": route_payload.get("owner_action", "none"),
        "method_component_refs": list(route_payload.get("method_component_refs", []))[:20],
    }


def user_budget_replay_relations(
    proposal: Mapping[str, Any],
    current: Mapping[str, Any] | None,
    candidates: list[Mapping[str, Any]],
) -> dict[str, list[str]]:
    route_payload = dict(proposal.get("route_payload", {}))
    canonical_ids = {
        str(proposal.get("canonical_resource_id", "")),
        str((current or {}).get("canonical_resource_id", "")),
        *(
            str(candidate.get("canonical_resource_id", ""))
            for candidate in candidates
        ),
    }
    coverage_digest = str(route_payload.get("coverage_digest", ""))
    owner_user_id = str(proposal.get("owner_user_id", ""))
    origin_endpoint_id = str(proposal.get("origin_endpoint_id", ""))
    evidence_attestation_ref = (
        sha256_text(
            f"user-evidence-attestation.v1:{owner_user_id}:"
            f"{origin_endpoint_id}:{coverage_digest}"
        )
        if owner_user_id and origin_endpoint_id and coverage_digest
        else ""
    )
    local_revision_ref = local_resource_revision_ref(
        str(proposal.get("local_resource_id", "")),
        int(proposal.get("local_revision", 0) or 0),
        str(proposal.get("local_content_hash", "")),
    )
    return {
        "proposal_id": [str(proposal.get("proposal_id", ""))],
        "proposal_payload_hash": [
            str(proposal.get("proposal_payload_hash", ""))
        ],
        "local_resource_revision": [local_revision_ref],
        "canonical_resource_id": sorted(item for item in canonical_ids if item),
        "evidence_attestation_ref": [evidence_attestation_ref],
    }


def local_resource_revision_ref(
    local_resource_id: str,
    local_revision: int,
    local_content_hash: str,
) -> str:
    if not local_resource_id or int(local_revision) < 1 or not local_content_hash:
        return ""
    return sha256_text(
        "user-local-resource-revision.v1:"
        f"{local_resource_id}:{int(local_revision)}:{local_content_hash}"
    )


def reuse_terms(manifest: Mapping[str, Any]) -> set[str]:
    return set(sparse_search_document_terms(
        [
            manifest.get("person_specific_delta", ""),
            *manifest.get("problem_types", [])[:4],
            *manifest.get("future_use_questions", [])[:3],
        ],
        max_terms=64,
        max_terms_per_field=24,
    ))


def compact_candidate(value: Mapping[str, Any] | None) -> dict[str, Any]:
    if not value:
        return {}
    compact = {
        "canonical_resource_id": value.get("canonical_resource_id", ""),
        "resource_type": value.get("resource_type", ""),
        "title": value.get("title", ""),
        "summary": value.get("summary", ""),
        "work_domain": value.get("work_domain", ""),
        "candidate_anchor": value.get("candidate_anchor", ""),
        "problem_types": list(value.get("problem_types", []))[:20],
        "transferable_application_contexts": list(
            value.get("transferable_application_contexts", [])
        )[:12],
        "origin_examples": list(value.get("origin_examples", []))[:12],
        "person_specific_delta": value.get("person_specific_delta", ""),
        "future_use_questions": list(
            value.get("future_use_questions", [])
        )[:10],
        "question_types": list(value.get("question_types", []))[:20],
        "heads": dict(value.get("heads", {})),
        "maintenance_state": value.get("maintenance_state", "clean"),
    }
    if "canonical_revision" in value:
        compact["canonical_revision"] = int(
            value.get("canonical_revision", 0) or 0
        )
        compact["canonical_content_hash"] = str(
            value.get("canonical_content_hash", "")
        )
        compact["content"] = str(value.get("content", ""))
        compact["content_complete"] = bool(
            value.get("content_complete", False)
        )
    return compact


def utf8_prefix(value: str, byte_limit: int) -> str:
    raw = str(value).encode("utf-8")
    if len(raw) <= int(byte_limit):
        return str(value)
    return raw[: max(1, int(byte_limit))].decode("utf-8", errors="ignore")


def validate_canonical_component_refs(values: Any) -> None:
    if not isinstance(values, list):
        raise ValueError("user_method_component_refs_array_required")
    allowed = {
        "canonical_artifact_view",
        "endpoint_scoped_binding_ref",
        "unresolved_contract_ref",
    }
    for item in values:
        if not isinstance(item, dict):
            raise ValueError("user_method_component_ref_invalid")
        require_closed_fields(item, USER_COMPONENT_FIELDS, "route_payload.method_component_refs[]")
        target = item.get("component_target")
        if not isinstance(target, dict) or target.get("kind") not in allowed:
            raise ValueError("user_method_component_target_invalid")
        target_kind = str(target["kind"])
        required_fields = {
            "canonical_artifact_view": {
                "canonical_artifact_resource_id",
                "canonical_artifact_view_id",
                "canonical_view_revision",
                "route_scope",
                "governed_scope_ref",
            },
            "endpoint_scoped_binding_ref": {"binding_ref"},
            "unresolved_contract_ref": {"contract_ref"},
        }[target_kind]
        if set(target) != {"kind", *required_fields}:
            raise ValueError("user_method_component_target_shape_invalid")
        for field in required_fields - {"canonical_view_revision"}:
            if not isinstance(target.get(field), str) or not str(target[field]).strip():
                raise ValueError("user_method_component_target_ref_required")
        if target_kind == "canonical_artifact_view":
            view_revision = target.get("canonical_view_revision")
            if (
                not isinstance(view_revision, int)
                or isinstance(view_revision, bool)
                or int(view_revision) < 1
                or target.get("route_scope") != USER_ROUTE_SCOPE
            ):
                raise ValueError("user_method_component_view_contract_invalid")
        serialized = canonical_json(target)
        if "local_artifact_id" in serialized and target.get("kind") != "endpoint_scoped_binding_ref":
            raise ValueError("bare_local_artifact_id_forbidden")
        if str(item.get("requiredness", "optional")) not in {
            "required",
            "replaceable",
            "optional",
        }:
            raise ValueError("user_method_component_requiredness_invalid")
        if str(item.get("content_strategy", "local_only")) not in {
            "owner_read_through",
            "local_only",
        }:
            raise ValueError("user_method_component_content_strategy_invalid")
        revision_value = item.get("expected_canonical_artifact_record_revision", 0)
        if not isinstance(revision_value, int) or isinstance(revision_value, bool):
            raise ValueError("user_method_component_revision_type_invalid")
        revision = int(revision_value)
        digest = str(item.get("expected_full_content_digest", ""))
        strategy = str(item.get("content_strategy", "local_only"))
        if target_kind == "canonical_artifact_view":
            if (
                strategy != "owner_read_through"
                or revision < 1
                or not SHA256_PATTERN.fullmatch(digest)
            ):
                raise ValueError("user_method_component_version_contract_invalid")
        elif revision != 0 or digest or strategy != "local_only":
            raise ValueError("user_method_component_version_contract_invalid")


def validate_user_proposal_shape(proposal: Mapping[str, Any]) -> None:
    if not isinstance(proposal, Mapping):
        raise ValueError("user_proposal_object_required")
    require_closed_fields(proposal, USER_PROPOSAL_FIELDS, "proposal")
    validate_user_proposal_bounds(proposal)
    for field in (
        "proposal_id",
        "proposal_payload_hash",
        "route_scope",
        "resource_type",
        "owner_user_id",
        "origin_endpoint_id",
        "local_resource_id",
        "local_content_hash",
        "canonical_resource_id",
        "base_canonical_content_hash",
        "proposed_content_body",
        "governance_run_id",
        "submitted_at",
    ):
        require_string_field(proposal, field, "proposal")
    for field in (
        "local_revision",
        "base_canonical_revision",
    ):
        require_integer_field(proposal, field, "proposal")
    require_string_list(proposal.get("source_fingerprints"), "proposal.source_fingerprints")
    route_payload = require_mapping(proposal.get("route_payload"), "route_payload")
    require_closed_fields(route_payload, USER_ROUTE_PAYLOAD_FIELDS, "route_payload")

    manifest = require_mapping(route_payload.get("manifest"), "route_payload.manifest")
    require_closed_fields(manifest, USER_MANIFEST_FIELDS, "route_payload.manifest")
    validate_mapping_list(
        manifest.get("governed_scope_applications", []),
        USER_SCOPE_APPLICATION_FIELDS,
        "route_payload.manifest.governed_scope_applications",
    )
    validate_relation_refs(
        manifest.get("relation_refs", []),
        "route_payload.manifest.relation_refs",
    )
    for field in (
        "route_scope",
        "resource_type",
        "title",
        "summary",
        "person_specific_delta",
        "work_domain",
        "candidate_anchor",
        "claim_basis",
        "confirmation_state",
        "maintenance_state",
        "lifecycle_status",
    ):
        if field in manifest:
            require_string_field(manifest, field, "route_payload.manifest")
    for field in (
        "domain_tags",
        "transferable_application_contexts",
        "origin_examples",
        "problem_types",
        "question_types",
        "future_use_questions",
    ):
        if field in manifest:
            require_string_list(
                manifest.get(field),
                f"route_payload.manifest.{field}",
            )

    acl_partition = require_mapping(
        route_payload.get("acl_partition"),
        "route_payload.acl_partition",
    )
    require_string_field(acl_partition, "kind", "route_payload.acl_partition")
    if acl_partition.get("kind") != "project":
        raise ValueError("user_proposal_team_partition_required")
    require_closed_fields(
        acl_partition,
        frozenset(
            {
                "kind",
                "scope_ref",
                "acl_version",
                "lifecycle_epoch",
                "access_principals",
            }
        ),
        "route_payload.acl_partition",
    )
    require_string_field(acl_partition, "scope_ref", "route_payload.acl_partition")
    require_integer_field(
        acl_partition,
        "acl_version",
        "route_payload.acl_partition",
    )
    require_integer_field(
        acl_partition,
        "lifecycle_epoch",
        "route_payload.acl_partition",
    )
    require_string_list(
        acl_partition.get("access_principals"),
        "route_payload.acl_partition.access_principals",
    )
    candidate_keys = require_mapping(
        route_payload.get("candidate_match_keys"),
        "route_payload.candidate_match_keys",
    )
    require_closed_fields(
        candidate_keys,
        frozenset(
            {
                "anchor",
                "domain",
                "problem_types",
                "question_types",
                "transferable_application_contexts",
                "future_use_questions",
            }
        ),
        "route_payload.candidate_match_keys",
    )
    for field in ("anchor", "domain"):
        if field in candidate_keys:
            require_string_field(
                candidate_keys,
                field,
                "route_payload.candidate_match_keys",
            )
    for field in (
        "problem_types",
        "question_types",
        "transferable_application_contexts",
        "future_use_questions",
    ):
        if field in candidate_keys:
            require_string_list(
                candidate_keys.get(field),
                f"route_payload.candidate_match_keys.{field}",
            )
    validate_mapping_list(
        route_payload.get("scope_application_attestations", []),
        USER_SCOPE_ATTESTATION_FIELDS,
        "route_payload.scope_application_attestations",
    )
    validate_relation_refs(
        route_payload.get("relation_refs", []),
        "route_payload.relation_refs",
    )
    components = route_payload.get("method_component_refs", [])
    if not isinstance(components, list):
        raise ValueError("user_method_component_refs_array_required")
    for item in components:
        if not isinstance(item, Mapping):
            raise ValueError("user_method_component_ref_invalid")
        require_closed_fields(
            item,
            USER_COMPONENT_FIELDS,
            "route_payload.method_component_refs[]",
        )


def validate_scope_application_contract(
    manifest: Mapping[str, Any],
    attestations: list[Any],
) -> None:
    applications = manifest.get("governed_scope_applications", [])
    if not isinstance(applications, list) or not applications:
        raise ValueError("user_governed_scope_applications_required")
    if not attestations:
        raise ValueError("user_scope_attestations_required")
    app_by_ref: dict[str, Mapping[str, Any]] = {}
    for raw in applications:
        item = require_mapping(raw, "route_payload.manifest.governed_scope_applications[]")
        for field in (
            "scope_ref",
            "scope_role",
            "transfer_basis",
            "safety_generalization_hash",
        ):
            require_string_field(
                item,
                field,
                "route_payload.manifest.governed_scope_applications[]",
            )
        scope_ref = str(item.get("scope_ref", ""))
        if not scope_ref or scope_ref in app_by_ref:
            raise ValueError("user_scope_application_identity_invalid")
        role = str(item.get("scope_role", ""))
        transfer = str(item.get("transfer_basis", ""))
        safety_hash = str(item.get("safety_generalization_hash", ""))
        if role not in {"primary", "applicable"}:
            raise ValueError("user_scope_application_role_invalid")
        if transfer not in {
            "current_work_application",
            "repeated_cross_task",
            "explicit_owner_transfer",
            "route_team_publication",
        }:
            raise ValueError("user_scope_application_transfer_invalid")
        if transfer == "current_work_application" and role != "primary":
            raise ValueError("user_current_work_scope_must_be_primary")
        if transfer != "current_work_application" and not SHA256_PATTERN.fullmatch(
            safety_hash
        ):
            raise ValueError("user_scope_safety_generalization_invalid")
        if safety_hash and not SHA256_PATTERN.fullmatch(safety_hash):
            raise ValueError("user_scope_safety_generalization_invalid")
        app_by_ref[scope_ref] = item
    primary = [
        item
        for item in app_by_ref.values()
        if str(item.get("scope_role", "")) == "primary"
    ]
    if len(primary) != 1 or str(primary[0].get("transfer_basis", "")) != (
        "route_team_publication"
    ):
        raise ValueError("user_scope_exact_primary_route_team_required")
    if any(
        str(item.get("scope_role", "")) == "applicable"
        and str(item.get("transfer_basis", "")) == "current_work_application"
        for item in app_by_ref.values()
    ):
        raise ValueError("user_applicable_scope_transfer_required")
    attestation_refs: set[str] = set()
    for raw in attestations:
        item = require_mapping(raw, "route_payload.scope_application_attestations[]")
        scope_ref = str(item.get("scope_ref", ""))
        application = app_by_ref.get(scope_ref)
        if application is None or scope_ref in attestation_refs:
            raise ValueError("user_scope_attestation_application_mismatch")
        attestation_refs.add(scope_ref)
        for field in (
            "expected_acl_version",
            "observed_scope_lifecycle_epoch",
            "evidence_count",
        ):
            require_integer_field(
                item,
                field,
                "route_payload.scope_application_attestations[]",
            )
        for field in (
            "scope_ref",
            "scope_role",
            "transfer_basis",
            "safety_generalization_hash",
            "coverage_digest",
            "evidence_mode",
        ):
            require_string_field(
                item,
                field,
                "route_payload.scope_application_attestations[]",
            )
        if (
            int(item.get("expected_acl_version", 0) or 0) < 1
            or int(item.get("observed_scope_lifecycle_epoch", 0) or 0) < 1
            or int(item.get("evidence_count", 0) or 0) < 1
            or str(item.get("evidence_mode", "")) not in EVIDENCE_MODES
            or not SHA256_PATTERN.fullmatch(str(item.get("coverage_digest", "")))
        ):
            raise ValueError("user_scope_attestation_semantics_invalid")
        for field in (
            "scope_role",
            "transfer_basis",
            "safety_generalization_hash",
        ):
            if str(item.get(field, "")) != str(application.get(field, "")):
                raise ValueError("user_scope_attestation_application_mismatch")
    if attestation_refs != set(app_by_ref):
        raise ValueError("user_scope_attestation_application_mismatch")


def validate_canonical_scope_expansion(
    repository: CentralGeneratedAssetRepository,
    proposal: Mapping[str, Any],
    manifest: Mapping[str, Any],
) -> None:
    canonical_id = str(proposal.get("canonical_resource_id", ""))
    base_revision = int(proposal.get("base_canonical_revision", 0) or 0)
    if not canonical_id or base_revision < 1:
        return
    metadata = repository.get_revision_metadata(canonical_id, base_revision)
    if not metadata:
        raise ValueError("user_scope_expansion_base_revision_missing")
    snapshot = metadata.get("revision_manifest_snapshot", {})
    if not isinstance(snapshot, Mapping):
        raise ValueError("user_scope_expansion_base_manifest_missing")
    previous = {
        str(item.get("scope_ref", ""))
        for item in snapshot.get("governed_scope_applications", [])
        if isinstance(item, Mapping) and item.get("scope_ref")
    }
    for raw in manifest.get("governed_scope_applications", []):
        item = require_mapping(raw, "route_payload.manifest.governed_scope_applications[]")
        scope_ref = str(item.get("scope_ref", ""))
        if scope_ref in previous:
            continue
        if str(item.get("transfer_basis", "")) not in {
            "repeated_cross_task",
            "explicit_owner_transfer",
            "route_team_publication",
        } or not SHA256_PATTERN.fullmatch(
            str(item.get("safety_generalization_hash", ""))
        ):
            raise ValueError("user_scope_expansion_requires_safe_owner_transfer")


def safe_user_manifest(value: Any) -> dict[str, Any]:
    manifest = require_mapping(value, "route_payload.manifest")
    return {
        key: json.loads(json.dumps(manifest[key], ensure_ascii=False))
        for key in USER_MANIFEST_FIELDS
        if key in manifest
    }


def safe_candidate_match_keys(value: Any) -> dict[str, Any]:
    candidate = require_mapping(value, "route_payload.candidate_match_keys")
    allowed = {
        "anchor",
        "domain",
        "problem_types",
        "question_types",
        "transferable_application_contexts",
        "future_use_questions",
    }
    return {
        key: json.loads(json.dumps(candidate[key], ensure_ascii=False))
        for key in allowed
        if key in candidate
    }


def validate_relation_refs(values: Any, path: str) -> None:
    if not isinstance(values, list):
        raise ValueError(f"user_proposal_array_required:{path}")
    for item in values:
        relation = require_mapping(item, f"{path}[]")
        require_closed_fields(relation, frozenset({"relation_type", "target"}), f"{path}[]")
        if str(relation.get("relation_type", "")) not in USER_RELATION_TYPES:
            raise ValueError("user_relation_type_invalid")
        target = require_mapping(relation.get("target"), f"{path}[].target")
        kind = str(target.get("kind", ""))
        field = {
            "canonical_user_card": "canonical_resource_id",
            "unresolved_relation_contract": "contract_ref",
        }.get(kind)
        if not field:
            raise ValueError("user_relation_target_kind_invalid")
        require_closed_fields(target, frozenset({"kind", field}), f"{path}[].target")


def validate_mapping_list(values: Any, allowed: frozenset[str], path: str) -> None:
    if not isinstance(values, list):
        raise ValueError(f"user_proposal_array_required:{path}")
    for item in values:
        mapping = require_mapping(item, f"{path}[]")
        require_closed_fields(mapping, allowed, f"{path}[]")


def validate_user_proposal_bounds(proposal: Mapping[str, Any]) -> None:
    serialized = canonical_json(proposal).encode("utf-8")
    if len(serialized) > USER_PROPOSAL_MAX_BYTES:
        raise ValueError("user_proposal_size_limit_exceeded")
    content = str(proposal.get("proposed_content_body", ""))
    if (
        len(content) > USER_CONTENT_MAX_CHARS
        or len(content.encode("utf-8")) > USER_CONTENT_MAX_BYTES
    ):
        raise ValueError("user_proposal_content_limit_exceeded")
    validate_bounded_user_value(proposal, "proposal", depth=0)
    raw_route_payload = proposal.get("route_payload", {})
    route_payload = raw_route_payload if isinstance(raw_route_payload, Mapping) else {}
    manifest = route_payload.get("manifest", {}) if isinstance(route_payload.get("manifest", {}), Mapping) else {}
    limits = (
        (
            manifest.get("governed_scope_applications", []),
            USER_SCOPE_APPLICATION_LIMIT,
            "manifest_scopes",
        ),
        (manifest.get("domain_tags", []), 20, "manifest_domain_tags"),
        (
            manifest.get("transferable_application_contexts", []),
            12,
            "manifest_transferable_application_contexts",
        ),
        (manifest.get("origin_examples", []), 12, "manifest_origin_examples"),
        (manifest.get("problem_types", []), 20, "manifest_problem_types"),
        (manifest.get("question_types", []), 20, "manifest_question_types"),
        (manifest.get("future_use_questions", []), 10, "manifest_future_questions"),
        (manifest.get("relation_refs", []), 20, "manifest_relations"),
        (
            route_payload.get("scope_application_attestations", []),
            USER_SCOPE_APPLICATION_LIMIT,
            "scope_attestations",
        ),
        (route_payload.get("relation_refs", []), 20, "relation_refs"),
        (route_payload.get("method_component_refs", []), 20, "method_components"),
        (proposal.get("source_fingerprints", []), 100, "source_fingerprints"),
    )
    for value, limit, label in limits:
        if not isinstance(value, list) or len(value) > limit:
            raise ValueError(f"user_proposal_array_limit_exceeded:{label}")


def validate_bounded_user_value(value: Any, path: str, *, depth: int) -> None:
    if depth > 8:
        raise ValueError("user_proposal_depth_limit_exceeded")
    if isinstance(value, Mapping):
        if len(value) > 64:
            raise ValueError(f"user_proposal_object_limit_exceeded:{path}")
        for key, item in value.items():
            validate_bounded_user_value(item, f"{path}.{key}", depth=depth + 1)
        return
    if isinstance(value, list):
        if len(value) > 100:
            raise ValueError(f"user_proposal_array_limit_exceeded:{path}")
        for index, item in enumerate(value):
            validate_bounded_user_value(item, f"{path}[{index}]", depth=depth + 1)
        return
    if isinstance(value, str) and path != "proposal.proposed_content_body":
        if len(value.encode("utf-8")) > USER_FIELD_MAX_BYTES:
            raise ValueError(f"user_proposal_field_limit_exceeded:{path}")


def require_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"user_proposal_object_required:{path}")
    return value


def require_closed_fields(value: Mapping[str, Any], allowed: frozenset[str] | set[str], path: str) -> None:
    unknown = sorted(str(key) for key in value if str(key) not in allowed)
    if unknown:
        raise ValueError(f"user_proposal_unknown_field:{path}.{unknown[0]}")


def require_string_field(value: Mapping[str, Any], field: str, path: str) -> None:
    if field not in value or not isinstance(value[field], str):
        raise ValueError(f"user_proposal_string_required:{path}.{field}")


def require_integer_field(value: Mapping[str, Any], field: str, path: str) -> None:
    if (
        field not in value
        or not isinstance(value[field], int)
        or isinstance(value[field], bool)
    ):
        raise ValueError(f"user_proposal_integer_required:{path}.{field}")


def require_string_list(value: Any, path: str) -> None:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"user_proposal_string_array_required:{path}")


def assert_no_forbidden_user_fields(value: Any, path: tuple[str, ...] = ()) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).casefold()
            if normalized in FORBIDDEN_PROPOSAL_KEYS:
                raise ValueError(f"user_proposal_forbidden_field:{'.'.join((*path, str(key)))}")
            assert_no_forbidden_user_fields(item, (*path, str(key)))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            assert_no_forbidden_user_fields(item, (*path, str(index)))


def normalize_anchor(value: str) -> str:
    return " ".join(str(value or "").casefold().split())[:200]


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def normalize_replay_relations(
    value: Mapping[str, Any] | None,
) -> tuple[tuple[str, str], ...]:
    if value is None:
        return ()
    if not isinstance(value, Mapping):
        raise ValueError("central_budget_replay_relations_object_required")
    unknown = sorted(set(str(key) for key in value) - CENTRAL_REPLAY_RELATION_KINDS)
    if unknown:
        raise ValueError(
            "central_budget_replay_relation_kind_invalid:" + unknown[0]
        )
    normalized: set[tuple[str, str]] = set()
    for raw_kind, raw_refs in value.items():
        relation_kind = str(raw_kind)
        if not isinstance(raw_refs, (list, tuple, set, frozenset)):
            raise ValueError("central_budget_replay_relation_refs_array_required")
        for raw_ref in raw_refs:
            relation_ref = str(raw_ref).strip()
            if not relation_ref:
                continue
            if (
                len(relation_ref.encode("utf-8")) > 512
                or any(ord(character) < 32 for character in relation_ref)
            ):
                raise ValueError("central_budget_replay_relation_ref_invalid")
            normalized.add((relation_kind, relation_ref))
    return tuple(sorted(normalized))
