from __future__ import annotations

import json
from difflib import SequenceMatcher
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, Callable, ContextManager, Mapping, Protocol, Sequence

from ...contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernanceAuthorizationError,
)
from ...contracts.config import llm_budget_config, load_runtime_config
from ...contracts.paths import ContextPaths
from ...contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from ...contracts.utils import make_id, now_iso, sha256_text, stable_id, to_plain
from ..plugin_llm import PluginLLMError
from ..conversation_identity import LOGICAL_CONVERSATION_CLUSTER_PREFIX
from ..conversation_runtime import (
    USER_WORK_ANCHOR_PROFILE,
    history_triage_retry_at,
)
from ..event_definitions import is_hook_observation_event
from ..llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
    assert_llm_start_window,
    charge_active_llm_call,
    llm_provider_slot,
)
from ..lease_heartbeat import LeaseLostError
from ..route_semantic_leases import (
    RouteSemanticLeaseBusy,
    RouteSemanticLeaseStore,
)
from ..route_window_partition import (
    bind_origin_window_guard,
    durable_origin_window_id,
    partition_durable_work_by_origin,
)
from ..generated_assets.proposals import proposal_payload_hash
from ..state import LocalState
from .admission import (
    MAX_CARD_BODY_CHARS,
    MAX_DEEP_CARDS,
    automatic_history_rejection_reason,
    build_admission_alias_request,
    deterministic_admission_candidate_identity,
    deterministic_rejection_reason,
    restore_admission_output_aliases,
    safe_future_use_questions,
    validate_admission_batch,
    validate_deep_cards_batch,
    validate_user_llm_output_limits,
    restore_deep_output_aliases,
)
from .llm import (
    UserDistillationLLM,
    admission_schema,
    deep_schema,
    user_distillation_llm_timeout_seconds,
    user_distillation_input_token_upper_bound,
)
from .models import (
    ADMISSION_EVIDENCE_GAPS,
    AdmissionDecision,
    EvidenceClaim,
    KnowledgeCardDraft,
    ScopeApplication,
    WORK_DOMAINS,
    evidence_threshold,
)
from .storage import (
    UserDistillationBudgetExceeded,
    UserDistillationConflict,
    UserDistillationSecretUnavailable,
    UserDistillationStore,
    admission_from_dict,
    canonical_json,
)


USER_DISTILLATION_LOOKBACK_DAYS = 30
USER_DISTILLATION_DURABLE_TIME_SLICE_SECONDS = 240.0
USER_DISTILLATION_DURABLE_MINIMUM_START_SECONDS = 185.0
USER_DISTILLATION_ROUTE_SCOPE = "user_distillation"
USER_HISTORY_TRIAGE_BATCH_SIZE = 12
USER_HISTORY_TRIAGE_CONCURRENCY = 2
ADMISSION_SAFE_SLICE_CHARS = 800
OWNER_TURN_SAFE_SLICE_CHARS = 3_200
ADMISSION_PROMPT_EXISTING_CANDIDATE_LIMIT = 8
ADMISSION_MAX_SAFE_SLICES = 128
ADMISSION_MAX_ANCHORS_PER_CALL = 32
ADMISSION_MAX_INPUT_TOKENS_PER_CALL = 64_000
ADMISSION_MAX_PARALLEL_CALLS = 3
USER_DEEP_PROJECTION_CONCURRENCY = 3
DEEP_MAX_INPUT_TOKENS_PER_CALL = 64_000
DEEP_MAX_ADMISSIONS_PER_CALL = 8
DEEP_ARTIFACT_CANDIDATE_LIMIT = 2
USER_ARTIFACT_CANDIDATE_LIMIT = 6
USER_ARTIFACT_SAFE_EXCERPT_CHARS = 1_200
PROJECTED_MESSAGE_LIMIT = 100
PROJECTED_OWNER_TEXT_LIMIT = 64_000
PROJECTED_CONTEXT_TEXT_LIMIT = 1_200


class UserDistillationContinuationRequired(RuntimeError):
    """The current bounded pass committed progress and should resume promptly."""


USER_DISTILLATION_SUBSCRIPTIONS = frozenset(
    {
        "workspace_enabled",
        "workspace_opened",
        "agent_session_started",
        "agent_user_input_observed",
        "agent_response_observed",
        "agent_turn_completed",
        "agent_conversation_compacting",
        "agent_conversation_compacted",
        "agent_session_ended",
        "agent_window_long_silence_observed",
        "service_reconcile",
        "explicit_refresh",
    }
)
USER_DISTILLATION_RETRYABLE_ERRORS = (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    PluginLLMError,
    UserDistillationBudgetExceeded,
    UserDistillationSecretUnavailable,
    GovernanceAuthorizationError,
    TimeoutError,
    TypeError,
    ValueError,
)


class PreparedAdmissionBatch(dict[str, list[AdmissionDecision]]):
    """Completed projections plus projection-scoped transient shard failures."""

    def __init__(
        self,
        values: Mapping[str, list[AdmissionDecision]] | None = None,
        *,
        failures: Mapping[str, Exception] | None = None,
    ) -> None:
        super().__init__(values or {})
        self.failures = dict(failures or {})


class ConversationGovernancePort(Protocol):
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

    def source_availability(
        self,
        *,
        source_ref_id: str,
        source_generation: int,
        source_cursor_from: int,
        source_cursor_to: int,
    ) -> str: ...

    def capture_event_marker(
        self,
        *,
        route_scope: str,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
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

    def due_projection_work(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> dict[str, Any]: ...

    def pending_logical_cluster_repairs(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...

    def complete_logical_cluster_repair(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        repair_id: str,
        canonical_cluster_ref: str,
        alias_cluster_ref: str,
    ) -> None: ...

    def projection_batch_lease(
        self,
        projections: list[dict[str, Any]],
        *,
        execution_guard: Callable[[], None] | None = None,
        heartbeat_interval_seconds: float | None = None,
    ) -> ContextManager[Callable[[], None]]: ...

    def commit_processing_unit(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
        target_receipts: list[dict[str, Any]],
        execution_guard: Callable[[], None] | None = None,
    ) -> None: ...

    def release_projection_batch(
        self,
        *,
        route_scope: str,
        projections: Sequence[Mapping[str, Any]],
        reason: str = "origin_window_became_active",
    ) -> dict[str, Any]: ...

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

    def reconcile(
        self,
        *,
        route_scope: str,
        identity: Identity,
        workspace: WorkspaceRecord,
        governance_event: ContextEvent | None = None,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]: ...


class GeneratedAssetPort(Protocol):
    def list_assets(self, route_scope: str) -> list[Any]: ...

    def append_local_revision(
        self,
        *,
        route_scope: str,
        local_resource_id: str,
        resource_type: str,
        owner_user_id: str,
        content: str,
        content_hash: str,
        metadata: dict[str, Any],
        based_on: dict[str, Any],
        processing_unit_id: str,
    ) -> dict[str, Any]: ...

    def enqueue_proposal(self, payload: dict[str, Any]) -> dict[str, Any]: ...


class ArtifactRegistryPort(Protocol):
    def resolve_component_candidate(
        self,
        *,
        principal: AuthenticatedPrincipal,
        candidate_ref: str,
        operation: str,
    ) -> dict[str, Any] | None: ...

    def attach_route_claim(
        self,
        *,
        principal: AuthenticatedPrincipal,
        local_artifact_id: str,
        route_scope: str,
        claim: dict[str, Any],
        expected_record_revision: int,
        processing_unit_id: str,
    ) -> dict[str, Any]: ...


def user_card_convergence_semantic_keys(
    admissions: Sequence[AdmissionDecision],
    existing_candidates: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Fence both candidate discovery and the card revision it may update."""

    keys = {
        f"candidate:{item.knowledge_candidate_ref}"
        for item in admissions
        if item.knowledge_candidate_ref
    }
    for admission in admissions:
        identity_basis = (
            admission.candidate_anchor
            or admission.knowledge_candidate_ref
            or admission.candidate_label
        )
        if not identity_basis:
            raise ValueError("user_card_identity_basis_required")
        for card_type in admission.card_types:
            keys.add(
                "card-identity:"
                + stable_id(
                    "user-card-identity",
                    f"{identity_basis}:{card_type}",
                )
            )
    keys.update(
        f"card-resource:{str(item.get('local_resource_id', '')).strip()}"
        for item in existing_candidates
        if str(item.get("local_resource_id", "")).strip()
    )
    return sorted(keys)


class UserDistillationRouteEngine:
    route_scope = USER_DISTILLATION_ROUTE_SCOPE
    subscriptions = USER_DISTILLATION_SUBSCRIPTIONS
    durable_time_slice_seconds = USER_DISTILLATION_DURABLE_TIME_SLICE_SECONDS
    durable_minimum_start_seconds = (
        USER_DISTILLATION_DURABLE_MINIMUM_START_SECONDS
    )
    durable_concurrency_safe = True
    durable_window_partition_aware = True

    def __init__(
        self,
        state: LocalState,
        *,
        conversation_runtime: ConversationGovernancePort,
        generated_assets: GeneratedAssetPort,
        scope_directory: GovernedScopeDirectory | None = None,
        artifact_registry: ArtifactRegistryPort | None = None,
        llm: UserDistillationLLM | None = None,
    ):
        self.state = state
        self.store = UserDistillationStore(state.paths)
        self.semantic_leases = RouteSemanticLeaseStore(state.paths)
        self.conversation_runtime = conversation_runtime
        self.generated_assets = generated_assets
        self.scope_directory = scope_directory or GovernedScopeDirectory(
            state.paths,
            storage_plane="local_replica",
        )
        self.artifact_registry = artifact_registry
        self.llm = llm or UserDistillationLLM()

    def accepts(self, event: ContextEvent) -> bool:
        return event.action in self.subscriptions

    def run_event(
        self,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[..., None] | None = None,
    ) -> dict[str, Any]:
        outer_guard = execution_guard or (lambda **_kwargs: None)
        policy_baseline = to_plain(policies)

        def guard(*, origin_window_id_hash: str = "") -> None:
            if origin_window_id_hash:
                outer_guard(origin_window_id_hash=origin_window_id_hash)
            else:
                outer_guard()
            latest_workspace = self.state.find_workspace(
                workspace_id=workspace.workspace_id
            )
            if latest_workspace is None or not latest_workspace.enabled:
                raise LeaseLostError("workspace_disabled_during_route")
            if to_plain(self.state.get_policies()) != policy_baseline:
                raise LeaseLostError("route_policy_changed_during_route")

        guard()
        if not policies.route_enabled:
            suspended = self.conversation_runtime.suspend_adoption(
                route_scope=self.route_scope,
                identity=identity,
                workspace=workspace,
                reason="route_disabled",
            )
            return {**self._skipped(event, "route_disabled"), "adoption": suspended}
        if not policies.distill_enabled:
            suspended = self.conversation_runtime.suspend_adoption(
                route_scope=self.route_scope,
                identity=identity,
                workspace=workspace,
                reason="distill_disabled",
            )
            return {**self._skipped(event, "distill_disabled"), "adoption": suspended}
        if (
            is_hook_observation_event(event.action)
            and not policies.hook_observation_enabled
        ):
            return self._skipped(event, "hook_observation_disabled")
        principal = AuthenticatedPrincipal.from_identity(identity)
        retention = (
            self.store.prune_expired_unbound(
                execution_guard=guard,
            )
            if event.action in {"service_reconcile", "agent_window_long_silence_observed"}
            else {
                "admissions": 0,
                "candidates": 0,
                "knowledge_candidates": 0,
            }
        )
        guard()
        adoption = self.conversation_runtime.ensure_adoption(
            route_scope=self.route_scope,
            identity=identity,
            workspace=workspace,
            lookback_days=USER_DISTILLATION_LOOKBACK_DAYS,
            policy_epoch=policy_epoch(policies, workspace),
            boundary_at=event.created_at,
            execution_guard=guard,
        )
        guard()
        marker = self.conversation_runtime.capture_event_marker(
            route_scope=self.route_scope,
            event=event,
            identity=identity,
            workspace=workspace,
        )
        guard()
        cycle_id = user_llm_cycle_id(event, identity, workspace)
        governance_event = (
            event
            if event.action == "agent_window_long_silence_observed"
            else None
        )
        governance_guard: Callable[[], None] = guard
        if governance_event is not None:
            governance_window_id_hash = str(
                event.payload.get("window_id_hash", "")
            ).strip()
            if not governance_window_id_hash:
                raise ValueError("window_governance_event_window_id_hash_required")

            def governance_guard() -> None:
                guard(origin_window_id_hash=governance_window_id_hash)

        if event.action not in {"service_reconcile", "explicit_refresh", "agent_window_long_silence_observed"}:
            setup_reconcile: dict[str, Any] | None = None
            if event.action == "workspace_enabled":
                guard()
                setup_reconcile = self.conversation_runtime.reconcile(
                    route_scope=self.route_scope,
                    identity=identity,
                    workspace=workspace,
                    execution_guard=guard,
                )
                guard()
                adoption = {**adoption, "reconcile": setup_reconcile}
            return {
                "status": "ok",
                "route_scope": self.route_scope,
                "route_action": "enqueue_user_knowledge_delta",
                "adoption": adoption,
                "marker": marker,
                "retention": retention,
                "reconcile": setup_reconcile,
                "runtime_summary": {"processed": 0, "queued": 1, "llm_calls": 0},
            }
        reconciliation = self.conversation_runtime.reconcile(
            route_scope=self.route_scope,
            identity=identity,
            workspace=workspace,
            governance_event=governance_event,
            execution_guard=governance_guard,
        )
        guard()
        cluster_repairs = self._drain_logical_cluster_repairs(
            principal,
            workspace,
            execution_guard=guard,
        )
        guard()
        evidence_retention = self.store.reconcile_evidence_source_availability(
            principal.user_id,
            self.conversation_runtime.source_availability,
            execution_guard=guard,
        )
        hmac_rotation = (
            self.store.rotate_hmac_key_if_due()
            if event.action == "service_reconcile"
            else {"status": "not_checked"}
        )
        retention = {
            **retention,
            "evidence_sources": evidence_retention,
            "hmac_rotation": hmac_rotation,
            "logical_cluster_repairs": cluster_repairs,
        }
        guard()
        adoption = {**adoption, "reconcile": reconciliation}
        if event.action != "explicit_refresh":
            pending = self.conversation_runtime.pending_count(
                self.route_scope,
                identity.user_id,
                workspace.workspace_id,
            )
            return {
                "status": "ok",
                "route_scope": self.route_scope,
                "route_action": "reconcile_user_knowledge_queue",
                "adoption": adoption,
                "marker": marker,
                "retention": retention,
                "reconcile": reconciliation,
                "processed": [],
                "deferred": [],
                "continuations": [],
                "failed": [],
                "runnable_backlog": False,
                "processing_deferred_to_durable_dispatcher": True,
                "runtime_summary": {
                    "processed": 0,
                    "deferred": 0,
                    "continuations": 0,
                    "failed": 0,
                    "claimed": 0,
                    "pending": pending,
                    "llm_calls": 0,
                },
            }
        history_triage = self._drain_history_triage_batch(
            identity,
            workspace,
            execution_guard=guard,
        )
        guard()
        batch = self.conversation_runtime.claim_projection_batch(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            limit=cycle_batch_limit(),
        )
        guard()
        drained = self._process_claimed_projection_batch(
            batch,
            principal=principal,
            workspace=workspace,
            policies=policies,
            cycle_id=cycle_id,
            execution_guard=guard,
        )
        guard()
        return {
            "status": drained["status"],
            "route_scope": self.route_scope,
            "route_action": "process_pending_user_knowledge",
            "adoption": adoption,
            "marker": marker,
            "retention": retention,
            "reconcile": reconciliation,
            "history_triage": history_triage,
            "processed": drained["processed"],
            "deferred": drained["deferred"],
            "continuations": drained["continuations"],
            "failed": drained["failed"],
            "runtime_summary": {
                "processed": len(drained["processed"]),
                "deferred": len(drained["deferred"]),
                "continuations": len(drained["continuations"]),
                "failed": len(drained["failed"]),
                "claimed": len(batch),
                "llm_cycle_id": cycle_id,
            },
        }

    def _drain_history_triage_batch(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[..., None],
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Screen native history summaries before any owner-turn Admission."""

        due = self.conversation_runtime.due_history_triage_work(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        due_count = int(due.get("due_count", 0) or 0)
        if not due_count:
            return {"status": "idle", "due": due, "processed": []}
        batch: list[dict[str, Any]] = []
        try:
            assert_llm_start_window(
                user_distillation_llm_timeout_seconds() + 5.0
            )
            batch = self.conversation_runtime.claim_history_triage_batch(
                route_scope=self.route_scope,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                limit=min(
                    USER_HISTORY_TRIAGE_BATCH_SIZE
                    * USER_HISTORY_TRIAGE_CONCURRENCY,
                    due_count,
                ),
                origin_window_id_hash=origin_window_id_hash,
                excluded_origin_window_id_hashes=(
                    excluded_origin_window_id_hashes
                ),
            )
            if not batch:
                return {
                    "status": "idle",
                    "due": due,
                    "processed": [],
                    "reason": "history_triage_claim_race",
                }
            released: list[dict[str, Any]] = []
            authority_ready: list[dict[str, Any]] = []
            for claimed in batch:
                try:
                    bind_origin_window_guard(execution_guard, claimed)()
                except LeaseLostError:
                    execution_guard()
                    self._release_cancelled_history_triage_batch([claimed])
                    released.append(
                        {
                            "binding_id": str(claimed.get("binding_id", "")),
                            "origin_window_id_hash": durable_origin_window_id(
                                claimed
                            ),
                        }
                    )
                    continue
                authority_ready.append(claimed)
            batch = authority_ready
            if not batch:
                return {
                    "status": "released",
                    "due": due,
                    "processed": [],
                    "released": released,
                    "reason": "origin_window_became_active",
                }
            shards = [
                origin_group[index : index + USER_HISTORY_TRIAGE_BATCH_SIZE]
                for origin_group in partition_durable_work_by_origin(batch)
                for index in range(
                    0,
                    len(origin_group),
                    USER_HISTORY_TRIAGE_BATCH_SIZE,
                )
            ]
            shard_results: dict[int, list[dict[str, str]]] = {}
            shard_errors: dict[int, Exception] = {}
            with ThreadPoolExecutor(
                max_workers=min(
                    USER_HISTORY_TRIAGE_CONCURRENCY,
                    len(shards),
                ),
                thread_name_prefix="user-history-triage",
            ) as executor:
                future_by_index = {}
                for shard_index, shard in enumerate(shards):
                    context = copy_context()
                    future = executor.submit(
                        context.run,
                        self.llm.triage_history_windows,
                        shard,
                    )
                    future_by_index[future] = shard_index
                for future in as_completed(future_by_index):
                    shard_index = future_by_index[future]
                    try:
                        shard_results[shard_index] = future.result()
                    except Exception as exc:
                        shard_errors[shard_index] = exc

            processed: list[dict[str, Any]] = []
            deferred: list[dict[str, Any]] = []
            continued: list[dict[str, Any]] = []
            for shard_index, shard in enumerate(shards):
                error = shard_errors.get(shard_index)
                if isinstance(error, LeaseLostError):
                    raise error
                if isinstance(error, LLMStartWindowInsufficient):
                    continued.append(
                        self._continue_history_triage_batch(shard, due)
                    )
                    continue
                if error is not None:
                    deferred.append(
                        self._defer_history_triage_batch(
                            shard,
                            due,
                            error,
                        )
                    )
                    continue
                claimed_by_id = {
                    str(item["binding_id"]): item for item in shard
                }
                for result in shard_results.get(shard_index, []):
                    claimed = claimed_by_id[str(result["binding_id"])]
                    try:
                        bind_origin_window_guard(execution_guard, claimed)()
                    except LeaseLostError:
                        execution_guard()
                        self._release_cancelled_history_triage_batch(
                            [claimed]
                        )
                        released.append(
                            {
                                "binding_id": str(
                                    claimed.get("binding_id", "")
                                ),
                                "origin_window_id_hash": (
                                    durable_origin_window_id(claimed)
                                ),
                            }
                        )
                        continue
                    processed.append(
                        self.conversation_runtime.commit_history_triage(
                            route_scope=self.route_scope,
                            binding_id=str(result["binding_id"]),
                            lease_token=str(claimed["lease_token"]),
                            preview_digest=str(result["preview_digest"]),
                            decision=str(result["decision"]),
                            reason=str(result["reason"]),
                        )
                    )
            return {
                "status": (
                    "partial"
                    if deferred
                    else "continued"
                    if continued
                    else "ok"
                ),
                "due": due,
                "processed": processed,
                "released": released,
                "deferred_shards": deferred,
                "continued_shards": continued,
                "llm_concurrency": len(shards),
            }
        except LLMStartWindowInsufficient:
            return {
                "status": "continued",
                "due": due,
                "processed": [],
                "reason": "insufficient_history_triage_llm_start_window",
            }
        except LeaseLostError:
            self._release_cancelled_history_triage_batch(batch)
            raise
        except Exception as exc:
            return self._defer_history_triage_batch(batch, due, exc)

    def _release_cancelled_history_triage_batch(
        self,
        batch: list[dict[str, Any]],
    ) -> None:
        """Return still-owned triage claims when foreground work preempts us."""

        retry_at = (
            datetime.now(timezone.utc) + timedelta(seconds=1)
        ).astimezone().isoformat(timespec="seconds")
        for claimed in batch:
            try:
                self.conversation_runtime.continue_history_triage(
                    route_scope=self.route_scope,
                    binding_id=str(claimed.get("binding_id", "")),
                    lease_token=str(claimed.get("lease_token", "")),
                    retry_at=retry_at,
                )
            except Exception:
                # A concurrently expired/reclaimed claim is already safe.
                # Cancellation cleanup must not hide the original authority
                # loss from the scheduler.
                continue

    def _defer_history_triage_batch(
        self,
        batch: list[dict[str, Any]],
        due: dict[str, Any],
        error: Exception,
    ) -> dict[str, Any]:
        failure_class, failure_code = classify_user_route_failure(error)
        reason = f"{failure_class}:{failure_code}"
        retry_times: list[str] = []
        for claimed in batch:
            try:
                retry_at = history_triage_retry_at(
                    int(claimed.get("triage_attempts", 1) or 1)
                )
                self.conversation_runtime.defer_history_triage(
                    route_scope=self.route_scope,
                    binding_id=str(claimed.get("binding_id", "")),
                    lease_token=str(claimed.get("lease_token", "")),
                    reason=reason,
                    retry_at=retry_at,
                )
                retry_times.append(retry_at)
            except Exception:
                pass
        return {
            "status": "retryable",
            "due": due,
            "processed": [],
            "reason": reason,
            "retry_at": min(retry_times, default=""),
        }

    def _continue_history_triage_batch(
        self,
        batch: list[dict[str, Any]],
        due: dict[str, Any],
    ) -> dict[str, Any]:
        retry_at = (
            datetime.now(timezone.utc) + timedelta(seconds=1)
        ).astimezone().isoformat(timespec="seconds")
        for claimed in batch:
            self.conversation_runtime.continue_history_triage(
                route_scope=self.route_scope,
                binding_id=str(claimed.get("binding_id", "")),
                lease_token=str(claimed.get("lease_token", "")),
                retry_at=retry_at,
            )
        return {
            "status": "continued",
            "due": due,
            "processed": [],
            "reason": "insufficient_history_triage_llm_start_window",
            "retry_at": retry_at,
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
        """Drain only already-durable due work; never discover history."""

        outer_guard = execution_guard or (lambda **_kwargs: None)

        def guard(*, origin_window_id_hash: str = "") -> None:
            if origin_window_id_hash:
                outer_guard(origin_window_id_hash=origin_window_id_hash)
            else:
                outer_guard()

        guard()
        if not policies.route_enabled or not policies.distill_enabled:
            return {
                "status": "disabled",
                "route_scope": self.route_scope,
                "due": {"due_count": 0, "pending_count": 0},
                "processed": [],
                "deferred": [],
                "continuations": [],
                "failed": [],
                "runnable_backlog": False,
            }
        cluster_repairs = self._drain_logical_cluster_repairs(
            AuthenticatedPrincipal.from_identity(identity),
            workspace,
            execution_guard=guard,
        )
        guard()
        triage_due = self.conversation_runtime.due_history_triage_work(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        due = self.conversation_runtime.due_projection_work(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        guard()
        triage_result: dict[str, Any] = {
            "status": "idle",
            "due": triage_due,
            "processed": [],
        }
        # Formal Admission/deep extraction is already unlocked work. Do not
        # spend its provider runway on discovering more candidates first.
        if (
            int(due.get("due_count", 0) or 0) <= 0
            and int(triage_due.get("due_count", 0) or 0) > 0
        ):
            triage_result = self._drain_history_triage_batch(
                identity,
                workspace,
                execution_guard=guard,
                origin_window_id_hash=origin_window_id_hash,
                excluded_origin_window_id_hashes=(
                    excluded_origin_window_id_hashes
                ),
            )
            guard()
            due = self.conversation_runtime.due_projection_work(
                route_scope=self.route_scope,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                origin_window_id_hash=origin_window_id_hash,
                excluded_origin_window_id_hashes=(
                    excluded_origin_window_id_hashes
                ),
            )
        triage_after = self.conversation_runtime.due_history_triage_work(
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
                "route_scope": self.route_scope,
                "due": {
                    "history_triage": triage_due,
                    "projections": due,
                },
                "history_triage": triage_result,
                "logical_cluster_repairs": cluster_repairs,
                "processed": [],
                "deferred": [],
                "continuations": [],
                "failed": [],
                "runnable_backlog": bool(
                    int(triage_after.get("due_count", 0) or 0)
                    or triage_result.get("status") == "continued"
                ),
            }
        batch = self.conversation_runtime.claim_projection_batch(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            limit=cycle_batch_limit(),
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        guard()
        drained = self._process_claimed_projection_batch(
            batch,
            principal=AuthenticatedPrincipal.from_identity(identity),
            workspace=workspace,
            policies=policies,
            cycle_id=stable_id(
                "user-due-cycle",
                f"{identity.user_id}:{workspace.workspace_id}:{now_iso()}",
            ),
            execution_guard=guard,
        )
        due_after = self.conversation_runtime.due_projection_work(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        triage_after = self.conversation_runtime.due_history_triage_work(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        return {
            **drained,
            "route_scope": self.route_scope,
            "due": {
                "history_triage": triage_due,
                "projections": due,
            },
            "history_triage": triage_result,
            "claimed": len(batch),
            "logical_cluster_repairs": cluster_repairs,
            "remaining_due": {
                "history_triage": triage_after,
                "projections": due_after,
            },
            "runnable_backlog": bool(
                int(triage_after.get("due_count", 0) or 0)
                or int(due_after.get("due_count", 0) or 0)
                or drained.get("continuations")
                or triage_result.get("status") == "continued"
            ),
        }

    def _release_origin_projection_batch(
        self,
        batch: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        released: list[dict[str, Any]] = []
        try:
            self.conversation_runtime.release_projection_batch(
                route_scope=self.route_scope,
                projections=batch,
                reason="origin_window_became_active",
            )
            return [
                {
                    "processing_unit_id": str(
                        item.get("processing_unit_id", "")
                    ),
                    "origin_window_id_hash": durable_origin_window_id(item),
                }
                for item in batch
            ]
        except Exception:
            pass
        for item in batch:
            try:
                self.conversation_runtime.release_projection_batch(
                    route_scope=self.route_scope,
                    projections=[item],
                    reason="origin_window_became_active",
                )
            except Exception:
                continue
            released.append(
                {
                    "processing_unit_id": str(
                        item.get("processing_unit_id", "")
                    ),
                    "origin_window_id_hash": durable_origin_window_id(item),
                }
            )
        return released

    def _process_claimed_projection_batch(
        self,
        batch: list[dict[str, Any]],
        *,
        principal: AuthenticatedPrincipal,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        cycle_id: str,
        execution_guard: Callable[..., None],
    ) -> dict[str, Any]:
        aggregate: dict[str, Any] = {
            "processed": [],
            "deferred": [],
            "continuations": [],
            "failed": [],
            "released": [],
        }
        for origin_batch in partition_durable_work_by_origin(batch):
            origin_guard = bind_origin_window_guard(
                execution_guard,
                origin_batch[0],
            )
            try:
                result = self._process_origin_projection_batch(
                    origin_batch,
                    principal=principal,
                    workspace=workspace,
                    policies=policies,
                    cycle_id=cycle_id,
                    execution_guard=origin_guard,
                )
            except LeaseLostError:
                execution_guard()
                aggregate["released"].extend(
                    self._release_origin_projection_batch(origin_batch)
                )
                continue
            for key in ("processed", "deferred", "continuations", "failed"):
                aggregate[key].extend(result[key])
        aggregate["status"] = (
            "failed"
            if aggregate["failed"]
            else "deferred"
            if aggregate["deferred"]
            else "released"
            if aggregate["released"] and not aggregate["processed"]
            else "ok"
        )
        aggregate["summary"] = {
            "due": len(batch),
            "processed": len(aggregate["processed"]),
            "deferred": len(aggregate["deferred"]),
            "continuations": len(aggregate["continuations"]),
            "failed": len(aggregate["failed"]),
        }
        return aggregate

    def _process_origin_projection_batch(
        self,
        batch: list[dict[str, Any]],
        *,
        principal: AuthenticatedPrincipal,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        cycle_id: str,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        guard = execution_guard
        processed: list[dict[str, Any]] = []
        deferred: list[dict[str, Any]] = []
        continuations: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        prepared: dict[str, list[AdmissionDecision]] = {}
        preparation_failures: dict[str, Exception] = {}
        active_batch = list(batch)
        if active_batch:
            try:
                with self.conversation_runtime.projection_batch_lease(
                    active_batch,
                    execution_guard=guard,
                ) as admission_guard:
                    prepared_batch = self._prepare_batch_admissions(
                        active_batch,
                        principal=principal,
                        workspace=workspace,
                        cycle_id=cycle_id,
                        execution_guard=admission_guard,
                    )
                    prepared = dict(prepared_batch)
                    preparation_failures = dict(
                        getattr(prepared_batch, "failures", {})
                    )
            except LeaseLostError:
                raise
            except LLMStartWindowInsufficient:
                for projection in active_batch:
                    continuations.append(
                        self._continue_projection(
                            projection,
                            principal=principal,
                            reason="llm_start_window_insufficient",
                        )
                    )
                active_batch = []
            except USER_DISTILLATION_RETRYABLE_ERRORS as exc:
                for projection in active_batch:
                    deferred.append(
                        self._defer_projection(
                            projection,
                            principal=principal,
                            error=exc,
                        )
                    )
                active_batch = []
            except UserDistillationConflict:
                for projection in active_batch:
                    failed.append(
                        self._defer_projection(
                            projection,
                            principal=principal,
                            failure_class="internal",
                            failure_code="durable_state_conflict",
                        )
                    )
                active_batch = []
        if active_batch:
            ready_batch: list[dict[str, Any]] = []
            for projection in active_batch:
                digest = str(projection.get("projection_digest", ""))
                if digest in prepared:
                    ready_batch.append(projection)
                    continue
                preparation_error = preparation_failures.get(digest)
                if isinstance(preparation_error, LLMStartWindowInsufficient):
                    continuations.append(
                        self._continue_projection(
                            projection,
                            principal=principal,
                            reason="llm_start_window_insufficient",
                        )
                    )
                    continue
                if isinstance(
                    preparation_error,
                    USER_DISTILLATION_RETRYABLE_ERRORS,
                ):
                    deferred.append(
                        self._defer_projection(
                            projection,
                            principal=principal,
                            error=preparation_error,
                        )
                    )
                    continue
                continuations.append(
                    self._continue_projection(
                        projection,
                        principal=principal,
                        reason="admission_shards_remaining",
                    )
                )
            active_batch = ready_batch
        if active_batch:
            # Do not make projections for the same user candidate race just
            # to let the durable cross-Sidecar lease choose a winner.  The
            # lease remains the authority across processes, while this local
            # scheduler marks local contenders before entering the executor.
            # Contenders still persist their independent Evidence, then stop
            # immediately before shared-card formalization and durably
            # continue.  This preserves evidence completeness without racing
            # the same candidate or emitting redundant deep calls.
            forced_continuation_digests: set[str] = set()
            occupied_semantic_keys: set[str] = set()
            for projection in active_batch:
                digest = str(projection.get("projection_digest", ""))
                decisions = [
                    item
                    for item in prepared.get(digest, [])
                    if item.status != "rejected"
                    and item.candidate_anchor
                    and item.knowledge_candidate_ref
                    and item.card_types
                ]
                existing_candidates: list[dict[str, Any]] = []
                for decision in decisions:
                    existing_candidates.extend(
                        self._existing_card_candidates(
                            principal.user_id,
                            decision,
                        )
                    )
                semantic_keys = set(
                    user_card_convergence_semantic_keys(
                        decisions,
                        existing_candidates,
                    )
                )
                if semantic_keys.intersection(occupied_semantic_keys):
                    forced_continuation_digests.add(digest)
                    continue
                occupied_semantic_keys.update(semantic_keys)
        else:
            forced_continuation_digests = set()
        if active_batch:
            outcomes: dict[int, tuple[str, dict[str, Any]]] = {}
            with ThreadPoolExecutor(
                max_workers=min(
                    USER_DEEP_PROJECTION_CONCURRENCY,
                    len(active_batch),
                ),
                thread_name_prefix="user-deep-projection",
            ) as executor:
                future_by_index = {}
                for index, projection in enumerate(active_batch):
                    context = copy_context()
                    future = executor.submit(
                        context.run,
                        self._process_claimed_projection_outcome,
                        projection,
                        principal=principal,
                        workspace=workspace,
                        policies=policies,
                        cycle_id=cycle_id,
                        prepared_decisions=prepared.get(
                            str(
                                projection.get(
                                    "projection_digest",
                                    "",
                                )
                            )
                        ),
                        preformalization_continuation_reason=(
                            "user_candidate_convergence_busy"
                            if str(
                                projection.get(
                                    "projection_digest",
                                    "",
                                )
                            )
                            in forced_continuation_digests
                            else ""
                        ),
                        execution_guard=guard,
                    )
                    future_by_index[future] = index
                for future in as_completed(future_by_index):
                    outcomes[future_by_index[future]] = future.result()

            # Commit order in the returned summary remains deterministic even
            # though provider calls and independent SQLite transactions run
            # concurrently.
            for index in range(len(active_batch)):
                kind, value = outcomes[index]
                if kind == "processed":
                    processed.append(value)
                elif kind == "deferred":
                    deferred.append(value)
                elif kind == "continued":
                    continuations.append(value)
                elif kind == "failed":
                    failed.append(value)
                else:
                    raise UserDistillationConflict(
                        "projection_batch_outcome_invalid"
                    )
        status = (
            "failed"
            if failed
            else "deferred"
            if deferred
            else "ok"
        )
        return {
            "status": status,
            "processed": processed,
            "deferred": deferred,
            "continuations": continuations,
            "failed": failed,
            "summary": {
                "due": len(batch),
                "processed": len(processed),
                "deferred": len(deferred),
                "continuations": len(continuations),
                "failed": len(failed),
            },
        }

    def _process_claimed_projection_outcome(
        self,
        projection: dict[str, Any],
        *,
        principal: AuthenticatedPrincipal,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        cycle_id: str,
        prepared_decisions: list[AdmissionDecision] | None,
        execution_guard: Callable[[], None],
        preformalization_continuation_reason: str = "",
    ) -> tuple[str, dict[str, Any]]:
        """Process one independent projection behind its own lease heartbeat."""

        execution_guard()
        try:
            with self.conversation_runtime.projection_batch_lease(
                [projection],
                execution_guard=execution_guard,
            ) as projection_guard:
                return (
                    "processed",
                    self.process_projection(
                        projection,
                        principal=principal,
                        workspace=workspace,
                        policies=policies,
                        cycle_id=cycle_id,
                        prepared_decisions=prepared_decisions,
                        preformalization_continuation_reason=(
                            preformalization_continuation_reason
                        ),
                        execution_guard=projection_guard,
                    ),
                )
        except LeaseLostError:
            raise
        except LLMStartWindowInsufficient:
            return (
                "continued",
                self._continue_projection(
                    projection,
                    principal=principal,
                    reason="llm_start_window_insufficient",
                ),
            )
        except UserDistillationContinuationRequired as exc:
            return (
                "continued",
                self._continue_projection(
                    projection,
                    principal=principal,
                    reason=str(exc),
                ),
            )
        except USER_DISTILLATION_RETRYABLE_ERRORS as exc:
            return (
                "deferred",
                self._defer_projection(
                    projection,
                    principal=principal,
                    error=exc,
                ),
            )
        except UserDistillationConflict:
            return (
                "failed",
                self._defer_projection(
                    projection,
                    principal=principal,
                    failure_class="internal",
                    failure_code="durable_state_conflict",
                ),
            )
        except Exception:
            # One unexpected projection-local failure must still release its
            # durable public lease.  Otherwise ThreadPoolExecutor propagates
            # the exception out of the whole batch and the unit remains
            # `running` until lease expiry, delaying unrelated work and
            # obscuring the original failure behind lease_expired_reclaimed.
            return (
                "failed",
                self._defer_projection(
                    projection,
                    principal=principal,
                    failure_class="internal",
                    failure_code="unexpected_projection_failure",
                ),
            )

    def _drain_logical_cluster_repairs(
        self,
        principal: AuthenticatedPrincipal,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        execution_guard()
        repairs = self.conversation_runtime.pending_logical_cluster_repairs(
            route_scope=self.route_scope,
            owner_user_id=principal.user_id,
            workspace_id=workspace.workspace_id,
            limit=100,
        )
        remapped_claim_ids: set[str] = set()
        cards_needing_refresh: set[str] = set()
        for repair in repairs:
            execution_guard()
            canonical_ref = str(repair["canonical_cluster_ref"])
            alias_ref = str(repair["alias_cluster_ref"])
            canonical_subject = self.store.evidence_subject_ref(
                owner_user_id=principal.user_id,
                subject_kind="evidence_cluster",
                semantic_value=canonical_ref,
            )
            alias_subject = self.store.evidence_subject_ref(
                owner_user_id=principal.user_id,
                subject_kind="evidence_cluster",
                semantic_value=alias_ref,
            )
            result = self.store.remap_evidence_clusters(
                owner_user_id=principal.user_id,
                canonical_cluster_id=canonical_subject,
                alias_cluster_ids=[alias_subject],
            )
            execution_guard()
            self.conversation_runtime.complete_logical_cluster_repair(
                route_scope=self.route_scope,
                owner_user_id=principal.user_id,
                workspace_id=workspace.workspace_id,
                repair_id=str(repair["repair_id"]),
                canonical_cluster_ref=canonical_ref,
                alias_cluster_ref=alias_ref,
            )
            remapped_claim_ids.update(result["remapped_claim_ids"])
            cards_needing_refresh.update(result["cards_needing_refresh"])
        return {
            "status": "repaired" if repairs else "unchanged",
            "repair_count": len(repairs),
            "remapped_claim_ids": sorted(remapped_claim_ids),
            "cards_needing_refresh": sorted(cards_needing_refresh),
        }

    def _defer_projection(
        self,
        projection: dict[str, Any],
        *,
        principal: AuthenticatedPrincipal,
        error: Exception | None = None,
        failure_class: str = "",
        failure_code: str = "",
    ) -> dict[str, Any]:
        processing_unit_id = str(
            projection.get("processing_unit_id", "")
        )
        failure_detail_code = ""
        if error is not None:
            failure_class, failure_code = classify_user_route_failure(error)
            failure_detail_code = user_route_failure_detail_code(error)
        local_state_defer_recorded = False
        try:
            processing = self.store.get_processing_unit(processing_unit_id)
            attempt_count = int(
                (processing or {})
                .get("payload", {})
                .get("retry_attempts", 0)
                or 0
            )
        except Exception:
            processing = None
            attempt_count = 0
        retry_at = (
            datetime.now(timezone.utc)
            + timedelta(minutes=user_distillation_retry_delay_minutes(attempt_count))
        ).astimezone().isoformat(timespec="seconds")
        try:
            if processing is None:
                self.store.begin_processing_unit(
                    processing_unit_id,
                    owner_user_id=principal.user_id,
                    projection_digest=str(
                        projection.get("projection_digest", "")
                    ),
                )
            self.store.mark_processing_deferred(
                processing_unit_id,
                failure_class=failure_class,
                failure_code=failure_code,
                failure_detail_code=failure_detail_code,
                retry_at=retry_at,
                retry_attempts=attempt_count + 1,
            )
            local_state_defer_recorded = True
        except Exception:
            # The route journal and route-neutral queue live in separate
            # SQLite databases.  A local journal write failure must not stop
            # the authoritative queue transition below; replay can rebuild
            # the journal state from the unchanged projection on retry.
            local_state_defer_recorded = False
        self.conversation_runtime.defer_processing_unit(
            route_scope=self.route_scope,
            processing_unit_id=processing_unit_id,
            lease_token=str(projection.get("lease_token", "")),
            reason=f"{failure_class}:{failure_code}",
            retry_at=retry_at,
        )
        return {
            "processing_unit_id": processing_unit_id,
            "failure_class": failure_class,
            "failure_code": failure_code,
            "failure_detail_code": failure_detail_code,
            "retry_at": retry_at,
            "local_state_defer_recorded": local_state_defer_recorded,
        }

    def _continue_projection(
        self,
        projection: dict[str, Any],
        *,
        principal: AuthenticatedPrincipal,
        reason: str,
    ) -> dict[str, Any]:
        """Release a bounded partial projection for the next maintenance pass."""

        processing_unit_id = str(
            projection.get("processing_unit_id", "")
        )
        retry_at = (
            datetime.now(timezone.utc) + timedelta(seconds=1)
        ).astimezone().isoformat(timespec="seconds")
        local_state_continuation_recorded = False
        try:
            if self.store.get_processing_unit(processing_unit_id) is None:
                self.store.begin_processing_unit(
                    processing_unit_id,
                    owner_user_id=principal.user_id,
                    projection_digest=str(
                        projection.get("projection_digest", "")
                    ),
                )
            self.store.mark_processing_continuation(
                processing_unit_id,
                reason=reason,
                retry_at=retry_at,
            )
            local_state_continuation_recorded = True
        except Exception:
            local_state_continuation_recorded = False
        self.conversation_runtime.continue_processing_unit(
            route_scope=self.route_scope,
            processing_unit_id=processing_unit_id,
            lease_token=str(projection.get("lease_token", "")),
            retry_at=retry_at,
        )
        return {
            "processing_unit_id": processing_unit_id,
            "continuation_reason": reason,
            "retry_at": retry_at,
            "local_state_continuation_recorded": (
                local_state_continuation_recorded
            ),
        }

    def process_projection(
        self,
        projection: dict[str, Any],
        *,
        principal: AuthenticatedPrincipal,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        cycle_id: str,
        prepared_decisions: list[AdmissionDecision] | None = None,
        preformalization_continuation_reason: str = "",
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        return self._process_projection_batch(
            projection,
            principal=principal,
            workspace=workspace,
            policies=policies,
            cycle_id=cycle_id,
            prepared_decisions=prepared_decisions,
            preformalization_continuation_reason=(
                preformalization_continuation_reason
            ),
            execution_guard=execution_guard,
        )

    def _process_projection_batch(
        self,
        projection: dict[str, Any],
        *,
        principal: AuthenticatedPrincipal,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        cycle_id: str,
        prepared_decisions: list[AdmissionDecision] | None,
        preformalization_continuation_reason: str,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        guard = execution_guard or (lambda: None)
        guard()
        self._validate_projection(projection, principal, workspace)
        self._remap_projection_cluster_aliases(projection, principal)
        processing_unit_id = str(projection["processing_unit_id"])
        lease_token = str(projection.get("lease_token", ""))
        source_digest = str(projection["projection_digest"])
        guard()
        processing = self.store.begin_processing_unit(
            processing_unit_id,
            owner_user_id=principal.user_id,
            projection_digest=source_digest,
        )
        payload = dict(processing.get("payload", {}))
        if processing.get("stage") == "cancelled":
            cancellation_receipt = {
                "store": "user_distillation",
                "effect": "processing_cancelled",
                "processing_unit_id": processing_unit_id,
                "reason": str(payload.get("reason", "processing_cancelled")),
            }
            result = {
                "processing_unit_id": processing_unit_id,
                "status": "cancelled",
                "reason": cancellation_receipt["reason"],
                "receipts": [cancellation_receipt],
            }
            guard()
            self.conversation_runtime.commit_processing_unit(
                route_scope=self.route_scope,
                processing_unit_id=processing_unit_id,
                lease_token=lease_token,
                target_receipts=[cancellation_receipt],
                execution_guard=guard,
            )
            return result
        if processing.get("stage") == "completed":
            receipts = list(payload.get("receipts", []))
            result = dict(payload.get("result", {}))
            guard()
            self.conversation_runtime.commit_processing_unit(
                route_scope=self.route_scope,
                processing_unit_id=processing_unit_id,
                lease_token=lease_token,
                target_receipts=receipts,
                execution_guard=guard,
            )
            return result
        processing = self.store.start_processing_attempt(
            processing_unit_id,
            owner_user_id=principal.user_id,
        )

        previous = [
            admission_from_dict(item)
            for item in self.store.find_admissions_by_source_projection(source_digest)
        ]
        if previous:
            decisions = previous
        elif prepared_decisions is not None:
            decisions = list(prepared_decisions)
        else:
            decisions = self._single_admissions(
                projection,
                self._scope_candidates(principal, workspace),
                principal.user_id,
                processing_unit_id,
                cycle_id,
                execution_guard=guard,
            )
        if not decisions:
            raise ValueError("projection_anchor_decisions_required")
        if any((item.source_projection_digest or source_digest) != source_digest for item in decisions):
            raise ValueError("projection_anchor_source_mismatch")

        safe_projection = safe_projection_payload(projection)
        safe_slices = {
            str(item["anchor_id"]): item
            for item in safe_projection.get("safe_slices", [])
            if isinstance(item, dict)
        }
        receipts: list[dict[str, Any]] = []
        for decision in decisions:
            guard()
            receipt = self.store.record_admission(decision)
            receipts.append({"store": "user_distillation", "effect": "admission", **receipt})
        guard()
        self.store.advance_processing_unit(
            processing_unit_id,
            "admission_recorded",
            {"admission_ids": [item.admission_id for item in decisions]},
        )
        work_candidates = [
            item
            for item in decisions
            if item.status != "rejected"
            and item.candidate_anchor
            and item.knowledge_candidate_ref
            and item.candidate_label
            and item.work_domain in WORK_DOMAINS
            and item.card_types
            and item.scope_applications
        ]
        if not work_candidates:
            return self._complete_projection(
                processing_unit_id,
                lease_token,
                receipts,
                {
                    "processing_unit_id": processing_unit_id,
                    "status": "anchors_filtered",
                    "anchors": [
                        {"anchor_id": item.anchor_id, "status": item.status, "reason": item.reason}
                        for item in decisions
                    ],
                    "receipts": receipts,
                },
                execution_guard=guard,
            )

        eligible: list[AdmissionDecision] = []
        evidence_by_key: dict[tuple[str, str], list[EvidenceClaim]] = {}
        material_by_anchor: dict[str, dict[str, Any]] = {}
        new_claim_ids: list[str] = []
        for decision in work_candidates:
            guard()
            safe_slice = safe_slices.get(decision.anchor_id)
            if safe_slice is None or str(safe_slice.get("slice_ref", "")) != decision.safe_slice_ref:
                raise ValueError("admitted_anchor_safe_slice_missing")
            material_by_anchor[decision.anchor_id] = safe_slice
            claims = self._commit_evidence(
                decision,
                {
                    **projection,
                    "projection_digest": decision.projection_digest,
                    "text": str(safe_slice["text"]),
                    "safe_slice_ref": decision.safe_slice_ref,
                },
                principal,
                execution_guard=guard,
            )
            new_claim_ids.extend(item.claim_id for item in claims)
            receipts.extend(
                {
                    "store": "user_distillation",
                    "effect": "evidence",
                    "anchor_id": decision.anchor_id,
                    "claim_id": item.claim_id,
                }
                for item in claims
            )
            eligible_types: list[str] = []
            evidence_subject = (
                decision.candidate_anchor
                if decision.candidate_anchor.startswith("subject-hmac:")
                else self.store.evidence_subject_ref(
                    owner_user_id=principal.user_id,
                    subject_kind="candidate_anchor",
                    semantic_value=decision.candidate_anchor,
                )
            )
            for card_type in decision.card_types:
                ledger = self.store.list_evidence(
                    principal.user_id,
                    evidence_subject,
                    card_type,
                )
                evidence_by_key[(decision.anchor_id, card_type)] = ledger
                threshold_met = evidence_threshold(card_type, ledger)
                gaps_closed_by_repetition = (
                    decision.status == "unbound_work_candidate"
                    and bool(decision.missing_evidence)
                    and set(decision.missing_evidence).issubset(
                        LOW_FRICTION_TEAM_HANDBOOK_GAPS
                    )
                    and threshold_met
                )
                if threshold_met and (
                    decision.status == "admitted_work_candidate"
                    or gaps_closed_by_repetition
                ):
                    eligible_types.append(card_type)
                    continue
                candidate_identity = deterministic_admission_candidate_identity(
                    owner_user_id=principal.user_id,
                    resource_type=card_type,
                    work_domain=decision.work_domain,
                    admission_anchor=decision.candidate_anchor,
                )
                self.store.upsert_candidate(
                    {
                        "candidate_id": stable_id(
                            "candidate",
                            f"{principal.user_id}:{candidate_identity}:{card_type}",
                        ),
                        "owner_user_id": principal.user_id,
                        "candidate_anchor": decision.candidate_anchor,
                        "candidate_identity": candidate_identity,
                        "anchor_id": decision.anchor_id,
                        "card_type": card_type,
                        "state": "insufficient_evidence",
                        "evidence_refs": [item.claim_id for item in ledger],
                    },
                    processing_unit_id=processing_unit_id,
                )
                guard()
            existing_knowledge_candidate = (
                self.store.get_knowledge_candidate(
                    decision.knowledge_candidate_ref,
                    owner_user_id=principal.user_id,
                )
                or {}
            )
            all_candidate_evidence = sorted(
                {
                    claim.claim_id
                    for card_type in decision.card_types
                    for claim in evidence_by_key.get(
                        (decision.anchor_id, card_type),
                        [],
                    )
                    if claim.ledger_state != "discarded"
                }
            )
            effective_missing = list(decision.missing_evidence)
            if eligible_types and set(effective_missing).issubset(
                LOW_FRICTION_TEAM_HANDBOOK_GAPS
            ):
                effective_missing = []
            self.store.upsert_knowledge_candidate(
                {
                    **existing_knowledge_candidate,
                    "candidate_ref": decision.knowledge_candidate_ref,
                    "owner_user_id": principal.user_id,
                    "candidate_anchor": decision.candidate_anchor,
                    "candidate_label": str(
                        existing_knowledge_candidate.get("candidate_label")
                        or decision.candidate_label
                    ),
                    "work_domain": decision.work_domain,
                    "card_types": sorted(
                        {
                            *[
                                str(item)
                                for item in existing_knowledge_candidate.get(
                                    "card_types", []
                                )
                            ],
                            *decision.card_types,
                        }
                    ),
                    "semantic_match_terms": sorted(
                        {
                            *[
                                str(item)
                                for item in existing_knowledge_candidate.get(
                                    "semantic_match_terms", []
                                )
                                if str(item)
                            ],
                            *decision.semantic_match_terms,
                        }
                    )[:24],
                    "future_use_questions": list(
                        dict.fromkeys(
                            [
                                *[
                                    str(item)
                                    for item in existing_knowledge_candidate.get(
                                        "future_use_questions", []
                                    )
                                    if str(item)
                                ],
                                *decision.future_use_questions,
                            ]
                        )
                    )[:10],
                    "missing_evidence": effective_missing,
                    "state": (
                        "ready_for_extraction"
                        if eligible_types
                        else "unbound_work_candidate"
                        if decision.status == "unbound_work_candidate"
                        else "insufficient_evidence"
                    ),
                    "evidence_refs": sorted(
                        {
                            *[
                                str(item)
                                for item in existing_knowledge_candidate.get(
                                    "evidence_refs", []
                                )
                                if str(item)
                            ],
                            *all_candidate_evidence,
                        }
                    ),
                    "expires_at": (
                        decision.expires_at
                        if decision.status == "unbound_work_candidate"
                        else ""
                    ),
                },
                processing_unit_id=processing_unit_id,
            )
            if eligible_types:
                eligible.append(
                    AdmissionDecisionCopy.as_admitted(
                        decision,
                        eligible_types,
                    )
                )
        guard()
        self.store.advance_processing_unit(
            processing_unit_id,
            "evidence_recorded",
            {"evidence_claim_ids": sorted(set(new_claim_ids))},
        )
        if not eligible:
            return self._complete_projection(
                processing_unit_id,
                lease_token,
                receipts,
                {
                    "processing_unit_id": processing_unit_id,
                    "status": "candidates_accumulated",
                    "anchors": [item.anchor_id for item in work_candidates],
                    "receipts": receipts,
                },
                execution_guard=guard,
            )

        if preformalization_continuation_reason:
            raise UserDistillationContinuationRequired(
                preformalization_continuation_reason
            )

        return self._formalize_eligible_candidates(
            processing_unit_id=processing_unit_id,
            lease_token=lease_token,
            principal=principal,
            workspace=workspace,
            policies=policies,
            projection=projection,
            eligible=eligible,
            material_by_anchor=material_by_anchor,
            evidence_by_key=evidence_by_key,
            receipts=receipts,
            cycle_id=cycle_id,
            execution_guard=guard,
        )

    def _formalize_eligible_candidates(
        self,
        *,
        processing_unit_id: str,
        lease_token: str,
        principal: AuthenticatedPrincipal,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        projection: dict[str, Any],
        eligible: list[AdmissionDecision],
        material_by_anchor: dict[str, dict[str, Any]],
        evidence_by_key: dict[tuple[str, str], list[EvidenceClaim]],
        receipts: list[dict[str, Any]],
        cycle_id: str,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        initial_candidates: list[dict[str, Any]] = []
        for admission in eligible:
            initial_candidates.extend(
                self._existing_card_candidates(
                    principal.user_id,
                    admission,
                )
            )
        semantic_keys = user_card_convergence_semantic_keys(
            eligible,
            initial_candidates,
        )
        try:
            with self.semantic_leases.lease(
                route_scope=self.route_scope,
                owner_user_id=principal.user_id,
                semantic_keys=semantic_keys,
                lease_owner=stable_id(
                    "user_candidate_worker", processing_unit_id
                ),
                execution_guard=execution_guard,
            ) as candidate_guard:
                candidate_guard()
                # A sibling window may have committed Evidence while this
                # projection waited.  Deep must see the complete current set.
                for admission in eligible:
                    evidence_subject = (
                        admission.candidate_anchor
                        if admission.candidate_anchor.startswith(
                            "subject-hmac:"
                        )
                        else self.store.evidence_subject_ref(
                            owner_user_id=principal.user_id,
                            subject_kind="candidate_anchor",
                            semantic_value=admission.candidate_anchor,
                        )
                    )
                    for card_type in admission.card_types:
                        evidence_by_key[(admission.anchor_id, card_type)] = (
                            self.store.list_evidence(
                                principal.user_id,
                                evidence_subject,
                                card_type,
                            )
                        )
                all_evidence = list(
                    {
                        item.claim_id: item
                        for admission in eligible
                        for card_type in admission.card_types
                        for item in evidence_by_key[
                            (admission.anchor_id, card_type)
                        ]
                        if item.ledger_state != "discarded"
                    }.values()
                )
                candidates: list[dict[str, Any]] = []
                for admission in eligible:
                    candidates.extend(
                        self._existing_card_candidates(
                            principal.user_id,
                            admission,
                        )
                    )
                candidates = list(
                    {
                        str(item["card_ref_id"]): item
                        for item in candidates
                        if item.get("card_ref_id")
                    }.values()
                )[:20]
                cards = self._deep_cards_for_processing(
                    processing_unit_id=processing_unit_id,
                    principal=principal,
                    workspace=workspace,
                    projection=projection,
                    admissions=eligible,
                    material_by_anchor=material_by_anchor,
                    evidence_by_key=evidence_by_key,
                    all_evidence=all_evidence,
                    existing_candidates=candidates,
                    cycle_id=cycle_id,
                    execution_guard=candidate_guard,
                )
                candidate_guard()
                if not cards:
                    return self._complete_projection(
                        processing_unit_id,
                        lease_token,
                        receipts,
                        {
                            "processing_unit_id": processing_unit_id,
                            "status": "deep_candidates_filtered",
                            "cards": [],
                            "anchors": [
                                item.anchor_id for item in eligible
                            ],
                            "receipts": receipts,
                        },
                        execution_guard=candidate_guard,
                    )
                resolve_card_relations(cards, candidates)
                self._materialize_cards(
                    cards,
                    processing_unit_id=processing_unit_id,
                    principal=principal,
                    policies=policies,
                    evidence=all_evidence,
                    receipts=receipts,
                    execution_guard=candidate_guard,
                )
                result = {
                    "processing_unit_id": processing_unit_id,
                    "status": "formal_cards_created",
                    "cards": [card.local_resource_id for card in cards],
                    "anchors": [item.anchor_id for item in eligible],
                    "receipts": receipts,
                }
                return self._complete_projection(
                    processing_unit_id,
                    lease_token,
                    receipts,
                    result,
                    execution_guard=candidate_guard,
                )
        except RouteSemanticLeaseBusy as exc:
            raise UserDistillationContinuationRequired(
                "user_candidate_convergence_busy"
            ) from exc

    def _deep_cards_for_processing(
        self,
        *,
        processing_unit_id: str,
        principal: AuthenticatedPrincipal,
        workspace: WorkspaceRecord,
        projection: dict[str, Any],
        admissions: list[AdmissionDecision],
        material_by_anchor: dict[str, dict[str, Any]],
        evidence_by_key: dict[tuple[str, str], list[EvidenceClaim]],
        all_evidence: list[EvidenceClaim],
        existing_candidates: list[dict[str, Any]],
        cycle_id: str,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[KnowledgeCardDraft]:
        guard = execution_guard or (lambda: None)
        guard()
        processing = self.store.get_processing_unit(processing_unit_id) or {}
        payload = dict(processing.get("payload", {}))
        stored_cards = payload.get("deep_cards")
        if isinstance(stored_cards, list):
            cards = [knowledge_card_from_dict(item) for item in stored_cards]
            if not cards and not bool(
                payload.get("deep_terminal_no_cards", False)
            ):
                raise UserDistillationConflict("deep_recorded_cards_missing")
            for card in cards:
                card.validate()
            # deep_cards is the durable aggregate.  A crash can happen after
            # recording it but before replay payload compaction; finish that
            # cleanup on replay instead of retaining model output until the
            # background retention deadline.
            for effect in self.store.list_llm_effects_for_processing_unit(
                processing_unit_id,
                owner_user_id=principal.user_id,
                operation="deep_extraction",
            ):
                guard()
                operation_key = str(effect["operation_key"])
                self._replay_deep_effect(
                    operation_key,
                    principal.user_id,
                )
                self.store.compact_llm_effect(
                    operation_key,
                    owner_user_id=principal.user_id,
                    expected_result_hash=str(effect["result_hash"]),
                )
            return cards

        artifact_candidates = safe_artifact_candidates(
            projection.get("artifact_candidate_refs", [])
        )
        allowed_artifact_candidate_refs = {
            str(item["artifact_candidate_ref"])
            for item in artifact_candidates
        }
        effect_keys: set[str] = set()
        covered_anchor_ids: set[str] = set()
        shard_cards: list[KnowledgeCardDraft] = []
        semantic_rejections: list[dict[str, str]] = []
        for effect in self.store.list_llm_effects_for_processing_unit(
            processing_unit_id,
            owner_user_id=principal.user_id,
            operation="deep_extraction",
        ):
            operation_key = str(effect["operation_key"])
            effect_keys.add(operation_key)
            (
                replay_cards,
                replayed_anchors,
                replayed_rejections,
            ) = self._replay_deep_effect(
                operation_key,
                principal.user_id,
            )
            shard_cards.extend(replay_cards)
            covered_anchor_ids.update(replayed_anchors)
            semantic_rejections.extend(replayed_rejections)

        allowed_anchor_ids = {item.anchor_id for item in admissions}
        if not covered_anchor_ids.issubset(allowed_anchor_ids):
            raise UserDistillationConflict(
                "deep_shard_anchor_outside_current_admissions"
            )
        remaining = self._prioritize_deep_admissions(
            [
            item
            for item in admissions
            if item.anchor_id not in covered_anchor_ids
            ]
        )
        if remaining:
            (
                selected,
                llm_payload,
                operation_key,
                selected_evidence,
            ) = self._pack_deep_admissions(
                processing_unit_id=processing_unit_id,
                owner_user_id=principal.user_id,
                admissions=remaining,
                material_by_anchor=material_by_anchor,
                evidence_by_key=evidence_by_key,
                existing_candidates=existing_candidates,
                artifact_candidates=artifact_candidates,
            )
            output_tokens = deep_output_token_limit(self.store.paths)
            # Do not create a durable reservation that is already known to be
            # unable to reach the Provider and commit inside this pass.
            assert_llm_start_window(
                user_distillation_llm_timeout_seconds() + 5.0
            )
            reservation_id, llm_payload, input_tokens = (
                self._reserve_deep_attempt(
                    owner_user_id=principal.user_id,
                    operation_key=operation_key,
                    cycle_id=cycle_id,
                    output_tokens=output_tokens,
                    payload=llm_payload,
                )
            )
            self.store.advance_processing_unit(
                processing_unit_id,
                "deep_inflight",
                {
                    "deep_operation_key": operation_key,
                    "deep_reservation_id": reservation_id,
                    "deep_input_tokens": input_tokens,
                    "deep_output_tokens": output_tokens,
                    "deep_covered_anchor_count": len(covered_anchor_ids),
                },
            )
            completion_limit = self._reserved_completion_limit(
                reservation_id
            )
            try:
                guard()
                with llm_provider_slot(
                    user_distillation_llm_timeout_seconds() + 5.0
                ):
                    self._charge_active_llm_or_defer(
                        task="user_knowledge_deep_extraction.v1",
                        reservation_id=reservation_id,
                    )
                    self.store.mark_budget_inflight(reservation_id)
                    guard()
                    raw = self.llm.deep_extract(
                        llm_payload,
                        max_completion_tokens=completion_limit,
                    )
                guard()
            except Exception:
                self._settle_failed_llm_attempt(
                    reservation_id,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )
                raise

            evidence_refs = {
                key: [item.claim_id for item in value]
                for key, value in evidence_by_key.items()
                if key[0] in {item.anchor_id for item in selected}
            }
            relation_targets = {
                str(item["card_ref_id"])
                for item in existing_candidates
                if item.get("card_ref_id")
            }
            try:
                validate_user_llm_output_limits(raw, task="deep")
                raw = restore_deep_output_aliases(raw, selected)
                shard_rejections: list[dict[str, str]] = []
                accepted_anchor_ids: set[str] = set()
                cards = validate_deep_cards_batch(
                    raw,
                    owner_user_id=principal.user_id,
                    admissions=selected,
                    evidence_refs=evidence_refs,
                    source_workspace_ids=[workspace.workspace_id],
                    allowed_artifact_candidate_refs=(
                        allowed_artifact_candidate_refs
                    ),
                    existing_card_candidates=existing_candidates,
                    allowed_relation_targets=relation_targets,
                    semantic_rejections=shard_rejections,
                    accepted_anchor_ids=accepted_anchor_ids,
                    allow_empty_after_safety=True,
                )
            except Exception:
                self._settle_failed_llm_attempt(
                    reservation_id,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )
                raise
            selected_anchor_ids = {item.anchor_id for item in selected}
            rejected_anchor_ids = {
                str(item.get("anchor_id", ""))
                for item in shard_rejections
                if str(item.get("anchor_id", ""))
            }
            disposed_anchor_ids = accepted_anchor_ids | rejected_anchor_ids
            if not disposed_anchor_ids.issubset(selected_anchor_ids):
                self._settle_failed_llm_attempt(
                    reservation_id,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )
                raise UserDistillationConflict(
                    "deep_disposition_anchor_outside_selected_shard"
                )
            if not disposed_anchor_ids:
                # Model omission is not a semantic rejection.  Keep the
                # Admission pending and rerun it as its own durable Deep task
                # after normal retry backoff instead of silently consuming it.
                self.store.settle_budget(
                    reservation_id,
                    input_tokens,
                    completion_limit,
                )
                raise ValueError(
                    "deep_model_omitted_all_selected_admissions"
                )
            guard()
            self.store.record_llm_effect(
                operation_key=operation_key,
                owner_user_id=principal.user_id,
                operation="deep_extraction",
                reservation_id=reservation_id,
                input_tokens=input_tokens,
                output_tokens=completion_limit,
                result={
                    "covered_anchor_ids": [
                        item.anchor_id
                        for item in selected
                        if item.anchor_id in disposed_anchor_ids
                    ],
                    "cards": [asdict(card) for card in cards],
                    "semantic_rejections": shard_rejections,
                },
                processing_unit_ids=[processing_unit_id],
            )
            self.store.settle_budget(
                reservation_id,
                input_tokens,
                completion_limit,
            )
            effect_keys.add(operation_key)
            covered_anchor_ids.update(disposed_anchor_ids)
            shard_cards.extend(cards)
            semantic_rejections.extend(shard_rejections)

        if covered_anchor_ids != allowed_anchor_ids:
            raise UserDistillationContinuationRequired(
                "deep_subunits_pending"
            )
        merged_cards = merge_deep_card_shards(shard_cards)
        if not merged_cards:
            guard()
            self.store.advance_processing_unit(
                processing_unit_id,
                "deep_recorded",
                {
                    "deep_cards": [],
                    "deep_terminal_no_cards": True,
                    "deep_semantic_rejections": semantic_rejections,
                },
            )
            for operation_key in sorted(effect_keys):
                effect = self.store.get_llm_effect(operation_key)
                if effect and effect.get("payload_state") == "replayable":
                    self.store.compact_llm_effect(
                        operation_key,
                        owner_user_id=principal.user_id,
                        expected_result_hash=str(effect["result_hash"]),
                    )
            return []
        guard()
        self.store.advance_processing_unit(
            processing_unit_id,
            "deep_recorded",
            {
                "deep_cards": [asdict(card) for card in merged_cards],
                "deep_terminal_no_cards": False,
                "deep_semantic_rejections": semantic_rejections,
            },
            relation_refs={
                "local_resource": [
                    card.local_resource_id for card in merged_cards
                ]
            },
        )
        for operation_key in sorted(effect_keys):
            effect = self.store.get_llm_effect(operation_key)
            if effect and effect.get("payload_state") == "replayable":
                self.store.compact_llm_effect(
                    operation_key,
                    owner_user_id=principal.user_id,
                    expected_result_hash=str(effect["result_hash"]),
                )
        return merged_cards

    def _pack_deep_admissions(
        self,
        *,
        processing_unit_id: str,
        owner_user_id: str,
        admissions: list[AdmissionDecision],
        material_by_anchor: Mapping[str, dict[str, Any]],
        evidence_by_key: Mapping[
            tuple[str, str], list[EvidenceClaim]
        ],
        existing_candidates: list[dict[str, Any]],
        artifact_candidates: list[dict[str, Any]],
    ) -> tuple[
        list[AdmissionDecision],
        dict[str, Any],
        str,
        list[EvidenceClaim],
    ]:
        selected: list[AdmissionDecision] = []
        selected_evidence: list[EvidenceClaim] = []
        selected_payload_options: dict[str, Any] = {}
        input_limit = user_request_input_limit(
            self.store.paths,
            DEEP_MAX_INPUT_TOKENS_PER_CALL,
        )
        selected_card_count = 0
        for admission in admissions:
            if len(selected) >= DEEP_MAX_ADMISSIONS_PER_CALL:
                break
            admission_card_count = len(admission.card_types)
            if selected_card_count + admission_card_count > MAX_DEEP_CARDS:
                break
            candidate = [*selected, admission]
            evidence = self._deep_evidence_for_admissions(
                candidate,
                evidence_by_key,
            )
            operation_key = self._deep_pack_operation_key(
                processing_unit_id,
                candidate,
            )
            reservation_id = stable_id(
                "budget",
                f"{operation_key}:0",
            )
            payload = self._deep_payload(
                reservation_id=reservation_id,
                admissions=candidate,
                material_by_anchor=material_by_anchor,
                evidence=evidence,
                existing_candidates=existing_candidates,
                artifact_candidates=artifact_candidates,
            )
            input_tokens = user_distillation_input_token_upper_bound(
                "user_knowledge_deep_extraction.v1",
                payload,
                deep_schema(),
            )
            if input_tokens > input_limit:
                if selected:
                    break
                compact_options = self._compact_deep_payload_options(
                    reservation_id=reservation_id,
                    admissions=candidate,
                    material_by_anchor=material_by_anchor,
                    evidence=evidence,
                    existing_candidates=existing_candidates,
                    artifact_candidates=artifact_candidates,
                    input_limit=input_limit,
                )
                if compact_options is None:
                    continue
                payload = self._deep_payload(
                    reservation_id=reservation_id,
                    admissions=candidate,
                    material_by_anchor=material_by_anchor,
                    evidence=evidence,
                    existing_candidates=existing_candidates,
                    artifact_candidates=artifact_candidates,
                    **compact_options,
                )
                input_tokens = user_distillation_input_token_upper_bound(
                    "user_knowledge_deep_extraction.v1",
                    payload,
                    deep_schema(),
                )
                if input_tokens > input_limit:
                    continue
                selected_payload_options = compact_options
            else:
                selected_payload_options = {}
            selected = candidate
            selected_evidence = evidence
            selected_card_count += admission_card_count
        if not selected:
            raise UserDistillationBudgetExceeded(
                "single_deep_subunit_exceeds_cycle_input_budget"
            )
        operation_key = self._deep_pack_operation_key(
            processing_unit_id,
            selected,
        )
        payload = self._deep_payload(
            reservation_id="",
            admissions=selected,
            material_by_anchor=material_by_anchor,
            evidence=selected_evidence,
            existing_candidates=existing_candidates,
            artifact_candidates=artifact_candidates,
            **selected_payload_options,
        )
        return selected, payload, operation_key, selected_evidence

    @staticmethod
    def _prioritize_deep_admissions(
        admissions: list[AdmissionDecision],
    ) -> list[AdmissionDecision]:
        priority = {
            "user_lexicon_entry": 0,
            "user_method_playbook": 1,
            "user_collaboration_protocol": 2,
            "user_judgment_lens": 3,
        }

        def key(item: AdmissionDecision) -> tuple[int, int, str]:
            best = min((priority.get(card_type, 9) for card_type in item.card_types), default=9)
            return best, len(item.card_types), item.admission_id

        return sorted(admissions, key=key)

    def _compact_deep_payload_options(
        self,
        *,
        reservation_id: str,
        admissions: list[AdmissionDecision],
        material_by_anchor: Mapping[str, dict[str, Any]],
        evidence: list[EvidenceClaim],
        existing_candidates: list[dict[str, Any]],
        artifact_candidates: list[dict[str, Any]],
        input_limit: int,
    ) -> dict[str, int | bool] | None:
        for options in (
            {
                "compact": True,
                "material_char_limit": 1_200,
                "evidence_limit": 8,
                "existing_candidate_limit": 4,
                "artifact_candidate_limit": 1,
            },
            {
                "compact": True,
                "material_char_limit": 500,
                "evidence_limit": 3,
                "existing_candidate_limit": 1,
                "artifact_candidate_limit": 0,
            },
            {
                "compact": True,
                "material_char_limit": 220,
                "evidence_limit": 1,
                "existing_candidate_limit": 0,
                "artifact_candidate_limit": 0,
            },
        ):
            payload = self._deep_payload(
                reservation_id=reservation_id,
                admissions=admissions,
                material_by_anchor=material_by_anchor,
                evidence=evidence,
                existing_candidates=existing_candidates,
                artifact_candidates=artifact_candidates,
                **options,
            )
            input_tokens = user_distillation_input_token_upper_bound(
                "user_knowledge_deep_extraction.v1",
                payload,
                deep_schema(),
            )
            if input_tokens <= input_limit:
                return options
        return None

    @staticmethod
    def _deep_evidence_for_admissions(
        admissions: list[AdmissionDecision],
        evidence_by_key: Mapping[
            tuple[str, str], list[EvidenceClaim]
        ],
    ) -> list[EvidenceClaim]:
        return list(
            {
                claim.claim_id: claim
                for admission in admissions
                for card_type in admission.card_types
                for claim in evidence_by_key.get(
                    (admission.anchor_id, card_type),
                    [],
                )
                if claim.ledger_state != "discarded"
            }.values()
        )

    @staticmethod
    def _deep_payload(
        *,
        reservation_id: str,
        admissions: list[AdmissionDecision],
        material_by_anchor: Mapping[str, dict[str, Any]],
        evidence: list[EvidenceClaim],
        existing_candidates: list[dict[str, Any]],
        artifact_candidates: list[dict[str, Any]],
        compact: bool = False,
        material_char_limit: int | None = None,
        evidence_limit: int | None = None,
        existing_candidate_limit: int | None = None,
        artifact_candidate_limit: int | None = None,
    ) -> dict[str, Any]:
        alias_by_anchor = {
            item.anchor_id: f"d{index}"
            for index, item in enumerate(admissions, start=1)
        }
        max_artifacts = (
            DEEP_ARTIFACT_CANDIDATE_LIMIT
            if artifact_candidate_limit is None
            else max(0, artifact_candidate_limit)
        )
        evidence_values = evidence if evidence_limit is None else evidence[: max(0, evidence_limit)]
        existing_values = (
            existing_candidates
            if existing_candidate_limit is None
            else existing_candidates[: max(0, existing_candidate_limit)]
        )
        return {
            "operation_id": reservation_id,
            "admissions": [
                {
                    **{
                        key: value
                        for key, value in safe_admission_payload(item).items()
                        if key
                        not in {
                            "admission_ref_id",
                            "anchor_id",
                            "safe_slice_ref",
                        }
                    },
                    "admission_alias": alias_by_anchor[item.anchor_id],
                }
                for item in admissions
            ],
            "materials": [
                {
                    "admission_alias": alias_by_anchor[item.anchor_id],
                    "text": compact_text(
                        str(material_by_anchor[item.anchor_id]["text"]),
                        material_char_limit,
                    ),
                }
                for item in admissions
            ],
            "evidence": [
                compact_evidence_payload(safe_evidence_payload(item), compact)
                for item in evidence_values
            ],
            "existing_card_candidates": [
                compact_existing_card_candidate(item, compact)
                for item in existing_values
            ],
            "artifact_candidates": [
                compact_artifact_candidate(item, compact)
                for item in artifact_candidates[:max_artifacts]
            ],
        }

    @staticmethod
    def _deep_pack_operation_key(
        processing_unit_id: str,
        admissions: list[AdmissionDecision],
    ) -> str:
        return (
            f"{processing_unit_id}:deep-pack:"
            + sha256_text(
                canonical_json(
                    [item.anchor_id for item in admissions]
                )
            )
        )

    def _reserve_deep_attempt(
        self,
        *,
        owner_user_id: str,
        operation_key: str,
        cycle_id: str,
        output_tokens: int,
        payload: dict[str, Any],
    ) -> tuple[str, dict[str, Any], int]:
        attempt = 0
        while True:
            reservation_id = stable_id(
                "budget",
                f"{operation_key}:{attempt}",
            )
            llm_payload = {
                **payload,
                "operation_id": reservation_id,
            }
            input_tokens = user_distillation_input_token_upper_bound(
                "user_knowledge_deep_extraction.v1",
                llm_payload,
                deep_schema(),
            )
            existing = self.store.get_budget_reservation(reservation_id)
            if existing is None:
                self.store.reserve_budget(
                    owner_user_id,
                    "deep_extraction",
                    reservation_id,
                    cycle_id,
                    estimated_input_tokens=input_tokens,
                    estimated_output_tokens=output_tokens,
                    max_calls_per_cycle=cycle_budget_limits(self.store.paths)[
                        "max_deep_calls"
                    ],
                    max_input_tokens_per_cycle=cycle_budget_limits(self.store.paths)[
                        "max_input_tokens"
                    ],
                    max_output_tokens_per_cycle=cycle_budget_limits(self.store.paths)[
                        "max_output_tokens"
                    ],
                    **daily_budget_limits(self.store.paths),
                )
                return reservation_id, llm_payload, input_tokens
            if existing["state"] == "reserved":
                self.store.settle_budget(
                    reservation_id,
                    0,
                    0,
                    state="cancelled",
                )
            elif existing["state"] == "inflight":
                self.store.settle_budget(
                    reservation_id,
                    int(existing["reserved_input_tokens"]),
                    int(existing["reserved_output_tokens"]),
                    state="unknown",
                )
            attempt += 1

    def _replay_deep_effect(
        self,
        operation_key: str,
        owner_user_id: str,
    ) -> tuple[
        list[KnowledgeCardDraft],
        set[str],
        list[dict[str, str]],
    ]:
        effect = self.store.get_llm_effect(operation_key)
        if effect is None:
            raise UserDistillationConflict("deep_llm_effect_missing")
        if (
            effect["owner_user_id"] != owner_user_id
            or effect["operation"] != "deep_extraction"
            or effect.get("payload_state") != "replayable"
        ):
            raise UserDistillationConflict(
                "deep_llm_effect_identity_conflict"
            )
        reservation_id = str(effect["reservation_id"])
        reservation = self.store.get_budget_reservation(reservation_id)
        if reservation is None:
            raise UserDistillationConflict(
                "deep_llm_effect_reservation_missing"
            )
        if reservation["state"] in {"reserved", "inflight"}:
            self.store.settle_budget(
                reservation_id,
                int(effect["input_tokens"]),
                int(effect["output_tokens"]),
            )
        elif reservation["state"] != "settled":
            raise UserDistillationConflict(
                "deep_llm_effect_budget_conflict"
            )
        cards_raw = effect["result"].get("cards")
        anchors_raw = effect["result"].get("covered_anchor_ids")
        rejections_raw = effect["result"].get("semantic_rejections")
        if not isinstance(cards_raw, list) or not isinstance(
            anchors_raw,
            list,
        ) or not isinstance(rejections_raw, list):
            raise UserDistillationConflict("deep_llm_effect_invalid")
        anchors = {str(item) for item in anchors_raw if str(item)}
        if len(anchors) != len(anchors_raw):
            raise UserDistillationConflict(
                "deep_llm_effect_anchor_identity_invalid"
            )
        rejections: list[dict[str, str]] = []
        for item in rejections_raw:
            if not isinstance(item, dict):
                raise UserDistillationConflict(
                    "deep_llm_effect_rejection_invalid"
                )
            reason = str(item.get("reason", ""))
            if not reason:
                raise UserDistillationConflict(
                    "deep_llm_effect_rejection_invalid"
                )
            rejections.append(
                {
                    "anchor_id": str(item.get("anchor_id", "")),
                    "resource_type": str(item.get("resource_type", "")),
                    "reason": reason,
                }
            )
        return (
            [knowledge_card_from_dict(item) for item in cards_raw],
            anchors,
            rejections,
        )

    def _materialize_cards(
        self,
        cards: list[KnowledgeCardDraft],
        *,
        processing_unit_id: str,
        principal: AuthenticatedPrincipal,
        policies: LocalPolicies,
        evidence: list[EvidenceClaim],
        receipts: list[dict[str, Any]],
        execution_guard: Callable[[], None] | None = None,
    ) -> None:
        guard = execution_guard or (lambda: None)
        publication_by_card: dict[int, dict[str, Any]] = {}
        evidence_by_card: dict[int, list[EvidenceClaim]] = {}
        for card in cards:
            guard()
            existing = self.store.find_card_control_by_candidate(
                principal.user_id,
                card.candidate_identity,
                card.resource_type,
            )
            if existing:
                card.local_resource_id = str(existing["local_resource_id"])
                card.based_on_canonical_resource_id = str(existing["canonical_resource_id"])
                card.based_on_canonical_revision = int(existing["accepted_canonical_revision"])
                card.based_on_canonical_content_hash = str(
                    existing["accepted_canonical_content_hash"]
                )
            else:
                candidate_id = stable_id(
                    "candidate",
                    f"{principal.user_id}:{card.candidate_identity}:{card.resource_type}",
                )
                candidate = self.store.get_candidate(candidate_id) or {}
                if candidate.get("local_resource_id"):
                    card.local_resource_id = str(candidate["local_resource_id"])
                self.store.upsert_candidate(
                    {
                        **candidate,
                        "candidate_id": candidate_id,
                        "owner_user_id": principal.user_id,
                        "candidate_anchor": card.candidate_anchor,
                        "candidate_identity": card.candidate_identity,
                        "card_type": card.resource_type,
                        "state": "formalizing",
                        "local_resource_id": card.local_resource_id,
                        "evidence_refs": list(card.evidence_refs),
                    },
                    processing_unit_id=processing_unit_id,
                )
            self._resolve_method_components(card, principal, processing_unit_id)
            card_claim_ids = set(card.evidence_refs)
            card_evidence = [
                item
                for item in evidence
                if item.claim_id in card_claim_ids
                and item.card_type == card.resource_type
                and item.ledger_state != "discarded"
            ]
            evidence_by_card[id(card)] = card_evidence
            publication_by_card[id(card)] = (
                user_card_central_publication_decision(
                    card,
                    card_evidence,
                )
            )
        guard()
        self.store.advance_processing_unit(
            processing_unit_id,
            "deep_recorded",
            {"deep_cards": [asdict(card) for card in cards]},
            relation_refs={
                "local_resource": [card.local_resource_id for card in cards]
            },
        )

        for card in cards:
            guard()
            self.store.assert_processing_unit_active(
                processing_unit_id,
                owner_user_id=principal.user_id,
            )

            publication = publication_by_card[id(card)]
            card_evidence = evidence_by_card[id(card)]
            central_requested = bool(
                policies.upload_enabled and policies.team_broker_enabled
            )
            publish_allowed = bool(
                central_requested and publication["eligible"]
            )

            def append_card_effect(
                current_card: KnowledgeCardDraft = card,
                publication_gate: Mapping[str, Any] = publication,
            ) -> dict[str, Any]:
                return self.generated_assets.append_local_revision(
                    route_scope=self.route_scope,
                    local_resource_id=current_card.local_resource_id,
                    resource_type=current_card.resource_type,
                    owner_user_id=current_card.owner_user_id,
                    content=current_card.content_body,
                    content_hash=current_card.content_hash,
                    metadata=safe_card_metadata(
                        current_card,
                        central_publication_gate=publication_gate,
                    ),
                    based_on={
                        "canonical_resource_id": (
                            current_card.based_on_canonical_resource_id
                        ),
                        "canonical_revision": (
                            current_card.based_on_canonical_revision
                        ),
                        "canonical_content_hash": (
                            current_card.based_on_canonical_content_hash
                        ),
                    },
                    processing_unit_id=processing_unit_id,
                )

            committed = self.store.commit_processing_card_effect(
                processing_unit_id=processing_unit_id,
                card=card,
                append_effect=append_card_effect,
                canonical_resource_id=card.based_on_canonical_resource_id,
                accepted_canonical_revision=card.based_on_canonical_revision,
                accepted_canonical_content_hash=(
                    card.based_on_canonical_content_hash
                ),
                binding_status=(
                    "pending"
                    if publish_allowed
                    else "local_only"
                ),
            )
            generated = dict(committed["generated"])
            local_revision = int(generated["local_revision"])
            receipts.append(generated)
            receipts.append(
                {
                    "store": "user_distillation",
                    "effect": "central_publication_gate",
                    "local_resource_id": card.local_resource_id,
                    "eligible": bool(publication["eligible"]),
                    "reason": str(publication["reason"]),
                }
            )
            knowledge_candidates = (
                self.store.list_knowledge_candidates_for_evidence(
                    principal.user_id,
                    card.evidence_refs,
                )
            )
            for knowledge_candidate in knowledge_candidates:
                self.store.upsert_knowledge_candidate(
                    {
                        **knowledge_candidate,
                        "state": "formalized",
                        "missing_evidence": [],
                        # A formal card can consolidate evidence from several
                        # Admission candidates.  Each candidate keeps only its
                        # own ledger relation; the card is the shared semantic
                        # product and carries the union.
                        "evidence_refs": sorted(
                            {
                                str(item)
                                for item in knowledge_candidate.get(
                                    "evidence_refs", []
                                )
                                if str(item)
                            }
                        ),
                    },
                    processing_unit_id=processing_unit_id,
                )
            if not publish_allowed:
                continue
            for scope in card.scope_applications:
                guard()
                self.scope_directory.authorize_governed_scope(
                    principal,
                    scope.scope_ref,
                    "propose",
                    scope.expected_acl_version,
                    scope.observed_scope_lifecycle_epoch,
                )
            proposal = build_proposal(
                card,
                local_revision,
                processing_unit_id,
                principal.endpoint_id,
                card_evidence,
            )
            guard()
            receipts.append(
                self.store.run_processing_effect(
                    processing_unit_id=processing_unit_id,
                    owner_user_id=principal.user_id,
                    effect=lambda: self.generated_assets.enqueue_proposal(
                        proposal
                    ),
                )
            )

    def _complete_projection(
        self,
        processing_unit_id: str,
        lease_token: str,
        receipts: list[dict[str, Any]],
        result: dict[str, Any],
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        guard = execution_guard or (lambda: None)
        guard()
        self.store.advance_processing_unit(
            processing_unit_id,
            "effects_recorded",
            {"receipts": receipts},
        )
        guard()
        self.store.advance_processing_unit(
            processing_unit_id,
            "completed",
            {"receipts": receipts, "result": result},
        )
        guard()
        self.conversation_runtime.commit_processing_unit(
            route_scope=self.route_scope,
            processing_unit_id=processing_unit_id,
            lease_token=lease_token,
            target_receipts=receipts,
            execution_guard=guard,
        )
        return result

    def _single_admissions(
        self,
        projection: dict[str, Any],
        scopes: list[ScopeApplication],
        owner_user_id: str,
        processing_unit_id: str,
        cycle_id: str,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[AdmissionDecision]:
        guard = execution_guard or (lambda: None)
        guard()
        safe = admission_projection_payload(projection)
        source_digest = str(projection["projection_digest"])
        deterministic = deterministic_projection_rejections(projection)
        if not safe["safe_slices"]:
            return deterministic or [
                rejected_anchor_decision(
                    source_digest,
                    stable_id("anchor", f"{source_digest}:no-work-slice"),
                    stable_id("safe-slice", f"{source_digest}:no-work-slice"),
                    "work_scope_gate_failed",
                )
            ]
        if not scopes:
            raise GovernanceAuthorizationError(
                "governed_scope_candidates_unavailable"
            )
        operation_key = f"{processing_unit_id}:admission"
        replayed = self._replay_admission_effect(
            operation_key,
            owner_user_id,
        )
        if replayed is not None:
            for decision in replayed:
                self.store.record_admission(decision)
            self._compact_admission_effect(operation_key, owner_user_id)
            return [*replayed, *deterministic]
        output_tokens = min(3000, 600 + 400 * len(safe["safe_slices"]))
        existing_candidate_values = self._existing_knowledge_candidates(
            owner_user_id
        )
        prompt_existing_candidate_values = admission_prompt_candidates(
            [safe],
            existing_candidate_values,
        )
        existing_candidate_map = {
            str(item["candidate_ref"]): item
            for item in existing_candidate_values
        }
        aliased_request, aliases = build_admission_alias_request(
            [safe],
            scope_candidates={source_digest: scopes},
            existing_candidates=prompt_existing_candidate_values,
        )
        (
            decisions,
            reservation_id,
            input_tokens,
            completion_limit,
        ) = self._run_admission(
            owner_user_id=owner_user_id,
            operation_key=operation_key,
            cycle_id=cycle_id,
            output_tokens=output_tokens,
            aliased_request=aliased_request,
            aliases=aliases,
            projections=[safe],
            scope_candidates={source_digest: scopes},
            existing_candidates=existing_candidate_map,
            execution_guard=guard,
        )
        guard()
        self.store.record_llm_effect(
            operation_key=operation_key,
            owner_user_id=owner_user_id,
            operation="admission_batch",
            reservation_id=reservation_id,
            input_tokens=input_tokens,
            output_tokens=completion_limit,
            result={"decisions": [asdict(item) for item in decisions]},
            processing_unit_ids=[processing_unit_id],
        )
        self.store.settle_budget(
            reservation_id,
            input_tokens,
            completion_limit,
        )
        for decision in decisions:
            self.store.record_admission(decision)
        self._compact_admission_effect(operation_key, owner_user_id)
        return [*decisions, *deterministic]

    def _prepare_batch_admissions(
        self,
        projections: list[dict[str, Any]],
        *,
        principal: AuthenticatedPrincipal,
        workspace: WorkspaceRecord,
        cycle_id: str,
        execution_guard: Callable[[], None] | None = None,
    ) -> PreparedAdmissionBatch:
        guard = execution_guard or (lambda: None)
        guard()
        decisions: dict[str, list[AdmissionDecision]] = {}
        pending: list[dict[str, Any]] = []
        scope_map: dict[str, list[ScopeApplication]] = {}
        processing_by_digest: dict[str, str] = {}
        deterministic_by_digest: dict[str, list[AdmissionDecision]] = {}
        replayed_by_digest: dict[str, list[AdmissionDecision]] = {}
        effect_keys: set[str] = set()
        scopes = self._scope_candidates(principal, workspace)
        for projection in projections:
            guard()
            self._validate_projection(projection, principal, workspace)
            self._remap_projection_cluster_aliases(projection, principal)
            digest = str(projection["projection_digest"])
            processing = self.store.begin_processing_unit(
                str(projection["processing_unit_id"]),
                owner_user_id=principal.user_id,
                projection_digest=digest,
            )
            if processing.get("stage") in {"completed", "cancelled"}:
                # process_projection owns the terminal replay/commit path.  A
                # present key prevents a terminal unit from being mistaken for
                # an unfinished admission shard by the Route scheduler.
                decisions[digest] = []
                continue
            self.store.start_processing_attempt(
                str(projection["processing_unit_id"]),
                owner_user_id=principal.user_id,
            )
            previous = [
                admission_from_dict(item)
                for item in self.store.find_admissions_by_source_projection(
                    digest
                )
            ]
            if previous:
                decisions[digest] = previous
                for effect in self.store.list_llm_effects_for_processing_unit(
                    str(projection["processing_unit_id"]),
                    owner_user_id=principal.user_id,
                    operation="admission_batch",
                ):
                    effect_keys.add(str(effect["operation_key"]))
                continue
            deterministic = deterministic_projection_rejections(projection)
            safe = admission_projection_payload(projection)
            deterministic_by_digest[digest] = deterministic
            if not safe["safe_slices"]:
                decisions[digest] = deterministic or [
                    rejected_anchor_decision(
                        digest,
                        stable_id("anchor", f"{digest}:no-work-slice"),
                        stable_id("safe-slice", f"{digest}:no-work-slice"),
                        "work_scope_gate_failed",
                    )
                ]
                for decision in decisions[digest]:
                    self.store.record_admission(decision)
                continue
            if not scopes:
                raise GovernanceAuthorizationError(
                    "governed_scope_candidates_unavailable"
                )
            pending.append(safe)
            scope_map[digest] = scopes
            processing_by_digest[digest] = str(projection["processing_unit_id"])
        if not pending:
            self._compact_ready_admission_effects(
                effect_keys,
                principal.user_id,
            )
            return PreparedAdmissionBatch(decisions)

        for safe in pending:
            digest = str(safe["projection_ref_id"])
            processing_unit_id = processing_by_digest[digest]
            replayed: list[AdmissionDecision] = []
            for effect in self.store.list_llm_effects_for_processing_unit(
                processing_unit_id,
                owner_user_id=principal.user_id,
                operation="admission_batch",
            ):
                operation_key = str(effect["operation_key"])
                effect_keys.add(operation_key)
                replay = self._replay_admission_effect(
                    operation_key,
                    principal.user_id,
                )
                if replay is None:
                    raise UserDistillationConflict(
                        "admission_shard_effect_missing"
                    )
                replayed.extend(
                    item
                    for item in replay
                    if item.source_projection_digest == digest
                )
            replayed_by_digest[digest] = self._ordered_admission_decisions(
                safe,
                replayed,
                require_complete=False,
            )
            completed = self._completed_admission_projection(
                safe,
                replayed_by_digest[digest],
                deterministic_by_digest[digest],
            )
            if completed is None:
                continue
            decisions[digest] = completed
            for decision in completed:
                self.store.record_admission(decision)

        incomplete = [
            safe
            for safe in pending
            if str(safe["projection_ref_id"]) not in decisions
        ]
        if not incomplete:
            self._compact_ready_admission_effects(
                effect_keys,
                principal.user_id,
            )
            return PreparedAdmissionBatch(decisions)

        existing_candidate_values = self._existing_knowledge_candidates(
            principal.user_id
        )
        prompt_existing_candidate_values = admission_prompt_candidates(
            incomplete,
            existing_candidate_values,
        )
        existing_candidate_map = {
            str(item["candidate_ref"]): item
            for item in existing_candidate_values
        }
        excluded_by_digest: dict[str, set[str]] = {}
        failures_by_digest: dict[str, Exception] = {}
        pack_specs: list[dict[str, Any]] = []
        parallel_call_limit = admission_parallel_call_limit(
            self.store.paths
        )
        if len(incomplete) > 1:
            group_count = min(
                parallel_call_limit,
                len(incomplete),
            )
            pack_groups = [
                incomplete[index::group_count]
                for index in range(group_count)
            ]
        else:
            # A single very large projection may still use several independent
            # anchor shards in parallel.  Multiple projections are partitioned
            # so one provider failure cannot defer every conversation in the
            # claimed batch.
            pack_groups = [
                incomplete for _index in range(parallel_call_limit)
            ]
        for pack_group in pack_groups:
            if not any(
                str(item.get("anchor_id", ""))
                not in {
                    *{
                        decision.anchor_id
                        for decision in replayed_by_digest.get(
                            str(safe["projection_ref_id"]),
                            [],
                        )
                    },
                    *excluded_by_digest.get(
                        str(safe["projection_ref_id"]),
                        set(),
                    ),
                }
                for safe in pack_group
                for item in safe.get("safe_slices", [])
            ):
                continue
            eligible_group: list[dict[str, Any]] = []
            for safe in pack_group:
                digest = str(safe["projection_ref_id"])
                try:
                    self._pack_admission_windows(
                        [safe],
                        scope_map=scope_map,
                        processing_by_digest=processing_by_digest,
                        replayed_by_digest=replayed_by_digest,
                        excluded_by_digest=excluded_by_digest,
                        owner_user_id=principal.user_id,
                        existing_candidates=prompt_existing_candidate_values,
                    )
                except UserDistillationBudgetExceeded as exc:
                    failures_by_digest.setdefault(digest, exc)
                    continue
                eligible_group.append(safe)
            if not eligible_group:
                continue
            (
                admission_windows,
                window_scope_map,
                operation_key,
                selected_processing_ids,
                pack_existing_candidates,
            ) = self._pack_admission_windows(
                eligible_group,
                scope_map=scope_map,
                processing_by_digest=processing_by_digest,
                replayed_by_digest=replayed_by_digest,
                excluded_by_digest=excluded_by_digest,
                owner_user_id=principal.user_id,
                existing_candidates=prompt_existing_candidate_values,
            )
            for window in admission_windows:
                source_digest = str(
                    window["source_projection_ref_id"]
                )
                excluded_by_digest.setdefault(
                    source_digest,
                    set(),
                ).update(
                    str(item["anchor_id"])
                    for item in window.get("safe_slices", [])
                )
            anchor_count = sum(
                len(item.get("safe_slices", []))
                for item in admission_windows
            )
            output_tokens = min(
                8_000,
                800 + 350 * anchor_count,
            )
            aliased_request, aliases = build_admission_alias_request(
                admission_windows,
                scope_candidates=window_scope_map,
                existing_candidates=pack_existing_candidates,
            )
            pack_specs.append(
                {
                    "admission_windows": admission_windows,
                    "window_scope_map": window_scope_map,
                    "operation_key": operation_key,
                    "selected_processing_ids": selected_processing_ids,
                    "output_tokens": output_tokens,
                    "aliased_request": aliased_request,
                    "aliases": aliases,
                }
            )

        first_fatal_error: Exception | None = None
        digest_by_processing = {
            processing_unit_id: digest
            for digest, processing_unit_id in processing_by_digest.items()
        }
        max_workers = max(1, len(pack_specs))
        with ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="user-admission",
        ) as executor:
            future_specs = {
                executor.submit(
                    copy_context().run,
                    partial(
                        self._run_admission,
                        owner_user_id=principal.user_id,
                        operation_key=str(spec["operation_key"]),
                        cycle_id=cycle_id,
                        output_tokens=int(spec["output_tokens"]),
                        aliased_request=dict(spec["aliased_request"]),
                        aliases=dict(spec["aliases"]),
                        projections=list(spec["admission_windows"]),
                        scope_candidates=dict(
                            spec["window_scope_map"]
                        ),
                        existing_candidates=existing_candidate_map,
                        execution_guard=guard,
                    ),
                ): spec
                for spec in pack_specs
            }
            for future in as_completed(future_specs):
                spec = future_specs[future]
                try:
                    (
                        validated,
                        reservation_id,
                        input_tokens,
                        completion_limit,
                    ) = future.result()
                    guard()
                    self.store.record_llm_effect(
                        operation_key=str(spec["operation_key"]),
                        owner_user_id=principal.user_id,
                        operation="admission_batch",
                        reservation_id=reservation_id,
                        input_tokens=input_tokens,
                        output_tokens=completion_limit,
                        result={
                            "decisions": [
                                asdict(item) for item in validated
                            ]
                        },
                        processing_unit_ids=list(
                            spec["selected_processing_ids"]
                        ),
                    )
                    self.store.settle_budget(
                        reservation_id,
                        input_tokens,
                        completion_limit,
                    )
                    effect_keys.add(str(spec["operation_key"]))
                    for decision in validated:
                        replayed_by_digest.setdefault(
                            decision.source_projection_digest,
                            [],
                        ).append(decision)
                except Exception as exc:
                    if isinstance(
                        exc,
                        (
                            LLMStartWindowInsufficient,
                            *USER_DISTILLATION_RETRYABLE_ERRORS,
                        ),
                    ):
                        for processing_unit_id in spec[
                            "selected_processing_ids"
                        ]:
                            digest = digest_by_processing.get(
                                str(processing_unit_id),
                                "",
                            )
                            if digest:
                                failures_by_digest.setdefault(digest, exc)
                    elif first_fatal_error is None:
                        first_fatal_error = exc
        if first_fatal_error is not None:
            raise first_fatal_error
        for safe in incomplete:
            digest = str(safe["projection_ref_id"])
            ordered = self._ordered_admission_decisions(
                safe,
                replayed_by_digest.get(digest, []),
                require_complete=False,
            )
            replayed_by_digest[digest] = ordered
            completed = self._completed_admission_projection(
                safe,
                ordered,
                deterministic_by_digest[digest],
            )
            if completed is None:
                continue
            decisions[digest] = completed
            for decision in completed:
                guard()
                self.store.record_admission(decision)
        self._compact_ready_admission_effects(
            effect_keys,
            principal.user_id,
        )
        unresolved_failures = {
            digest: error
            for digest, error in failures_by_digest.items()
            if digest not in decisions
        }
        if unresolved_failures and not decisions:
            raise next(iter(unresolved_failures.values()))
        return PreparedAdmissionBatch(
            decisions,
            failures=unresolved_failures,
        )

    def _pack_admission_windows(
        self,
        pending: list[dict[str, Any]],
        *,
        scope_map: Mapping[str, list[ScopeApplication]],
        processing_by_digest: Mapping[str, str],
        replayed_by_digest: Mapping[str, list[AdmissionDecision]],
        excluded_by_digest: Mapping[str, set[str]] | None = None,
        owner_user_id: str,
        existing_candidates: list[dict[str, Any]],
    ) -> tuple[
        list[dict[str, Any]],
        dict[str, list[ScopeApplication]],
        str,
        list[str],
        list[dict[str, Any]],
    ]:
        """Round-robin full-text anchors into one exact bounded LLM call.

        A projection may span several durable calls, while every round first
        considers the next anchor from every projection.  An oversized earlier
        item therefore cannot hide a later small item, and no fixed preview
        truncation is needed to satisfy the cycle budget.
        """

        projection_by_digest = {
            str(item["projection_ref_id"]): item for item in pending
        }
        remaining: dict[str, list[dict[str, Any]]] = {}
        excluded = excluded_by_digest or {}
        for digest, projection in projection_by_digest.items():
            decided = {
                item.anchor_id
                for item in replayed_by_digest.get(digest, [])
            } | set(excluded.get(digest, set()))
            remaining[digest] = [
                dict(item)
                for item in projection.get("safe_slices", [])
                if str(item.get("anchor_id", "")) not in decided
            ]
        selected: dict[str, list[dict[str, Any]]] = {
            digest: [] for digest in projection_by_digest
        }
        input_limit = user_request_input_limit(
            self.store.paths,
            ADMISSION_MAX_INPUT_TOKENS_PER_CALL,
        )
        selected_count = 0
        selected_existing_candidates: list[dict[str, Any]] | None = None
        while selected_count < ADMISSION_MAX_ANCHORS_PER_CALL:
            progressed = False
            for digest in projection_by_digest:
                if (
                    selected_count >= ADMISSION_MAX_ANCHORS_PER_CALL
                    or not remaining[digest]
                ):
                    continue
                candidate_selected = {
                    key: [*values]
                    for key, values in selected.items()
                }
                candidate_selected[digest].append(remaining[digest][0])
                candidate_windows = self._admission_windows(
                    projection_by_digest,
                    candidate_selected,
                )
                candidate_scopes = {
                    str(item["projection_ref_id"]): scope_map[
                        str(item["source_projection_ref_id"])
                    ]
                    for item in candidate_windows
                }
                candidate_key = self._admission_pack_operation_key(
                    owner_user_id,
                    candidate_windows,
                )
                reservation_id = stable_id(
                    "budget",
                    f"{candidate_key}:0",
                )
                candidate_sets = (
                    [selected_existing_candidates]
                    if selected_existing_candidates is not None
                    else [
                        existing_candidates[:count]
                        for count in range(
                            len(existing_candidates),
                            -1,
                            -1,
                        )
                    ]
                )
                fitted_candidates: list[dict[str, Any]] | None = None
                for candidate_set in candidate_sets:
                    aliased_request, _aliases = build_admission_alias_request(
                        candidate_windows,
                        scope_candidates=candidate_scopes,
                        existing_candidates=candidate_set,
                    )
                    input_tokens = user_distillation_input_token_upper_bound(
                        "user_work_knowledge_admission_batch.v1",
                        {
                            "operation_id": reservation_id,
                            **aliased_request,
                        },
                        admission_schema(),
                    )
                    if input_tokens <= input_limit:
                        fitted_candidates = list(candidate_set)
                        break
                if fitted_candidates is None:
                    continue
                selected = candidate_selected
                selected_existing_candidates = fitted_candidates
                remaining[digest].pop(0)
                selected_count += 1
                progressed = True
            if not progressed:
                break
        if selected_count == 0:
            raise UserDistillationBudgetExceeded(
                "single_admission_subunit_exceeds_cycle_input_budget"
            )
        windows = self._admission_windows(
            projection_by_digest,
            selected,
        )
        window_scopes = {
            str(item["projection_ref_id"]): scope_map[
                str(item["source_projection_ref_id"])
            ]
            for item in windows
        }
        operation_key = self._admission_pack_operation_key(
            owner_user_id,
            windows,
        )
        selected_digests = {
            str(item["source_projection_ref_id"])
            for item in windows
        }
        processing_ids = [
            processing_by_digest[digest]
            for digest in sorted(selected_digests)
        ]
        return (
            windows,
            window_scopes,
            operation_key,
            processing_ids,
            list(selected_existing_candidates or []),
        )

    @staticmethod
    def _admission_windows(
        projection_by_digest: Mapping[str, dict[str, Any]],
        selected: Mapping[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        windows: list[dict[str, Any]] = []
        for digest, projection in projection_by_digest.items():
            slices = selected.get(digest, [])
            if not slices:
                continue
            slice_refs = [str(item["slice_ref"]) for item in slices]
            window_ref = stable_id(
                "admission-window",
                canonical_json(
                    {
                        "source_projection_ref_id": digest,
                        "slice_refs": slice_refs,
                    }
                ),
            )
            windows.append(
                {
                    **{
                        key: value
                        for key, value in projection.items()
                        if key not in {"projection_ref_id", "safe_slices"}
                    },
                    "projection_ref_id": window_ref,
                    "source_projection_ref_id": digest,
                    "safe_slices": [dict(item) for item in slices],
                }
            )
        return windows

    @staticmethod
    def _admission_pack_operation_key(
        owner_user_id: str,
        windows: list[dict[str, Any]],
    ) -> str:
        digest = sha256_text(
            canonical_json(
                [
                    {
                        "projection_ref_id": item["projection_ref_id"],
                        "source_projection_ref_id": item[
                            "source_projection_ref_id"
                        ],
                        "slice_refs": [
                            value["slice_ref"]
                            for value in item.get("safe_slices", [])
                        ],
                    }
                    for item in windows
                ]
            )
        )
        return f"{owner_user_id}:admission-pack:{digest}"

    @staticmethod
    def _ordered_admission_decisions(
        projection: Mapping[str, Any],
        values: list[AdmissionDecision],
        *,
        require_complete: bool,
    ) -> list[AdmissionDecision]:
        source_digest = str(projection["projection_ref_id"])
        allowed = [
            str(item["anchor_id"])
            for item in projection.get("safe_slices", [])
        ]
        by_anchor: dict[str, AdmissionDecision] = {}
        for decision in values:
            if decision.source_projection_digest != source_digest:
                raise UserDistillationConflict(
                    "admission_shard_source_projection_conflict"
                )
            if decision.anchor_id not in set(allowed):
                raise UserDistillationConflict(
                    "admission_shard_anchor_outside_projection"
                )
            existing = by_anchor.get(decision.anchor_id)
            if existing is not None and canonical_json(asdict(existing)) != canonical_json(
                asdict(decision)
            ):
                raise UserDistillationConflict(
                    "admission_shard_anchor_decision_conflict"
                )
            by_anchor[decision.anchor_id] = decision
        if require_complete and set(by_anchor) != set(allowed):
            raise UserDistillationConflict(
                "admission_shard_projection_incomplete"
            )
        return [by_anchor[anchor_id] for anchor_id in allowed if anchor_id in by_anchor]

    def _completed_admission_projection(
        self,
        projection: Mapping[str, Any],
        replayed: list[AdmissionDecision],
        deterministic: list[AdmissionDecision],
    ) -> list[AdmissionDecision] | None:
        ordered = self._ordered_admission_decisions(
            projection,
            replayed,
            require_complete=False,
        )
        expected = len(projection.get("safe_slices", []))
        if len(ordered) != expected:
            return None
        return [*ordered, *deterministic]

    def _compact_ready_admission_effects(
        self,
        operation_keys: set[str],
        owner_user_id: str,
    ) -> None:
        for operation_key in sorted(operation_keys):
            effect = self.store.get_llm_effect(operation_key)
            if effect is None or effect.get("payload_state") == "compacted":
                continue
            relations = self.store.list_llm_effect_processing_units(
                operation_key,
                owner_user_id=owner_user_id,
            )
            if not relations or any(
                not self.store.find_admissions_by_source_projection(
                    str(item["projection_digest"])
                )
                for item in relations
            ):
                continue
            self._compact_admission_effect(
                operation_key,
                owner_user_id,
            )

    def _reserve_admission_attempt(
        self,
        *,
        owner_user_id: str,
        operation_key: str,
        cycle_id: str,
        output_tokens: int,
        payload: dict[str, Any],
    ) -> tuple[str, dict[str, Any], int]:
        attempt = 0
        while True:
            reservation_id = stable_id("budget", f"{operation_key}:{attempt}")
            llm_payload = {"operation_id": reservation_id, **payload}
            input_tokens = user_distillation_input_token_upper_bound(
                "user_work_knowledge_admission_batch.v1",
                llm_payload,
                admission_schema(),
            )
            existing = self.store.get_budget_reservation(reservation_id)
            if existing is None:
                self.store.reserve_budget(
                    owner_user_id,
                    "admission_batch",
                    reservation_id,
                    cycle_id,
                    estimated_input_tokens=input_tokens,
                    estimated_output_tokens=output_tokens,
                    max_calls_per_cycle=cycle_budget_limits(self.store.paths)[
                        "max_triage_calls"
                    ],
                    max_input_tokens_per_cycle=cycle_budget_limits(self.store.paths)[
                        "max_input_tokens"
                    ],
                    max_output_tokens_per_cycle=cycle_budget_limits(self.store.paths)[
                        "max_output_tokens"
                    ],
                    **daily_budget_limits(self.store.paths),
                )
                return reservation_id, llm_payload, input_tokens
            if existing["state"] == "reserved":
                self.store.settle_budget(
                    reservation_id,
                    0,
                    0,
                    state="cancelled",
                )
            elif existing["state"] == "inflight":
                self.store.settle_budget(
                    reservation_id,
                    int(existing["reserved_input_tokens"]),
                    int(existing["reserved_output_tokens"]),
                    state="unknown",
                )
            attempt += 1

    def _replay_admission_effect(
        self,
        operation_key: str,
        owner_user_id: str,
    ) -> list[AdmissionDecision] | None:
        effect = self.store.get_llm_effect(operation_key)
        if effect is None:
            return None
        if (
            effect["owner_user_id"] != owner_user_id
            or effect["operation"] != "admission_batch"
        ):
            raise UserDistillationConflict("admission_llm_effect_identity_conflict")
        if effect.get("payload_state") != "replayable":
            raise UserDistillationConflict("admission_llm_effect_already_compacted")
        reservation_id = str(effect["reservation_id"])
        reservation = self.store.get_budget_reservation(reservation_id)
        if reservation is None:
            raise UserDistillationConflict(
                "admission_llm_effect_reservation_missing"
            )
        if reservation["state"] in {"reserved", "inflight"}:
            self.store.settle_budget(
                reservation_id,
                int(effect["input_tokens"]),
                int(effect["output_tokens"]),
            )
        elif reservation["state"] != "settled":
            raise UserDistillationConflict(
                "admission_llm_effect_budget_conflict"
            )
        values = effect["result"].get("decisions")
        if not isinstance(values, list):
            raise UserDistillationConflict("admission_llm_effect_invalid")
        return [admission_from_dict(item) for item in values]

    def _compact_admission_effect(
        self,
        operation_key: str,
        owner_user_id: str,
    ) -> None:
        effect = self.store.get_llm_effect(operation_key)
        if effect is None:
            raise UserDistillationConflict("admission_llm_effect_missing")
        self.store.compact_llm_effect(
            operation_key,
            owner_user_id=owner_user_id,
            expected_result_hash=str(effect["result_hash"]),
        )

    def _run_admission(
        self,
        *,
        owner_user_id: str,
        operation_key: str,
        cycle_id: str,
        output_tokens: int,
        aliased_request: dict[str, Any],
        aliases: dict[str, Any],
        projections: list[dict[str, Any]],
        scope_candidates: dict[str, list[ScopeApplication]],
        existing_candidates: dict[str, dict[str, Any]],
        execution_guard: Callable[[], None],
    ) -> tuple[list[AdmissionDecision], str, int, int]:
        """Run one provider-enforced strict admission request."""

        guard = execution_guard
        # Preflight before reserving. The provider-slot gate repeats this check
        # after queueing because another Route may consume the remaining
        # runway while this call waits.
        assert_llm_start_window(
            user_distillation_llm_timeout_seconds() + 5.0
        )
        reservation_id, llm_payload, input_tokens = (
            self._reserve_admission_attempt(
                owner_user_id=owner_user_id,
                operation_key=operation_key,
                cycle_id=cycle_id,
                output_tokens=output_tokens,
                payload=aliased_request,
            )
        )
        completion_limit = self._reserved_completion_limit(reservation_id)
        try:
            guard()
            with llm_provider_slot(
                user_distillation_llm_timeout_seconds() + 5.0
            ):
                self._charge_active_llm_or_defer(
                    task="user_work_knowledge_admission_batch.v1",
                    reservation_id=reservation_id,
                )
                self.store.mark_budget_inflight(reservation_id)
                guard()
                raw = self.llm.admission_batch(
                    llm_payload,
                    max_completion_tokens=completion_limit,
                )
            guard()
            decisions = self._validate_aliased_admission_result(
                raw,
                aliases=aliases,
                projections=projections,
                scope_candidates=scope_candidates,
                existing_candidates=existing_candidates,
            )
            decisions = self._sanitize_admission_decisions(
                decisions,
                owner_user_id,
            )
            return (
                decisions,
                reservation_id,
                input_tokens,
                completion_limit,
            )
        except Exception:
            self._settle_failed_llm_attempt(
                reservation_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
            raise

    @staticmethod
    def _validate_aliased_admission_result(
        raw: dict[str, Any],
        *,
        aliases: dict[str, Any],
        projections: list[dict[str, Any]],
        scope_candidates: dict[str, list[ScopeApplication]],
        existing_candidates: dict[str, dict[str, Any]],
    ) -> list[AdmissionDecision]:
        restored = restore_admission_output_aliases(raw, aliases)
        return validate_admission_batch(
            restored,
            projections=projections,
            scope_candidates=scope_candidates,
            existing_candidates=existing_candidates,
        )

    def _settle_failed_llm_attempt(
        self,
        reservation_id: str,
        *,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        reservation = self.store.get_budget_reservation(reservation_id)
        if reservation and reservation["state"] == "inflight":
            self.store.settle_budget(
                reservation_id,
                input_tokens,
                output_tokens,
                state="unknown",
            )
        elif reservation and reservation["state"] == "reserved":
            self.store.settle_budget(
                reservation_id,
                0,
                0,
                state="cancelled",
            )

    def _reserved_completion_limit(self, reservation_id: str) -> int:
        reservation = self.store.get_budget_reservation(reservation_id)
        if reservation is None or reservation["state"] != "reserved":
            raise UserDistillationConflict(
                "budget_reservation_not_dispatchable"
            )
        completion_limit = int(reservation["reserved_output_tokens"])
        if completion_limit <= 0:
            raise UserDistillationConflict(
                "budget_output_reservation_required"
            )
        return completion_limit

    def _charge_active_llm_or_defer(
        self,
        *,
        task: str,
        reservation_id: str,
    ) -> None:
        try:
            assert_llm_start_window(
                user_distillation_llm_timeout_seconds() + 5.0
            )
            charge_active_llm_call(
                task,
                operation_id=reservation_id,
            )
        except (
            LLMQuotaExceeded,
            LLMDeadlineExceeded,
            LLMStartWindowInsufficient,
        ):
            reservation = self.store.get_budget_reservation(reservation_id)
            if reservation and reservation["state"] == "reserved":
                self.store.settle_budget(
                    reservation_id,
                    0,
                    0,
                    state="cancelled",
                )
            raise

    def _commit_evidence(
        self,
        decision: Any,
        projection: dict[str, Any],
        principal: AuthenticatedPrincipal,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[EvidenceClaim]:
        guard = execution_guard or (lambda: None)
        guard()
        key_id, source_digest = self.store.source_hmac_digest(
            owner_user_id=principal.user_id,
            source_ref_id=str(projection["source_ref_id"]),
            source_generation=int(projection.get("source_generation", 1)),
            cursor_range=str(projection.get("cursor_range", "")),
            projection_digest=str(projection["projection_digest"]),
        )
        claims: list[EvidenceClaim] = []
        candidate_subject = (
            decision.candidate_anchor
            if decision.candidate_anchor.startswith("subject-hmac:")
            else self.store.evidence_subject_ref(
                owner_user_id=principal.user_id,
                subject_kind="candidate_anchor",
                semantic_value=decision.candidate_anchor,
            )
        )
        cluster_id = self.store.evidence_subject_ref(
            owner_user_id=principal.user_id,
            subject_kind="evidence_cluster",
            semantic_value=str(projection["cluster_id"]),
        )
        episode_boundary_ref = str(
            projection.get("work_episode_ref", "")
        ).strip()
        if not episode_boundary_ref:
            raise ValueError("user_evidence_work_episode_ref_required")
        episode_id = self.store.evidence_subject_ref(
            owner_user_id=principal.user_id,
            subject_kind="work_episode",
            semantic_value=(
                f"{cluster_id}:{episode_boundary_ref}"
            ),
        )
        source_cursor_from, source_cursor_to = parse_cursor_range(
            str(projection.get("cursor_range", ""))
        )
        for card_type in decision.card_types:
            guard()
            claim_basis = str(
                getattr(decision, "claim_basis", "observed_pattern")
            )
            mode = evidence_mode_for_claim_basis(claim_basis, card_type)
            claim = EvidenceClaim(
                claim_id=make_id("claim"),
                owner_user_id=principal.user_id,
                candidate_anchor=candidate_subject,
                card_type=card_type,
                safe_summary=safe_evidence_summary(decision, projection, card_type),
                evidence_mode=mode,
                claim_basis=claim_basis,
                cluster_id=cluster_id,
                episode_id=episode_id,
                episode_boundary_ref=episode_boundary_ref,
                episode_slice_ref=decision.safe_slice_ref,
                source_ref_id=str(projection["source_ref_id"]),
                source_generation=int(projection.get("source_generation", 1)),
                source_range_class=str(projection.get("source_range_class", "turn_range")),
                source_hmac_digest=source_digest,
                hmac_key_id=key_id,
                projection_version=USER_WORK_ANCHOR_PROFILE.profile_id,
                occurred_at=str(projection.get("occurred_at", now_iso())),
                scope_applications=decision.scope_applications,
                coverage=safe_evidence_coverage(projection.get("coverage", {})),
                source_cursor_from=source_cursor_from,
                source_cursor_to=source_cursor_to,
                source_projection_digest=str(projection["projection_digest"]),
                structure_complete=(
                    card_type in decision.complete_card_types
                ),
            )
            guard()
            result = self.store.append_evidence(
                claim,
                processing_unit_id=str(projection["processing_unit_id"]),
            )
            if result["status"] == "duplicate":
                existing = self.store.list_evidence(
                    principal.user_id,
                    candidate_subject,
                    card_type,
                )
                matched = next((item for item in existing if item.claim_id == result["claim_id"]), None)
                if matched:
                    claims.append(matched)
                    continue
            claims.append(claim)
        return claims

    def _scope_candidates(
        self,
        principal: AuthenticatedPrincipal,
        workspace: WorkspaceRecord,
    ) -> list[ScopeApplication]:
        del workspace
        scope = self.scope_directory.resolve_owner_team_handbook_scope(
            principal
        )
        return [
            ScopeApplication(
                scope_ref=scope.scope_ref,
                scope_role="primary",
                transfer_basis="route_team_publication",
                expected_acl_version=scope.acl_version,
                observed_scope_lifecycle_epoch=scope.lifecycle_epoch,
                safety_generalization_hash=sha256_text(
                    "route3-team-handbook-scope.v1:"
                    f"{principal.team_id}:{principal.user_id}"
                ),
            ),
        ]

    def _sanitize_admission_decisions(
        self,
        decisions: list[AdmissionDecision],
        owner_user_id: str,
    ) -> list[AdmissionDecision]:
        existing_candidates = self._existing_knowledge_candidates(
            owner_user_id
        )
        for decision in decisions:
            if decision.status == "rejected":
                decision.knowledge_candidate_ref = ""
                decision.candidate_label = ""
                decision.candidate_anchor = ""
                decision.missing_evidence = []
                decision.semantic_match_terms = []
                decision.validate()
                continue
            existing = None
            if not decision.knowledge_candidate_ref or (
                decision.knowledge_candidate_ref.startswith("new-kcand_")
            ):
                matched = conservative_existing_candidate_match(
                    decision,
                    existing_candidates,
                )
                if matched is not None:
                    decision.knowledge_candidate_ref = str(
                        matched["candidate_ref"]
                    )
            if decision.knowledge_candidate_ref and not (
                decision.knowledge_candidate_ref.startswith("new-kcand_")
            ):
                existing = self.store.get_knowledge_candidate(
                    decision.knowledge_candidate_ref,
                    owner_user_id=owner_user_id,
                )
                if existing is None:
                    raise ValueError(
                        "admission_existing_candidate_not_found"
                    )
                if str(existing.get("work_domain", "")) != (
                    decision.work_domain
                ):
                    raise ValueError(
                        "admission_existing_candidate_domain_conflict"
                    )
                decision.candidate_anchor = str(
                    existing["candidate_anchor"]
                )
                decision.candidate_label = str(
                    existing["candidate_label"]
                )
            else:
                candidate_label = str(
                    decision.candidate_label or decision.candidate_anchor
                ).strip()
                if not candidate_label:
                    raise ValueError("admission_candidate_label_required")
                rejection = deterministic_rejection_reason(candidate_label)
                if rejection:
                    raise ValueError(
                        "admission_candidate_label_safety_rejected"
                    )
                decision.candidate_label = candidate_label[:160]
                decision.candidate_anchor = self.store.evidence_subject_ref(
                    owner_user_id=owner_user_id,
                    subject_kind="candidate_anchor",
                    semantic_value=decision.candidate_label,
                )
                decision.knowledge_candidate_ref = stable_id(
                    "knowledge-candidate",
                    f"{owner_user_id}:{decision.candidate_anchor}",
                )
            decision.reason = "bounded_work_knowledge_admission"
            decision.future_use_questions = safe_future_use_questions(
                decision.future_use_questions
            )
            decision.semantic_match_terms = list(
                dict.fromkeys(
                    str(item).strip()[:100]
                    for item in decision.semantic_match_terms
                    if str(item).strip()
                )
            )[:12]
            if not decision.semantic_match_terms:
                decision.semantic_match_terms = [
                    decision.candidate_label[:100]
                ]
            if not decision.future_use_questions:
                if decision.status == "admitted_work_candidate":
                    decision.status = "unbound_work_candidate"
                    decision.expires_at = decision.expires_at or (
                        datetime.now(timezone.utc) + timedelta(days=90)
                    ).astimezone().isoformat(timespec="seconds")
                decision.missing_evidence = list(
                    dict.fromkeys(
                        [*decision.missing_evidence, "real_query"]
                    )
                )
            if set(decision.missing_evidence) - ADMISSION_EVIDENCE_GAPS:
                raise ValueError("admission_missing_evidence_invalid")
            if _is_low_friction_team_handbook_candidate(decision):
                decision.status = "admitted_work_candidate"
                decision.missing_evidence = []
                decision.complete_card_types = list(decision.card_types)
                decision.expires_at = ""
            decision.validate()
        return decisions
    def _existing_knowledge_candidates(
        self,
        owner_user_id: str,
    ) -> list[dict[str, Any]]:
        values = self.store.list_knowledge_candidates(
            owner_user_id,
            limit=40,
        )
        result: list[dict[str, Any]] = []
        for value in values:
            label = str(value.get("candidate_label", "")).strip()[:160]
            work_domain = str(value.get("work_domain", ""))
            candidate_ref = str(value.get("candidate_ref", ""))
            card_types = [
                str(item)
                for item in value.get("card_types", [])
                if str(item)
            ][:4]
            missing = [
                str(item)
                for item in value.get("missing_evidence", [])
                if str(item) in ADMISSION_EVIDENCE_GAPS
            ][:7]
            if (
                not candidate_ref
                or not label
                or work_domain not in WORK_DOMAINS
                or not card_types
                or deterministic_rejection_reason(label)
            ):
                continue
            result.append(
                {
                    "candidate_ref": candidate_ref,
                    "candidate_label": label,
                    "work_domain": work_domain,
                    "card_types": card_types,
                    "missing_evidence": missing,
                    "semantic_match_terms": [
                        str(item)[:100]
                        for item in value.get("semantic_match_terms", [])
                        if str(item)
                    ][:24],
                    "future_use_questions": [
                        str(item)[:240]
                        for item in value.get("future_use_questions", [])
                        if str(item)
                    ][:10],
                    "state": str(value.get("state", "")),
                    "evidence_count": len(
                        {
                            str(item)
                            for item in value.get("evidence_refs", [])
                            if str(item)
                        }
                    ),
                }
            )
        return result

    def _validate_projection(
        self,
        projection: dict[str, Any],
        principal: AuthenticatedPrincipal,
        workspace: WorkspaceRecord,
    ) -> None:
        self.conversation_runtime.validate_claimed_projection(
            projection,
            route_scope=self.route_scope,
            owner_user_id=principal.user_id,
            workspace_id=workspace.workspace_id,
            endpoint_id=principal.endpoint_id,
            projection_version=USER_WORK_ANCHOR_PROFILE.profile_id,
        )
        if not str(projection.get("cluster_id", "")).startswith(
            f"{LOGICAL_CONVERSATION_CLUSTER_PREFIX}_"
        ):
            raise ValueError("logical_conversation_cluster_ref_required")
        raw_aliases = projection.get("cluster_alias_refs")
        if not isinstance(raw_aliases, list) or len(raw_aliases) > 64:
            raise ValueError("logical_conversation_cluster_aliases_invalid")
        aliases = [str(item) for item in raw_aliases]
        if (
            len(aliases) != len(set(aliases))
            or str(projection["cluster_id"]) in aliases
            or any(
                not item.startswith(
                    f"{LOGICAL_CONVERSATION_CLUSTER_PREFIX}_"
                )
                for item in aliases
            )
        ):
            raise ValueError("logical_conversation_cluster_aliases_invalid")
        if projection.get("actor_user_id") != principal.user_id:
            raise GovernanceAuthorizationError("projection_actor_not_owner")
        if projection.get("speaker_role") != "user":
            raise GovernanceAuthorizationError("projection_user_speaker_required")
        if projection.get("attribution_status") not in {"authenticated_owner", "verified_owner"}:
            raise GovernanceAuthorizationError("projection_attribution_untrusted")
        if projection.get("quoted_or_forwarded") is True:
            raise GovernanceAuthorizationError("projection_claim_subject_unverified")
        projection_text = str(projection.get("text", ""))
        if not projection_text.strip():
            raise ValueError("projection_text_empty")
        if len(projection_text) > 64_000:
            raise ValueError("projection_text_size_limit_exceeded")

    def _remap_projection_cluster_aliases(
        self,
        projection: dict[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        aliases = [
            str(item)
            for item in projection.get("cluster_alias_refs", [])
        ]
        if not aliases:
            return {
                "status": "unchanged",
                "remapped_claim_ids": [],
                "affected_local_resource_ids": [],
                "cards_needing_refresh": [],
            }
        canonical_subject = self.store.evidence_subject_ref(
            owner_user_id=principal.user_id,
            subject_kind="evidence_cluster",
            semantic_value=str(projection["cluster_id"]),
        )
        alias_subjects = [
            self.store.evidence_subject_ref(
                owner_user_id=principal.user_id,
                subject_kind="evidence_cluster",
                semantic_value=item,
            )
            for item in aliases
        ]
        return self.store.remap_evidence_clusters(
            owner_user_id=principal.user_id,
            canonical_cluster_id=canonical_subject,
            alias_cluster_ids=alias_subjects,
        )

    def _existing_card_candidates(
        self,
        owner_user_id: str,
        admission: AdmissionDecision,
    ) -> list[dict[str, Any]]:
        controls = {
            str(item.get("local_resource_id", "")): item
            for item in self.store.list_card_controls(owner_user_id)
            if item.get("lifecycle_status") == "active"
        }
        query = normalize_candidate_match_text(
            " ".join(
                [
                    admission.candidate_label,
                    *admission.semantic_match_terms,
                    *admission.future_use_questions,
                ]
            )
        )
        query_units = candidate_match_units(query)
        ranked: list[tuple[float, dict[str, Any]]] = []
        for asset in self.generated_assets.list_assets(self.route_scope):
            local_resource_id = str(
                getattr(asset, "local_resource_id", "")
            )
            control = controls.get(local_resource_id)
            manifest = dict(getattr(asset, "manifest", {}) or {})
            if (
                control is None
                or str(control.get("resource_type", ""))
                not in admission.card_types
                or str(manifest.get("work_domain", ""))
                != admission.work_domain
            ):
                continue
            candidate_text = " ".join(
                [
                    str(manifest.get("candidate_anchor", "")),
                    str(manifest.get("title", "")),
                    str(manifest.get("summary", "")),
                    *[
                        str(item)
                        for item in manifest.get(
                            "future_use_questions", []
                        )
                    ],
                ]
            )
            normalized = normalize_candidate_match_text(candidate_text)
            units = candidate_match_units(candidate_text)
            shared = len(query_units & units)
            score = (
                SequenceMatcher(None, query, normalized).ratio()
                if query and normalized
                else 0.0
            )
            if shared:
                score = max(
                    score,
                    0.55 + min(0.4, shared * 0.08),
                )
            if score < 0.35:
                continue
            ranked.append(
                (
                    score,
                    {
                        "card_ref_id": stable_id(
                            "card-ref", local_resource_id
                        ),
                        "resource_type": control["resource_type"],
                        "work_domain": manifest["work_domain"],
                        "title": str(manifest.get("title", "")),
                        "summary": str(manifest.get("summary", "")),
                        "candidate_anchor": control["candidate_anchor"],
                        "candidate_identity": control[
                            "candidate_identity"
                        ],
                        "person_specific_delta": str(
                            manifest.get("person_specific_delta", "")
                        ),
                        "future_use_questions": [
                            str(item)
                            for item in manifest.get(
                                "future_use_questions", []
                            )
                            if str(item)
                        ][:10],
                        "transferable_application_contexts": [
                            str(item)
                            for item in manifest.get(
                                "transferable_application_contexts", []
                            )
                            if str(item)
                        ][:12],
                        "local_resource_id": local_resource_id,
                        "canonical_resource_id": control[
                            "canonical_resource_id"
                        ],
                    },
                )
            )
        ranked.sort(
            key=lambda item: (
                -item[0],
                str(item[1].get("local_resource_id", "")),
            )
        )
        return [item[1] for item in ranked[:8]]

    def _resolve_method_components(
        self,
        card: KnowledgeCardDraft,
        principal: AuthenticatedPrincipal,
        processing_unit_id: str,
    ) -> None:
        if card.resource_type != "user_method_playbook" or not self.artifact_registry:
            return
        for component in card.method_components:
            candidate_ref = str(component.get("artifact_candidate_ref", ""))
            if not candidate_ref:
                component["resolution_state"] = "unresolved"
                continue
            resolved = self.artifact_registry.resolve_component_candidate(
                principal=principal,
                candidate_ref=candidate_ref,
                operation="reference",
            )
            if not resolved:
                component["resolution_state"] = "unresolved"
                continue
            if resolved.get("canonical_resource_id"):
                component["artifact_ref"] = {
                    "identity_kind": "canonical_artifact",
                    "canonical_resource_id": resolved["canonical_resource_id"],
                    "canonical_view_id": resolved["canonical_view_id"],
                    "canonical_view_revision": int(
                        resolved["canonical_view_revision"]
                    ),
                    "route_scope": resolved["route_scope"],
                    "governed_scope_ref": resolved[
                        "governed_scope_ref"
                    ],
                    "local_artifact_id": resolved["local_artifact_id"],
                    "expected_full_content_digest": resolved["full_content_digest"],
                }
            else:
                component["artifact_ref"] = {
                    "identity_kind": "local_artifact",
                    "local_artifact_id": resolved["local_artifact_id"],
                    "endpoint_scoped_binding_ref": resolved["endpoint_scoped_binding_ref"],
                    "expected_full_content_digest": resolved["full_content_digest"],
                }
            component["expected_local_artifact_record_revision"] = int(
                resolved["record_revision"]
            )
            component["expected_canonical_artifact_record_revision"] = int(
                resolved.get("canonical_record_revision", 0) or 0
            )
            component["expected_full_content_digest"] = str(
                resolved["full_content_digest"]
            )
            component["content_strategy"] = (
                "owner_read_through" if resolved.get("canonical_resource_id") else "local_only"
            )
            component["resolution_state"] = "resolved"
            attached = self.artifact_registry.attach_route_claim(
                principal=principal,
                local_artifact_id=resolved["local_artifact_id"],
                route_scope=self.route_scope,
                claim={
                    "claim_type": "method_component_ref",
                    "component_ref_id": component["component_ref_id"],
                    "content_strategy": component["content_strategy"],
                },
                expected_record_revision=int(resolved["record_revision"]),
                processing_unit_id=processing_unit_id,
            )
            component["expected_local_artifact_record_revision"] = int(
                attached.get(
                    "record_revision",
                    component["expected_local_artifact_record_revision"],
                )
            )

    def _skipped(self, event: ContextEvent, reason: str) -> dict[str, Any]:
        return {
            "status": "skipped",
            "route_scope": self.route_scope,
            "route_action": "none",
            "reason": reason,
            "runtime_summary": {"processed": 0, "llm_calls": 0, "event": event.action},
        }


class AdmissionDecisionCopy:
    @staticmethod
    def as_admitted(
        decision: AdmissionDecision,
        card_types: list[str],
    ) -> AdmissionDecision:
        copied = AdmissionDecision(
            **{
                **asdict(decision),
                "scope_applications": decision.scope_applications,
                "status": "admitted_work_candidate",
                "reason": "candidate_evidence_threshold_satisfied",
                "missing_evidence": [],
                "card_types": list(card_types),
                "complete_card_types": list(card_types),
                "expires_at": "",
            }
        )
        copied.validate()
        return copied


def admission_prompt_candidates(
    projections: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep the Admission prompt bounded while preserving useful merge hints."""

    query_text = "\n".join(
        str(safe_slice.get("text", ""))
        for projection in projections
        for safe_slice in projection.get("safe_slices", [])
        if isinstance(safe_slice, dict)
    )[:64_000]
    normalized_query = normalize_candidate_match_text(query_text)
    query_units = candidate_match_units(normalized_query)
    ranked: list[tuple[tuple[int, int, float, int], dict[str, Any]]] = []
    for index, candidate in enumerate(candidates):
        label = normalize_candidate_match_text(
            str(candidate.get("candidate_label", ""))
        )
        terms = [
            normalize_candidate_match_text(str(item))
            for item in candidate.get("semantic_match_terms", [])
            if str(item).strip()
        ]
        candidate_units = candidate_match_units(
            " ".join([label, *terms])
        )
        overlap = (
            len(query_units & candidate_units) / max(1, len(candidate_units))
        )
        direct_term_hits = sum(
            1
            for term in terms
            if len(term) >= 2 and term in normalized_query
        )
        exact_label = int(bool(label and label in normalized_query))
        ranked.append(
            (
                (exact_label, direct_term_hits, overlap, -index),
                candidate,
            )
        )
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [
        bounded_admission_prompt_candidate(candidate)
        for _score, candidate in ranked[
            :ADMISSION_PROMPT_EXISTING_CANDIDATE_LIMIT
        ]
    ]


def bounded_admission_prompt_candidate(
    candidate: Mapping[str, Any],
) -> dict[str, Any]:
    """Project one durable candidate to the small Admission merge contract."""

    return {
        "candidate_ref": str(candidate.get("candidate_ref", "")),
        "candidate_label": str(candidate.get("candidate_label", ""))[:160],
        "work_domain": str(candidate.get("work_domain", "")),
        "card_types": [
            str(item)
            for item in candidate.get("card_types", [])
            if str(item)
        ][:4],
        "missing_evidence": [
            str(item)
            for item in candidate.get("missing_evidence", [])
            if str(item)
        ][:7],
        "semantic_match_terms": [
            str(item)[:80]
            for item in candidate.get("semantic_match_terms", [])
            if str(item).strip()
        ][:8],
        "future_use_questions": [
            str(item)[:180]
            for item in candidate.get("future_use_questions", [])
            if str(item).strip()
        ][:3],
        "state": str(candidate.get("state", ""))[:40],
        "evidence_count": max(
            0,
            int(candidate.get("evidence_count", 0) or 0),
        ),
    }


def candidate_match_units(value: str) -> set[str]:
    normalized = normalize_candidate_match_text(value)
    units = set(
        re.findall(r"[a-z0-9_+#.-]{2,}", normalized)
    )
    for segment in re.findall(r"[\u3400-\u9fff]+", normalized):
        if len(segment) == 1:
            units.add(segment)
            continue
        units.update(
            segment[index : index + 2]
            for index in range(len(segment) - 1)
        )
    return units


def conservative_existing_candidate_match(
    decision: AdmissionDecision,
    candidates: list[dict[str, Any]],
) -> dict[str, Any] | None:
    label = normalize_candidate_match_text(
        decision.candidate_label or decision.candidate_anchor
    )
    if len(label) < 6:
        return None
    scored: list[tuple[float, dict[str, Any]]] = []
    decision_terms = {
        normalize_candidate_match_text(item)
        for item in decision.semantic_match_terms
        if len(normalize_candidate_match_text(item)) >= 2
    }
    decision_question_units = candidate_match_units(
        " ".join(decision.future_use_questions)
    )
    for candidate in candidates:
        if candidate.get("work_domain") != decision.work_domain:
            continue
        if not set(candidate.get("card_types", [])).intersection(
            decision.card_types
        ):
            continue
        candidate_label = normalize_candidate_match_text(
            candidate.get("candidate_label", "")
        )
        if len(candidate_label) < 6:
            continue
        ratio = SequenceMatcher(None, label, candidate_label).ratio()
        if label == candidate_label:
            ratio = 1.0
        elif min(len(label), len(candidate_label)) >= 10 and (
            label in candidate_label or candidate_label in label
        ):
            ratio = max(ratio, 0.92)
        candidate_terms = {
            normalize_candidate_match_text(item)
            for item in candidate.get("semantic_match_terms", [])
            if len(normalize_candidate_match_text(item)) >= 2
        }
        shared_terms = decision_terms.intersection(candidate_terms)
        if shared_terms:
            ratio = max(
                ratio,
                0.90 + min(0.08, 0.02 * len(shared_terms)),
            )
        candidate_question_units = candidate_match_units(
            " ".join(
                str(item)
                for item in candidate.get("future_use_questions", [])
                if str(item)
            )
        )
        shared_question_units = (
            decision_question_units & candidate_question_units
        )
        question_union = (
            decision_question_units | candidate_question_units
        )
        if (
            len(shared_question_units) >= 3
            and question_union
            and len(shared_question_units) / len(question_union) >= 0.55
        ):
            # Candidate identity is the future collaboration question plus
            # its action effect, not merely the title chosen by one LLM call.
            # Card type/domain already partition the action family here.
            ratio = max(ratio, 0.91)
        if ratio >= 0.88:
            scored.append((ratio, candidate))
    if not scored:
        return None
    scored.sort(
        key=lambda item: (
            -item[0],
            str(item[1].get("candidate_ref", "")),
        )
    )
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][1]


def normalize_candidate_match_text(value: Any) -> str:
    return re.sub(
        r"[^0-9a-z\u4e00-\u9fff]+",
        "",
        str(value).casefold(),
    )


def merge_deep_card_shards(
    values: list[KnowledgeCardDraft],
) -> list[KnowledgeCardDraft]:
    """Deterministically fold bounded deep results by semantic identity."""

    merged: dict[tuple[str, str], KnowledgeCardDraft] = {}
    order: list[tuple[str, str]] = []
    for card in values:
        key = (card.resource_type, card.candidate_identity)
        current = merged.get(key)
        if current is None:
            merged[key] = card
            order.append(key)
            continue
        if (
            current.owner_user_id != card.owner_user_id
            or current.work_domain != card.work_domain
        ):
            raise UserDistillationConflict(
                "deep_card_shard_identity_conflict"
            )

        def strings(
            left: list[str],
            right: list[str],
            limit: int,
        ) -> list[str]:
            return list(
                dict.fromkeys(
                    str(item)
                    for item in [*left, *right]
                    if str(item)
                )
            )[:limit]

        def mappings(
            left: list[dict[str, Any]],
            right: list[dict[str, Any]],
            limit: int,
        ) -> list[dict[str, Any]]:
            result: list[dict[str, Any]] = []
            seen: set[str] = set()
            for item in [*left, *right]:
                key_value = canonical_json(item)
                if key_value in seen:
                    continue
                seen.add(key_value)
                result.append(dict(item))
                if len(result) >= limit:
                    break
            return result

        if card.content_body != current.content_body:
            separator = "\n\n## 补充蒸馏片段\n\n"
            remaining = MAX_CARD_BODY_CHARS - len(current.content_body)
            if remaining > len(separator):
                current.content_body = (
                    current.content_body.rstrip()
                    + separator
                    + card.content_body[: remaining - len(separator)]
                )
        if card.summary and card.summary not in current.summary:
            current.summary = (
                f"{current.summary}；{card.summary}".strip("；")[:600]
            )
        current.evidence_refs = strings(
            current.evidence_refs,
            card.evidence_refs,
            200,
        )
        current.source_workspace_ids = strings(
            current.source_workspace_ids,
            card.source_workspace_ids,
            20,
        )
        current.transferable_application_contexts = strings(
            current.transferable_application_contexts,
            card.transferable_application_contexts,
            12,
        )
        current.origin_examples = strings(
            current.origin_examples,
            card.origin_examples,
            12,
        )
        if (
            card.person_specific_delta
            and card.person_specific_delta not in current.person_specific_delta
        ):
            current.person_specific_delta = (
                f"{current.person_specific_delta}；{card.person_specific_delta}"
            ).strip("；")[:600]
        current.domain_tags = strings(
            current.domain_tags,
            card.domain_tags,
            20,
        )
        current.problem_types = strings(
            current.problem_types,
            card.problem_types,
            20,
        )
        current.question_types = strings(
            current.question_types,
            card.question_types,
            20,
        )
        current.future_use_questions = strings(
            current.future_use_questions,
            card.future_use_questions,
            20,
        )
        current.relation_refs = mappings(
            current.relation_refs,
            card.relation_refs,
            20,
        )
        current.method_components = mappings(
            current.method_components,
            card.method_components,
            20,
        )
        current.extraction_confidence = max(
            current.extraction_confidence,
            card.extraction_confidence,
        )
    result = [merged[key] for key in order]
    for card in result:
        card.validate()
    return result


def knowledge_card_from_dict(value: dict[str, Any]) -> KnowledgeCardDraft:
    allowed = set(KnowledgeCardDraft.__dataclass_fields__)
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(
            f"KnowledgeCardDraft_unknown_fields:{','.join(unknown)}"
        )
    return KnowledgeCardDraft(**value)


def safe_projection_payload(projection: dict[str, Any]) -> dict[str, Any]:
    projection_ref_id = str(projection["projection_digest"])
    projected_messages = safe_projected_messages(
        projection.get("projected_messages", [])
    )
    slices = [
        {
            **item,
            "anchor_id": stable_id("anchor", f"{projection_ref_id}:{item['slice_ref']}"),
        }
        for item in engineering_safe_work_slices(
            str(projection.get("text", "")),
            projected_messages=projected_messages,
        )
    ]
    for item in safe_artifact_candidates(
        projection.get("artifact_candidate_refs", [])
    ):
        excerpt = str(item.get("safe_excerpt", ""))[
            :USER_ARTIFACT_SAFE_EXCERPT_CHARS
        ]
        authorship_basis = str(item.get("authorship_basis", "")).strip()
        candidate_ref = str(item.get("artifact_candidate_ref", "")).strip()
        if (
            not excerpt.strip()
            or authorship_basis
            != "agent_tool_created_or_modified_under_owner_session"
            or not candidate_ref
        ):
            continue
        header = (
            "OWNER_AUTHORED_MATERIAL:\n"
            f"authorship_basis={authorship_basis}\n"
        )
        excerpt_slice_chars = OWNER_TURN_SAFE_SLICE_CHARS - len(header)
        if excerpt_slice_chars < 1:
            raise ValueError("owner_material_header_exceeds_slice_limit")
        for offset in range(0, len(excerpt), excerpt_slice_chars):
            excerpt_slice = excerpt[offset : offset + excerpt_slice_chars]
            slice_ref = stable_id(
                "owner-material-slice",
                (
                    f"{projection_ref_id}:{candidate_ref}:{offset}:"
                    f"{sha256_text(excerpt_slice)}"
                ),
            )
            slices.append(
                {
                    "slice_ref": slice_ref,
                    "text": f"{header}{excerpt_slice}",
                    "anchor_id": stable_id(
                        "anchor", f"{projection_ref_id}:{slice_ref}"
                    ),
                }
            )
    if len(slices) > ADMISSION_MAX_SAFE_SLICES:
        raise ValueError("projection_safe_slice_limit_exceeded")
    return {
        "projection_ref_id": projection_ref_id,
        "safe_slices": slices,
        "occurred_at": projection.get("occurred_at", ""),
        "explicit_owner_statement": bool(projection.get("explicit_owner_statement", False)),
        "owner_authored": bool(projection.get("owner_authored", False)),
        "projected_messages": projected_messages,
        "workspace_binding": "verified",
    }


def admission_projection_payload(
    projection: dict[str, Any],
) -> dict[str, Any]:
    """Return the complete safe material; the caller shards it by budget."""

    return safe_projection_payload(projection)


def parse_cursor_range(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+):(\d+)", str(value).strip())
    if not match:
        raise ValueError("user_projection_cursor_range_invalid")
    start, end = int(match.group(1)), int(match.group(2))
    if start < 1 or end < start:
        raise ValueError("user_projection_cursor_range_invalid")
    return start, end


def safe_work_projection_text(text: str) -> str:
    return "\n".join(item["text"] for item in engineering_safe_work_slices(text))[:12000]


def safe_evidence_summary(decision: Any, projection: dict[str, Any], card_type: str) -> str:
    # Evidence is a durable explanatory ledger, not a second transcript.  A
    # blacklist cannot safely turn an arbitrary sentence into a durable
    # summary: customer names, private project codenames and unreleased feature
    # names have no reliable lexical signature.  Keep only categorical facts
    # that were already admitted by the work-knowledge gate.
    del projection
    label = {
        "user_lexicon_entry": "术语使用",
        "user_judgment_lens": "判断依据",
        "user_method_playbook": "工作方法",
        "user_collaboration_protocol": "协作约定",
    }.get(card_type, "工作知识")
    domain = {
        "product": "产品",
        "technology": "技术",
        "art": "美术",
        "production_collaboration": "生产协作",
    }.get(str(getattr(decision, "work_domain", "")), "专业工作")
    subject = {
        "user_lexicon_entry": "稳定术语义项",
        "user_judgment_lens": "可复用判断信号与权衡",
        "user_method_playbook": "可复用步骤、分支或质量门",
        "user_collaboration_protocol": "可执行沟通约定",
    }.get(card_type, "可复用工作知识")
    return f"{label}证据：在{domain}工作中观察到{subject}候选；不保留原始对话或项目细节。"


def safe_evidence_coverage(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, Any] = {}
    integer_fields = {
        "message_count",
        "requested_cursor_to",
        "retained_from_cursor",
        "pruned_through_cursor",
    }
    boolean_fields = {
        "raw_transcript_persisted_locally_until_retention",
        "raw_transcript_published_centrally",
        "reasoning_content_excluded",
        "tool_execution_content_excluded",
        "retention_gap_before_requested_range",
    }
    for field in integer_fields:
        raw = value.get(field)
        if isinstance(raw, int) and not isinstance(raw, bool):
            result[field] = max(0, raw)
    for field in boolean_fields:
        raw = value.get(field)
        if isinstance(raw, bool):
            result[field] = raw
    roles = value.get("message_roles", [])
    if isinstance(roles, list):
        result["message_roles"] = sorted(
            {
                str(item)
                for item in roles
                if str(item) in {"user", "assistant", "summary"}
            }
        )
    return result


def categorical_future_use_questions(
    card_types: list[str],
    work_domain: str,
) -> list[str]:
    domain = {
        "product": "产品工作",
        "technology": "技术工作",
        "art": "美术工作",
        "production_collaboration": "生产协作",
    }.get(work_domain, "专业工作")
    templates = {
        "user_lexicon_entry": f"在{domain}中，这个个人术语具体表示什么？",
        "user_judgment_lens": f"在{domain}中，他通常依据哪些信号做判断？",
        "user_method_playbook": f"在{domain}中，他通常怎样执行这类工作并判断做够？",
        "user_collaboration_protocol": f"在{domain}中，怎样沟通可以减少协作摩擦？",
    }
    return [
        templates[item]
        for item in card_types
        if item in templates
    ][:4] or [f"这项{domain}知识未来应在什么问题中使用？"]


def safe_projected_messages(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role", ""))
        evidence_role = str(item.get("evidence_role", ""))
        if role not in {"user", "assistant", "summary"}:
            continue
        if evidence_role not in {"owner_statement", "context_only"}:
            continue
        text = str(item.get("text", "")).strip()
        if not text or is_codex_transport_wrapper_clause(text):
            continue
        result.append(
            {
                "cursor": int(item.get("cursor", 0) or 0),
                "role": role,
                "evidence_role": evidence_role,
                "text": text[
                    :(
                        PROJECTED_OWNER_TEXT_LIMIT
                        if evidence_role == "owner_statement"
                        else PROJECTED_CONTEXT_TEXT_LIMIT
                    )
                ],
                "timestamp": str(item.get("timestamp", ""))[:80],
            }
        )
        if len(result) >= PROJECTED_MESSAGE_LIMIT:
            break
    return result


def engineering_safe_work_slices(
    text: str,
    *,
    projected_messages: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Pre-allocate bounded work-only topic blocks from a mixed turn."""

    from .admission import infer_work_domain

    result: list[dict[str, str]] = []
    blocks = engineering_projection_topic_blocks(
        text,
        projected_messages=projected_messages,
    )
    slice_chars = (
        OWNER_TURN_SAFE_SLICE_CHARS
        if projected_messages
        else ADMISSION_SAFE_SLICE_CHARS
    )
    for index, block in enumerate(blocks):
        owner_text = "\n".join(
            line
            for line in block.splitlines()
            if line.startswith("OWNER_EVIDENCE:")
        ) or block
        if automatic_history_rejection_reason(owner_text):
            continue
        for offset in range(0, len(block), slice_chars):
            cleaned = block[offset : offset + slice_chars]
            if not cleaned:
                continue
            result.append(
                {
                    "slice_ref": stable_id(
                        "safe-slice",
                        f"{index}:{offset}:{cleaned}",
                    ),
                    "text": cleaned,
                    "work_domain_hint": infer_work_domain(owner_text),
                }
            )
    if len(result) > ADMISSION_MAX_SAFE_SLICES:
        raise ValueError("projection_safe_slice_limit_exceeded")
    return result


def engineering_projection_topic_blocks(
    text: str,
    *,
    projected_messages: list[dict[str, Any]] | None = None,
) -> list[str]:
    messages = list(projected_messages or [])
    if not messages:
        return [
            f"OWNER_EVIDENCE: {clause}"
            for _index, clause in engineering_projection_clauses(text)
            if not automatic_history_rejection_reason(clause)
        ]

    blocks: list[str] = []
    pending_context: list[str] = []
    for message in messages:
        raw_text = str(message.get("text", "")).strip()
        if not raw_text:
            continue
        role = str(message.get("role", ""))
        evidence_role = str(message.get("evidence_role", ""))
        if evidence_role == "owner_statement":
            preceding_context = bounded_preceding_context(
                pending_context
            )
            pending_context = []
            clauses = [
                clause
                for _index, clause in engineering_projection_clauses(raw_text)
                if not automatic_history_rejection_reason(clause)
            ]
            if not clauses:
                continue
            owner_evidence = (
                "OWNER_EVIDENCE: "
                + "\nOWNER_EVIDENCE: ".join(clauses)
            )
            blocks.append(
                "\n".join(
                    [
                        *preceding_context,
                        owner_evidence,
                    ]
                ).strip()
            )
        else:
            if role not in {"assistant", "summary"}:
                continue
            pending_context.append(
                f"CONTEXT_ONLY_{role.upper()}: {raw_text[:900]}"
            )
    return blocks


def bounded_preceding_context(values: list[str]) -> list[str]:
    result: list[str] = []
    char_count = 0
    for value in reversed(values):
        if len(result) >= 2 or char_count + len(value) > 1200:
            break
        result.append(value)
        char_count += len(value)
    return list(reversed(result))


def engineering_projection_clauses(text: str) -> list[tuple[int, str]]:
    parts: list[str] = []
    for line in str(text or "").splitlines() or [str(text or "")]:
        if is_codex_transport_wrapper_clause(line):
            continue
        parts.extend(
            re.split(r"(?<=[。！？!?；;])", line)
        )
    values = [
        (index, item.strip())
        for index, item in enumerate(parts)
        if item.strip()
        if not is_codex_transport_wrapper_clause(item)
    ]
    if len(values) > 512:
        raise ValueError("projection_clause_limit_exceeded")
    return values


def is_codex_transport_wrapper_clause(value: str) -> bool:
    """Reject Codex rendering envelopes that contain no authored meaning."""

    text = str(value or "").strip()
    if not text:
        return True
    heading_text = re.sub(r"^#{1,6}\s*", "", text).strip().lower()
    if heading_text.rstrip(":：") in {
        "files mentioned by the user",
        "files mentioned",
        "my request for codex",
        "attachments",
        "attached files",
        "用户提到的文件",
        "附件",
        "给 codex 的请求",
    }:
        return True
    if re.fullmatch(
        r"#{1,6}\s+[^\r\n:：]+\s*[:：]\s*(?:[a-zA-Z]:[\\/]|/).+",
        text,
        flags=re.IGNORECASE,
    ):
        return True
    if re.fullmatch(r"!\[[^\]]*\]\([^)]+\)", text):
        return True
    if re.fullmatch(
        r"(?:<<\s*)?(?:<\s*)?(?:image|img|image[_ -]?displayed|图片|图像)(?:\s+[^>]*)?(?:\s*/?>)?(?:\s*>>)?",
        text,
        flags=re.IGNORECASE,
    ):
        return True
    if re.fullmatch(
        r"\[(?:image|img|图片|图像)(?:\s*#?\d+)?\]",
        text,
        flags=re.IGNORECASE,
    ):
        return True
    if re.fullmatch(
        r"\{\s*\"type\"\s*:\s*\"(?:image|image_url|input_image)\"[^{}]*\}",
        text,
        flags=re.IGNORECASE,
    ):
        return True
    return False


def deterministic_projection_rejections(projection: dict[str, Any]) -> list[AdmissionDecision]:
    source_digest = str(projection["projection_digest"])
    result: list[AdmissionDecision] = []
    for index, clause in engineering_projection_clauses(str(projection.get("text", ""))):
        reason = automatic_history_rejection_reason(clause)
        if not reason:
            continue
        slice_ref = stable_id("rejected-slice", f"{index}:{sha256_text(clause)}")
        anchor_id = stable_id("anchor", f"{source_digest}:{slice_ref}")
        result.append(rejected_anchor_decision(source_digest, anchor_id, slice_ref, reason))
    return result


def rejected_anchor_decision(
    source_projection_digest: str,
    anchor_id: str,
    safe_slice_ref: str,
    reason: str,
) -> AdmissionDecision:
    return AdmissionDecision(
        admission_id=stable_id(
            "admission",
            f"{source_projection_digest}:{anchor_id}:rejected",
        ),
        projection_digest=sha256_text(
            f"{source_projection_digest}:{anchor_id}:{safe_slice_ref}"
        ),
        source_projection_digest=source_projection_digest,
        anchor_id=anchor_id,
        safe_slice_ref=safe_slice_ref,
        status="rejected",
        reason=reason,
    )


def user_distillation_retry_delay_minutes(attempt_count: int) -> int:
    """Back off background LLM retries so one bad window cannot churn forever."""

    schedule = (1, 5, 15, 30, 60, 120)
    index = max(0, min(int(attempt_count), len(schedule) - 1))
    return schedule[index]


LOW_FRICTION_TEAM_HANDBOOK_GAPS = frozenset(
    {
        "person_difference",
        "cross_context_value",
        "useful_structure",
    }
)


LOW_FRICTION_TEAM_HANDBOOK_BASES = frozenset(
    {
        "explicit_owner_statement",
        "owner_confirmation",
        "owner_authored_material",
        "demonstrated_workflow",
    }
)


def _is_low_friction_team_handbook_candidate(decision: Any) -> bool:
    """Promote safe, owner-grounded Route 3 candidates for the demo Handbook.

    Route 3 is intentionally low-mindshare in the current demo: a teammate should
    not need the owner to manually confirm/share every useful collaboration rule.
    The hard lines stay hard (work scope, governed scope, route duplication), but
    Person-specificity may be established by a repeated owner pattern;
    cross-context accumulation and structure completion are also soft here.
    A real future query, action delta, Route 2 non-duplication, and transfer
    safety remain hard semantic gates even in the low-mindshare demo.
    """

    if decision.status != "unbound_work_candidate":
        return False
    if decision.route_classification != "person_knowledge":
        return False
    if decision.claim_basis not in LOW_FRICTION_TEAM_HANDBOOK_BASES:
        return False
    if not decision.card_types or not decision.future_use_questions:
        return False
    if not decision.candidate_label or not decision.semantic_match_terms:
        return False
    if not decision.scope_applications:
        return False
    if not set(decision.missing_evidence).issubset(LOW_FRICTION_TEAM_HANDBOOK_GAPS):
        return False
    if deterministic_rejection_reason(decision.candidate_label):
        return False
    return True


def user_card_central_publication_decision(
    card: KnowledgeCardDraft,
    evidence: list[EvidenceClaim],
) -> dict[str, Any]:
    """Keep useful local cards while publishing only Handbook-grade knowledge.

    Deep Extraction is intentionally recall-friendly.  This independent,
    deterministic gate prevents one narrow project correction from becoming a
    team-wide personal rule.  It never deletes the local card or Evidence
    Ledger; later independent episodes can make the next revision publishable.
    """

    matching = [
        item
        for item in evidence
        if item.card_type == card.resource_type
        and item.ledger_state != "discarded"
    ]
    # Central publication requires independent conversation/work contexts.
    # Multiple safe slices from one chat are useful local evidence but must
    # not masquerade as repeated cross-context behavior.
    episodes = {item.cluster_id for item in matching if item.cluster_id}
    complete_explicit = any(
        item.structure_complete
        and item.evidence_mode
        in {
            "explicit_owner_statement",
            "owner_authored_material",
            "owner_correction",
        }
        for item in matching
    )
    complete_demonstration = any(
        item.structure_complete
        and item.evidence_mode == "demonstrated_workflow"
        for item in matching
    )

    def result(eligible: bool, reason: str) -> dict[str, Any]:
        return {
            "version": "user_card_central_publication_gate.v1",
            "eligible": eligible,
            "reason": reason,
            "card_type": card.resource_type,
            "independent_episode_count": len(episodes),
            "transferable_context_count": len(
                card.transferable_application_contexts
            ),
        }

    if card.lifecycle_status != "active":
        return result(False, "card_not_active")
    if card.maintenance_state != "clean":
        return result(False, "card_requires_maintenance")
    if not matching:
        return result(False, "publication_evidence_missing")
    if not card.future_use_questions:
        return result(False, "natural_future_query_missing")
    if len(card.person_specific_delta.strip()) < 12:
        return result(False, "person_specific_action_delta_weak")
    if not card.transferable_application_contexts:
        return result(False, "cross_project_transfer_context_missing")
    if card.extraction_confidence < 0.55:
        return result(False, "extraction_confidence_too_low")

    if card.resource_type == "user_lexicon_entry":
        if complete_explicit or len(episodes) >= 2:
            return result(True, "personal_meaning_grounded")
        return result(False, "lexicon_meaning_needs_more_evidence")

    if card.resource_type == "user_judgment_lens":
        repeated = len(episodes) >= 2
        exceptional_explicit = bool(
            complete_explicit
            and card.extraction_confidence >= 0.80
            and len(card.transferable_application_contexts) >= 2
        )
        if repeated or exceptional_explicit:
            return result(True, "judgment_tradeoff_reusable")
        return result(False, "judgment_needs_independent_episode")

    if card.resource_type == "user_method_playbook":
        if complete_demonstration or complete_explicit or (
            len(episodes) >= 2
            and any(
                item.evidence_mode == "demonstrated_workflow"
                for item in matching
            )
        ):
            return result(True, "method_workflow_reusable")
        return result(False, "method_workflow_evidence_incomplete")

    if card.resource_type == "user_collaboration_protocol":
        if len(episodes) >= 2 or complete_explicit:
            return result(True, "collaboration_response_reusable")
        return result(False, "protocol_needs_pattern_or_explicit_contract")

    return result(False, "publication_card_type_invalid")


def evidence_mode_for_claim_basis(claim_basis: str, card_type: str) -> str:
    if claim_basis in {"explicit_owner_statement", "owner_confirmation"}:
        return "explicit_owner_statement"
    if claim_basis == "owner_authored_material":
        return "owner_authored_material"
    if claim_basis == "demonstrated_workflow":
        return "demonstrated_workflow"
    del card_type
    return "repeated_usage"


def safe_admission_payload(decision: Any) -> dict[str, Any]:
    return {
        "admission_ref_id": decision.admission_id,
        "anchor_id": decision.anchor_id,
        "safe_slice_ref": decision.safe_slice_ref,
        "status": decision.status,
        "work_domain": decision.work_domain,
        "future_use_questions": decision.future_use_questions,
        "card_types": decision.card_types,
        "candidate_anchor": decision.candidate_anchor,
        "semantic_match_terms": decision.semantic_match_terms,
        "route_classification": decision.route_classification,
        "claim_basis": decision.claim_basis,
        "knowledge_candidate_ref": decision.knowledge_candidate_ref,
        "candidate_label": decision.candidate_label,
        "scope_refs": [scope.scope_ref for scope in decision.scope_applications],
    }


def safe_evidence_payload(claim: EvidenceClaim) -> dict[str, Any]:
    return {
        "claim_ref": claim.claim_id,
        "card_type": claim.card_type,
        "candidate_anchor": claim.candidate_anchor,
        "safe_summary": claim.safe_summary,
        "evidence_mode": claim.evidence_mode,
        "cluster_id": claim.cluster_id,
        "episode_id": claim.episode_id,
        "episode_boundary_ref": claim.episode_boundary_ref,
        "source_availability": claim.source_availability,
    }


def compact_text(value: str, limit: int | None) -> str:
    if limit is None or len(value) <= limit:
        return value
    head = max(80, limit // 2)
    tail = max(40, limit - head - 40)
    return (
        value[:head].rstrip()
        + "\n...[trimmed for deep extraction input budget]...\n"
        + value[-tail:].lstrip()
    )[: limit + 80]


def compact_evidence_payload(
    value: dict[str, Any],
    compact: bool,
) -> dict[str, Any]:
    if not compact:
        return value
    return {
        key: (str(item)[:260] if key == "safe_summary" else item)
        for key, item in value.items()
    }


def compact_existing_card_candidate(
    value: dict[str, Any],
    compact: bool,
) -> dict[str, Any]:
    if not compact:
        return value
    result = {
        key: str(value.get(key, ""))[:240]
        for key in (
            "card_ref_id",
            "resource_type",
            "work_domain",
            "title",
            "summary",
            "candidate_anchor",
            "person_specific_delta",
        )
        if value.get(key)
    }
    for key, limit in (
        ("future_use_questions", 5),
        ("transferable_application_contexts", 8),
    ):
        values = value.get(key, [])
        if isinstance(values, list) and values:
            result[key] = [
                str(item)[:200]
                for item in values
                if str(item).strip()
            ][:limit]
    return result


def compact_artifact_candidate(
    value: dict[str, Any],
    compact: bool,
) -> dict[str, Any]:
    if not compact:
        return value
    return {
        key: str(value.get(key, ""))[:200]
        for key in (
            "artifact_candidate_ref",
            "display_role",
            "authorship_basis",
        )
        if value.get(key)
    }


def safe_card_metadata(
    card: KnowledgeCardDraft,
    *,
    central_publication_gate: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    metadata = {
        "manifest_kind": "generated_route_asset",
        "identity_kind": "local_generated_asset",
        "route_scope": USER_DISTILLATION_ROUTE_SCOPE,
        "resource_type": card.resource_type,
        "owner_user_id": card.owner_user_id,
        "title": card.title,
        "summary": card.summary,
        "work_domain": card.work_domain,
        "candidate_anchor": card.candidate_anchor,
        "candidate_identity": card.candidate_identity,
        "scope_applications": [asdict(scope) for scope in card.scope_applications],
        "source_workspace_ids": card.source_workspace_ids,
        "transferable_application_contexts": (
            card.transferable_application_contexts
        ),
        "origin_examples": card.origin_examples,
        "person_specific_delta": card.person_specific_delta,
        "domain_tags": card.domain_tags,
        "problem_types": card.problem_types,
        "question_types": card.question_types,
        "future_use_questions": card.future_use_questions,
        "evidence_refs": card.evidence_refs,
        "relation_refs": card.relation_refs,
        "method_components": card.method_components,
        "claim_basis": card.claim_basis,
        "confirmation_state": "inferred",
        "maintenance_state": card.maintenance_state,
        "lifecycle_status": card.lifecycle_status,
        "extraction_confidence": card.extraction_confidence,
    }
    if central_publication_gate is not None:
        metadata["central_publication_gate"] = {
            "version": str(central_publication_gate.get("version", "")),
            "eligible": bool(
                central_publication_gate.get("eligible", False)
            ),
            "reason": str(
                central_publication_gate.get("reason", "")
            )[:160],
            "card_type": str(
                central_publication_gate.get("card_type", "")
            ),
            "independent_episode_count": max(
                0,
                int(
                    central_publication_gate.get(
                        "independent_episode_count", 0
                    )
                    or 0
                ),
            ),
            "transferable_context_count": max(
                0,
                int(
                    central_publication_gate.get(
                        "transferable_context_count", 0
                    )
                    or 0
                ),
            ),
        }
    return metadata


def safe_artifact_candidates(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in value[:USER_ARTIFACT_CANDIDATE_LIMIT]:
        if isinstance(item, str) and item:
            candidate = {"artifact_candidate_ref": item[:200]}
            dedupe_key = (candidate["artifact_candidate_ref"], "", "", "")
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            result.append(candidate)
        elif isinstance(item, dict) and item.get("artifact_candidate_ref"):
            candidate = {
                "artifact_candidate_ref": str(item["artifact_candidate_ref"])[:200],
                "display_role": str(item.get("display_role", ""))[:100],
            }
            if item.get("safe_excerpt") and item.get("authorship_basis"):
                candidate.update(
                    {
                        "safe_excerpt": str(item["safe_excerpt"])[
                            :USER_ARTIFACT_SAFE_EXCERPT_CHARS
                        ],
                        "authorship_basis": str(
                            item["authorship_basis"]
                        )[:120],
                    }
                )
            dedupe_key = (
                candidate["artifact_candidate_ref"],
                candidate.get("display_role", ""),
                candidate.get("authorship_basis", ""),
                sha256_text(candidate.get("safe_excerpt", "")),
            )
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            result.append(candidate)
    return result


def build_proposal(
    card: KnowledgeCardDraft,
    local_revision: int,
    processing_unit_id: str,
    endpoint_id: str,
    evidence: list[EvidenceClaim],
) -> dict[str, Any]:
    proposal_id = stable_id(
        "proposal",
        f"{processing_unit_id}:{card.local_resource_id}:{local_revision}:{card.content_hash}",
    )
    coverage_digest = sha256_text(
        canonical_json(sorted({item.episode_id for item in evidence}))
    )
    acl_partition = user_card_acl_partition(card)
    payload: dict[str, Any] = {
        "proposal_id": proposal_id,
        "route_scope": USER_DISTILLATION_ROUTE_SCOPE,
        "resource_type": card.resource_type,
        "owner_user_id": card.owner_user_id,
        "origin_endpoint_id": endpoint_id,
        "local_resource_id": card.local_resource_id,
        "local_revision": local_revision,
        "local_content_hash": card.content_hash,
        "canonical_resource_id": card.based_on_canonical_resource_id,
        "base_canonical_revision": card.based_on_canonical_revision,
        "base_canonical_content_hash": card.based_on_canonical_content_hash,
        "proposed_content_body": card.content_body,
        "route_payload": {
            "schema_version": "user_knowledge_change.v2",
            "manifest": central_card_manifest(card),
            "acl_partition": acl_partition,
            "change_kind": "extend" if card.based_on_canonical_resource_id else "create",
            "claim_basis": card.claim_basis,
            "proposed_maintenance_state": card.maintenance_state,
            "owner_action": "none",
            "candidate_match_keys": {
                "anchor": card.candidate_anchor,
                "domain": card.work_domain,
                "problem_types": card.problem_types,
                "question_types": card.question_types,
                "transferable_application_contexts": (
                    card.transferable_application_contexts
                ),
                "future_use_questions": card.future_use_questions,
            },
            "scope_application_attestations": [
                scope.central_attestation(coverage_digest, len(evidence), evidence[0].evidence_mode)
                for scope in card.scope_applications
            ],
            "coverage_digest": coverage_digest,
            "evidence_count": len(evidence),
            "evidence_mode": evidence[0].evidence_mode,
            "relation_refs": canonical_safe_relation_refs(card.relation_refs),
            "method_component_refs": canonical_safe_method_component_refs(card.method_components),
        },
        "source_fingerprints": [coverage_digest],
        "governance_run_id": processing_unit_id,
        "submitted_at": card.created_at,
    }
    payload["proposal_payload_hash"] = proposal_payload_hash(payload)
    return payload


def user_card_acl_partition(card: KnowledgeCardDraft) -> dict[str, Any]:
    primary_scope = next(
        (
            scope
            for scope in card.scope_applications
            if scope.scope_role == "primary"
            and scope.transfer_basis == "route_team_publication"
        ),
        None,
    )
    if primary_scope is None:
        raise ValueError("user_card_team_publication_scope_required")
    return {
        "kind": "project",
        "scope_ref": primary_scope.scope_ref,
        "acl_version": primary_scope.expected_acl_version,
        "lifecycle_epoch": primary_scope.observed_scope_lifecycle_epoch,
        "access_principals": [],
    }


def canonical_safe_method_component_refs(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for value in values[:20]:
        target = value.get("artifact_ref") if isinstance(value.get("artifact_ref"), dict) else {}
        identity_kind = str(target.get("identity_kind", ""))
        if identity_kind == "canonical_artifact" and all(
            target.get(field)
            for field in (
                "canonical_resource_id",
                "canonical_view_id",
                "canonical_view_revision",
                "route_scope",
                "governed_scope_ref",
            )
        ):
            component_target = {
                "kind": "canonical_artifact_view",
                "canonical_artifact_resource_id": str(target["canonical_resource_id"]),
                "canonical_artifact_view_id": str(target["canonical_view_id"]),
                "route_scope": str(target["route_scope"]),
                "governed_scope_ref": str(target["governed_scope_ref"]),
                "canonical_view_revision": int(
                    target["canonical_view_revision"]
                ),
            }
        elif identity_kind == "endpoint_scoped_binding" and target.get("binding_ref"):
            component_target = {
                "kind": "endpoint_scoped_binding_ref",
                "binding_ref": str(target["binding_ref"]),
            }
        elif identity_kind == "local_artifact" and target.get("endpoint_scoped_binding_ref"):
            component_target = {
                "kind": "endpoint_scoped_binding_ref",
                "binding_ref": str(target["endpoint_scoped_binding_ref"]),
            }
        else:
            component_target = {
                "kind": "unresolved_contract_ref",
                "contract_ref": stable_id(
                    "component-contract",
                    canonical_json(
                        {
                            "role": value.get("component_role", ""),
                            "kind": value.get("component_kind", ""),
                            "input": value.get("input_contract", ""),
                            "output": value.get("output_contract", ""),
                        }
                    ),
                ),
            }
        canonical_target = component_target.get("kind") == "canonical_artifact_view"
        result.append(
            {
                "component_ref_id": str(value.get("component_ref_id", "")),
                "component_target": component_target,
                "step_key": str(value.get("step_key", "")),
                "component_slot_key": str(value.get("component_slot_key", "")),
                "component_role": str(value.get("component_role", "")),
                "component_kind": str(value.get("component_kind", "")),
                "requiredness": str(value.get("requiredness", "optional")),
                "purpose": str(value.get("purpose", "")),
                "input_contract": str(value.get("input_contract", "")),
                "output_contract": str(value.get("output_contract", "")),
                "quality_contract": str(value.get("quality_contract", "")),
                "substitution_contract": str(value.get("substitution_contract", "")),
                "expected_canonical_artifact_record_revision": int(
                    value.get(
                        "expected_canonical_artifact_record_revision", 0
                    )
                    or 0
                )
                if canonical_target
                else 0,
                "expected_full_content_digest": str(
                    value.get("expected_full_content_digest", "")
                )
                if canonical_target
                else "",
                "content_strategy": (
                    "owner_read_through"
                    if canonical_target
                    else "local_only"
                ),
                "binding_generation": int(
                    value.get("binding_generation", 0) or 0
                ),
            }
        )
    return result


def resolve_card_relations(
    cards: list[KnowledgeCardDraft],
    candidates: list[dict[str, Any]],
) -> None:
    allowed = {str(item.get("card_ref_id", "")): item for item in candidates}
    for card in cards:
        resolved_relations: list[dict[str, Any]] = []
        for relation in card.relation_refs:
            candidate = allowed.get(str(relation.get("target_ref", "")))
            if candidate is None:
                continue
            canonical_id = str(candidate.get("canonical_resource_id", ""))
            relation["resolved_target"] = (
                {
                    "kind": "canonical_user_card",
                    "canonical_resource_id": canonical_id,
                }
                if canonical_id
                else {
                    "kind": "unresolved_relation_contract",
                    "contract_ref": stable_id(
                        "relation-contract",
                        canonical_json(
                            {
                                "relation_type": relation.get("relation_type", ""),
                                "candidate_identity": candidate.get("candidate_identity", ""),
                            }
                        ),
                    ),
                }
            )
            resolved_relations.append(relation)
        card.relation_refs = resolved_relations


def canonical_safe_relation_refs(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for value in values[:20]:
        target = value.get("resolved_target")
        if not isinstance(target, dict) or target.get("kind") not in {
            "canonical_user_card",
            "unresolved_relation_contract",
        }:
            continue
        result.append(
            {
                "relation_type": str(value.get("relation_type", "")),
                "target": dict(target),
            }
        )
    return result


def central_card_manifest(card: KnowledgeCardDraft) -> dict[str, Any]:
    return {
        "route_scope": USER_DISTILLATION_ROUTE_SCOPE,
        "resource_type": card.resource_type,
        "title": card.title,
        "summary": card.summary,
        "work_domain": card.work_domain,
        "candidate_anchor": card.candidate_anchor,
        "governed_scope_applications": [
            {
                "scope_ref": scope.scope_ref,
                "scope_role": scope.scope_role,
                "transfer_basis": scope.transfer_basis,
                "safety_generalization_hash": scope.safety_generalization_hash,
            }
            for scope in card.scope_applications
        ],
        "domain_tags": card.domain_tags[:20],
        "transferable_application_contexts": (
            card.transferable_application_contexts[:12]
        ),
        "origin_examples": card.origin_examples[:12],
        "person_specific_delta": card.person_specific_delta,
        "problem_types": card.problem_types[:20],
        "question_types": card.question_types[:20],
        "future_use_questions": card.future_use_questions[:10],
        "relation_refs": canonical_safe_relation_refs(card.relation_refs),
        "claim_basis": card.claim_basis,
        "confirmation_state": "inferred",
        "maintenance_state": card.maintenance_state,
        "lifecycle_status": card.lifecycle_status,
    }


def policy_epoch(policies: LocalPolicies, workspace: WorkspaceRecord) -> str:
    return sha256_text(
        canonical_json(
            {
                "distill_enabled": policies.distill_enabled,
                "route_enabled": policies.route_enabled,
                "workspace_id": workspace.workspace_id,
                "workspace_updated_at": workspace.updated_at,
            }
        )
    )


def cycle_batch_limit() -> int:
    return max(
        1,
        min(
            int(
                os.environ.get(
                    "SHARED_CONTEXT_USER_DISTILLATION_CYCLE_BATCH",
                    "8",
                )
            ),
            20,
        ),
    )


def classify_user_route_failure(error: Exception) -> tuple[str, str]:
    value = str(error).lower()
    if isinstance(error, LLMDeadlineExceeded) or isinstance(
        error, TimeoutError
    ) or any(
        item in value
        for item in {"timeout", "timed_out", "deadline", "timeouterror"}
    ):
        return "deadline", "llm_deadline_exceeded"
    if isinstance(error, LLMQuotaExceeded):
        return "quota", "llm_quota_exceeded"
    if isinstance(error, PluginLLMError):
        if "structured_output" in value:
            return "schema", "provider_structured_output_invalid"
        return "provider", "llm_provider_unavailable"
    if isinstance(error, UserDistillationBudgetExceeded):
        if value.startswith("single_"):
            return "internal", "llm_input_contract_exceeded"
        return "quota", "llm_quota_exceeded"
    if isinstance(error, UserDistillationSecretUnavailable):
        return "secret", "local_secret_unavailable"
    if isinstance(error, GovernanceAuthorizationError):
        return "authorization", "governed_scope_unavailable"
    if isinstance(error, (TypeError, ValueError)):
        if "admission" in value:
            return "schema", "admission_schema_invalid"
        if "deep" in value or "card" in value:
            return "schema", "deep_schema_invalid"
        return "schema", "projection_schema_invalid"
    return "provider", "llm_provider_unavailable"


def user_route_failure_detail_code(error: Exception) -> str:
    """Keep a bounded validator code without persisting model output."""

    if not isinstance(
        error,
        (
            TypeError,
            ValueError,
            LLMQuotaExceeded,
            UserDistillationBudgetExceeded,
            PluginLLMError,
        ),
    ):
        return ""
    value = str(error).strip().lower()
    if isinstance(error, PluginLLMError):
        structured_codes = {
            "structured_output_incomplete:length": "structured_output_length",
            "structured_output_incomplete:content_filter": "structured_output_content_filter",
            "structured_output_refused": "structured_output_refused",
            "structured_output_content_required": "structured_output_content_missing",
            "structured_output_json_invalid": "structured_output_json_invalid",
            "structured_output_object_required": "structured_output_object_invalid",
        }
        for marker, code in structured_codes.items():
            if marker in value:
                return code
        http_match = re.search(r"httperror:(\d{3})", value)
        if http_match is not None:
            return f"provider_http_{http_match.group(1)}"
        url_match = re.search(r"urlerror:([a-z][a-z0-9_]*)", value)
        if url_match is not None:
            return f"provider_url_{url_match.group(1)}"[:80]
        request_match = re.search(
            r"llm_request_failed:([a-z][a-z0-9_]*)",
            value,
        )
        if request_match is not None:
            return f"provider_{request_match.group(1)}"[:80]
        if "structured_output" in value:
            return "structured_output_invalid"
        return "provider_unavailable"
    match = re.fullmatch(r"([a-z][a-z0-9_]{1,80})(?::.*)?", value)
    if match is None:
        return type(error).__name__.lower()
    return match.group(1)


def cycle_budget_limits(paths: ContextPaths) -> dict[str, int]:
    budget = llm_budget_config(load_runtime_config(paths))
    return {
        "max_triage_calls": int(budget["user_triage_calls_per_cycle"]),
        "max_deep_calls": int(budget["user_deep_calls_per_cycle"]),
        "max_input_tokens": int(budget["user_input_tokens_per_cycle"]),
        "max_output_tokens": int(budget["user_output_tokens_per_cycle"]),
    }


def user_request_input_limit(paths: ContextPaths, hard_limit: int) -> int:
    """Bound one provider request without reviving disabled quota limits.

    The cycle input setting is a quota only when quota enforcement is enabled.
    Treating its old configured value as an always-on packing limit caused the
    same system prompt and strict schema to be paid once per one or two owner
    messages even in unlimited mode.
    """

    budget = llm_budget_config(load_runtime_config(paths))
    limit = max(1, int(hard_limit))
    if not bool(budget["enabled"]):
        return limit
    return min(limit, max(1, int(budget["user_input_tokens_per_cycle"])))


def bounded_positive_env(name: str, default: int, upper: int) -> int:
    try:
        return max(1, min(upper, int(os.environ.get(name, str(default)))))
    except ValueError:
        return default


def admission_parallel_call_limit(paths: ContextPaths) -> int:
    """Use the faster default without bypassing an enabled cycle budget."""

    budget = llm_budget_config(load_runtime_config(paths))
    if not bool(budget["enabled"]):
        return ADMISSION_MAX_PARALLEL_CALLS
    return max(
        1,
        min(
            ADMISSION_MAX_PARALLEL_CALLS,
            int(budget["user_triage_calls_per_cycle"]),
        ),
    )


def user_llm_cycle_id(
    event: ContextEvent,
    identity: Identity,
    workspace: WorkspaceRecord,
) -> str:
    return stable_id(
        "user-llm-cycle",
        canonical_json(
            {
                "owner_user_id": identity.user_id,
                "endpoint_id": identity.local_device_id,
                "workspace_id": workspace.workspace_id,
                "event_action": event.action,
                "event_source": event.source,
                "event_created_at": event.created_at,
                "event_payload": event.payload,
            }
        ),
    )


def deep_output_token_limit(paths: ContextPaths | None = None) -> int:
    configured = max(
        512,
        min(
            12_000,
            int(
                os.environ.get(
                    "SHARED_CONTEXT_USER_DISTILLATION_DEEP_OUTPUT_TOKENS",
                    "8000",
                )
            ),
        ),
    )
    if paths is None:
        return configured
    budget = llm_budget_config(load_runtime_config(paths))
    if not bool(budget["enabled"]):
        return configured
    limits = cycle_budget_limits(paths)
    # The cycle token pool is shared by Admission and Deep. Reserve one equal
    # share for Admission so the advertised Deep call count remains usable
    # under the default limited policy instead of being defeated by a single
    # oversized completion reservation.
    token_share = max(
        512,
        limits["max_output_tokens"]
        // (max(1, limits["max_deep_calls"]) + 1),
    )
    return min(configured, token_share)


def daily_budget_limits(paths: ContextPaths) -> dict[str, int]:
    budget = llm_budget_config(load_runtime_config(paths))
    return {
        "max_calls_per_day": int(budget["user_daily_calls"]),
        "max_input_tokens_per_day": int(budget["user_daily_input_tokens"]),
        "max_output_tokens_per_day": int(budget["user_daily_output_tokens"]),
    }
