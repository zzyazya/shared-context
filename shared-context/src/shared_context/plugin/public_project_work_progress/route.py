from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timedelta, timezone
import fnmatch
from pathlib import Path
import re
import time
from typing import Any, Callable, ContextManager, Mapping, Protocol, Sequence
import unicodedata
from urllib.error import HTTPError

from ...contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from ...contracts.public_project_work import (
    CONTRIBUTOR_ROLES,
    PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA,
    PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
    PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
    PublicProjectWorkContractError,
    catalog_patch_allowed_fields,
    catalog_proposal_formal_missing_fields,
    catalog_proposal_missing_fact,
    public_project_work_payload_hash,
    validate_public_project_work_observation,
    validate_work_catalog_proposal,
)
from ...contracts.utils import now_iso, sha256_text, stable_id, to_plain
from ..conversation_runtime import (
    ConversationLeaseConflict,
    ConversationProcessingConflict,
    PUBLIC_PROJECT_WORK_PROGRESS_PROFILE,
    history_triage_retry_at,
)
from ..event_definitions import is_hook_observation_event
from ..lease_heartbeat import LeaseLostError
from ..llm_budget import LLMStartWindowInsufficient, assert_llm_start_window
from ..route_window_partition import (
    bind_origin_window_guard,
    durable_origin_window_id,
    partition_durable_work_by_origin,
)
from ..state import LocalState
from .central_port import PublicProjectWorkBackgroundPort
from .llm import (
    PROGRESS_LLM_MAX_INPUT_BYTES,
    PublicProjectWorkProgressLLM,
    PublicProjectWorkProgressLLMError,
    progress_analysis_input_bytes,
    progress_history_triage_input_bytes,
    progress_llm_defer_reason,
    progress_llm_timeout_seconds,
)
from .models import (
    AttentionItem,
    BackgroundSnapshot,
    CatalogObjectCandidate,
    FINAL_SUBSCRIPTIONS,
    PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
    coerce_background_snapshot,
    safe_relative_document_path,
    snapshot_policy_epoch,
)
from .storage import PublicProjectWorkProgressStore, canonical_json


PROGRESS_LOOKBACK_DAYS = 30
PROGRESS_ROUTE_BATCH_SIZE = 32
PROGRESS_PROJECTION_BATCH_SIZE = 1
PROGRESS_TRIAGE_BATCH_SIZE = 12
PROGRESS_OUTBOX_BATCH_SIZE = 32
PROGRESS_WORK_CANDIDATE_BATCH_SIZE = 24
PROGRESS_CATALOG_CANDIDATE_LIMIT = 40
PROGRESS_DOCUMENT_RECONCILE_BATCH_SIZE = 1
PROGRESS_RETRY_SECONDS = 60
PROGRESS_LLM_CALLS_PER_DRAIN = 4
PROGRESS_OWNER_MATERIAL_BYTES = 12_000
PROGRESS_CONTEXT_MATERIAL_BYTES = 4_000
PROGRESS_DOCUMENT_MATERIAL_BYTES = 16_000
PROGRESS_MESSAGE_EXCERPT_BYTES = 2_400
AGENT_PROGRESS_EVIDENCE_ROLE = "agent_progress_report"
AGENT_REPORTED_PROGRESS_RISK = "agent_reported_progress"
AGENT_REPORTED_COMPLETION_RISK = "agent_reported_completion_unverified"
MOJIBAKE_SIGNAL_CHARS = frozenset(
    "锛銆鈥鐢璺鎴鍙浠灏鏈杩鍚姝鍦鎺"
)

SAFE_EVENT_PAYLOAD_FIELDS = frozenset(
    {
        "schema_version",
        "raw_text_included",
        "workspace_id",
        "enable_generation",
        "enabled_at",
        "window_id_hash",
        "window_identity_reliable",
        "window_episode_id",
        "inbox_ref_id",
        "inbox_high_watermark",
        "conversation_slice_available",
        "silence_seconds",
        "threshold_seconds",
        "repeat_interval_seconds",
        "silence_period_id_hash",
        "repeat_index",
        "active_operation_count",
        "activity_generation",
        "relative_path",
        "file_suffix",
        "candidate_kind",
        "native_file_event",
        "change_kind",
        "agent_change_provenance",
    }
)


class ConversationProgressPort(Protocol):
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
    ) -> dict[str, Any]: ...

    def suspend_adoption(
        self,
        *,
        route_scope: str,
        identity: Identity,
        workspace: WorkspaceRecord,
        reason: str,
    ) -> dict[str, Any]: ...

    def adoption_reactivation_state(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
    ) -> dict[str, Any]: ...

    def is_route_backlog_caught_up(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
    ) -> bool: ...

    def reconcile(
        self,
        *,
        route_scope: str,
        identity: Identity,
        workspace: WorkspaceRecord,
        governance_event: ContextEvent | None = None,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]: ...

    def due_history_triage_work(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> dict[str, Any]: ...

    def claim_history_triage_batch(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        limit: int,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> list[dict[str, Any]]: ...

    def commit_history_triage(
        self,
        *,
        route_scope: str,
        binding_id: str,
        lease_token: str,
        preview_digest: str,
        decision: str,
        work_package_affinity_ids: Sequence[str],
        catalog_proposal_candidate: bool,
        reason: str,
    ) -> dict[str, Any]: ...

    def defer_history_triage(
        self,
        *,
        route_scope: str,
        binding_id: str,
        lease_token: str,
        reason: str,
        retry_at: str,
    ) -> None: ...

    def continue_history_triage(
        self,
        *,
        route_scope: str,
        binding_id: str,
        lease_token: str,
        retry_at: str,
    ) -> None: ...

    def due_projection_work(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> dict[str, Any]: ...

    def claim_projection_batch(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        limit: int,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> list[dict[str, Any]]: ...

    def projection_batch_lease(
        self,
        projections: list[dict[str, Any]],
        *,
        execution_guard: Callable[[], None] | None = None,
        heartbeat_interval_seconds: float | None = None,
    ) -> ContextManager[Callable[[], None]]: ...

    def validate_claimed_projection(
        self,
        projection: Mapping[str, Any],
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        endpoint_id: str,
        projection_version: str,
    ) -> Any: ...

    def commit_processing_unit(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
        target_receipts: list[dict[str, Any]],
        execution_guard: Callable[[], None] | None = None,
    ) -> None: ...

    def defer_processing_unit(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
        reason: str,
        retry_at: str,
    ) -> None: ...

    def continue_processing_unit(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
        retry_at: str,
    ) -> None: ...

    def release_projection_batch(
        self,
        *,
        route_scope: str,
        projections: Sequence[Mapping[str, Any]],
        reason: str = "origin_window_became_active",
    ) -> None: ...


class ProgressLLMContinuationRequired(RuntimeError):
    """The bounded pass is complete; durable work must remain pending."""


class ProgressLLMRunBudget:
    def __init__(self) -> None:
        self.used = 0

    @property
    def limit(self) -> int:
        return PROGRESS_LLM_CALLS_PER_DRAIN

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def consume(self) -> None:
        if self.used >= self.limit:
            raise ProgressLLMContinuationRequired(
                "progress_llm_calls_per_drain_exhausted"
            )
        self.used += 1


def combine_progress_projection_drains(
    first: Mapping[str, Any],
    second: Mapping[str, Any],
) -> dict[str, Any]:
    processed = [
        *list(first.get("processed", [])),
        *list(second.get("processed", [])),
    ]
    deferred = [
        *list(first.get("deferred", [])),
        *list(second.get("deferred", [])),
    ]
    continued = [
        *list(first.get("continued", [])),
        *list(second.get("continued", [])),
    ]
    released = [
        *list(first.get("released", [])),
        *list(second.get("released", [])),
    ]
    if deferred or (continued and (processed or released)):
        status = "partial"
    elif continued:
        status = "continued"
    elif released and processed:
        status = "partial"
    elif released:
        status = "released"
    elif processed:
        status = "ok"
    else:
        status = "idle"
    result = {
        "status": status,
        "processed": processed,
        "deferred": deferred,
        "continued": continued,
        "due": dict(second.get("due") or first.get("due") or {}),
    }
    if released:
        result["released"] = released
    return result


class PublicProjectWorkProgressRoute:
    route_scope = PUBLIC_PROJECT_WORK_ROUTE_SCOPE
    subscriptions = FINAL_SUBSCRIPTIONS
    durable_concurrency_safe = True
    durable_window_partition_aware = True
    durable_time_slice_seconds = 240.0
    durable_minimum_start_seconds = 115.0

    def __init__(
        self,
        state: LocalState,
        *,
        conversation_runtime: ConversationProgressPort,
        background_port: PublicProjectWorkBackgroundPort,
        llm: PublicProjectWorkProgressLLM | None = None,
    ):
        self.state = state
        self.store = PublicProjectWorkProgressStore(state.paths)
        self.conversation_runtime = conversation_runtime
        self.background_port = background_port
        self.llm = llm or PublicProjectWorkProgressLLM()

    def accepts(self, event: ContextEvent) -> bool:
        return event.action in self.subscriptions

    def run_event(
        self,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Persist a bounded marker only; never call the LLM or central here."""

        guard = execution_guard or (lambda: None)
        guard()
        if not self.accepts(event):
            return self._skipped(event, "event_not_subscribed")
        if not policies.route_enabled:
            return self._skipped(event, "route_disabled")
        if (
            event.action == "agent_document_candidate_changed"
            and not policies.workspace_index_enabled
        ):
            return self._skipped(event, "workspace_index_disabled")
        if (
            event.action != "agent_document_candidate_changed"
            and is_hook_observation_event(event.action)
            and not policies.hook_observation_enabled
        ):
            return self._skipped(event, "hook_observation_disabled")
        safe_payload = safe_event_payload(event)
        marker = self.store.register_event_job(
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            event_action=event.action,
            event_source=event.source,
            event_created_at=event.created_at,
            safe_payload=safe_payload,
        )
        guard()
        return {
            "status": "ok",
            "route_scope": self.route_scope,
            "route_action": "register_progress_marker",
            "marker": marker,
            "runtime_summary": {
                "registered": 1,
                "llm_calls": 0,
                "central_calls": 0,
            },
        }

    def drain_due_work(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[..., None] | None = None,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> dict[str, Any]:
        outer_guard = execution_guard or (lambda **_kwargs: None)
        policy_baseline = to_plain(policies)

        def guard(*, origin_window_id_hash: str = "") -> None:
            if origin_window_id_hash:
                outer_guard(
                    origin_window_id_hash=origin_window_id_hash
                )
            else:
                outer_guard()
            current_workspace = self.state.find_workspace(
                workspace_id=workspace.workspace_id
            )
            if current_workspace is None or not current_workspace.enabled:
                raise LeaseLostError("workspace_disabled_during_progress_route")
            if to_plain(self.state.get_policies()) != policy_baseline:
                raise LeaseLostError("progress_policy_changed_during_route")

        guard()
        if not policies.route_enabled:
            adoption = self._suspend(identity, workspace, "route_disabled")
            source_boundary = self.store.suspend_workspace_sources(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                boundary_at=now_iso(),
            )
            self.store.discard_due_jobs(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
            )
            self.store.suspend_workspace_outbox(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                reason="route_disabled",
            )
            return {
                **self._disabled_result("route_disabled", adoption),
                "source_boundary": source_boundary,
            }
        if not policies.team_broker_enabled:
            adoption = self._suspend(
                identity, workspace, "team_broker_disabled"
            )
            suspended_outbox = self.store.suspend_workspace_outbox(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                reason="team_broker_disabled",
            )
            source_boundary = self.store.suspend_workspace_sources(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                boundary_at=now_iso(),
            )
            discarded_jobs = self.store.discard_due_jobs(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
            )
            return {
                **self._disabled_result(
                    "team_broker_disabled", adoption
                ),
                "discarded_jobs": discarded_jobs,
                "suspended_outbox": suspended_outbox,
                "source_boundary": source_boundary,
            }
        try:
            snapshot = coerce_background_snapshot(
                self.background_port.fetch_background_snapshot(
                    workspace=workspace,
                )
            )
            if snapshot.participation.principal_user_id != identity.user_id:
                raise ValueError("progress_background_principal_mismatch")
            if snapshot.ready and (
                snapshot.project is None
                or snapshot.participation.project_id
                != snapshot.project.project_id
            ):
                raise ValueError("progress_background_project_mismatch")
        except LeaseLostError:
            raise
        except Exception as exc:
            retry_after = int(time.time()) + PROGRESS_RETRY_SECONDS
            reason = f"{type(exc).__name__}:{exc}"[:500]
            deferred = self.store.defer_workspace_due_work(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                retry_after_epoch=retry_after,
                reason="background_authority_unavailable",
            )
            due = self.store.due_summary(
                identity.user_id, workspace.workspace_id
            )
            return {
                "status": "retryable",
                "route_scope": self.route_scope,
                "reason": reason,
                "deferred_due_work": deferred,
                "runnable_backlog": bool(
                    due["route_jobs"]["count"]
                    or due["outbox"]["count"]
                ),
                "due": due,
            }
        guard()
        if not snapshot.ready or snapshot.project is None:
            adoption = self._suspend(
                identity,
                workspace,
                snapshot.reason or "public_project_authority_required",
            )
            if snapshot.status in {
                "ambiguous_project_binding",
                "attention_overflow",
            }:
                discarded = 0
                terminalized = 0
                suspended = self.store.suspend_workspace_outbox(
                    owner_user_id=identity.user_id,
                    workspace_id=workspace.workspace_id,
                    reason=snapshot.status,
                )
                cleared_state = 0
                source_boundary = self.store.suspend_workspace_sources(
                    owner_user_id=identity.user_id,
                    workspace_id=workspace.workspace_id,
                    boundary_at=now_iso(),
                )
            else:
                discarded = self.store.discard_due_jobs(
                    owner_user_id=identity.user_id,
                    workspace_id=workspace.workspace_id,
                )
                terminalized = self.store.terminalize_workspace_outbox(
                    owner_user_id=identity.user_id,
                    workspace_id=workspace.workspace_id,
                    reason="project_authority_changed",
                )
                suspended = 0
                cleared_state = self.store.clear_workspace_authority_state(
                    owner_user_id=identity.user_id,
                    workspace_id=workspace.workspace_id,
                )
                source_boundary = {
                    "inactive_attention": 0,
                    "document_baselines": 0,
                }
            return {
                "status": "skipped",
                "route_scope": self.route_scope,
                "reason": snapshot.reason or "public_project_authority_required",
                "adoption": adoption,
                "discarded_jobs": discarded,
                "terminalized_outbox": terminalized,
                "suspended_outbox": suspended,
                "cleared_authority_state": cleared_state,
                "source_boundary": source_boundary,
                "runnable_backlog": False,
            }
        project = snapshot.project
        reactivation_state = (
            self.conversation_runtime.adoption_reactivation_state(
                route_scope=self.route_scope,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
            )
        )
        active_attention = eligible_background_attention(snapshot)
        snapshot_result = self.store.apply_snapshot(
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            snapshot=snapshot,
            new_hot_requires_boundary=bool(
                reactivation_state.get("ever_adopted")
            ),
            active_work_package_ids=[
                item.work_package_id for item in active_attention
            ],
        )
        guard()
        member_background = bool(active_attention)
        maintainer_background = bool(
            project.is_maintainer
            and background_participation_active(snapshot)
        )
        if not policies.workspace_index_enabled:
            self.store.require_document_reauthorization_baseline(
                project_id=project.project_id,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                bindings=[
                    (item.work_package_id, ref.relative_path)
                    for item in active_attention
                    for ref in item.bound_document_refs
                ],
            )
        if not policies.upload_enabled or not policies.share_enabled:
            policy_reason = (
                "upload_disabled"
                if not policies.upload_enabled
                else "share_disabled"
            )
            suspended_outbox = self.store.suspend_workspace_outbox(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                reason=policy_reason,
            )
            source_boundary = self.store.suspend_workspace_sources(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                boundary_at=now_iso(),
            )
            discarded_jobs = self.store.discard_due_jobs(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
            )
            adoption = self._suspend(
                identity, workspace, policy_reason
            )
            return {
                **self._disabled_result(policy_reason, adoption),
                "snapshot": snapshot_result,
                "discarded_jobs": discarded_jobs,
                "suspended_outbox": suspended_outbox,
                "source_boundary": source_boundary,
            }
        self._rebind_current_outbox(
            identity,
            workspace,
            snapshot,
        )
        if not maintainer_background and not member_background:
            adoption = self._suspend(
                identity,
                workspace,
                "background_contribution_not_granted",
            )
            jobs = self.store.discard_due_jobs(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
            )
            outbox = self._drain_outbox(
                identity,
                workspace,
                snapshot,
                policies=policies,
                execution_guard=guard,
            )
            remaining = self.store.due_summary(
                identity.user_id,
                workspace.workspace_id,
            )
            return {
                "status": "idle",
                "route_scope": self.route_scope,
                "reason": "background_contribution_not_granted",
                "snapshot": snapshot_result,
                "adoption": adoption,
                "discarded_jobs": jobs,
                "outbox": outbox,
                "remaining_due": remaining,
                "runnable_backlog": bool(
                    remaining["route_jobs"]["count"]
                    or remaining["outbox"]["count"]
                    or outbox["retryable"]
                ),
            }

        llm_run_budget = ProgressLLMRunBudget()
        reactivation_boundaries = self.store.reactivation_boundaries(
            project_id=project.project_id,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            work_package_ids=[
                item.work_package_id for item in active_attention
            ],
        )
        route_reactivation_boundary = str(
            reactivation_state.get("boundary_at", "")
        )
        adoption = self.conversation_runtime.ensure_adoption(
            route_scope=self.route_scope,
            identity=identity,
            workspace=workspace,
            lookback_days=progress_adoption_lookback_days(
                reactivation_state
            ),
            policy_epoch=snapshot_policy_epoch(snapshot),
            boundary_at=route_reactivation_boundary or now_iso(),
            execution_guard=guard,
        )
        jobs = self.store.claim_route_jobs(
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            limit=PROGRESS_ROUTE_BATCH_SIZE,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        job_result = self._process_jobs(
            jobs,
            identity=identity,
            workspace=workspace,
            policies=policies,
            snapshot=snapshot,
            reactivation_boundaries=reactivation_boundaries,
            llm_run_budget=llm_run_budget,
            execution_guard=guard,
        )
        guard()
        reconciliation = dict(job_result["reconcile"])
        # Finish an already-admitted projection before screening more
        # history.  This keeps adoption from building a large queue of
        # relevant windows while useful durable results are still pending.
        projections = self._drain_projections(
            identity,
            workspace,
            snapshot,
            reactivation_boundaries=reactivation_boundaries,
            llm_run_budget=llm_run_budget,
            execution_guard=guard,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        guard()
        triage = self._drain_history_triage(
            identity,
            workspace,
            snapshot,
            llm_run_budget=llm_run_budget,
            execution_guard=guard,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        guard()
        if triage.get("processed") and llm_run_budget.remaining:
            projections = combine_progress_projection_drains(
                projections,
                self._drain_projections(
                    identity,
                    workspace,
                    snapshot,
                    reactivation_boundaries=reactivation_boundaries,
                    llm_run_budget=llm_run_budget,
                    execution_guard=guard,
                    origin_window_id_hash=origin_window_id_hash,
                    excluded_origin_window_id_hashes=(
                        excluded_origin_window_id_hashes
                    ),
                ),
            )
            guard()
        retain_document_boundaries = {
            item.work_package_id
            for item in snapshot.hot_attention
            if item.bound_document_refs
            and (
                not policies.workspace_index_enabled
                or any(
                    not self.store.document_binding_processed(
                        project_id=project.project_id,
                        owner_user_id=identity.user_id,
                        workspace_id=workspace.workspace_id,
                        work_package_id=item.work_package_id,
                        relative_path=ref.relative_path,
                    )
                    for ref in item.bound_document_refs
                )
            )
        }
        tombstones_pruned = (
            self.store.prune_caught_up_tombstones(
                project_id=project.project_id,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                retain_work_package_ids=sorted(
                    retain_document_boundaries
                ),
            )
            if self.conversation_runtime.is_route_backlog_caught_up(
                route_scope=self.route_scope,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
            )
            else 0
        )
        history_due = self.conversation_runtime.due_history_triage_work(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        projection_due = self.conversation_runtime.due_projection_work(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        next_history_discovery_at_epoch = int(
            reconciliation.get("next_history_discovery_at_epoch", 0)
            or adoption.get("next_history_discovery_at_epoch", 0)
            or 0
        )
        history_discovery_pending = bool(
            next_history_discovery_at_epoch > 0
            and int(reconciliation.get("run_count", 0) or 0) > 0
        )
        history_discovery_is_due = bool(
            history_discovery_pending
            and next_history_discovery_at_epoch <= int(time.time())
        )
        history_discovery_due = {
            "status": "due" if history_discovery_is_due else "idle",
            "due_count": int(history_discovery_is_due),
            "pending_count": int(history_discovery_pending),
            "next_due_at_epoch": (
                next_history_discovery_at_epoch
                if history_discovery_pending
                else 0
            ),
        }
        guard()
        outbox = self._drain_outbox(
            identity,
            workspace,
            snapshot,
            policies=policies,
            execution_guard=guard,
        )
        remaining = self.store.due_summary(
            identity.user_id,
            workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        remaining = {
            **remaining,
            "history_triage": history_due,
            "conversation_projections": projection_due,
            "history_discovery": history_discovery_due,
        }
        immediate_job_continuation = any(
            not int(item.get("retry_after_epoch", 0) or 0)
            or int(item.get("retry_after_epoch", 0) or 0)
            <= int(time.time())
            for item in job_result["continued"]
        )
        return {
            "status": (
                "partial"
                if job_result["deferred"]
                or immediate_job_continuation
                or triage.get("deferred")
                or triage.get("continued")
                or projections["deferred"]
                or projections.get("continued")
                or outbox["retryable"]
                else "ok"
            ),
            "route_scope": self.route_scope,
            "snapshot": snapshot_result,
            "adoption": adoption,
            "reactivation": {
                "route_boundary_at": str(
                    reactivation_state.get("boundary_at", "")
                ),
                "work_package_boundaries": reactivation_boundaries,
                "lookback_days": progress_adoption_lookback_days(
                    reactivation_state
                ),
            },
            "jobs": job_result,
            "reconcile": reconciliation,
            "history_triage": triage,
            "projections": projections,
            "tombstones_pruned": tombstones_pruned,
            "outbox": outbox,
            "llm_run_budget": {
                "limit": llm_run_budget.limit,
                "used": llm_run_budget.used,
                "remaining": llm_run_budget.remaining,
            },
            "remaining_due": remaining,
            "runnable_backlog": bool(
                remaining["route_jobs"]["count"]
                or remaining["outbox"]["count"]
                or int(history_due.get("due_count", 0) or 0)
                or int(projection_due.get("due_count", 0) or 0)
                or int(history_discovery_due["due_count"])
                or projections["deferred"]
                or projections.get("continued")
                or outbox["retryable"]
            ),
        }

    def _process_jobs(
        self,
        jobs: Sequence[Mapping[str, Any]],
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        snapshot: BackgroundSnapshot,
        reactivation_boundaries: Mapping[str, str],
        llm_run_budget: ProgressLLMRunBudget,
        execution_guard: Callable[..., None],
    ) -> dict[str, Any]:
        aggregate: dict[str, Any] = {
            "completed": [],
            "deferred": [],
            "continued": [],
            "released": [],
            "reconcile_runs": [],
        }
        for origin_jobs in partition_durable_work_by_origin(
            [dict(item) for item in jobs]
        ):
            origin_guard = bind_origin_window_guard(
                execution_guard,
                origin_jobs[0],
            )
            result = self._process_origin_route_jobs(
                origin_jobs,
                identity=identity,
                workspace=workspace,
                policies=policies,
                snapshot=snapshot,
                reactivation_boundaries=reactivation_boundaries,
                llm_run_budget=llm_run_budget,
                execution_guard=origin_guard,
            )
            lease_lost = result.pop("lease_lost", None)
            for key in (
                "completed",
                "deferred",
                "continued",
                "reconcile_runs",
            ):
                aggregate[key].extend(result[key])
            if isinstance(lease_lost, LeaseLostError):
                origin_window = durable_origin_window_id(origin_jobs[0])
                if not origin_window:
                    raise lease_lost
                # The detached authority still holds, so the interruption is
                # local to this exact origin. Preserve already completed work
                # from the same group and continue with sibling partitions.
                execution_guard()
                released_job_ids = set(
                    result.get("released_job_ids", set())
                )
                aggregate["released"].extend(
                    {
                        "job_id": str(item.get("job_id", "")),
                        "origin_window_id_hash": origin_window,
                    }
                    for item in origin_jobs
                    if str(item.get("job_id", "")) in released_job_ids
                )
                continue
        reconcile_runs = list(aggregate.pop("reconcile_runs"))
        if reconcile_runs:
            reconciliation = {
                **dict(reconcile_runs[-1]),
                "run_count": len(reconcile_runs),
                "runs": reconcile_runs,
            }
        else:
            reconciliation = {
                "status": "not_requested",
                "next_history_discovery_at_epoch": 0,
                "run_count": 0,
                "runs": [],
            }
        return {**aggregate, "reconcile": reconciliation}

    def _process_origin_route_jobs(
        self,
        jobs: Sequence[Mapping[str, Any]],
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        snapshot: BackgroundSnapshot,
        reactivation_boundaries: Mapping[str, str],
        llm_run_budget: ProgressLLMRunBudget,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        completed: list[dict[str, Any]] = []
        deferred: list[dict[str, Any]] = []
        continued: list[dict[str, Any]] = []
        reconcile_runs: list[dict[str, Any]] = []
        checked_documents: set[str] = set()
        workspace_reconciled = False
        for index, job in enumerate(jobs):
            job_id = str(job["job_id"])
            lease_token = str(job["lease_token"])
            payload = dict(job.get("payload", {}))
            conversation_retry_after_epoch = 0
            try:
                execution_guard()
                action = str(job["event_action"])
                final_payload: dict[str, Any] | None = None
                if action == "agent_document_candidate_changed":
                    relative = safe_relative_document_path(
                        str(payload.get("relative_path", ""))
                    )
                    if policies.workspace_index_enabled:
                        result = self._process_bound_document(
                            relative,
                            identity=identity,
                            workspace=workspace,
                            policies=policies,
                            snapshot=snapshot,
                            observed_at=str(job["event_created_at"]),
                            reactivation_boundaries=reactivation_boundaries,
                            document_change_event=True,
                            llm_run_budget=llm_run_budget,
                            execution_guard=execution_guard,
                        )
                    else:
                        result = {
                            "status": "skipped",
                            "reason": "workspace_index_disabled",
                        }
                    if relative:
                        checked_documents.add(relative)
                elif action == "agent_window_long_silence_observed":
                    governance_event = progress_governance_event_from_job(
                        job,
                        identity=identity,
                        workspace=workspace,
                    )
                    reconciliation = self.conversation_runtime.reconcile(
                        route_scope=self.route_scope,
                        identity=identity,
                        workspace=workspace,
                        governance_event=governance_event,
                        execution_guard=execution_guard,
                    )
                    reconcile_runs.append(dict(reconciliation))
                    result = {
                        "status": "window_slice_reconciled",
                        "reconcile": reconciliation,
                    }
                elif (
                    action
                    in {
                        "workspace_enabled",
                        "workspace_opened",
                        "service_reconcile",
                        "explicit_refresh",
                    }
                ):
                    if not workspace_reconciled:
                        reconcile_after_epoch = int(
                            payload.get(
                                "conversation_reconcile_after_epoch", 0
                            )
                            or 0
                        )
                        if reconcile_after_epoch > int(time.time()):
                            reconciliation = {
                                "status": "history_discovery_scheduled",
                                "next_history_discovery_at_epoch": (
                                    reconcile_after_epoch
                                ),
                                "history_discovery_ran": False,
                            }
                        else:
                            reconciliation = (
                                self.conversation_runtime.reconcile(
                                    route_scope=self.route_scope,
                                    identity=identity,
                                    workspace=workspace,
                                    execution_guard=execution_guard,
                                )
                            )
                            reconcile_after_epoch = int(
                                reconciliation.get(
                                    "next_history_discovery_at_epoch", 0
                                )
                                or 0
                            )
                            if reconcile_after_epoch > 0:
                                payload[
                                    "conversation_reconcile_after_epoch"
                                ] = reconcile_after_epoch
                            else:
                                payload.pop(
                                    "conversation_reconcile_after_epoch",
                                    None,
                                )
                        conversation_retry_after_epoch = (
                            reconcile_after_epoch
                        )
                        reconcile_runs.append(dict(reconciliation))
                        workspace_reconciled = True
                        result = {
                            "status": "workspace_reconciled",
                            "reconcile": reconciliation,
                        }
                    else:
                        result = {
                            "status": "workspace_reconcile_coalesced"
                        }
                else:
                    result = {
                        "status": "rejected",
                        "reason": "progress_route_job_action_invalid",
                    }
                if (
                    policies.workspace_index_enabled
                    and action in {
                        "service_reconcile",
                        "workspace_opened",
                        "explicit_refresh",
                    }
                ):
                    if not payload.get("document_reconcile_after"):
                        previous_cursor = (
                            self.store.latest_document_reconcile_cursor(
                                owner_user_id=identity.user_id,
                                workspace_id=workspace.workspace_id,
                                exclude_job_id=job_id,
                            )
                        )
                        if previous_cursor:
                            payload["document_reconcile_after"] = previous_cursor
                    page, cursor_state, has_more = (
                        bound_document_reconcile_page(
                            bound_hot_documents(snapshot),
                            payload,
                        )
                    )
                    document_results = []
                    for relative in page:
                        if relative in checked_documents:
                            continue
                        checked_documents.add(relative)
                        document_results.append(
                            self._process_bound_document(
                                relative,
                                identity=identity,
                                workspace=workspace,
                                policies=policies,
                                snapshot=snapshot,
                                observed_at=str(job["event_created_at"]),
                                reactivation_boundaries=reactivation_boundaries,
                                document_change_event=False,
                                llm_run_budget=llm_run_budget,
                                execution_guard=execution_guard,
                            )
                        )
                    payload.update(cursor_state)
                    result = {
                        **result,
                        "document_reconcile": document_results,
                        "document_reconcile_has_more": has_more,
                    }
                    if has_more:
                        self.store.continue_route_job(
                            job_id,
                            lease_token,
                            payload=payload,
                            retry_after_epoch=int(time.time()),
                        )
                        continued.append(
                            {
                                "job_id": job_id,
                                "document_reconcile": document_results,
                                "remaining": int(
                                    cursor_state[
                                        "document_reconcile_remaining"
                                    ]
                                ),
                            }
                        )
                        continue
                    final_payload = payload
                if conversation_retry_after_epoch > 0:
                    self.store.continue_route_job(
                        job_id,
                        lease_token,
                        payload=payload,
                        retry_after_epoch=(
                            conversation_retry_after_epoch
                        ),
                    )
                    continued.append(
                        {
                            "job_id": job_id,
                            "reason": "history_discovery_continuation",
                            "retry_after_epoch": (
                                conversation_retry_after_epoch
                            ),
                        }
                    )
                    continue
                self.store.complete_route_job(
                    job_id,
                    lease_token,
                    final_payload=final_payload,
                )
                completed.append({"job_id": job_id, **result})
            except LeaseLostError as exc:
                released_job_ids = self._release_cancelled_route_jobs(
                    jobs[index:],
                    first_payload=payload,
                )
                return {
                    "completed": completed,
                    "continued": continued,
                    "deferred": deferred,
                    "reconcile_runs": reconcile_runs,
                    "released_job_ids": released_job_ids,
                    "lease_lost": exc,
                }
            except ProgressLLMContinuationRequired as exc:
                self.store.continue_route_job(
                    job_id,
                    lease_token,
                    payload=payload,
                    retry_after_epoch=int(time.time()),
                )
                continued.append(
                    {"job_id": job_id, "reason": str(exc)}
                )
            except Exception as exc:
                reason = f"{type(exc).__name__}:{exc}"[:500]
                self.store.defer_route_job(
                    job_id,
                    lease_token,
                    retry_after_epoch=int(time.time()) + PROGRESS_RETRY_SECONDS,
                )
                deferred.append({"job_id": job_id, "reason": reason})
        return {
            "completed": completed,
            "continued": continued,
            "deferred": deferred,
            "reconcile_runs": reconcile_runs,
        }

    def _release_cancelled_route_jobs(
        self,
        jobs: Sequence[Mapping[str, Any]],
        *,
        first_payload: Mapping[str, Any] | None = None,
    ) -> set[str]:
        """Return still-owned Route jobs when foreground work preempts us."""

        retry_after_epoch = int(time.time())
        released: set[str] = set()
        for index, job in enumerate(jobs):
            payload = (
                dict(first_payload)
                if index == 0 and first_payload is not None
                else dict(job.get("payload", {}))
            )
            try:
                self.store.continue_route_job(
                    str(job.get("job_id", "")),
                    str(job.get("lease_token", "")),
                    payload=payload,
                    retry_after_epoch=retry_after_epoch,
                )
                released.add(str(job.get("job_id", "")))
            except Exception:
                # A completed, deliberately released, expired, or reclaimed
                # claim is already fenced. Cleanup must preserve the original
                # authority-loss signal from the scheduler.
                continue
        return released

    def _process_bound_document(
        self,
        relative_path: str,
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        snapshot: BackgroundSnapshot,
        observed_at: str,
        reactivation_boundaries: Mapping[str, str],
        document_change_event: bool,
        llm_run_budget: ProgressLLMRunBudget,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        if not relative_path:
            return {"status": "skipped", "reason": "unsafe_or_unsupported_document"}
        if blocked_relative_path(relative_path, policies.blocked_patterns):
            return {"status": "skipped", "reason": "blocked_document"}
        candidates = [
            item
            for item in snapshot.hot_attention
            if relative_path in item.bound_document_paths
            and attention_background_authorized(snapshot, item)
        ]
        if not candidates or snapshot.project is None:
            return {"status": "skipped", "reason": "document_not_in_hot_attention"}
        execution_guard()
        root = Path(workspace.root_path).resolve()
        candidate_path = (root / Path(relative_path)).resolve()
        try:
            candidate_path.relative_to(root)
        except ValueError:
            return {"status": "skipped", "reason": "document_outside_workspace"}
        if not candidate_path.is_file():
            return {"status": "unavailable", "reason": "document_missing"}
        execution_guard()
        maximum_bytes = max(1, int(policies.max_read_bytes))
        file_stat = candidate_path.stat()
        if file_stat.st_size > maximum_bytes:
            return {"status": "unavailable", "reason": "document_too_large"}
        raw = candidate_path.read_bytes()
        if len(raw) > maximum_bytes:
            return {"status": "unavailable", "reason": "document_too_large"}
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {"status": "unavailable", "reason": "document_utf8_required"}
        content_hash = sha256_text(text)
        file_observed_at = datetime.fromtimestamp(
            file_stat.st_mtime,
            tz=timezone.utc,
        ).astimezone().isoformat(timespec="seconds")
        source_occurred_at = (
            str(observed_at or now_iso())
            if document_change_event
            else file_observed_at
        )
        bound_ref_by_work_package = {
            item.work_package_id: next(
                ref
                for ref in item.bound_document_refs
                if ref.relative_path == relative_path
            )
            for item in candidates
        }
        observations = [
            (
                item,
                self.store.record_document_observation(
                    project_id=snapshot.project.project_id,
                    owner_user_id=identity.user_id,
                    workspace_id=workspace.workspace_id,
                    work_package_id=item.work_package_id,
                    relative_path=relative_path,
                    content_hash=content_hash,
                ),
            )
            for item in candidates
        ]
        pending_observations = [
            (item, observation)
            for item, observation in observations
            if self.store.document_needs_processing(
                project_id=snapshot.project.project_id,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                work_package_id=item.work_package_id,
                relative_path=relative_path,
                content_hash=content_hash,
            )
        ]
        if not pending_observations:
            return {"status": "unchanged", "content_hash": content_hash}
        baseline_observations: list[tuple[AttentionItem, Mapping[str, Any]]] = []
        processing_observations: list[tuple[AttentionItem, Mapping[str, Any]]] = []
        for item, observation in pending_observations:
            bound_ref = bound_ref_by_work_package[item.work_package_id]
            boundary = str(
                reactivation_boundaries.get(item.work_package_id, "")
            )
            requires_authorization_baseline = (
                self.store.document_authorization_baseline_required(
                    project_id=snapshot.project.project_id,
                    owner_user_id=identity.user_id,
                    workspace_id=workspace.workspace_id,
                    work_package_id=item.work_package_id,
                    relative_path=relative_path,
                )
            )
            is_pre_reactivation = bool(boundary) and not (
                occurred_after_work_package_boundary(
                    source_occurred_at,
                    boundary,
                )
            )
            if (
                is_pre_reactivation
                or requires_authorization_baseline
            ):
                baseline_observations.append((item, observation))
            else:
                processing_observations.append((item, observation))
        for item, observation in baseline_observations:
            self.store.mark_document_processed(
                project_id=snapshot.project.project_id,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                work_package_id=item.work_package_id,
                relative_path=relative_path,
                revision=int(observation["observed_revision"]),
                content_hash=content_hash,
                expected_last_processed_revision=int(
                    observation["expected_last_processed_revision"]
                ),
                expected_last_processed_hash=str(
                    observation["expected_last_processed_hash"]
                ),
                expected_authorization_baseline_required=bool(
                    observation[
                        "expected_authorization_baseline_required"
                    ]
                ),
            )
        if not processing_observations:
            return {
                "status": "baselined",
                "content_hash": content_hash,
                "baselined_work_packages": len(baseline_observations),
            }
        processing_candidates = [
            item for item, _observation in processing_observations
        ]
        document_source_identity = {
            "project_id": snapshot.project.project_id,
            "governed_scope_ref": snapshot.project.governed_scope_ref,
            "workspace_id": workspace.workspace_id,
            "relative_path": relative_path,
        }
        source_ref_id = stable_id(
            "progress-document-source",
            canonical_json(document_source_identity),
        )
        candidate_identity_set = sorted(
            {
                canonical_json(
                    {
                        "workstream_id": item.workstream_id,
                        "feature_id": item.feature_id,
                        "work_package_id": item.work_package_id,
                        "bound_document_revision": (
                            bound_ref_by_work_package[
                                item.work_package_id
                            ].document_revision
                        ),
                        "bound_content_hash": (
                            bound_ref_by_work_package[
                                item.work_package_id
                            ].content_hash
                        ),
                        "document_role": (
                            bound_ref_by_work_package[
                                item.work_package_id
                            ].document_role
                        ),
                    }
                )
                for item in processing_candidates
            }
        )
        candidate_identity_digest = sha256_text(
            canonical_json(candidate_identity_set)
        )
        document_processing_identity = {
            "project_id": snapshot.project.project_id,
            "governed_scope_ref": snapshot.project.governed_scope_ref,
            "source_ref_id": source_ref_id,
            "content_hash": content_hash,
            "catalog_revision": snapshot.project.catalog_revision,
            "candidate_identity_digest": candidate_identity_digest,
        }
        projection_digest = sha256_text(
            canonical_json(document_processing_identity)
        )
        processing_unit_id = stable_id(
            "progress-document-unit",
            canonical_json(document_processing_identity),
        )
        completed_receipts = self.store.completed_processing_receipts(
            processing_unit_id=processing_unit_id,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            project_id=snapshot.project.project_id,
            source_kind="bound_document",
            source_ref_id=source_ref_id,
            source_revision=content_hash,
            source_hash=content_hash,
            projection_digest=projection_digest,
        )
        if completed_receipts is not None:
            return {
                "status": "processed",
                "content_hash": content_hash,
                "baselined_work_packages": len(baseline_observations),
                "receipts": completed_receipts,
            }
        evidence_refs = []
        for item in processing_candidates:
            bound_ref = bound_ref_by_work_package[item.work_package_id]
            evidence_refs.append(
                {
                    "evidence_ref": stable_id(
                        "progress-document-evidence",
                        canonical_json(
                            {
                                "source_ref_id": source_ref_id,
                                "content_hash": content_hash,
                                "bound_revision": bound_ref.document_revision,
                                "document_role": bound_ref.document_role,
                            }
                        ),
                    ),
                    "evidence_kind": "bound_development_document_revision",
                    "digest": content_hash,
                    "observed_at": source_occurred_at,
                    "coverage": [
                        "document_delta",
                        (
                            "bound_revision:"
                            f"{sha256_text(bound_ref.document_revision)}"
                        ),
                        (
                            "document_role:"
                            f"{sha256_text(bound_ref.document_role)}"
                        ),
                        f"bound_content:{bound_ref.content_hash}",
                    ],
                }
            )
        evidence_refs = list(
            {
                item["evidence_ref"]: item for item in evidence_refs
            }.values()
        )
        material = {
            "projection_digest": projection_digest,
            "source_kind": "bound_document",
            "text": text,
            "projected_messages": [],
            "occurred_at": source_occurred_at,
            "evidence_refs": evidence_refs,
        }
        result = self._extract_work_effects(
            processing_unit_id=processing_unit_id,
            source_kind="bound_document",
            source_ref_id=source_ref_id,
            source_revision=content_hash,
            source_hash=content_hash,
            projection_digest=projection_digest,
            material=material,
            identity=identity,
            workspace=workspace,
            snapshot=snapshot,
            candidates=processing_candidates,
            persist=False,
            llm_run_budget=llm_run_budget,
            execution_guard=execution_guard,
        )
        execution_guard()
        receipts = self.store.record_processing_effects(
            processing_unit_id=processing_unit_id,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            project_id=snapshot.project.project_id,
            source_kind="bound_document",
            source_ref_id=source_ref_id,
            source_revision=content_hash,
            source_hash=content_hash,
            projection_digest=projection_digest,
            outbox_messages=result["outbox_messages"],
            document_cursors=[
                {
                    "work_package_id": item.work_package_id,
                    "relative_path": relative_path,
                    "revision": int(observation["observed_revision"]),
                    "content_hash": content_hash,
                    "expected_last_processed_revision": int(
                        observation["expected_last_processed_revision"]
                    ),
                    "expected_last_processed_hash": str(
                        observation["expected_last_processed_hash"]
                    ),
                    "expected_authorization_baseline_required": bool(
                        observation[
                            "expected_authorization_baseline_required"
                        ]
                    ),
                }
                for item, observation in processing_observations
            ],
            no_op_reason="document_has_no_safe_progress_delta",
        )
        return {
            "status": "processed",
            "content_hash": content_hash,
            "baselined_work_packages": len(baseline_observations),
            "receipts": receipts,
        }

    def _drain_history_triage(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        snapshot: BackgroundSnapshot,
        *,
        llm_run_budget: ProgressLLMRunBudget,
        execution_guard: Callable[..., None],
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> dict[str, Any]:
        due = self.conversation_runtime.due_history_triage_work(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        if int(due.get("due_count", 0) or 0) <= 0:
            return {
                "status": "idle",
                "processed": [],
                "continued": [],
                "deferred": [],
                "due": due,
            }
        work_package_candidates = [
            attention_llm_candidate(snapshot, item)
            for item in eligible_background_attention(snapshot)
        ]
        catalog_proposal_authorized = bool(
            snapshot.project is not None
            and snapshot.project.is_maintainer
            and background_participation_active(snapshot)
        )
        if not work_package_candidates and not catalog_proposal_authorized:
            return {
                "status": "idle",
                "processed": [],
                "continued": [],
                "deferred": [],
                "reason": "progress_history_triage_candidates_unavailable",
                "due": due,
            }
        try:
            assert_llm_start_window(progress_llm_timeout_seconds() + 5.0)
        except LLMStartWindowInsufficient as exc:
            return {
                "status": "continued",
                "processed": [],
                "continued": [],
                "deferred": [],
                "reason": progress_llm_defer_reason(exc),
                "due": due,
            }
        batch = self.conversation_runtime.claim_history_triage_batch(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            limit=min(PROGRESS_TRIAGE_BATCH_SIZE, int(due["due_count"])),
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        aggregate: dict[str, Any] = {
            "processed": [],
            "continued": [],
            "deferred": [],
            "released": [],
        }
        statuses: list[str] = []
        for origin_batch in partition_durable_work_by_origin(batch):
            origin_guard = bind_origin_window_guard(
                execution_guard,
                origin_batch[0],
            )
            try:
                result = self._process_history_triage_origin_batch(
                    origin_batch,
                    work_package_candidates=work_package_candidates,
                    catalog_proposal_authorized=(
                        catalog_proposal_authorized
                    ),
                    llm_run_budget=llm_run_budget,
                    due=due,
                    execution_guard=origin_guard,
                )
            except LeaseLostError:
                released_binding_ids = (
                    self._release_cancelled_history_triage_batch(
                        origin_batch
                    )
                )
                origin_window = durable_origin_window_id(origin_batch[0])
                if not origin_window:
                    raise
                execution_guard()
                aggregate["released"].extend(
                    {
                        "binding_id": str(item.get("binding_id", "")),
                        "origin_window_id_hash": (
                            durable_origin_window_id(item)
                        ),
                    }
                    for item in origin_batch
                    if str(item.get("binding_id", ""))
                    in released_binding_ids
                )
                statuses.append("released")
                continue
            statuses.append(str(result["status"]))
            for key in ("processed", "continued", "deferred"):
                aggregate[key].extend(result[key])
        status = (
            "retryable"
            if "retryable" in statuses
            else "partial"
            if any(value in {"partial", "continued"} for value in statuses)
            or (
                "released" in statuses
                and any(value != "released" for value in statuses)
            )
            else "released"
            if statuses and all(value == "released" for value in statuses)
            else "ok"
        )
        return {**aggregate, "status": status, "due": due}

    def _process_history_triage_origin_batch(
        self,
        batch: Sequence[dict[str, Any]],
        *,
        work_package_candidates: Sequence[Mapping[str, Any]],
        catalog_proposal_authorized: bool,
        llm_run_budget: ProgressLLMRunBudget,
        due: Mapping[str, Any],
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        selected: list[dict[str, Any]] = []
        continued: list[dict[str, str]] = []
        deferred: list[dict[str, str]] = []
        for item in batch:
            execution_guard()
            candidate = [*selected, item]
            input_bytes = progress_history_triage_input_bytes(
                candidate,
                work_package_candidates,
                catalog_proposal_authorized,
            )
            if input_bytes > PROGRESS_LLM_MAX_INPUT_BYTES:
                if (
                    progress_history_triage_input_bytes(
                        [item],
                        work_package_candidates,
                        catalog_proposal_authorized,
                    )
                    > PROGRESS_LLM_MAX_INPUT_BYTES
                ):
                    reason = "progress_history_preview_exceeds_input_budget"
                    self.conversation_runtime.defer_history_triage(
                        route_scope=self.route_scope,
                        binding_id=str(item["binding_id"]),
                        lease_token=str(item["lease_token"]),
                        reason=reason,
                        retry_at=history_triage_retry_at(
                            int(item.get("triage_attempts", 1) or 1)
                        ),
                    )
                    deferred.append(
                        {
                            "binding_id": str(item["binding_id"]),
                            "reason": reason,
                        }
                    )
                else:
                    self.conversation_runtime.continue_history_triage(
                        route_scope=self.route_scope,
                        binding_id=str(item["binding_id"]),
                        lease_token=str(item["lease_token"]),
                        retry_at=now_iso(),
                    )
                    continued.append(
                        {
                            "binding_id": str(item["binding_id"]),
                            "reason": "triage_request_byte_budget",
                        }
                    )
                continue
            selected.append(item)
        if not selected:
            return {
                "status": "retryable" if deferred else "continued",
                "processed": [],
                "continued": continued,
                "deferred": deferred,
            }
        try:
            execution_guard()
            llm_run_budget.consume()
            results = self.llm.triage_history_windows(
                selected,
                work_package_candidates,
                catalog_proposal_authorized,
            )
            processed = []
            claimed = {
                str(item["binding_id"]): item for item in selected
            }
            for result in results:
                execution_guard()
                source = claimed[str(result["binding_id"])]
                processed.append(
                    self.conversation_runtime.commit_history_triage(
                        route_scope=self.route_scope,
                        binding_id=str(result["binding_id"]),
                        lease_token=str(source["lease_token"]),
                        preview_digest=str(result["preview_digest"]),
                        decision=str(result["decision"]),
                        work_package_affinity_ids=[
                            str(value)
                            for value in result[
                                "matched_work_package_ids"
                            ]
                        ],
                        catalog_proposal_candidate=bool(
                            result["catalog_proposal_candidate"]
                        ),
                        reason=str(result["reason"]),
                    )
                )
            return {
                "status": "partial" if continued or deferred else "ok",
                "processed": processed,
                "continued": continued,
                "deferred": deferred,
            }
        except LeaseLostError:
            raise
        except (
            ProgressLLMContinuationRequired,
            LLMStartWindowInsufficient,
        ) as exc:
            released: list[dict[str, str]] = list(continued)
            for item in selected:
                self.conversation_runtime.continue_history_triage(
                    route_scope=self.route_scope,
                    binding_id=str(item["binding_id"]),
                    lease_token=str(item["lease_token"]),
                    retry_at=now_iso(),
                )
                released.append(
                    {
                        "binding_id": str(item["binding_id"]),
                        "reason": progress_llm_defer_reason(exc),
                    }
                )
            return {
                "status": "continued",
                "processed": [],
                "continued": released,
                "deferred": deferred,
            }
        except Exception as exc:
            reason = progress_llm_defer_reason(exc)
            for item in selected:
                self.conversation_runtime.defer_history_triage(
                    route_scope=self.route_scope,
                    binding_id=str(item["binding_id"]),
                    lease_token=str(item["lease_token"]),
                    reason=reason,
                    retry_at=history_triage_retry_at(
                        int(item.get("triage_attempts", 1) or 1)
                    ),
                )
            return {
                "status": "retryable",
                "processed": [],
                "continued": continued,
                "deferred": deferred,
                "reason": reason,
                "due": due,
            }

    def _release_cancelled_history_triage_batch(
        self,
        batch: Sequence[Mapping[str, Any]],
    ) -> set[str]:
        """Return still-owned history claims without recording a failure."""

        retry_at = now_iso()
        released: set[str] = set()
        for item in batch:
            binding_id = str(item.get("binding_id", ""))
            try:
                self.conversation_runtime.continue_history_triage(
                    route_scope=self.route_scope,
                    binding_id=binding_id,
                    lease_token=str(item.get("lease_token", "")),
                    retry_at=retry_at,
                )
                released.add(binding_id)
            except Exception:
                # Partial commits and concurrent reclaim are already fenced.
                # Neither should mask the original foreground preemption.
                continue
        return released

    def _drain_projections(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        snapshot: BackgroundSnapshot,
        *,
        reactivation_boundaries: Mapping[str, str],
        llm_run_budget: ProgressLLMRunBudget,
        execution_guard: Callable[..., None],
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> dict[str, Any]:
        due = self.conversation_runtime.due_projection_work(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        if int(due.get("due_count", 0) or 0) <= 0:
            return {
                "status": "idle",
                "processed": [],
                "deferred": [],
                "continued": [],
                "due": due,
            }
        try:
            assert_llm_start_window(progress_llm_timeout_seconds() + 5.0)
        except LLMStartWindowInsufficient as exc:
            return {
                "status": "continued",
                "processed": [],
                "deferred": [],
                "continued": [{"reason": progress_llm_defer_reason(exc)}],
                "due": due,
            }
        batch = self.conversation_runtime.claim_projection_batch(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            limit=PROGRESS_PROJECTION_BATCH_SIZE,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        if not batch:
            return {
                "status": "idle",
                "processed": [],
                "deferred": [],
                "continued": [],
                "due": due,
            }
        processed: list[dict[str, Any]] = []
        deferred: list[dict[str, Any]] = []
        continued: list[dict[str, Any]] = []
        origin_guard = bind_origin_window_guard(
            execution_guard,
            batch[0],
        )
        try:
            lease_context = self.conversation_runtime.projection_batch_lease(
                batch,
                execution_guard=origin_guard,
            )
            with lease_context as batch_guard:
                for projection in batch:
                    batch_guard()
                    processing_unit_id = str(projection["processing_unit_id"])
                    lease_token = str(projection["lease_token"])
                    try:
                        self.conversation_runtime.validate_claimed_projection(
                            projection,
                            route_scope=self.route_scope,
                            owner_user_id=identity.user_id,
                            workspace_id=workspace.workspace_id,
                            endpoint_id=identity.local_device_id,
                            projection_version=PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id,
                        )
                        result = self._process_projection(
                            projection,
                            identity=identity,
                            workspace=workspace,
                            snapshot=snapshot,
                            reactivation_boundaries=reactivation_boundaries,
                            llm_run_budget=llm_run_budget,
                            execution_guard=batch_guard,
                        )
                        batch_guard()
                        self.conversation_runtime.commit_processing_unit(
                            route_scope=self.route_scope,
                            processing_unit_id=processing_unit_id,
                            lease_token=lease_token,
                            target_receipts=list(result["receipts"]),
                            execution_guard=batch_guard,
                        )
                        processed.append(
                            {
                                "processing_unit_id": processing_unit_id,
                                "receipts": result["receipts"],
                            }
                        )
                    except LeaseLostError:
                        raise
                    except (
                        ProgressLLMContinuationRequired,
                        LLMStartWindowInsufficient,
                    ) as exc:
                        retry_at = now_iso()
                        self.conversation_runtime.continue_processing_unit(
                            route_scope=self.route_scope,
                            processing_unit_id=processing_unit_id,
                            lease_token=lease_token,
                            retry_at=retry_at,
                        )
                        continued.append(
                            {
                                "processing_unit_id": processing_unit_id,
                                "reason": progress_llm_defer_reason(exc),
                            }
                        )
                    except Exception as exc:
                        reason = progress_llm_defer_reason(exc)
                        retry_at = (
                            datetime.now(timezone.utc)
                            + timedelta(seconds=PROGRESS_RETRY_SECONDS)
                        ).astimezone().isoformat(timespec="seconds")
                        self.conversation_runtime.defer_processing_unit(
                            route_scope=self.route_scope,
                            processing_unit_id=processing_unit_id,
                            lease_token=lease_token,
                            reason=reason,
                            retry_at=retry_at,
                        )
                        deferred.append(
                            {
                                "processing_unit_id": processing_unit_id,
                                "reason": reason,
                            }
                        )
        except LeaseLostError:
            released_processing_unit_ids = (
                self._release_cancelled_projection_batch(batch)
            )
            origin_window = durable_origin_window_id(batch[0])
            if not origin_window:
                raise
            execution_guard()
            return {
                "status": "released",
                "processed": processed,
                "deferred": deferred,
                "continued": continued,
                "released": [
                    {
                        "processing_unit_id": str(
                            item.get("processing_unit_id", "")
                        ),
                        "origin_window_id_hash": (
                            durable_origin_window_id(item)
                        ),
                    }
                    for item in batch
                    if str(item.get("processing_unit_id", ""))
                    in released_processing_unit_ids
                ],
                "due": due,
            }
        return {
            "status": (
                "partial" if deferred else "continued" if continued else "ok"
            ),
            "processed": processed,
            "deferred": deferred,
            "continued": continued,
            "due": due,
        }

    def _release_cancelled_projection_batch(
        self,
        batch: Sequence[Mapping[str, Any]],
    ) -> set[str]:
        """Return still-owned projections while preserving durable effects."""

        try:
            self.conversation_runtime.release_projection_batch(
                route_scope=self.route_scope,
                projections=batch,
                reason="origin_window_became_active",
            )
        except (
            ConversationLeaseConflict,
            ConversationProcessingConflict,
            KeyError,
        ):
            # A terminal, replaced, or concurrently reclaimed unit no longer
            # owns a live source claim.  The atomic Runtime operation is the
            # only release path; unexpected storage failures remain visible.
            return set()
        return {
            str(item.get("processing_unit_id", "")) for item in batch
        }

    def _process_projection(
        self,
        projection: Mapping[str, Any],
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
        snapshot: BackgroundSnapshot,
        reactivation_boundaries: Mapping[str, str],
        llm_run_budget: ProgressLLMRunBudget,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        execution_guard()
        if snapshot.project is None:
            raise ValueError("progress_project_authority_required")
        completed_receipts = self.store.completed_processing_receipts(
            processing_unit_id=str(projection["processing_unit_id"]),
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            project_id=snapshot.project.project_id,
            source_kind="conversation_window",
            source_ref_id=str(projection["source_ref_id"]),
            source_revision=str(projection["cursor_range"]),
            source_hash=str(projection["projection_digest"]),
            projection_digest=str(projection["projection_digest"]),
        )
        if completed_receipts is not None:
            return {"receipts": completed_receipts}
        raw_material = projection_material(projection)
        if not progress_material_has_factual_evidence(raw_material):
            receipts = self.store.record_processing_effects(
                processing_unit_id=str(projection["processing_unit_id"]),
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                project_id=snapshot.project.project_id,
                source_kind="conversation_window",
                source_ref_id=str(projection["source_ref_id"]),
                source_revision=str(projection["cursor_range"]),
                source_hash=str(projection["projection_digest"]),
                projection_digest=str(projection["projection_digest"]),
                outbox_messages=[],
                no_op_reason="no_reliable_progress_evidence",
            )
            return {"receipts": receipts}
        if (
            raw_material.get("history_projection_mode") == "bounded_preview"
            and not raw_material.get("work_package_affinity_ids")
            and not raw_material.get("catalog_proposal_candidate")
        ):
            receipts = self.store.record_processing_effects(
                processing_unit_id=str(projection["processing_unit_id"]),
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                project_id=snapshot.project.project_id,
                source_kind="conversation_window",
                source_ref_id=str(projection["source_ref_id"]),
                source_revision=str(projection["cursor_range"]),
                source_hash=str(projection["projection_digest"]),
                projection_digest=str(projection["projection_digest"]),
                outbox_messages=[],
                no_op_reason="history_work_package_binding_missing",
            )
            return {"receipts": receipts}
        outbox: list[dict[str, Any]] = []
        history_projection = bool(
            raw_material.get("history_projection_mode") == "bounded_preview"
        )
        catalog_authorized = bool(
            snapshot.project.is_maintainer
            and background_participation_active(snapshot)
            and (
                not history_projection
                or raw_material.get("catalog_proposal_candidate") is True
            )
        )
        recalled_catalog = (
            recall_catalog_candidates(
                raw_material,
                snapshot.catalog_candidates,
            )
            if catalog_authorized
            else []
        )
        eligible_attention = [
            item
            for item in eligible_background_attention(snapshot)
            if occurred_after_work_package_boundary(
                str(projection["occurred_at"]),
                reactivation_boundaries.get(item.work_package_id, ""),
            )
        ]
        candidate_batches = (
            []
            if history_projection
            and not raw_material.get("work_package_affinity_ids")
            else recall_attention_candidate_batches(
                raw_material,
                eligible_attention,
                source_kind="conversation_window",
            )
        )
        selected_attention = [
            item for batch in candidate_batches for item in batch
        ]
        material = bounded_progress_material(
            raw_material,
            candidate_phrases=progress_candidate_phrases(
                recalled_catalog,
                selected_attention,
            ),
        )
        if catalog_authorized:
            catalog_candidate_payloads = [
                catalog_llm_candidate(item) for item in recalled_catalog
            ]
            pending_clarifications = bounded_pending_clarifications(
                snapshot.pending_clarifications
            )
            catalog_material = progress_llm_call_material(
                material,
                phase="catalog",
                candidate_ids=[
                    canonical_json(item)
                    for item in [
                        *catalog_candidate_payloads,
                        *pending_clarifications,
                    ]
                ],
            )
            catalog_material = fit_progress_analysis_material(
                "extract_public_project_work_catalog_proposal",
                catalog_material,
                catalog_candidate_payloads,
                pending_clarifications=pending_clarifications,
            )
            catalog_results = self._load_or_run_llm_shard(
                processing_unit_id=str(projection["processing_unit_id"]),
                projection_digest=str(projection["projection_digest"]),
                phase="catalog",
                material=catalog_material,
                candidate_payloads=[
                    *catalog_candidate_payloads,
                    *pending_clarifications,
                ],
                identity=identity,
                workspace=workspace,
                snapshot=snapshot,
                llm_run_budget=llm_run_budget,
                validate_effects=lambda effects: [
                    build_maintainer_catalog_proposal(
                        effect,
                        processing_unit_id=str(
                            projection["processing_unit_id"]
                        ),
                        source_ref_id=str(projection["source_ref_id"]),
                        source_revision=str(projection["cursor_range"]),
                        source_hash=str(projection["projection_digest"]),
                        occurred_at=str(projection["occurred_at"]),
                        snapshot=snapshot,
                    )
                    for effect in effects
                ],
                invoke=lambda: self.llm.extract_catalog_proposals(
                    material=catalog_material,
                    catalog_candidates=catalog_candidate_payloads,
                    pending_clarifications=pending_clarifications,
                ),
            )
            execution_guard()
            for catalog_result in catalog_results:
                proposal = build_maintainer_catalog_proposal(
                    catalog_result,
                    processing_unit_id=str(
                        projection["processing_unit_id"]
                    ),
                    source_ref_id=str(projection["source_ref_id"]),
                    source_revision=str(projection["cursor_range"]),
                    source_hash=str(projection["projection_digest"]),
                    occurred_at=str(projection["occurred_at"]),
                    snapshot=snapshot,
                )
                if catalog_proposal_is_resultant_no_op(
                    proposal, snapshot
                ):
                    continue
                outbox.append(
                    authority_outbox_message(
                        "catalog_proposal",
                        proposal,
                        snapshot=snapshot,
                    )
                )
        if candidate_batches:
            work_result = self._extract_work_effects(
                processing_unit_id=str(projection["processing_unit_id"]),
                source_kind="conversation_window",
                source_ref_id=str(projection["source_ref_id"]),
                source_revision=str(projection["cursor_range"]),
                source_hash=str(projection["projection_digest"]),
                projection_digest=str(projection["projection_digest"]),
                material=material,
                identity=identity,
                workspace=workspace,
                snapshot=snapshot,
                candidates=eligible_attention,
                candidate_batches=candidate_batches,
                material_is_bounded=True,
                persist=False,
                llm_run_budget=llm_run_budget,
                execution_guard=execution_guard,
            )
            outbox.extend(work_result["outbox_messages"])
        execution_guard()
        receipts = self.store.record_processing_effects(
            processing_unit_id=str(projection["processing_unit_id"]),
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            project_id=snapshot.project.project_id,
            source_kind="conversation_window",
            source_ref_id=str(projection["source_ref_id"]),
            source_revision=str(projection["cursor_range"]),
            source_hash=str(projection["projection_digest"]),
            projection_digest=str(projection["projection_digest"]),
            outbox_messages=outbox,
            no_op_reason="no_safe_progress_effect",
        )
        return {"receipts": receipts}

    def _load_or_run_llm_shard(
        self,
        *,
        processing_unit_id: str,
        projection_digest: str,
        phase: str,
        material: Mapping[str, Any],
        candidate_payloads: Sequence[Mapping[str, Any]],
        identity: Identity,
        workspace: WorkspaceRecord,
        snapshot: BackgroundSnapshot,
        llm_run_budget: ProgressLLMRunBudget,
        validate_effects: Callable[[list[dict[str, Any]]], Any],
        invoke: Callable[[], list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        if snapshot.project is None:
            raise ValueError("progress_project_authority_required")
        operation_id = str(material.get("operation_id", ""))
        candidate_digest = sha256_text(
            canonical_json(
                sorted(canonical_json(dict(item)) for item in candidate_payloads)
            )
        )
        shard_id = stable_id(
            "progress-llm-shard",
            f"{processing_unit_id}:{phase}:{candidate_digest}",
        )
        stored = self.store.load_llm_shard(
            shard_id=shard_id,
            processing_unit_id=processing_unit_id,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            project_id=snapshot.project.project_id,
            projection_digest=projection_digest,
            phase=phase,
            operation_id=operation_id,
            candidate_digest=candidate_digest,
        )
        if stored is not None:
            try:
                effects = stored.get("effects")
                if not isinstance(effects, list) or any(
                    not isinstance(item, dict) for item in effects
                ):
                    raise ValueError("progress_llm_shard_effects_invalid")
                replayed_effects = [dict(item) for item in effects]
                validate_effects(replayed_effects)
            except (
                KeyError,
                TypeError,
                ValueError,
                PublicProjectWorkContractError,
                PublicProjectWorkProgressLLMError,
            ):
                self.store.discard_llm_shard(
                    shard_id=shard_id,
                    processing_unit_id=processing_unit_id,
                    owner_user_id=identity.user_id,
                    workspace_id=workspace.workspace_id,
                    project_id=snapshot.project.project_id,
                    projection_digest=projection_digest,
                    phase=phase,
                    operation_id=operation_id,
                    candidate_digest=candidate_digest,
                )
            else:
                return replayed_effects
        llm_run_budget.consume()
        effects = invoke()
        if not isinstance(effects, list) or any(
            not isinstance(item, dict) for item in effects
        ):
            raise ValueError("progress_llm_shard_effects_invalid")
        normalized_effects = [dict(item) for item in effects]
        validate_effects(normalized_effects)
        recorded = self.store.record_llm_shard(
            shard_id=shard_id,
            processing_unit_id=processing_unit_id,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            project_id=snapshot.project.project_id,
            projection_digest=projection_digest,
            phase=phase,
            operation_id=operation_id,
            candidate_digest=candidate_digest,
            result={"effects": normalized_effects},
        )
        replay = recorded.get("effects")
        if not isinstance(replay, list):
            raise ValueError("progress_llm_shard_effects_invalid")
        replayed_effects = [dict(item) for item in replay]
        validate_effects(replayed_effects)
        return replayed_effects

    def _extract_work_effects(
        self,
        *,
        processing_unit_id: str,
        source_kind: str,
        source_ref_id: str,
        source_revision: str,
        source_hash: str,
        projection_digest: str,
        material: Mapping[str, Any],
        identity: Identity,
        workspace: WorkspaceRecord,
        snapshot: BackgroundSnapshot,
        candidates: Sequence[AttentionItem],
        candidate_batches: Sequence[Sequence[AttentionItem]] | None = None,
        material_is_bounded: bool = False,
        persist: bool = True,
        llm_run_budget: ProgressLLMRunBudget,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        guard = execution_guard or (lambda: None)
        guard()
        if snapshot.project is None:
            raise ValueError("progress_project_authority_required")
        if str(material.get("projection_digest", "")) != projection_digest:
            raise ValueError("progress_llm_material_projection_digest_mismatch")
        if persist:
            completed_receipts = self.store.completed_processing_receipts(
                processing_unit_id=processing_unit_id,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                project_id=snapshot.project.project_id,
                source_kind=source_kind,
                source_ref_id=source_ref_id,
                source_revision=source_revision,
                source_hash=source_hash,
                projection_digest=projection_digest,
            )
            if completed_receipts is not None:
                return {"receipts": completed_receipts}
        resolved_batches = (
            [list(batch) for batch in candidate_batches]
            if candidate_batches is not None
            else recall_attention_candidate_batches(
                material,
                candidates,
                source_kind=source_kind,
            )
        )
        selected_candidates = [
            item for batch in resolved_batches for item in batch
        ]
        llm_material = (
            dict(material)
            if material_is_bounded
            else bounded_progress_material(
                material,
                candidate_phrases=progress_candidate_phrases(
                    (),
                    selected_candidates,
                ),
            )
        )
        extractions: list[dict[str, Any]] = []
        for candidate_batch in resolved_batches:
            guard()
            candidate_payloads = [
                attention_llm_candidate(snapshot, item)
                for item in candidate_batch
            ]
            call_material = progress_llm_call_material(
                llm_material,
                phase="work",
                candidate_ids=[
                    canonical_json(item) for item in candidate_payloads
                ],
            )
            call_material = fit_progress_analysis_material(
                "extract_public_project_work_package_contribution",
                call_material,
                candidate_payloads,
            )
            extractions.extend(
                self._load_or_run_llm_shard(
                    processing_unit_id=processing_unit_id,
                    projection_digest=projection_digest,
                    phase="work",
                    material=call_material,
                    candidate_payloads=candidate_payloads,
                    identity=identity,
                    workspace=workspace,
                    snapshot=snapshot,
                    llm_run_budget=llm_run_budget,
                    validate_effects=lambda effects,
                    candidate_batch=candidate_batch: (
                        self._build_work_outbox_messages(
                            extractions=effects,
                            material=material,
                            selected_candidates=candidate_batch,
                            processing_unit_id=processing_unit_id,
                            source_kind=source_kind,
                            source_ref_id=source_ref_id,
                            source_revision=source_revision,
                            source_hash=source_hash,
                            snapshot=snapshot,
                        )
                    ),
                    invoke=lambda candidate_payloads=candidate_payloads,
                    call_material=call_material: (
                        self.llm.extract_work_package_contributions(
                            material=call_material,
                            attention_candidates=candidate_payloads,
                        )
                    ),
                )
            )
        guard()
        outbox_messages = self._build_work_outbox_messages(
            extractions=extractions,
            material=material,
            selected_candidates=selected_candidates,
            processing_unit_id=processing_unit_id,
            source_kind=source_kind,
            source_ref_id=source_ref_id,
            source_revision=source_revision,
            source_hash=source_hash,
            snapshot=snapshot,
        )
        guard()
        if not persist:
            return {"outbox_messages": outbox_messages}
        receipts = self.store.record_processing_effects(
            processing_unit_id=processing_unit_id,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            project_id=snapshot.project.project_id,
            source_kind=source_kind,
            source_ref_id=source_ref_id,
            source_revision=source_revision,
            source_hash=source_hash,
            projection_digest=projection_digest,
            outbox_messages=outbox_messages,
            no_op_reason="document_has_no_safe_progress_delta",
        )
        return {"receipts": receipts}

    def _build_work_outbox_messages(
        self,
        *,
        extractions: Sequence[Mapping[str, Any]],
        material: Mapping[str, Any],
        selected_candidates: Sequence[AttentionItem],
        processing_unit_id: str,
        source_kind: str,
        source_ref_id: str,
        source_revision: str,
        source_hash: str,
        snapshot: BackgroundSnapshot,
    ) -> list[dict[str, Any]]:
        identities = [
            (
                str(item["matched_feature_id"]),
                str(item["matched_work_package_id"]),
            )
            for item in extractions
        ]
        if len(set(identities)) != len(identities):
            raise ValueError("progress_work_effect_duplicate_across_batches")
        candidate_by_identity = {
            (item.feature_id, item.work_package_id): item
            for item in selected_candidates
        }
        outbox_messages: list[dict[str, Any]] = []
        evidence_by_id = {
            str(item.get("evidence_ref", "")): dict(item)
            for item in material.get("evidence_refs", [])
            if isinstance(item, Mapping) and item.get("evidence_ref")
        }
        for extraction in extractions:
            extraction_identity = (
                str(extraction["matched_feature_id"]),
                str(extraction["matched_work_package_id"]),
            )
            attention = candidate_by_identity.get(extraction_identity)
            if attention is None:
                raise ValueError("progress_work_effect_candidate_out_of_bounds")
            unknown_evidence = set(extraction["evidence_ref_ids"]) - set(
                evidence_by_id
            )
            if unknown_evidence:
                raise ValueError("progress_evidence_ref_out_of_bounds")
            evidence_refs = [
                evidence_by_id[item]
                for item in extraction["evidence_ref_ids"]
                if item in evidence_by_id
            ]
            if source_kind == "bound_document" and evidence_by_id:
                evidence_refs = list(evidence_by_id.values())
            has_contribution = work_effect_has_contribution(extraction)
            has_promotion = extraction["promotion_kind"] != "stay_in_note"
            if not has_contribution and not has_promotion:
                raise ValueError("progress_work_effect_empty")
            validate_progress_effect_evidence(
                extraction,
                source_kind=source_kind,
                evidence_refs=evidence_refs,
                has_contribution=has_contribution,
                has_promotion=has_promotion,
            )
            if has_contribution:
                observation = build_contribution_observation(
                    extraction,
                    attention=attention,
                    source_kind=source_kind,
                    source_ref_id=source_ref_id,
                    source_revision=source_revision,
                    source_hash=source_hash,
                    occurred_at=str(material.get("occurred_at", "")),
                    evidence_refs=evidence_refs,
                    processing_unit_id=processing_unit_id,
                    snapshot=snapshot,
                )
                outbox_messages.append(
                    authority_outbox_message(
                        "work_package_contribution",
                        observation,
                        snapshot=snapshot,
                    )
                )
            if has_promotion:
                proposal = build_member_promotion_proposal(
                    extraction,
                    attention=attention,
                    processing_unit_id=processing_unit_id,
                    source_kind=source_kind,
                    source_ref_id=source_ref_id,
                    source_revision=source_revision,
                    source_hash=source_hash,
                    occurred_at=str(material.get("occurred_at", "")),
                    snapshot=snapshot,
                )
                if catalog_proposal_is_resultant_no_op(
                    proposal, snapshot
                ):
                    continue
                outbox_messages.append(
                    authority_outbox_message(
                        "catalog_proposal",
                        proposal,
                        snapshot=snapshot,
                    )
                )
        return outbox_messages

    def _rebind_current_outbox(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        snapshot: BackgroundSnapshot,
    ) -> dict[str, int]:
        if snapshot.project is None:
            return {"resumed": 0, "terminalized": 0}
        resumed = 0
        terminalized = 0
        suspended = self.store.suspended_outbox(
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
        )
        boundaries = self.store.reactivation_boundaries(
            project_id=snapshot.project.project_id,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            work_package_ids=[
                work_package_id
                for item in suspended
                if (work_package_id := outbox_work_package_id(item))
            ],
        )
        for item in suspended:
            reason = outbox_authority_failure(item, snapshot)
            if not reason:
                reason = outbox_reactivation_failure(item, boundaries)
            if reason and outbox_authority_failure_is_terminal(reason):
                terminalized += int(
                    self.store.terminalize_suspended_outbox(
                        outbox_id=str(item["outbox_id"]),
                        reason=reason,
                    )
                )
            elif not reason:
                resumed += int(
                    self.store.rebind_suspended_outbox(
                        outbox_id=str(item["outbox_id"]),
                    )
                )
        return {"resumed": resumed, "terminalized": terminalized}

    def _drain_outbox(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        snapshot: BackgroundSnapshot,
        *,
        policies: LocalPolicies,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        policy_reason = (
            "team_broker_disabled"
            if not policies.team_broker_enabled
            else "upload_disabled"
            if not policies.upload_enabled
            else "share_disabled"
            if not policies.share_enabled
            else ""
        )
        if policy_reason:
            suspended_count = self.store.suspend_workspace_outbox(
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                reason=policy_reason,
            )
            return {
                "claimed": 0,
                "terminal": [],
                "awaiting_receipt": [],
                "suspended": [
                    {"reason": policy_reason, "count": suspended_count}
                ],
                "retryable": [],
            }
        claimed = self.store.claim_due_outbox(
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            limit=PROGRESS_OUTBOX_BATCH_SIZE,
        )
        terminal: list[dict[str, Any]] = []
        awaiting: list[dict[str, Any]] = []
        suspended: list[dict[str, Any]] = []
        retryable: list[dict[str, Any]] = []
        boundaries = (
            self.store.reactivation_boundaries(
                project_id=snapshot.project.project_id,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                work_package_ids=[
                    work_package_id
                    for item in claimed
                    if (work_package_id := outbox_work_package_id(item))
                ],
            )
            if snapshot.project is not None
            else {}
        )
        for index, item in enumerate(claimed):
            outbox_id = str(item["outbox_id"])
            lease_token = str(item["lease_token"])
            response_phase = "not_started"
            try:
                execution_guard()
                reason = outbox_authority_failure(item, snapshot)
                if not reason:
                    reason = outbox_reactivation_failure(item, boundaries)
                if reason:
                    if outbox_authority_failure_is_terminal(reason):
                        self.store.mark_outbox_terminal(
                            outbox_id=outbox_id,
                            lease_token=lease_token,
                            terminal_status="conflict",
                            receipt={
                                "status": "conflict",
                                "reason": reason,
                                "local_authority_rejection": True,
                            },
                        )
                        terminal.append(
                            {
                                "outbox_id": outbox_id,
                                "terminal_status": "conflict",
                                "reason": reason,
                            }
                        )
                    else:
                        self.store.suspend_outbox(
                            outbox_id=outbox_id,
                            lease_token=lease_token,
                            reason=reason,
                        )
                        suspended.append(
                            {"outbox_id": outbox_id, "reason": reason}
                        )
                    continue
                response_phase = "receipt_lookup"
                existing = self.background_port.get_submission_receipt(
                    project_id=str(item["project_id"]),
                    message_id=str(item["message_id"]),
                    payload_hash=str(item["payload_hash"]),
                )
                execution_guard()
                receipt_state = normalize_receipt_lookup(existing)
                if receipt_state is not None:
                    validate_outbox_terminal_receipt(
                        item,
                        receipt_state["receipt"],
                    )
                    self.store.mark_outbox_terminal(
                        outbox_id=outbox_id,
                        lease_token=lease_token,
                        terminal_status=receipt_state["terminal_status"],
                        receipt=receipt_state["receipt"],
                    )
                    terminal.append(
                        {"outbox_id": outbox_id, **receipt_state}
                    )
                    continue
                payload = dict(item["payload"])
                execution_guard()
                response_phase = "submission_call"
                if item["message_kind"] == "catalog_proposal":
                    response = self.background_port.submit_catalog_proposal(payload)
                else:
                    response = self.background_port.submit_work_package_contribution(
                        payload
                    )
                execution_guard()
                response_phase = "submission_response"
                submission = normalize_submission_response(response)
                validate_outbox_terminal_receipt(
                    item,
                    submission["receipt"],
                )
                self.store.mark_outbox_terminal(
                    outbox_id=outbox_id,
                    lease_token=lease_token,
                    terminal_status=submission["terminal_status"],
                    receipt=submission["receipt"],
                )
                terminal.append({"outbox_id": outbox_id, **submission})
            except LeaseLostError:
                self._release_cancelled_outbox_batch(
                    claimed[index:],
                    first_response_phase=response_phase,
                )
                raise
            except HTTPError as exc:
                disposition, terminal_status = classify_outbox_http_error(exc)
                reason = f"HTTPError:{exc.code}"
                if disposition == "terminal":
                    self.store.mark_outbox_terminal(
                        outbox_id=outbox_id,
                        lease_token=lease_token,
                        terminal_status=terminal_status,
                        receipt={
                            "status": terminal_status,
                            "reason": reason,
                        },
                    )
                    terminal.append(
                        {
                            "outbox_id": outbox_id,
                            "terminal_status": terminal_status,
                            "reason": reason,
                        }
                    )
                elif disposition == "suspend":
                    self.store.suspend_outbox(
                        outbox_id=outbox_id,
                        lease_token=lease_token,
                        reason="central_authorization_changed",
                    )
                    suspended.append(
                        {
                            "outbox_id": outbox_id,
                            "reason": "central_authorization_changed",
                        }
                    )
                else:
                    self.store.defer_outbox(
                        outbox_id=outbox_id,
                        lease_token=lease_token,
                        reason=reason,
                        retry_after_epoch=(
                            int(time.time()) + PROGRESS_RETRY_SECONDS
                        ),
                    )
                    retryable.append(
                        {"outbox_id": outbox_id, "reason": reason}
                    )
            except PermissionError as exc:
                reason = f"{type(exc).__name__}:{exc}"[:500]
                self.store.mark_outbox_terminal(
                    outbox_id=outbox_id,
                    lease_token=lease_token,
                    terminal_status="conflict",
                    receipt={"status": "conflict", "reason": reason},
                )
                terminal.append(
                    {
                        "outbox_id": outbox_id,
                        "terminal_status": "conflict",
                        "reason": reason,
                    }
                )
            except Exception as exc:
                reason = f"{type(exc).__name__}:{exc}"[:500]
                if response_phase in {
                    "submission_call",
                    "submission_response",
                }:
                    retry_after = int(time.time()) + PROGRESS_RETRY_SECONDS
                    self.store.mark_outbox_awaiting_receipt(
                        outbox_id=outbox_id,
                        lease_token=lease_token,
                        retry_after_epoch=retry_after,
                    )
                    awaiting.append(
                        {
                            "outbox_id": outbox_id,
                            "retry_after_epoch": retry_after,
                            "reason": reason,
                        }
                    )
                else:
                    self.store.defer_outbox(
                        outbox_id=outbox_id,
                        lease_token=lease_token,
                        reason=reason,
                        retry_after_epoch=(
                            int(time.time()) + PROGRESS_RETRY_SECONDS
                        ),
                    )
                    retryable.append(
                        {"outbox_id": outbox_id, "reason": reason}
                    )
        return {
            "claimed": len(claimed),
            "terminal": terminal,
            "awaiting_receipt": awaiting,
            "suspended": suspended,
            "retryable": retryable,
        }

    def _release_cancelled_outbox_batch(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        first_response_phase: str,
    ) -> None:
        """Release outbox claims without risking a duplicate submission."""

        retry_after_epoch = int(time.time())
        for index, item in enumerate(items):
            outbox_id = str(item.get("outbox_id", ""))
            lease_token = str(item.get("lease_token", ""))
            submission_may_have_reached_central = bool(
                index == 0
                and first_response_phase
                in {"submission_call", "submission_response"}
            )
            try:
                if submission_may_have_reached_central:
                    self.store.mark_outbox_awaiting_receipt(
                        outbox_id=outbox_id,
                        lease_token=lease_token,
                        retry_after_epoch=retry_after_epoch,
                    )
                else:
                    self.store.defer_outbox(
                        outbox_id=outbox_id,
                        lease_token=lease_token,
                        reason="foreground_preempted",
                        retry_after_epoch=retry_after_epoch,
                    )
            except Exception:
                # Terminal, released, expired, or reclaimed claims are fenced.
                continue

    def _suspend(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        reason: str,
    ) -> dict[str, Any]:
        try:
            return self.conversation_runtime.suspend_adoption(
                route_scope=self.route_scope,
                identity=identity,
                workspace=workspace,
                reason=reason,
            )
        except Exception as exc:
            return {
                "status": "not_suspended",
                "reason": f"{type(exc).__name__}:{exc}"[:500],
            }

    def _skipped(self, event: ContextEvent, reason: str) -> dict[str, Any]:
        return {
            "status": "skipped",
            "route_scope": self.route_scope,
            "route_action": "no_op",
            "event_action": event.action,
            "reason": reason,
            "runtime_summary": {"registered": 0, "llm_calls": 0, "central_calls": 0},
        }

    def _disabled_result(
        self,
        reason: str,
        adoption: Mapping[str, Any],
    ) -> dict[str, Any]:
        return {
            "status": "disabled",
            "route_scope": self.route_scope,
            "reason": reason,
            "adoption": dict(adoption),
            "runnable_backlog": False,
        }


def safe_event_payload(event: ContextEvent) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for field in SAFE_EVENT_PAYLOAD_FIELDS:
        if field not in event.payload:
            continue
        value = event.payload[field]
        if isinstance(value, bool):
            safe[field] = value
        elif isinstance(value, int) and not isinstance(value, bool):
            safe[field] = value
        elif isinstance(value, str):
            safe[field] = value[:1000]
    if event.action == "agent_document_candidate_changed":
        safe["relative_path"] = safe_relative_document_path(
            str(event.payload.get("relative_path", ""))
        )
        safe.pop("file_path", None)
    safe["raw_text_included"] = False
    return safe


def progress_governance_event_from_job(
    job: Mapping[str, Any],
    *,
    identity: Identity,
    workspace: WorkspaceRecord,
) -> ContextEvent:
    if str(job.get("owner_user_id", "")) != identity.user_id:
        raise ValueError("progress_window_job_owner_mismatch")
    if str(job.get("workspace_id", "")) != workspace.workspace_id:
        raise ValueError("progress_window_job_workspace_mismatch")
    if str(job.get("event_action", "")) != (
        "agent_window_long_silence_observed"
    ):
        raise ValueError("progress_window_job_action_invalid")
    payload = job.get("payload")
    if not isinstance(payload, Mapping):
        raise ValueError("progress_window_job_payload_invalid")
    return ContextEvent(
        actor_user_id=identity.user_id,
        action="agent_window_long_silence_observed",
        source=str(job.get("event_source", "")),
        workspace_path=workspace.root_path,
        activation="observed_context",
        payload=dict(payload),
        created_at=str(job.get("event_created_at", "")),
    )


def projection_material(projection: Mapping[str, Any]) -> dict[str, Any]:
    projection_digest = str(projection["projection_digest"])
    occurred_at = str(projection["occurred_at"])
    projected_messages: list[dict[str, Any]] = []
    evidence_refs: list[dict[str, Any]] = []
    text_evidence_ref_ids: list[str] = []
    raw_projected_messages = projection.get("projected_messages", [])
    has_projected_message_records = bool(
        isinstance(raw_projected_messages, list)
        and any(isinstance(item, Mapping) for item in raw_projected_messages)
    )
    for item in raw_projected_messages:
        if not isinstance(item, Mapping):
            continue
        role = str(item.get("role", ""))
        claimed_evidence_role = str(
            item.get("evidence_role", "context_only")
        )
        evidence_role = (
            AGENT_PROGRESS_EVIDENCE_ROLE
            if role == "assistant"
            else "owner_statement"
            if role == "user" and claimed_evidence_role == "owner_statement"
            else "context_only"
        )
        text = str(item.get("text", ""))
        if not progress_message_text_is_reliable(text):
            continue
        cursor = int(item.get("cursor", 0) or 0)
        content_hash = str(item.get("content_hash", "")) or sha256_text(text)
        timestamp = str(item.get("timestamp", "")) or occurred_at
        evidence_ref = stable_id(
            "conversation-message-evidence",
            f"{projection_digest}:{cursor}:{content_hash}:{evidence_role}",
        )
        projected_messages.append(
            {
                "cursor": cursor,
                "role": role,
                "text": text,
                "content_hash": content_hash,
                "timestamp": timestamp,
                "evidence_role": evidence_role,
                "evidence_ref": evidence_ref,
            }
        )
        evidence_refs.append(
            {
                "evidence_ref": evidence_ref,
                "evidence_kind": "conversation_message",
                "digest": sha256_text(text),
                "observed_at": timestamp,
                "coverage": [
                    f"evidence_role:{evidence_role}",
                    f"speaker_role:{role or 'unknown'}",
                ],
            }
        )
        if evidence_role == "owner_statement":
            text_evidence_ref_ids.append(evidence_ref)
    owner_text = "\n\n".join(
        str(item["text"])
        for item in projected_messages
        if str(item.get("evidence_role", "")) == "owner_statement"
    ).strip()
    if not has_projected_message_records:
        fallback_owner_text = str(projection["text"])
        if progress_message_text_is_reliable(fallback_owner_text):
            owner_text = fallback_owner_text.strip()
    if owner_text and not text_evidence_ref_ids:
        evidence_ref = stable_id(
            "conversation-owner-evidence",
            f"{projection_digest}:{sha256_text(owner_text)}",
        )
        text_evidence_ref_ids.append(evidence_ref)
        evidence_refs.append(
            {
                "evidence_ref": evidence_ref,
                "evidence_kind": "conversation_owner_projection",
                "digest": sha256_text(owner_text),
                "observed_at": occurred_at,
                "coverage": [
                    "evidence_role:owner_statement",
                    "speaker_role:user",
                ],
            }
        )
    coverage = projection.get("coverage", {})
    if not isinstance(coverage, Mapping):
        raise ValueError("progress_projection_coverage_invalid")
    raw_affinity_ids = coverage.get("work_package_affinity_ids", [])
    if not isinstance(raw_affinity_ids, list) or any(
        not isinstance(item, str) or not item.strip()
        for item in raw_affinity_ids
    ):
        raise ValueError("progress_work_package_affinity_invalid")
    work_package_affinity_ids = list(
        dict.fromkeys(str(item) for item in raw_affinity_ids)
    )
    if len(work_package_affinity_ids) != len(raw_affinity_ids):
        raise ValueError("progress_work_package_affinity_duplicate")
    if len(work_package_affinity_ids) > PROGRESS_WORK_CANDIDATE_BATCH_SIZE:
        raise ValueError("progress_work_package_affinity_limit_exceeded")
    catalog_proposal_candidate = coverage.get(
        "catalog_proposal_candidate", False
    )
    if not isinstance(catalog_proposal_candidate, bool):
        raise ValueError("progress_catalog_proposal_candidate_invalid")
    return {
        "projection_digest": projection_digest,
        "source_kind": "conversation_window",
        "text": owner_text,
        "text_evidence_ref_ids": text_evidence_ref_ids,
        "projected_messages": projected_messages,
        "occurred_at": occurred_at,
        "evidence_refs": evidence_refs,
        "work_package_affinity_ids": work_package_affinity_ids,
        "catalog_proposal_candidate": catalog_proposal_candidate,
        "history_projection_mode": str(
            coverage.get("history_projection_mode", "")
        ),
    }


def progress_message_text_is_reliable(text: str) -> bool:
    """Reject damaged conversation text before it can become factual evidence."""

    value = str(text).strip()
    if not value or "\ufffd" in value or "\x00" in value:
        return False
    cjk_question_edges = len(
        re.findall(r"[\u3400-\u9fff]\?|\?[\u3400-\u9fff]", value)
    )
    mojibake_signals = {
        character
        for character in value
        if character in MOJIBAKE_SIGNAL_CHARS
    }
    return not (
        cjk_question_edges >= 2
        and len(mojibake_signals) >= 2
    )


def progress_material_has_factual_evidence(
    material: Mapping[str, Any],
) -> bool:
    return any(
        str(item.get("evidence_role", ""))
        in {"owner_statement", AGENT_PROGRESS_EVIDENCE_ROLE}
        for item in material.get("projected_messages", [])
        if isinstance(item, Mapping)
    ) or bool(material.get("text_evidence_ref_ids"))


def bounded_progress_material(
    material: Mapping[str, Any],
    *,
    candidate_phrases: Sequence[str],
) -> dict[str, Any]:
    """Build the only material shape allowed to cross the LLM boundary.

    Candidate recall runs against the complete local projection first.  The
    provider receives bounded owner excerpts plus separately attributed Agent
    reports and context-only excerpts. Every factual conversation excerpt has
    an opaque evidence ref so the engineering layer, rather than the LLM, owns
    the final provenance and risk flags.
    """

    phrases = tuple(
        value
        for item in candidate_phrases
        if (value := str(item).strip())
    )
    source_kind = str(material.get("source_kind", ""))
    raw_messages = [
        dict(item)
        for item in material.get("projected_messages", [])
        if isinstance(item, Mapping)
    ]
    if source_kind == "bound_document":
        owner_text = _bounded_relevant_excerpt(
            str(material.get("text", "")),
            phrases,
            PROGRESS_DOCUMENT_MATERIAL_BYTES,
        )
        context_messages: list[dict[str, Any]] = []
    else:
        owner_messages = [
            item
            for item in raw_messages
            if str(item.get("evidence_role", "")) == "owner_statement"
        ]
        selected_owner = _bounded_message_excerpts(
            owner_messages,
            phrases=phrases,
            total_bytes=PROGRESS_OWNER_MATERIAL_BYTES,
            per_message_bytes=PROGRESS_MESSAGE_EXCERPT_BYTES,
        )
        owner_text = "\n\n".join(
            str(item.get("text", "")) for item in selected_owner
        ).strip()
        if not owner_text:
            owner_text = _bounded_relevant_excerpt(
                str(material.get("text", "")),
                phrases,
                PROGRESS_OWNER_MATERIAL_BYTES,
            )
        context_messages = _bounded_message_excerpts(
            [
                item
                for item in raw_messages
                if str(item.get("evidence_role", "context_only"))
                != "owner_statement"
            ],
            phrases=phrases,
            total_bytes=PROGRESS_CONTEXT_MATERIAL_BYTES,
            per_message_bytes=min(
                1_200,
                PROGRESS_MESSAGE_EXCERPT_BYTES,
            ),
        )
    selected_text_ref_ids = (
        [
            str(item.get("evidence_ref", ""))
            for item in selected_owner
            if str(item.get("evidence_ref", ""))
        ]
        if source_kind != "bound_document" and selected_owner
        else [
            str(item)
            for item in material.get("text_evidence_ref_ids", [])
            if str(item)
        ]
    )
    selected_message_ref_ids = {
        str(item.get("evidence_ref", ""))
        for item in context_messages
        if str(item.get("evidence_ref", ""))
    }
    selected_evidence_ref_ids = {
        *selected_text_ref_ids,
        *selected_message_ref_ids,
    }
    evidence_refs = [
        dict(item)
        for item in material.get("evidence_refs", [])
        if isinstance(item, Mapping)
        and (
            source_kind == "bound_document"
            or str(item.get("evidence_ref", ""))
            in selected_evidence_ref_ids
        )
    ][:20]
    bounded = {
        "projection_digest": str(material.get("projection_digest", "")),
        "source_kind": source_kind,
        "text": owner_text,
        "text_evidence_ref_ids": selected_text_ref_ids,
        "projected_messages": context_messages,
        "occurred_at": str(material.get("occurred_at", "")),
        "evidence_refs": evidence_refs,
        "work_package_affinity_ids": [
            str(item)
            for item in material.get("work_package_affinity_ids", [])
            if str(item)
        ],
        "catalog_proposal_candidate": bool(
            material.get("catalog_proposal_candidate", False)
        ),
        "history_projection_mode": str(
            material.get("history_projection_mode", "")
        ),
        "material_policy": "bounded_progress_evidence.v2",
    }
    if material.get("operation_id"):
        bounded["operation_id"] = str(material["operation_id"])
    return bounded


def _bounded_message_excerpts(
    messages: Sequence[Mapping[str, Any]],
    *,
    phrases: Sequence[str],
    total_bytes: int,
    per_message_bytes: int,
) -> list[dict[str, Any]]:
    if not messages or total_bytes <= 0:
        return []
    deduplicated: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for item in messages:
        key = (
            int(item.get("cursor", 0) or 0),
            str(item.get("content_hash", "")),
        )
        if key in seen:
            continue
        seen.add(key)
        deduplicated.append(dict(item))
    strong = [
        index
        for index, item in enumerate(deduplicated)
        if _contains_candidate_phrase(str(item.get("text", "")), phrases)
    ]
    fallback = list(range(len(deduplicated) - 1, -1, -1))
    priority = list(dict.fromkeys([*strong, *fallback, 0]))
    chosen: dict[int, dict[str, Any]] = {}
    remaining = max(0, int(total_bytes))
    for index in priority:
        if remaining <= 0:
            break
        item = dict(deduplicated[index])
        excerpt = _bounded_relevant_excerpt(
            str(item.get("text", "")),
            phrases,
            min(per_message_bytes, remaining),
        )
        if not excerpt:
            continue
        item["text"] = excerpt
        item["evidence_role"] = str(
            item.get("evidence_role", "context_only")
        )
        chosen[index] = item
        remaining -= len(excerpt.encode("utf-8"))
    return [chosen[index] for index in sorted(chosen)]


def _contains_candidate_phrase(
    text: str,
    phrases: Sequence[str],
) -> bool:
    folded = str(text).casefold()
    normalized = _normalized_recall_text(text)
    return any(
        phrase.casefold() in folded
        or (
            (normalized_phrase := _normalized_recall_phrase(phrase))
            and _recall_phrase_occurs(normalized_phrase, normalized)
        )
        for phrase in phrases
        if phrase
    )


def _bounded_relevant_excerpt(
    text: str,
    phrases: Sequence[str],
    maximum_bytes: int,
) -> str:
    value = str(text).strip()
    limit = max(0, int(maximum_bytes))
    if not value or limit <= 0:
        return ""
    if len(value.encode("utf-8")) <= limit:
        return value
    folded = value.casefold()
    positions = [
        position
        for phrase in phrases
        if phrase and (position := folded.find(phrase.casefold())) >= 0
    ]
    if positions:
        position = min(positions)
        radius = max(64, limit // 4)
        start = max(0, position - radius)
        return _clip_utf8(value[start:], limit)
    marker = "\n…\n"
    marker_bytes = len(marker.encode("utf-8"))
    if limit <= marker_bytes + 8:
        return _clip_utf8(value, limit)
    head_limit = int((limit - marker_bytes) * 0.65)
    tail_limit = limit - marker_bytes - head_limit
    return _clip_utf8(
        _clip_utf8(value, head_limit)
        + marker
        + _clip_utf8_tail(value, tail_limit),
        limit,
    )


def _clip_utf8(value: str, maximum_bytes: int) -> str:
    encoded = str(value).encode("utf-8")
    if len(encoded) <= maximum_bytes:
        return str(value)
    return encoded[: max(0, int(maximum_bytes))].decode(
        "utf-8", errors="ignore"
    )


def _clip_utf8_tail(value: str, maximum_bytes: int) -> str:
    if maximum_bytes <= 0:
        return ""
    encoded = str(value).encode("utf-8")
    if len(encoded) <= maximum_bytes:
        return str(value)
    return encoded[-max(0, int(maximum_bytes)) :].decode(
        "utf-8", errors="ignore"
    )


def progress_candidate_phrases(
    catalog_candidates: Sequence[CatalogObjectCandidate],
    attention_candidates: Sequence[AttentionItem],
) -> list[str]:
    return list(
        dict.fromkeys(
            value
            for item in catalog_candidates
            for value in (
                item.stable_object_id,
                item.title,
                *item.aliases,
            )
            if value
        )
    ) + list(
        dict.fromkeys(
            value
            for item in attention_candidates
            for value in (
                item.work_package_id,
                item.title,
                *item.aliases,
            )
            if value
        )
    )


def progress_llm_call_material(
    material: Mapping[str, Any],
    *,
    phase: str,
    candidate_ids: Sequence[str],
) -> dict[str, Any]:
    projection_digest = str(material.get("projection_digest", ""))
    if not projection_digest:
        raise ValueError("progress_llm_material_projection_digest_required")
    candidate_digest = sha256_text(
        canonical_json(sorted(str(item) for item in candidate_ids))
    )
    result = {
        **dict(material),
        "operation_id": stable_id(
            "progress-llm-operation",
            f"{projection_digest}:{phase}:{candidate_digest}",
        ),
    }
    if phase == "catalog":
        result["catalog_patch_allowed_fields"] = {
            target_kind: sorted(
                catalog_patch_allowed_fields(target_kind)
            )
            for target_kind in ("workstream", "feature", "work_package")
        }
    return result


def fit_progress_analysis_material(
    task: str,
    material: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    *,
    pending_clarifications: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Shrink only optional excerpts until the exact provider body fits."""

    for owner_bytes, context_bytes in (
        (PROGRESS_OWNER_MATERIAL_BYTES, PROGRESS_CONTEXT_MATERIAL_BYTES),
        (6_000, 2_000),
        (2_400, 800),
        (800, 0),
    ):
        bounded_messages = _bounded_message_excerpts(
            [
                dict(item)
                for item in material.get("projected_messages", [])
                if isinstance(item, Mapping)
            ],
            phrases=(),
            total_bytes=context_bytes,
            per_message_bytes=min(800, max(1, context_bytes)),
        )
        kept_evidence_ref_ids = {
            str(item)
            for item in material.get("text_evidence_ref_ids", [])
            if str(item)
        } | {
            str(item.get("evidence_ref", ""))
            for item in bounded_messages
            if str(item.get("evidence_ref", ""))
        }
        candidate_material = {
            **dict(material),
            "text": _bounded_relevant_excerpt(
                str(material.get("text", "")),
                (),
                owner_bytes,
            ),
            "projected_messages": bounded_messages,
            "evidence_refs": [
                dict(item)
                for item in material.get("evidence_refs", [])
                if isinstance(item, Mapping)
                and (
                    str(material.get("source_kind", "")) == "bound_document"
                    or str(item.get("evidence_ref", ""))
                    in kept_evidence_ref_ids
                )
            ],
        }
        if (
            progress_analysis_input_bytes(
                task,
                candidate_material,
                candidates,
                pending_clarifications=pending_clarifications,
            )
            <= PROGRESS_LLM_MAX_INPUT_BYTES
        ):
            return candidate_material
    raise ValueError("progress_llm_candidate_closure_exceeds_input_budget")


def catalog_llm_candidate(
    item: CatalogObjectCandidate,
) -> dict[str, Any]:
    return {
        "object_kind": item.object_kind,
        "workstream_id": item.workstream_id,
        "feature_id": item.feature_id,
        "work_package_id": item.work_package_id,
        "title": _clip_utf8(item.title, 160),
        "aliases": [
            _clip_utf8(value, 64) for value in item.aliases[:4]
        ],
        "goal_and_boundary": _clip_utf8(item.goal_and_boundary, 256),
        "business_lifecycle": item.business_lifecycle,
        "allowed_set_fields": sorted(
            catalog_patch_allowed_fields(item.object_kind)
        ),
        "planned_stage_ids": [
            _clip_utf8(value, 64) for value in item.planned_stage_ids[:8]
        ],
    }


def bounded_pending_clarifications(
    values: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    return [
        {
            "clarification_id": str(item.get("clarification_id", "")),
            "target_ref": str(item.get("target_ref", "")),
            "missing_fact": _clip_utf8(
                str(item.get("missing_fact", "")),
                320,
            ),
            "expires_at": str(item.get("expires_at", "")),
        }
        for item in values[:8]
    ]


def progress_adoption_lookback_days(
    reactivation_state: Mapping[str, Any],
) -> int:
    return 0 if bool(reactivation_state.get("ever_adopted")) else PROGRESS_LOOKBACK_DAYS


def recall_attention_candidate_batches(
    material: Mapping[str, Any],
    candidates: Sequence[AttentionItem],
    *,
    source_kind: str,
) -> list[list[AttentionItem]]:
    if not candidates:
        return []
    if source_kind == "bound_document":
        selected = list(candidates)
        ambiguous_groups: list[frozenset[str]] = []
    else:
        affinity_ids = {
            str(item)
            for item in material.get("work_package_affinity_ids", [])
            if str(item)
        }
        if affinity_ids:
            selected = [
                item
                for item in candidates
                if item.work_package_id in affinity_ids
            ]
            ambiguous_groups = []
        else:
            recalled, ambiguous_groups, required = _recall_candidates(
                material,
                candidates,
                limit=PROGRESS_WORK_CANDIDATE_BATCH_SIZE,
                identity=lambda item: item.work_package_id,
                phrases=lambda item: (
                    item.work_package_id,
                    item.title,
                    *item.aliases,
                ),
                expand_required=True,
            )
            selected = [
                item
                for item in recalled
                if item.work_package_id in required
            ]
            ambiguous_groups = [
                group
                for group in ambiguous_groups
                if group.issubset(required)
            ]
        if not selected:
            return []
    return _pack_candidate_batches(
        selected,
        ambiguous_groups,
        identity=lambda item: item.work_package_id,
        limit=PROGRESS_WORK_CANDIDATE_BATCH_SIZE,
    )


def recall_catalog_candidates(
    material: Mapping[str, Any],
    candidates: Sequence[CatalogObjectCandidate],
) -> list[CatalogObjectCandidate]:
    selected, _ambiguous_groups, required_identities = _recall_candidates(
        material,
        candidates,
        limit=PROGRESS_CATALOG_CANDIDATE_LIMIT,
        identity=lambda item: (
            f"{item.object_kind}:{item.stable_object_id}"
        ),
        phrases=lambda item: (
            item.stable_object_id,
            item.title,
            *item.aliases,
        ),
        expand_required=False,
    )
    by_feature = {
        item.feature_id: item
        for item in candidates
        if item.object_kind == "feature"
    }
    by_workstream = {
        item.workstream_id: item
        for item in candidates
        if item.object_kind == "workstream"
    }
    by_key = {
        (item.object_kind, item.stable_object_id): item
        for item in candidates
    }

    def candidate_closure(
        item: CatalogObjectCandidate,
    ) -> set[tuple[str, str]]:
        keys = {(item.object_kind, item.stable_object_id)}
        feature: CatalogObjectCandidate | None = None
        if item.object_kind == "work_package":
            feature = by_feature.get(item.feature_id)
            if feature is None:
                raise ValueError("progress_catalog_parent_feature_missing")
            keys.add((feature.object_kind, feature.stable_object_id))
        if item.object_kind == "feature":
            feature = item
        if feature is not None and feature.workstream_id:
            workstream = by_workstream.get(feature.workstream_id)
            if workstream is None:
                raise ValueError("progress_catalog_parent_workstream_missing")
            keys.add((workstream.object_kind, workstream.stable_object_id))
        return keys

    required_items = [
        item
        for item in candidates
        if f"{item.object_kind}:{item.stable_object_id}"
        in required_identities
    ]
    required_keys: set[tuple[str, str]] = set()
    for item in required_items:
        required_keys.update(candidate_closure(item))
    if len(required_keys) > PROGRESS_CATALOG_CANDIDATE_LIMIT:
        raise ValueError("progress_catalog_recall_required_exceeds_limit")
    chosen_keys = set(required_keys)
    for item in selected:
        expanded = chosen_keys | candidate_closure(item)
        if len(expanded) <= PROGRESS_CATALOG_CANDIDATE_LIMIT:
            chosen_keys = expanded
    original_rank = {
        (item.object_kind, item.stable_object_id): index
        for index, item in enumerate(candidates)
    }
    return sorted(
        (by_key[key] for key in chosen_keys),
        key=lambda item: original_rank[(item.object_kind, item.stable_object_id)],
    )


def _recall_candidates(
    material: Mapping[str, Any],
    candidates: Sequence[Any],
    *,
    limit: int,
    identity: Callable[[Any], str],
    phrases: Callable[[Any], Sequence[str]],
    expand_required: bool,
) -> tuple[list[Any], list[frozenset[str]], set[str]]:
    primary_text = _normalized_recall_text(str(material.get("text", "")))
    context_text = _normalized_recall_text(
        " ".join(
            str(item.get("text", ""))
            for item in material.get("projected_messages", [])
            if isinstance(item, Mapping)
        )
    )
    primary_tokens = _recall_tokens(primary_text, limit=256)
    context_tokens = _recall_tokens(context_text, limit=128)
    identities = [identity(item) for item in candidates]
    if len(set(identities)) != len(identities):
        raise ValueError("progress_recall_candidate_identity_duplicate")
    phrase_owners: dict[str, set[str]] = {}
    candidate_tokens: dict[str, set[str]] = {}
    for item, item_identity in zip(candidates, identities, strict=True):
        normalized_phrases = {
            normalized
            for raw in phrases(item)
            if (normalized := _normalized_recall_phrase(raw))
        }
        candidate_tokens[item_identity] = set().union(
            *(
                _recall_tokens(value, limit=32)
                for value in normalized_phrases
            ),
        ) if normalized_phrases else set()
        for normalized in normalized_phrases:
            phrase_owners.setdefault(normalized, set()).add(item_identity)

    strong: set[str] = set()
    ambiguous_groups: set[frozenset[str]] = set()
    for phrase, owners in phrase_owners.items():
        if not _recall_phrase_occurs(phrase, primary_text):
            continue
        if len(owners) == 1:
            strong.update(owners)
        else:
            ambiguous_groups.add(frozenset(owners))
    ambiguous = set().union(*ambiguous_groups) if ambiguous_groups else set()
    rank = {item_identity: index for index, item_identity in enumerate(identities)}

    def recall_rank(item: Any) -> tuple[int, int, int, int, int]:
        item_identity = identity(item)
        tokens = candidate_tokens[item_identity]
        primary_overlap = min(8, len(tokens & primary_tokens))
        context_overlap = min(4, len(tokens & context_tokens))
        return (
            -int(item_identity in strong),
            -int(item_identity in ambiguous),
            -primary_overlap,
            -context_overlap,
            rank[item_identity],
        )

    ordered = sorted(candidates, key=recall_rank)
    required = strong | ambiguous
    if len(required) > limit and not expand_required:
        raise ValueError("progress_catalog_recall_required_exceeds_limit")
    selected_limit = (
        max(max(1, int(limit)), len(required))
        if expand_required
        else max(1, int(limit))
    )
    selected = list(ordered[:selected_limit])
    selected_identities = {identity(item) for item in selected}
    if not required.issubset(selected_identities):
        raise ValueError("progress_recall_required_candidate_omitted")
    return (
        selected,
        sorted(
            ambiguous_groups,
            key=lambda group: min(rank[item] for item in group),
        ),
        required,
    )


def _pack_candidate_batches(
    candidates: Sequence[Any],
    ambiguous_groups: Sequence[frozenset[str]],
    *,
    identity: Callable[[Any], str],
    limit: int,
) -> list[list[Any]]:
    by_identity = {identity(item): item for item in candidates}
    ordered_identities = [identity(item) for item in candidates]
    batches: list[list[Any]] = []
    assigned: set[str] = set()
    merged_groups: list[set[str]] = []
    for raw_group in ambiguous_groups:
        group = set(raw_group)
        overlapping = [
            existing for existing in merged_groups if existing & group
        ]
        for existing in overlapping:
            group.update(existing)
            merged_groups.remove(existing)
        merged_groups.append(group)
    merged_groups.sort(
        key=lambda group: min(ordered_identities.index(item) for item in group)
    )
    for group in merged_groups:
        members = [
            item_identity
            for item_identity in ordered_identities
            if item_identity in group and item_identity in by_identity
        ]
        if not members:
            continue
        if len(members) > limit:
            raise ValueError("progress_recall_ambiguity_exceeds_batch")
        if not batches or len(batches[-1]) + len(members) > limit:
            batches.append([])
        batches[-1].extend(by_identity[item_identity] for item_identity in members)
        assigned.update(members)
    remaining = [
        by_identity[item_identity]
        for item_identity in ordered_identities
        if item_identity not in assigned
    ]
    for item in remaining:
        if not batches or len(batches[-1]) >= limit:
            batches.append([])
        batches[-1].append(item)
    return batches


def _normalized_recall_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(value)).casefold()
    return " ".join(re.sub(r"[^0-9a-z_\u3400-\u9fff]+", " ", normalized).split())


def _normalized_recall_phrase(value: str) -> str:
    normalized = _normalized_recall_text(value)
    compact = normalized.replace(" ", "")
    if len(compact) < (2 if re.search(r"[\u3400-\u9fff]", compact) else 3):
        return ""
    return normalized


def _recall_phrase_occurs(phrase: str, normalized_text: str) -> bool:
    normalized_phrase = _normalized_recall_phrase(phrase)
    if not normalized_phrase or not normalized_text:
        return False
    return f" {normalized_phrase} " in f" {normalized_text} "


def _recall_tokens(value: str, *, limit: int) -> set[str]:
    tokens: list[str] = []
    for part in re.findall(r"[0-9a-z_]{2,64}|[\u3400-\u9fff]{2,64}", value):
        if re.fullmatch(r"[\u3400-\u9fff]+", part):
            tokens.extend(
                part[index : index + 2]
                for index in range(max(1, len(part) - 1))
            )
        else:
            tokens.append(part)
        if len(tokens) >= limit:
            break
    return set(tokens[:limit])


def eligible_background_attention(snapshot: BackgroundSnapshot) -> list[AttentionItem]:
    return [
        item
        for item in snapshot.hot_attention
        if attention_background_authorized(snapshot, item)
    ]


def background_participation_active(snapshot: BackgroundSnapshot) -> bool:
    participation = snapshot.participation
    return bool(
        participation.participation_mode == "background_contribution"
        and participation.background_enabled
        and participation.scope_binding_current
    )


def attention_background_authorized(
    snapshot: BackgroundSnapshot,
    item: AttentionItem,
) -> bool:
    return any(
        item.allows_mode(mode)
        and snapshot.participation.allows_background(mode)
        for mode in ("contribute", "verify")
    )


def effective_attention_modes(
    snapshot: BackgroundSnapshot,
    item: AttentionItem,
) -> tuple[str, ...]:
    return tuple(
        mode
        for mode in ("contribute", "verify")
        if item.allows_mode(mode)
        and snapshot.participation.allows_background(mode)
    )


def attention_llm_candidate(
    snapshot: BackgroundSnapshot,
    item: AttentionItem,
) -> dict[str, Any]:
    work_package = next(
        (
            candidate
            for candidate in snapshot.catalog_candidates
            if candidate.object_kind == "work_package"
            and candidate.feature_id == item.feature_id
            and candidate.work_package_id == item.work_package_id
        ),
        None,
    )
    feature = next(
        (
            candidate
            for candidate in snapshot.catalog_candidates
            if candidate.object_kind == "feature"
            and candidate.feature_id == item.feature_id
        ),
        None,
    )
    return {
        "workstream_id": item.workstream_id,
        "feature_id": item.feature_id,
        "work_package_id": item.work_package_id,
        "title": _clip_utf8(item.title, 160),
        "aliases": [
            _clip_utf8(value, 64) for value in item.aliases[:4]
        ],
        "goal_and_boundary": _clip_utf8(
            work_package.goal_and_boundary if work_package else "",
            512,
        ),
        "feature_title": _clip_utf8(feature.title if feature else "", 160),
        "feature_goal_and_boundary": _clip_utf8(
            feature.goal_and_boundary if feature else "",
            384,
        ),
        "attention_state": item.attention_state,
        "attention_modes": list(
            effective_attention_modes(snapshot, item)
        ),
        "business_lifecycle": item.business_lifecycle,
        "participant_roles": [
            _clip_utf8(value, 48) for value in item.participant_roles[:8]
        ],
        "planned_stage_ids": [
            _clip_utf8(value, 64) for value in item.planned_stage_ids[:8]
        ],
    }


def occurred_after_work_package_boundary(
    occurred_at: str,
    boundary_at: str,
) -> bool:
    boundary_text = str(boundary_at or "").strip()
    if not boundary_text:
        return True
    try:
        occurred = datetime.fromisoformat(
            str(occurred_at).replace("Z", "+00:00")
        )
        boundary = datetime.fromisoformat(
            boundary_text.replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise ValueError("progress_reactivation_boundary_invalid") from exc
    if occurred.tzinfo is None:
        occurred = occurred.replace(tzinfo=timezone.utc)
    if boundary.tzinfo is None:
        boundary = boundary.replace(tzinfo=timezone.utc)
    return occurred.astimezone(timezone.utc) > boundary.astimezone(timezone.utc)


def bound_hot_documents(snapshot: BackgroundSnapshot) -> list[str]:
    return sorted(
        {
            relative
            for item in eligible_background_attention(snapshot)
            for relative in item.bound_document_paths
        }
    )


def bound_document_reconcile_page(
    relative_paths: Sequence[str],
    payload: Mapping[str, Any],
) -> tuple[list[str], dict[str, Any], bool]:
    paths = sorted({str(item) for item in relative_paths if str(item)})
    collection_digest = sha256_text(canonical_json(paths))
    after = str(payload.get("document_reconcile_after", ""))
    previous_digest = str(
        payload.get("document_reconcile_collection_digest", "")
    )
    raw_remaining = payload.get("document_reconcile_remaining")
    if (
        not isinstance(raw_remaining, int)
        or isinstance(raw_remaining, bool)
        or raw_remaining < 0
        or previous_digest != collection_digest
    ):
        remaining = len(paths)
    else:
        remaining = min(int(raw_remaining), len(paths))
    if not paths or remaining <= 0:
        state = {
            "document_reconcile_after": after,
            "document_reconcile_remaining": 0,
            "document_reconcile_collection_digest": collection_digest,
        }
        return [], state, False
    start = bisect_right(paths, after)
    ordered = paths[start:] + paths[:start]
    take = min(
        PROGRESS_DOCUMENT_RECONCILE_BATCH_SIZE,
        remaining,
        len(ordered),
    )
    page = ordered[:take]
    remaining -= len(page)
    state = {
        "document_reconcile_after": page[-1] if page else after,
        "document_reconcile_remaining": remaining,
        "document_reconcile_collection_digest": collection_digest,
    }
    return page, state, remaining > 0


def normalize_semantic_title(value: str) -> str:
    normalized = " ".join(str(value).strip().casefold().split())
    if not normalized:
        raise ValueError("progress_catalog_title_required")
    return normalized


def build_maintainer_catalog_proposal(
    extraction: Mapping[str, Any],
    *,
    processing_unit_id: str,
    source_ref_id: str,
    source_revision: str,
    source_hash: str,
    occurred_at: str,
    snapshot: BackgroundSnapshot,
) -> dict[str, Any]:
    if snapshot.project is None:
        raise ValueError("progress_project_authority_required")
    project = snapshot.project
    kind = str(extraction["target_kind"])
    workstream_id = str(extraction["workstream_id"])
    feature_id = str(extraction["feature_id"])
    work_package_id = str(extraction["work_package_id"])
    set_fields = dict(extraction["set_fields"])
    if kind == "workstream" and not workstream_id:
        semantic_title = normalize_semantic_title(
            str(set_fields.get("title", ""))
        )
        workstream_id = stable_id(
            "workstream",
            f"{project.project_id}:{semantic_title}",
        )
    elif kind == "feature" and not feature_id:
        semantic_title = normalize_semantic_title(
            str(set_fields.get("title", ""))
        )
        feature_id = stable_id(
            "feature",
            f"{project.project_id}:{workstream_id}:{semantic_title}",
        )
    elif kind == "work_package" and not work_package_id:
        if not feature_id:
            raise ValueError("progress_catalog_parent_feature_required")
        semantic_title = normalize_semantic_title(
            str(set_fields.get("title", ""))
        )
        work_package_id = stable_id(
            "work-package",
            f"{project.project_id}:{feature_id}:{semantic_title}",
        )
    if kind == "work_package":
        workstream_id = ""
    target = {
        "target_kind": kind,
        "workstream_id": workstream_id,
        "feature_id": feature_id,
        "work_package_id": work_package_id,
    }
    identity_digest = sha256_text(
        canonical_json(
            {
                "processing_unit_id": processing_unit_id,
                "target": target,
                "change_kind": extraction["change_kind"],
                "set_fields": set_fields,
            }
        )
    )
    explicitness = str(extraction["explicitness"])
    missing_fact = str(extraction["missing_fact"])
    missing_formal_fields = catalog_proposal_formal_missing_fields(
        proposal_kind="maintainer_catalog_change",
        target_kind=kind,
        change_kind=str(extraction["change_kind"]),
        set_fields=set_fields,
    )
    if missing_formal_fields:
        explicitness = "ambiguous"
        missing_fact = catalog_proposal_missing_fact(
            kind,
            missing_formal_fields,
        )
    proposal = {
        "proposal_schema": PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA,
        "proposal_id": stable_id("work-catalog-proposal", identity_digest),
        "payload_hash": "",
        "project_id": project.project_id,
        "governed_scope_ref": project.governed_scope_ref,
        "expected_acl_version": project.acl_version,
        "observed_scope_lifecycle_epoch": project.lifecycle_epoch,
        "base_catalog_revision": project.catalog_revision,
        "proposal_kind": "maintainer_catalog_change",
        "origin_work_package_selector": None,
        "target": target,
        "patch": {
            "change_kind": str(extraction["change_kind"]),
            "set_fields": set_fields,
        },
        "explicitness": explicitness,
        "source": {
            "source_kind": "conversation_window",
            "source_id": source_ref_id,
            "source_revision": source_revision,
            "source_hash": source_hash,
            "occurred_at": occurred_at,
            "risk_flags": list(extraction["risk_flags"]),
        },
        "missing_fact": missing_fact,
        "expires_at": (
            datetime.now(timezone.utc) + timedelta(days=30)
        ).astimezone().isoformat(timespec="seconds"),
    }
    proposal["payload_hash"] = public_project_work_payload_hash(proposal)
    return validate_work_catalog_proposal(proposal)


def catalog_proposal_is_resultant_no_op(
    proposal: Mapping[str, Any],
    snapshot: BackgroundSnapshot,
) -> bool:
    target = proposal.get("target")
    patch = proposal.get("patch")
    if not isinstance(target, Mapping) or not isinstance(patch, Mapping):
        raise ValueError("progress_catalog_proposal_shape_invalid")
    target_kind = str(target.get("target_kind", ""))
    candidate = next(
        (
            item
            for item in snapshot.catalog_candidates
            if item.object_kind == target_kind
            and (
                (
                    target_kind == "workstream"
                    and item.workstream_id
                    == str(target.get("workstream_id", ""))
                )
                or (
                    target_kind == "feature"
                    and item.feature_id
                    == str(target.get("feature_id", ""))
                )
                or (
                    target_kind == "work_package"
                    and item.feature_id
                    == str(target.get("feature_id", ""))
                    and item.work_package_id
                    == str(target.get("work_package_id", ""))
                )
            )
        ),
        None,
    )
    if candidate is None:
        return False
    role_fields = {
        "primary_owner_user_id": (
            candidate.participant_roles.get("primary_owner", ("",))[0]
            if candidate.participant_roles.get("primary_owner")
            else ""
        ),
        "participant_user_ids": list(
            candidate.participant_roles.get("participant", ())
        ),
        "coordinator_user_ids": list(
            candidate.participant_roles.get("coordinator", ())
        ),
        "contributor_user_ids": list(
            candidate.participant_roles.get("contributor", ())
        ),
        "reviewer_user_ids": list(
            candidate.participant_roles.get("reviewer", ())
        ),
        "tester_user_ids": list(
            candidate.participant_roles.get("tester", ())
        ),
        "acceptance_owner_user_ids": list(
            candidate.participant_roles.get("acceptance_owner", ())
        ),
    }
    current_fields: dict[str, Any] = {
        "title": candidate.title,
        "aliases": list(candidate.aliases),
        "goal_and_boundary": candidate.goal_and_boundary,
        "business_lifecycle": candidate.business_lifecycle,
        **role_fields,
    }
    set_fields = patch.get("set_fields")
    if not isinstance(set_fields, Mapping) or not set_fields:
        raise ValueError("progress_catalog_proposal_patch_invalid")
    return all(
        field in current_fields and current_fields[field] == value
        for field, value in set_fields.items()
    )


def build_member_promotion_proposal(
    extraction: Mapping[str, Any],
    *,
    attention: AttentionItem,
    processing_unit_id: str,
    source_kind: str,
    source_ref_id: str,
    source_revision: str,
    source_hash: str,
    occurred_at: str,
    snapshot: BackgroundSnapshot,
) -> dict[str, Any]:
    if snapshot.project is None:
        raise ValueError("progress_project_authority_required")
    if "contribute" not in effective_attention_modes(snapshot, attention):
        raise ValueError("progress_member_promotion_not_authorized")
    project = snapshot.project
    promotion_kind = str(extraction["promotion_kind"])
    if promotion_kind == "scope_change_candidate":
        proposal_kind = "member_scope_change"
        work_package_id = attention.work_package_id
        patch = {
            "change_kind": "patch",
            "set_fields": {
                "goal_and_boundary": str(
                    extraction["promotion_goal_and_boundary"]
                )
            },
        }
    elif promotion_kind == "new_work_package_candidate":
        proposal_kind = "member_new_work_package"
        title = str(extraction["promotion_title"])
        work_package_id = stable_id(
            "work-package",
            (
                f"{project.project_id}:{attention.feature_id}:"
                f"{normalize_semantic_title(title)}"
            ),
        )
        patch = {
            "change_kind": "upsert",
            "set_fields": {
                "title": title,
                "goal_and_boundary": str(
                    extraction["promotion_goal_and_boundary"]
                ),
            },
        }
    else:
        raise ValueError("progress_member_promotion_kind_invalid")
    target = {
        "target_kind": "work_package",
        "workstream_id": "",
        "feature_id": attention.feature_id,
        "work_package_id": work_package_id,
    }
    identity_digest = sha256_text(
        canonical_json(
            {
                "processing_unit_id": processing_unit_id,
                "proposal_kind": proposal_kind,
                "origin": attention.target_selector,
                "target": target,
                "patch": patch,
            }
        )
    )
    proposal = {
        "proposal_schema": PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA,
        "proposal_id": stable_id("work-catalog-proposal", identity_digest),
        "payload_hash": "",
        "project_id": project.project_id,
        "governed_scope_ref": project.governed_scope_ref,
        "expected_acl_version": project.acl_version,
        "observed_scope_lifecycle_epoch": project.lifecycle_epoch,
        "base_catalog_revision": project.catalog_revision,
        "proposal_kind": proposal_kind,
        "origin_work_package_selector": dict(attention.target_selector),
        "target": target,
        "patch": patch,
        "explicitness": "inferred",
        "source": {
            "source_kind": source_kind,
            "source_id": source_ref_id,
            "source_revision": source_revision,
            "source_hash": source_hash,
            "occurred_at": occurred_at or now_iso(),
            "risk_flags": list(extraction["risk_flags"]),
        },
        "missing_fact": "",
        "expires_at": (
            datetime.now(timezone.utc) + timedelta(days=30)
        ).astimezone().isoformat(timespec="seconds"),
    }
    proposal["payload_hash"] = public_project_work_payload_hash(proposal)
    return validate_work_catalog_proposal(proposal)


def work_effect_has_contribution(extraction: Mapping[str, Any]) -> bool:
    return bool(
        str(extraction["observed_stage"]).strip()
        or bool(extraction["completion_claim"])
        or any(
            str(extraction[field]).strip()
            for field in (
                "understanding_delta",
                "approach_delta",
                "execution_plan_delta",
                "progress_delta",
                "blocker_delta",
                "next_action_delta",
                "verification_claim",
            )
        )
    )


def progress_evidence_roles(
    evidence_refs: Sequence[Mapping[str, Any]],
) -> set[str]:
    roles: set[str] = set()
    for evidence in evidence_refs:
        for raw in evidence.get("coverage", []):
            value = str(raw)
            if value.startswith("evidence_role:"):
                role = value.partition(":")[2].strip()
                if role:
                    roles.add(role)
    return roles


def validate_progress_effect_evidence(
    extraction: Mapping[str, Any],
    *,
    source_kind: str,
    evidence_refs: Sequence[Mapping[str, Any]],
    has_contribution: bool,
    has_promotion: bool,
) -> None:
    if source_kind != "conversation_window":
        return
    if not evidence_refs:
        raise ValueError("progress_conversation_evidence_required")
    evidence_roles = progress_evidence_roles(evidence_refs)
    factual_roles = evidence_roles.intersection(
        {"owner_statement", AGENT_PROGRESS_EVIDENCE_ROLE}
    )
    if (has_contribution or has_promotion) and not factual_roles:
        raise ValueError("progress_conversation_factual_evidence_required")
    if has_promotion and factual_roles != {"owner_statement"}:
        raise ValueError("progress_agent_report_catalog_promotion_forbidden")
    if (
        str(extraction.get("verification_claim", "")).strip()
        and AGENT_PROGRESS_EVIDENCE_ROLE in factual_roles
    ):
        raise ValueError("progress_agent_report_verification_claim_forbidden")


def contribution_source_risk_flags(
    extraction: Mapping[str, Any],
    evidence_refs: Sequence[Mapping[str, Any]],
) -> list[str]:
    flags = {
        str(item).strip()
        for item in extraction.get("risk_flags", [])
        if str(item).strip()
    }
    if AGENT_PROGRESS_EVIDENCE_ROLE in progress_evidence_roles(evidence_refs):
        flags.add(AGENT_REPORTED_PROGRESS_RISK)
        if bool(extraction.get("completion_claim", False)):
            flags.add(AGENT_REPORTED_COMPLETION_RISK)
    return sorted(flags)


def build_contribution_observation(
    extraction: Mapping[str, Any],
    *,
    attention: AttentionItem,
    source_kind: str,
    source_ref_id: str,
    source_revision: str,
    source_hash: str,
    occurred_at: str,
    evidence_refs: Sequence[Mapping[str, Any]],
    processing_unit_id: str,
    snapshot: BackgroundSnapshot,
) -> dict[str, Any]:
    if snapshot.project is None:
        raise ValueError("progress_project_authority_required")
    project = snapshot.project
    effective_modes = set(effective_attention_modes(snapshot, attention))
    non_verification_fields = (
        "understanding_delta",
        "approach_delta",
        "execution_plan_delta",
        "progress_delta",
        "blocker_delta",
        "next_action_delta",
    )
    verification_only = bool(extraction["verification_claim"]) and not (
        bool(str(extraction["observed_stage"]).strip())
        or bool(extraction["completion_claim"])
        or any(str(extraction[field]) for field in non_verification_fields)
    )
    if effective_modes == {"verify"} and not verification_only:
        raise ValueError("progress_verify_only_contribution_invalid")
    if "verify" not in effective_modes and extraction["verification_claim"]:
        raise ValueError("progress_verification_claim_not_authorized")
    role_order = (
        (
            "tester",
            "acceptance_owner",
            "reviewer",
            "primary_owner",
            "contributor",
            "coordinator",
            "maintainer",
        )
        if verification_only and "verify" in effective_modes
        else (
            "primary_owner",
            "contributor",
            "reviewer",
            "coordinator",
            "maintainer",
            "tester",
            "acceptance_owner",
        )
    )
    role = next(
        (
            item
            for item in role_order
            if item in attention.participant_roles
            and item in CONTRIBUTOR_ROLES
            and (
                effective_modes != {"verify"}
                or item in {"tester", "acceptance_owner"}
            )
        ),
        "",
    )
    if not role:
        raise ValueError("progress_authorized_contributor_role_required")
    if role in {"tester", "acceptance_owner"} and not verification_only:
        raise ValueError("progress_verification_only_contribution_required")
    observation_id = stable_id(
        "work-progress-observation",
        f"{processing_unit_id}:{attention.work_package_id}:{source_hash}",
    )
    observation = {
        "observation_schema": PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
        "observation_kind": "work_package_contribution",
        "observation_id": observation_id,
        "payload_hash": "",
        "project_id": project.project_id,
        "governed_scope_ref": project.governed_scope_ref,
        "expected_acl_version": project.acl_version,
        "observed_scope_lifecycle_epoch": project.lifecycle_epoch,
        "catalog_revision": project.catalog_revision,
        "target_selector": dict(attention.target_selector),
        "contributor_role": role,
        "observed_stage": str(extraction["observed_stage"]),
        "understanding_delta": str(extraction["understanding_delta"]),
        "approach_delta": str(extraction["approach_delta"]),
        "execution_plan_delta": str(extraction["execution_plan_delta"]),
        "progress_delta": str(extraction["progress_delta"]),
        "blocker_delta": str(extraction["blocker_delta"]),
        "next_action_delta": str(extraction["next_action_delta"]),
        "completion_claim": bool(extraction["completion_claim"]),
        "verification_claim": str(extraction["verification_claim"]),
        "evidence_refs": [dict(item) for item in evidence_refs],
        "source": {
            "source_kind": source_kind,
            "source_id": source_ref_id,
            "source_revision": source_revision,
            "source_hash": source_hash,
            "occurred_at": str(occurred_at or now_iso()),
            "risk_flags": contribution_source_risk_flags(
                extraction,
                evidence_refs,
            ),
        },
    }
    observation["payload_hash"] = public_project_work_payload_hash(observation)
    return validate_public_project_work_observation(observation)


def authority_outbox_message(
    message_kind: str,
    payload: Mapping[str, Any],
    *,
    snapshot: BackgroundSnapshot,
) -> dict[str, Any]:
    if snapshot.project is None:
        raise ValueError("progress_project_authority_required")
    return {
        "message_kind": message_kind,
        "payload": dict(payload),
        "authority_acl_version": snapshot.project.acl_version,
        "authority_lifecycle_epoch": snapshot.project.lifecycle_epoch,
        "authority_catalog_revision": snapshot.project.catalog_revision,
        "authority_grant_revision": snapshot.participation.grant_revision,
    }


def outbox_authority_failure(
    outbox: Mapping[str, Any],
    snapshot: BackgroundSnapshot,
) -> str:
    project = snapshot.project
    if project is None or str(outbox["project_id"]) != project.project_id:
        return "project_authority_changed"
    if (
        int(outbox["authority_acl_version"]) != project.acl_version
        or int(outbox["authority_lifecycle_epoch"]) != project.lifecycle_epoch
    ):
        return "exact_authority_stale"
    if (
        int(outbox["authority_grant_revision"])
        != snapshot.participation.grant_revision
    ):
        return "participation_grant_revision_changed"
    if outbox["message_kind"] == "catalog_proposal":
        payload = outbox.get("payload", {})
        if not isinstance(payload, Mapping):
            return "outbox_payload_invalid"
        proposal_kind = str(payload.get("proposal_kind", ""))
        if proposal_kind == "maintainer_catalog_change":
            if not project.is_maintainer:
                return "maintainer_role_revoked"
            if not background_participation_active(snapshot):
                return "participation_grant_revoked"
            return ""
        if proposal_kind not in {
            "member_scope_change",
            "member_new_work_package",
        }:
            return "outbox_payload_invalid"
        origin = payload.get("origin_work_package_selector", {})
        work_package_id = (
            str(origin.get("work_package_id", ""))
            if isinstance(origin, Mapping)
            else ""
        )
        attention = next(
            (
                item
                for item in snapshot.hot_attention
                if item.work_package_id == work_package_id
            ),
            None,
        )
        if attention is None:
            return "work_package_not_in_hot_attention"
        if "contribute" not in effective_attention_modes(snapshot, attention):
            return "participation_grant_revoked"
        return ""
    if int(outbox["authority_catalog_revision"]) != project.catalog_revision:
        return "exact_authority_stale"
    payload = outbox.get("payload", {})
    if not isinstance(payload, Mapping):
        return "outbox_payload_invalid"
    target = payload.get("target_selector", {})
    work_package_id = str(target.get("work_package_id", ""))
    attention = next(
        (
            item
            for item in snapshot.hot_attention
            if item.work_package_id == work_package_id
        ),
        None,
    )
    if attention is None:
        return "work_package_not_in_hot_attention"
    contributor_role = (
        str(payload.get("contributor_role", ""))
        if isinstance(payload, Mapping)
        else ""
    )
    verification_only = bool(payload.get("verification_claim")) and not (
        bool(str(payload.get("observed_stage", "")).strip())
        or bool(payload.get("completion_claim"))
        or any(
            str(payload.get(field, "")).strip()
            for field in (
                "understanding_delta",
                "approach_delta",
                "execution_plan_delta",
                "progress_delta",
                "blocker_delta",
                "next_action_delta",
            )
        )
    )
    if (
        contributor_role in {"tester", "acceptance_owner"}
        and not verification_only
    ):
        return "outbox_payload_invalid"
    required_mode = (
        "verify"
        if verification_only
        and contributor_role in {"tester", "acceptance_owner"}
        else "contribute"
    )
    if required_mode not in effective_attention_modes(snapshot, attention):
        return "participation_grant_revoked"
    return ""


def outbox_work_package_id(outbox: Mapping[str, Any]) -> str:
    payload = outbox.get("payload", {})
    if not isinstance(payload, Mapping):
        return ""
    if outbox.get("message_kind") == "catalog_proposal":
        if payload.get("proposal_kind") == "maintainer_catalog_change":
            return ""
        selector = payload.get("origin_work_package_selector", {})
    else:
        selector = payload.get("target_selector", {})
    if not isinstance(selector, Mapping):
        return ""
    return str(selector.get("work_package_id", ""))


def outbox_reactivation_failure(
    outbox: Mapping[str, Any],
    boundaries: Mapping[str, str],
) -> str:
    work_package_id = outbox_work_package_id(outbox)
    boundary = str(boundaries.get(work_package_id, ""))
    if not work_package_id or not boundary:
        return ""
    payload = outbox.get("payload", {})
    source = payload.get("source", {}) if isinstance(payload, Mapping) else {}
    occurred_at = (
        str(source.get("occurred_at", ""))
        if isinstance(source, Mapping)
        else ""
    )
    if not occurred_at:
        return "outbox_source_time_invalid"
    try:
        after_boundary = occurred_after_work_package_boundary(
            occurred_at,
            boundary,
        )
    except ValueError:
        return "outbox_source_time_invalid"
    return "" if after_boundary else "source_precedes_reactivation_boundary"


def outbox_authority_failure_is_terminal(reason: str) -> bool:
    return reason in {
        "project_authority_changed",
        "exact_authority_stale",
        "participation_grant_revision_changed",
        "maintainer_role_revoked",
        "outbox_payload_invalid",
        "work_package_not_in_hot_attention",
        "outbox_source_time_invalid",
        "source_precedes_reactivation_boundary",
    }


def normalize_receipt_lookup(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        raise ValueError("progress_receipt_response_mapping_required")
    status = str(value.get("status", ""))
    if status == "not_found":
        return None
    if status != "terminal" or not isinstance(value.get("terminal_receipt"), Mapping):
        raise ValueError("progress_receipt_response_invalid")
    receipt = dict(value["terminal_receipt"])
    terminal_status = str(receipt.get("status", ""))
    if terminal_status not in {"accepted", "rejected"}:
        raise ValueError("progress_terminal_receipt_status_invalid")
    return {
        "terminal_status": terminal_status,
        "receipt": receipt,
    }


def normalize_submission_response(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("progress_submission_response_mapping_required")
    response = dict(value)
    status = str(response.get("status", ""))
    if status in {"accepted", "rejected"}:
        return {
            "terminal_status": status,
            "receipt": response,
        }
    raise ValueError("progress_submission_response_status_invalid")


def validate_outbox_terminal_receipt(
    outbox: Mapping[str, Any],
    receipt: Mapping[str, Any],
) -> None:
    message_id = str(outbox.get("message_id", ""))
    project_id = str(outbox.get("project_id", ""))
    payload_hash = str(outbox.get("payload_hash", ""))
    terminal_status = str(receipt.get("status", ""))
    if terminal_status not in {"accepted", "rejected"}:
        raise ValueError("progress_terminal_receipt_status_invalid")
    if outbox.get("message_kind") == "catalog_proposal":
        if str(receipt.get("proposal_id", "")) != message_id:
            raise ValueError("progress_terminal_receipt_identity_mismatch")
        if str(receipt.get("project_id", "")) != project_id:
            raise ValueError("progress_terminal_receipt_project_mismatch")
        if str(receipt.get("payload_hash", "")) != payload_hash:
            raise ValueError("progress_terminal_receipt_payload_mismatch")
        proposal_state = str(receipt.get("proposal_state", ""))
        if proposal_state not in {
            "pending",
            "resolved",
            "expired",
            "superseded",
            "no_op",
        }:
            raise ValueError("progress_terminal_receipt_proposal_state_invalid")
        if terminal_status == "rejected" and proposal_state != "expired":
            raise ValueError("progress_terminal_receipt_proposal_state_invalid")
        return
    if (
        str(receipt.get("observation_id", "")) != message_id
        or str(receipt.get("submission_id", "")) != message_id
    ):
        raise ValueError("progress_terminal_receipt_identity_mismatch")
    if str(receipt.get("observation_kind", "")) != "work_package_contribution":
        raise ValueError("progress_terminal_receipt_kind_mismatch")
    if str(receipt.get("project_id", "")) != project_id:
        raise ValueError("progress_terminal_receipt_project_mismatch")
    if str(receipt.get("payload_hash", "")) != payload_hash:
        raise ValueError("progress_terminal_receipt_payload_mismatch")


def classify_outbox_http_error(exc: HTTPError) -> tuple[str, str]:
    code = int(exc.code)
    if code == 401:
        return "suspend", "conflict"
    if code == 403:
        return "terminal", "conflict"
    if code in {408, 425, 429} or code >= 500:
        return "retry", ""
    if code == 409:
        return "terminal", "conflict"
    if 400 <= code < 500:
        return "terminal", "rejected"
    return "retry", ""


def blocked_relative_path(relative_path: str, patterns: Sequence[str]) -> bool:
    normalized = relative_path.replace("\\", "/").casefold()
    name = Path(normalized).name
    for raw_pattern in patterns:
        pattern = str(raw_pattern).strip().replace("\\", "/").casefold()
        if not pattern:
            continue
        if fnmatch.fnmatchcase(normalized, pattern) or fnmatch.fnmatchcase(name, pattern):
            return True
    return False


__all__ = [
    "PROGRESS_LOOKBACK_DAYS",
    "PublicProjectWorkProgressRoute",
    "safe_event_payload",
]
