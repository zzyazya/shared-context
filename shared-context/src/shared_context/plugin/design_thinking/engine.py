from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from contextvars import copy_context
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, ContextManager, Mapping, Protocol, Sequence

from ...contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    ContextEvent,
    Identity,
    LocalPolicies,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
    WorkspaceRecord,
)
from ...contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernanceAuthorizationError,
    GovernanceConflictError,
)
from ...contracts.utils import now_iso, sha256_text, stable_id, to_plain
from ..conversation_models import TranscriptChunk, TranscriptMessage, TranscriptSource
from ..conversation_runtime import (
    DESIGN_OWNER_DIALOGUE_PROFILE,
    history_triage_failure_code,
    history_triage_retry_at,
)
from ..execution_fence import ExecutionFence
from ..event_definitions import is_hook_observation_event
from ..generated_assets import (
    GeneratedChangeProposal,
    GeneratedProposalOutbox,
    LocalGeneratedAssetRepository,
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
from ..llm_budget import (
    LLMStartWindowInsufficient,
    assert_llm_start_window,
)
from ..state import LocalState, repo_fingerprint_for_path
from .llm import (
    DesignThinkingLLM,
    DesignThinkingLLMError,
    FORMAL_ADMISSION_CONFIDENCE,
    design_admission_from_stage,
    design_identity_units,
    design_llm_timeout_seconds,
    design_llm_defer_reason,
    normalize_design_identity_text,
)
from .models import (
    DesignAdmission,
    DesignDetection,
    DesignEffect,
    DesignMaterialBundle,
    DesignNoteCandidate,
    DesignObjectCandidate,
    DesignPlan,
)
from .artifacts import (
    DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION,
    DesignArtifactIndexer,
    require_design_artifact_members_schema,
)


DESIGN_SUBSCRIPTIONS = frozenset(
    {
        "workspace_enabled",
        "workspace_opened",
        "agent_session_started",
        "agent_user_input_observed",
        "agent_response_observed",
        "agent_turn_completed",
        "agent_document_candidate_changed",
        "agent_conversation_compacting",
        "agent_conversation_compacted",
        "agent_session_ended",
        "agent_window_long_silence_observed",
        "service_reconcile",
        "explicit_refresh",
    }
)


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

    def capture_event_marker(
        self,
        *,
        route_scope: str,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
    ) -> dict[str, Any]: ...

    def reconcile(
        self,
        *,
        route_scope: str,
        identity: Identity,
        workspace: WorkspaceRecord,
        governance_event: ContextEvent | None = None,
        execution_guard: Callable[[], None] | None = None,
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

    def release_projection_batch(
        self,
        *,
        route_scope: str,
        projections: Sequence[Mapping[str, Any]],
        reason: str = "origin_window_became_active",
    ) -> dict[str, Any]: ...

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

    def load_processing_stage(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
    ) -> dict[str, Any]: ...

    def save_processing_stage(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
        stage_name: str,
        stage_payload: Mapping[str, Any],
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]: ...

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

    def defer_processing_unit(
        self,
        *,
        route_scope: str,
        processing_unit_id: str,
        lease_token: str,
        reason: str,
        retry_at: str,
    ) -> None: ...

    def pending_count(self, route_scope: str, owner_user_id: str, workspace_id: str) -> int: ...

    def due_projection_work(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        workspace_id: str,
        now_epoch: int | None = None,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> dict[str, Any]: ...


def merge_artifact_processing(*results: dict[str, Any]) -> dict[str, Any]:
    processed = [item for result in results for item in result.get("processed", [])]
    local_artifact_ids = sorted(
        {
            str(artifact_id)
            for result in results
            for artifact_id in result.get("local_artifact_ids", [])
            if artifact_id
        }
    )
    return {
        "status": "ok" if any(result.get("status") == "ok" for result in results) else "skipped",
        "processed": processed,
        "local_artifact_ids": local_artifact_ids,
        "artifact_command_ids": sorted(
            {
                str(command_id)
                for result in results
                for command_id in result.get("artifact_command_ids", [])
                if command_id
            }
        ),
        "pending_count": int(results[-1].get("pending_count", 0) or 0) if results else 0,
        "passes": list(results),
    }


DESIGN_THINKING_DURABLE_TIME_SLICE_SECONDS = 240.0
DESIGN_ADMISSION_STAGE_NAME = "design-admission.v1"
DESIGN_ADMISSION_CONCURRENCY = 4
DESIGN_NOTE_CONCURRENCY = 3
DESIGN_HISTORY_TRIAGE_BATCH_SIZE = 12
DESIGN_HISTORY_TRIAGE_CONCURRENCY = 2


class DesignThinkingRouteEngine:
    route_scope = "design_thinking"
    subscriptions = DESIGN_SUBSCRIPTIONS
    durable_time_slice_seconds = (
        DESIGN_THINKING_DURABLE_TIME_SLICE_SECONDS
    )
    durable_minimum_start_seconds = 125.0
    durable_concurrency_safe = True
    durable_window_partition_aware = True

    def __init__(
        self,
        state: LocalState,
        *,
        conversation_runtime: ConversationGovernancePort,
        generated_assets: LocalGeneratedAssetRepository,
        generated_proposals: GeneratedProposalOutbox,
        artifact_registry: Any,
        scope_directory: GovernedScopeDirectory,
        llm: DesignThinkingLLM | None = None,
        task_batch_size: int = 8,
        history_lookback_days: int = 30,
        artifact_indexer: DesignArtifactIndexer | None = None,
    ):
        self.state = state
        self.conversation_runtime = conversation_runtime
        self.generated_assets = generated_assets
        self.generated_proposals = generated_proposals
        self.scope_directory = scope_directory
        self.semantic_leases = RouteSemanticLeaseStore(state.paths)
        self.llm = llm or DesignThinkingLLM()
        self.task_batch_size = max(1, min(20, task_batch_size))
        self.history_lookback_days = max(1, min(365, int(history_lookback_days or 30)))
        self.artifact_indexer = artifact_indexer or DesignArtifactIndexer(
            state,
            artifact_registry=artifact_registry,
            scope_directory=scope_directory,
        )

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
            return self._skipped(event, "route_disabled", status="forbidden")
        if (
            is_hook_observation_event(event.action)
            and not policies.hook_observation_enabled
        ):
            return self._skipped(event, "hook_observation_disabled")
        if not policies.workspace_index_enabled:
            return self._skipped(event, "workspace_index_disabled", status="forbidden")

        maintenance_event = event.action in {
            "service_reconcile",
            "explicit_refresh",
            "agent_window_long_silence_observed",
        }
        direct_processing_event = event.action == "explicit_refresh"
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

        candidate_retention = (
            self._prune_candidates(
                retention_days=30,
                execution_guard=guard,
            )
            if event.action in {"service_reconcile", "agent_window_long_silence_observed"}
            else {"status": "not_run"}
        )
        guard()
        adoption = self.conversation_runtime.ensure_adoption(
            route_scope=self.route_scope,
            identity=identity,
            workspace=workspace,
            lookback_days=self.history_lookback_days,
            policy_epoch=design_policy_epoch(policies, workspace, self.history_lookback_days),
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
        processed: list[dict[str, Any]] = []
        deferred: list[dict[str, Any]] = []
        continuations: list[dict[str, Any]] = []
        reconciliation: list[dict[str, Any]] = []
        if event.action == "workspace_enabled":
            guard()
            reconciliation.append(
                self.conversation_runtime.reconcile(
                    route_scope=self.route_scope,
                    identity=identity,
                    workspace=workspace,
                    execution_guard=guard,
                )
            )
            guard()
            adoption = {**adoption, "reconcile": reconciliation[-1]}
        proposal_reconcile: dict[str, Any] = {"status": "not_run"}
        artifact_processing: dict[str, Any] = {"status": "not_run", "processed": []}
        history_triage: dict[str, Any] = {"status": "not_run"}
        if maintenance_event:
            guard()
            proposal_reconcile = self._reconcile_generated_proposals(
                workspace,
                execution_guard=guard,
            )
            guard()
            artifact_before_history = self._process_artifacts(
                identity,
                workspace,
                policies,
                execution_guard=guard,
            )
            guard()
            reconciliation.append(
                self.conversation_runtime.reconcile(
                    route_scope=self.route_scope,
                    identity=identity,
                    workspace=workspace,
                    governance_event=governance_event,
                    execution_guard=governance_guard,
                )
            )
            guard()
            # History reconciliation can discover Agent-created .md/.mdc
            # documents. Classify that durable inbox work before consuming the
            # matching conversation projection so the first Design Note pass
            # can already see current-solution Artifact hints.
            artifact_from_history = self._process_artifacts(
                identity,
                workspace,
                policies,
                execution_guard=guard,
            )
            guard()
            history_triage = (
                self._drain_history_triage_batch(
                    identity,
                    workspace,
                    execution_guard=guard,
                )
                if direct_processing_event
                else {"status": "deferred_to_durable_dispatcher"}
            )
            guard()
            while (
                direct_processing_event
                and len(processed) + len(deferred) + len(continuations)
                < self.task_batch_size
            ):
                guard()
                batch = self.conversation_runtime.claim_projection_batch(
                    route_scope=self.route_scope,
                    owner_user_id=identity.user_id,
                    workspace_id=workspace.workspace_id,
                    limit=1,
                )
                if not batch:
                    break
                batch_deferred = False
                batch_continued = False
                for index, projection in enumerate(batch):
                    guard()
                    try:
                        remaining_batch = batch[index:]
                        with self.conversation_runtime.projection_batch_lease(
                            remaining_batch,
                            execution_guard=guard,
                        ) as projection_guard:
                            processed.append(
                                self.process_projection(
                                    projection,
                                    identity=identity,
                                    workspace=workspace,
                                    policies=policies,
                                    execution_guard=projection_guard,
                                )
                            )
                    except LeaseLostError:
                        raise
                    except LLMStartWindowInsufficient:
                        continuations.append(
                            self._continue_projection(
                                projection,
                                reason="llm_start_window_insufficient",
                            )
                        )
                        batch_continued = True
                    except Exception as exc:
                        reason = design_llm_defer_reason(exc)
                        retry_at = (
                            datetime.now(timezone.utc) + timedelta(minutes=15)
                        ).astimezone().isoformat(timespec="seconds")
                        self.conversation_runtime.defer_processing_unit(
                            route_scope=self.route_scope,
                            processing_unit_id=str(projection.get("processing_unit_id", "")),
                            lease_token=str(projection.get("lease_token", "")),
                            reason=reason,
                            retry_at=retry_at,
                        )
                        deferred.append(
                            {
                                "processing_unit_id": projection.get("processing_unit_id", ""),
                                "reason": reason,
                            }
                        )
                        batch_deferred = True
                if (
                    len(processed) + len(deferred) + len(continuations)
                    >= self.task_batch_size
                ):
                    break
                # In unlimited-budget mode an old quota retry is deliberately
                # runnable immediately.  A unit deferred during this same
                # event must still be attempted at most once; otherwise the
                # refill loop can reclaim it repeatedly until the batch limit
                # is exhausted.  Other units already claimed in this batch
                # were processed above, and later chunks can resume on the
                # next maintenance opportunity.
                if batch_deferred or batch_continued:
                    break
                reconciliation.append(
                    self.conversation_runtime.reconcile(
                        route_scope=self.route_scope,
                        identity=identity,
                        workspace=workspace,
                        execution_guard=guard,
                    )
                )
                guard()
            artifact_after_history = self._process_artifacts(
                identity,
                workspace,
                policies,
                execution_guard=guard,
            )
            guard()
            artifact_processing = merge_artifact_processing(
                artifact_before_history,
                artifact_from_history,
                artifact_after_history,
            )

        pending = self.conversation_runtime.pending_count(
            self.route_scope,
            identity.user_id,
            workspace.workspace_id,
        )
        artifact_pending = int(artifact_processing.get("pending_count", 0) or 0)
        return {
            "status": "ok",
            "route_scope": self.route_scope,
            "route_action": (
                "reconcile_design_governance"
                if processed or artifact_processing.get("processed")
                else "mark_design_governance_candidate"
            ),
            "source_event": {"action": event.action, "source": event.source},
            "pipeline": [
                "ContextEvent",
                "SourceCollector",
                "MaterialBundle",
                "Detector",
                "RouteRule",
                "Ability",
                "ContextEffect",
                "EffectApplier",
            ],
            "adoption": adoption,
            "marker": marker,
            "reconciliation": reconciliation,
            "processed_projections": processed,
            "deferred_projections": deferred,
            "continued_projections": continuations,
            "pending_projections": pending,
            "artifact_processing": artifact_processing,
            "artifact_pending_tasks": artifact_pending,
            "proposal_reconcile": proposal_reconcile,
            "history_triage": history_triage,
            "processing_deferred_to_durable_dispatcher": (
                maintenance_event and not direct_processing_event
            ),
            "does_not_persist_raw_transcript": True,
            "conversation_control_owned_by_shared_runtime": True,
            "design_candidate_retention": candidate_retention,
            "does_not_persist_reasoning": True,
            "runtime_summary": {
                "projections_scheduled": sum(int(item.get("scheduled", 0) or 0) for item in reconciliation),
                "projections_processed": len(processed),
                "projections_deferred": len(deferred),
                "projections_continued": len(continuations),
                "resources_changed": sum(len(item.get("resource_ids", [])) for item in processed),
                "pending_projections": pending,
                "artifact_resources_changed": len(artifact_processing.get("local_artifact_ids", [])),
                "artifact_commands_queued": len(artifact_processing.get("artifact_command_ids", [])),
                "artifact_pending_tasks": artifact_pending,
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
        cli = isinstance(self.llm, DesignThinkingLLM) and self.llm.uses_cli()
        batch_size = 3 if cli else DESIGN_HISTORY_TRIAGE_BATCH_SIZE
        concurrency = 1 if cli else DESIGN_HISTORY_TRIAGE_CONCURRENCY
        if due.get("retry_reasons", {}).keys() & {
            "codex_cli_timeout", "codex_cli_invalid_output",
            "llm_deadline_exceeded", "provider_structured_output_invalid",
        }:
            batch_size = 1 if cli else 3
        batch: list[dict[str, Any]] = []
        try:
            assert_llm_start_window(design_llm_timeout_seconds(cli=cli, triage=True) + 5.0)
            batch = self.conversation_runtime.claim_history_triage_batch(
                route_scope=self.route_scope,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                limit=min(batch_size * concurrency, due_count),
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
                    # A no-argument failure is workspace/policy/detached
                    # authority loss and must still abort the Route.  If the
                    # detached guard remains valid, only this source window
                    # resumed activity and its uncommitted claim is returned.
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
                origin_group[index : index + batch_size]
                for origin_group in partition_durable_work_by_origin(batch)
                for index in range(0, len(origin_group), batch_size)
            ]
            shard_results: dict[int, list[dict[str, str]]] = {}
            shard_errors: dict[int, Exception] = {}
            with ThreadPoolExecutor(
                max_workers=min(concurrency, len(shards)),
                thread_name_prefix="design-history-triage",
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
                "llm_concurrency": min(concurrency, len(shards)),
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
        reason = design_llm_defer_reason(error)
        retry_times: list[str] = []
        for claimed in batch:
            try:
                retry_at = history_triage_retry_at(
                    int(claimed.get("triage_attempts", 1) or 1), reason=reason,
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
        """Resume only already-durable work whose retry time is due.

        This entry point deliberately does not adopt/reconcile conversation
        sources, discover history, capture an event marker, prune candidates,
        or synthesize a ContextEvent.  It is safe for the shared maintenance
        scheduler to call independently of Route event admission throttles.
        """

        outer_guard = execution_guard or (lambda **_kwargs: None)
        policy_baseline = to_plain(policies)

        def guard(*, origin_window_id_hash: str = "") -> None:
            if origin_window_id_hash:
                outer_guard(origin_window_id_hash=origin_window_id_hash)
            else:
                outer_guard()
            current_workspace = self.state.find_workspace(
                workspace_id=workspace.workspace_id
            )
            if current_workspace is None or not current_workspace.enabled:
                raise LeaseLostError("workspace_disabled_during_due_drain")
            if to_plain(self.state.get_policies()) != policy_baseline:
                raise LeaseLostError("route_policy_changed_during_due_drain")

        guard()
        if not policies.route_enabled:
            return {
                "status": "forbidden",
                "route_scope": self.route_scope,
                "reason": "route_disabled",
                "due_count": 0,
                "processed_count": 0,
                "deferred_count": 0,
                "failed_count": 0,
                "runnable_backlog": False,
            }
        if not policies.workspace_index_enabled:
            return {
                "status": "forbidden",
                "route_scope": self.route_scope,
                "reason": "workspace_index_disabled",
                "due_count": 0,
                "processed_count": 0,
                "deferred_count": 0,
                "failed_count": 0,
                "runnable_backlog": False,
            }

        triage_due = self.conversation_runtime.due_history_triage_work(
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
        artifact_due = (
            self.artifact_indexer.inbox.runnable_count(
                workspace.workspace_id
            )
            if policies.artifact_index_enabled
            else 0
        )
        initial_projection_due = int(
            projection_due.get("due_count", 0) or 0
        )
        initial_triage_due = int(triage_due.get("due_count", 0) or 0)
        due_count = initial_triage_due + initial_projection_due + artifact_due
        if due_count == 0:
            return {
                "status": "idle",
                "route_scope": self.route_scope,
                "due_count": 0,
                "processed_count": 0,
                "deferred_count": 0,
                "failed_count": 0,
                "due": {
                    "history_triage": triage_due,
                    "projections": projection_due,
                    "artifact_tasks": artifact_due,
                },
                "discovery_ran": False,
                "event_marker_written": False,
                "runnable_backlog": False,
            }

        processed: list[dict[str, Any]] = []
        deferred: list[dict[str, Any]] = []
        continuations: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        released: list[dict[str, Any]] = []
        triage_processed: list[dict[str, Any]] = []
        triage_deferred: list[dict[str, Any]] = []
        triage_continued: list[dict[str, Any]] = []
        artifact_result: dict[str, Any] = {
            "status": "not_run",
            "processed": [],
        }
        triage_result: dict[str, Any] = {
            "status": "not_run",
            "processed": [],
        }
        # A due projection has already paid the discovery cost and can produce
        # a usable Design Note.  It therefore owns this pass.  When no
        # projection is ready, independent history screening and artifact
        # classification may overlap behind the endpoint-wide provider gate.
        if initial_projection_due <= 0 and initial_triage_due and artifact_due:
            with ThreadPoolExecutor(
                max_workers=2,
                thread_name_prefix="design-durable-stage",
            ) as executor:
                triage_context = copy_context()
                artifact_context = copy_context()
                triage_future = executor.submit(
                    triage_context.run,
                    self._drain_history_triage_batch,
                    identity,
                    workspace,
                    execution_guard=guard,
                    origin_window_id_hash=origin_window_id_hash,
                    excluded_origin_window_id_hashes=(
                        excluded_origin_window_id_hashes
                    ),
                )
                artifact_future = executor.submit(
                    artifact_context.run,
                    self._process_artifacts,
                    identity,
                    workspace,
                    policies,
                    execution_guard=guard,
                )
                triage_result = triage_future.result()
                artifact_result = artifact_future.result()
            guard()
        elif initial_projection_due <= 0 and initial_triage_due:
            guard()
            triage_result = self._drain_history_triage_batch(
                identity,
                workspace,
                execution_guard=guard,
                origin_window_id_hash=origin_window_id_hash,
                excluded_origin_window_id_hashes=(
                    excluded_origin_window_id_hashes
                ),
            )
        elif initial_projection_due <= 0 and artifact_due:
            guard()
            artifact_result = self._process_artifacts(
                identity,
                workspace,
                policies,
                execution_guard=guard,
            )
            guard()

        if triage_result.get("status") != "not_run":
            triage_processed.extend(triage_result.get("processed", []))
            if triage_result.get("status") == "continued":
                triage_continued.append(
                    {
                        "reason": str(
                            triage_result.get("reason", "")
                            or "history_triage_start_window_continuation"
                        )
                    }
                )
            if triage_result.get("status") in {"retryable", "partial"}:
                for shard in triage_result.get("deferred_shards") or [triage_result]:
                    triage_deferred.append({
                        "reason": history_triage_failure_code(str(shard.get("reason", ""))),
                        "retry_at": shard.get("retry_at", ""),
                    })
            projection_due = self.conversation_runtime.due_projection_work(
                route_scope=self.route_scope,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                origin_window_id_hash=origin_window_id_hash,
                excluded_origin_window_id_hashes=(
                    excluded_origin_window_id_hashes
                ),
            )
            initial_projection_due = int(
                projection_due.get("due_count", 0) or 0
            )
        remaining = min(self.task_batch_size, initial_projection_due)
        cli = isinstance(self.llm, DesignThinkingLLM) and self.llm.uses_cli()
        projection_start_deferred_reason = ""
        while remaining > 0:
            guard()
            try:
                assert_llm_start_window(
                    design_llm_timeout_seconds(cli=cli) + 5.0
                )
            except LLMStartWindowInsufficient:
                projection_start_deferred_reason = (
                    "insufficient_projection_llm_start_window"
                )
                break
            batch = self.conversation_runtime.claim_projection_batch(
                route_scope=self.route_scope,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                limit=min(2 if cli else DESIGN_ADMISSION_CONCURRENCY, remaining),
                origin_window_id_hash=origin_window_id_hash,
                excluded_origin_window_id_hashes=(
                    excluded_origin_window_id_hashes
                ),
            )
            if not batch:
                break
            batch_result = self._process_claimed_projection_batch(
                batch,
                identity=identity,
                workspace=workspace,
                policies=policies,
                execution_guard=guard,
            )
            processed.extend(batch_result["processed"])
            deferred.extend(batch_result["deferred"])
            continuations.extend(batch_result["continuations"])
            failed.extend(batch_result["failed"])
            released.extend(batch_result.get("released", []))
            remaining -= len(batch)
            if batch_result["continuations"]:
                projection_start_deferred_reason = (
                    "insufficient_projection_llm_start_window"
                )
            if batch_result["stop_refill"]:
                break

        artifact_items = list(artifact_result.get("processed", []))
        artifact_processed = [
            item for item in artifact_items if item.get("status") == "ok"
        ]
        artifact_deferred = [
            item
            for item in artifact_items
            if item.get("status") == "retryable"
        ]
        artifact_continued = [
            item
            for item in artifact_items
            if item.get("status") == "continued"
        ]
        artifact_failed = [
            item
            for item in artifact_items
            if item.get("status")
            not in {"ok", "retryable", "continued"}
        ]
        processed_count = (
            len(triage_processed) + len(processed) + len(artifact_processed)
        )
        deferred_count = (
            len(triage_deferred) + len(deferred) + len(artifact_deferred)
        )
        failed_count = len(failed) + len(artifact_failed)
        triage_after = self.conversation_runtime.due_history_triage_work(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        projections_after = self.conversation_runtime.due_projection_work(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            origin_window_id_hash=origin_window_id_hash,
            excluded_origin_window_id_hashes=(
                excluded_origin_window_id_hashes
            ),
        )
        artifact_runnable_after = (
            self.artifact_indexer.inbox.runnable_count(workspace.workspace_id)
            if policies.artifact_index_enabled
            else 0
        )
        runnable_backlog = bool(
            int(triage_after.get("due_count", 0) or 0)
            or int(projections_after.get("due_count", 0) or 0)
            or artifact_runnable_after
            or continuations
            or triage_continued
        )
        return {
            "status": "ok" if failed_count == 0 else "partial",
            "route_scope": self.route_scope,
            "due_count": due_count,
            "processed_count": processed_count,
            "deferred_count": deferred_count,
            "failed_count": failed_count,
            "due": {
                "history_triage": triage_due,
                "projections": projection_due,
                "artifact_tasks": artifact_due,
            },
            "processed": {
                "history_triage": triage_processed,
                "projections": processed,
                "artifact_tasks": artifact_processed,
            },
            "deferred": {
                "history_triage": triage_deferred,
                "projections": deferred,
                "artifact_tasks": artifact_deferred,
            },
            "continuations": {
                "history_triage": triage_continued,
                "projections": continuations,
                "artifact_tasks": artifact_continued,
            },
            "failed": {
                "projections": failed,
                "artifact_tasks": artifact_failed,
            },
            "released": {
                "history_triage": list(
                    triage_result.get("released", [])
                ),
                "projections": released,
            },
            "pending_projections": self.conversation_runtime.pending_count(
                self.route_scope,
                identity.user_id,
                workspace.workspace_id,
            ),
            "artifact_pending_tasks": int(
                artifact_result.get("pending_count", 0) or 0
            ),
            "runnable_backlog": runnable_backlog,
            "remaining_due": {
                "history_triage": triage_after,
                "projections": projections_after,
                "artifact_tasks": artifact_runnable_after,
            },
            "projection_start_deferred_reason": (
                projection_start_deferred_reason
            ),
            "discovery_ran": False,
            "event_marker_written": False,
        }

    def _release_origin_projection_batch(
        self,
        batch: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Return only still-owned claims after expected window preemption."""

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
            # A unit earlier in the same origin group may already have
            # committed.  Retry release per unit so its siblings do not wait
            # for lease expiry; terminal/already-reclaimed units are safe.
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
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        execution_guard: Callable[..., None],
    ) -> dict[str, Any]:
        aggregate: dict[str, Any] = {
            "processed": [],
            "deferred": [],
            "continuations": [],
            "failed": [],
            "released": [],
            "note_maintenance_waves": 0,
            "note_maintenance_max_concurrency": 0,
            "stop_refill": False,
        }
        for origin_batch in partition_durable_work_by_origin(batch):
            origin_guard = bind_origin_window_guard(
                execution_guard,
                origin_batch[0],
            )
            try:
                result = self._process_origin_projection_batch(
                    origin_batch,
                    identity=identity,
                    workspace=workspace,
                    policies=policies,
                    execution_guard=origin_guard,
                )
            except LeaseLostError:
                # Preserve ordinary workspace/policy failure semantics.  If
                # the detached authority is still valid, the precise source
                # window alone resumed and this is expected preemption.
                execution_guard()
                aggregate["released"].extend(
                    self._release_origin_projection_batch(origin_batch)
                )
                aggregate["stop_refill"] = True
                continue
            for key in ("processed", "deferred", "continuations", "failed"):
                aggregate[key].extend(result[key])
            aggregate["note_maintenance_waves"] += int(
                result.get("note_maintenance_waves", 0) or 0
            )
            aggregate["note_maintenance_max_concurrency"] = max(
                int(aggregate["note_maintenance_max_concurrency"]),
                int(result.get("note_maintenance_max_concurrency", 0) or 0),
            )
            aggregate["stop_refill"] = bool(
                aggregate["stop_refill"] or result.get("stop_refill")
            )
        return aggregate

    def _process_origin_projection_batch(
        self,
        batch: list[dict[str, Any]],
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        """Prepare Admission concurrently, then serialize Note effects safely."""

        processed: list[dict[str, Any]] = []
        deferred: list[dict[str, Any]] = []
        continuations: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        preparation_errors: dict[str, Exception] = {}
        object_keys_by_processing_unit: dict[str, set[str]] = {}
        with self.conversation_runtime.projection_batch_lease(
            batch,
            execution_guard=execution_guard,
        ) as projection_guard, ExitStack() as semantic_stack:
            with ThreadPoolExecutor(
                max_workers=min(DESIGN_ADMISSION_CONCURRENCY, len(batch)),
                thread_name_prefix="design-admission",
            ) as executor:
                future_by_id = {}
                for projection in batch:
                    context = copy_context()
                    future = executor.submit(
                        context.run,
                        self._prepare_admission_stage,
                        projection,
                        identity=identity,
                        workspace=workspace,
                        execution_guard=projection_guard,
                    )
                    future_by_id[future] = str(
                        projection.get("processing_unit_id", "")
                    )
                for future in as_completed(future_by_id):
                    processing_unit_id = future_by_id[future]
                    try:
                        result = future.result()
                        object_keys_by_processing_unit[
                            processing_unit_id
                        ] = {
                            str(item)
                            for item in result.get("object_keys", [])
                            if str(item)
                        }
                    except Exception as exc:
                        preparation_errors[processing_unit_id] = exc

            def handle_error(
                projection: dict[str, Any],
                error: Exception,
                *,
                continuation_reason: str,
            ) -> None:
                if isinstance(error, LeaseLostError):
                    raise error
                if isinstance(error, LLMStartWindowInsufficient):
                    continuations.append(
                        self._continue_projection(
                            projection,
                            reason=continuation_reason,
                        )
                    )
                    return
                processing_unit_id = str(
                    projection.get("processing_unit_id", "")
                )
                reason = design_llm_defer_reason(error)
                retry_at = (
                    datetime.now(timezone.utc) + timedelta(minutes=15)
                ).astimezone().isoformat(timespec="seconds")
                try:
                    self.conversation_runtime.defer_processing_unit(
                        route_scope=self.route_scope,
                        processing_unit_id=processing_unit_id,
                        lease_token=str(projection.get("lease_token", "")),
                        reason=reason,
                        retry_at=retry_at,
                    )
                    deferred.append(
                        {
                            "processing_unit_id": processing_unit_id,
                            "reason": reason,
                        }
                    )
                except Exception as defer_exc:
                    failed.append(
                        {
                            "processing_unit_id": processing_unit_id,
                            "reason": (
                                f"{reason};defer_failed:"
                                f"{type(defer_exc).__name__}:{defer_exc}"
                            ),
                        }
                    )

            ready: list[dict[str, Any]] = []
            for projection in batch:
                projection_guard()
                processing_unit_id = str(
                    projection.get("processing_unit_id", "")
                )
                error = preparation_errors.get(processing_unit_id)
                if error is not None:
                    handle_error(
                        projection,
                        error,
                        continuation_reason=(
                            "admission_llm_start_window_insufficient"
                        ),
                    )
                    continue
                ready.append(projection)

            waves = disjoint_design_projection_waves(
                ready,
                object_keys_by_processing_unit,
                concurrency=DESIGN_NOTE_CONCURRENCY,
            )
            if not ready:
                return {
                    "processed": processed,
                    "deferred": deferred,
                    "continuations": continuations,
                    "failed": failed,
                    "note_maintenance_waves": 0,
                    "note_maintenance_max_concurrency": 0,
                    "stop_refill": bool(
                        deferred or continuations or failed
                    ),
                }
            semantic_keys = sorted(
                {
                    key
                    for projection in ready
                    for key in object_keys_by_processing_unit.get(
                        str(projection.get("processing_unit_id", "")),
                        set(),
                    )
                }
            )
            if not semantic_keys:
                semantic_keys = [
                    f"processing:{projection.get('processing_unit_id', '')}"
                    for projection in ready
                ]
            try:
                semantic_guard = semantic_stack.enter_context(
                    self.semantic_leases.lease(
                        route_scope=self.route_scope,
                        owner_user_id=identity.user_id,
                        semantic_keys=semantic_keys,
                        lease_owner=stable_id(
                            "design_object_worker",
                            ":".join(
                                sorted(
                                    str(item.get("processing_unit_id", ""))
                                    for item in ready
                                )
                            ),
                        ),
                        execution_guard=projection_guard,
                    )
                )
            except RouteSemanticLeaseBusy:
                for projection in ready:
                    continuations.append(
                        self._continue_projection(
                            projection,
                            reason="design_object_convergence_busy",
                        )
                    )
                return {
                    "processed": processed,
                    "deferred": deferred,
                    "continuations": continuations,
                    "failed": failed,
                    "note_maintenance_waves": len(waves),
                    "note_maintenance_max_concurrency": 0,
                    "stop_refill": True,
                }
            for wave in waves:
                detection_by_processing_unit: dict[str, dict[str, Any]] = {}
                detection_errors: dict[str, Exception] = {}
                with ThreadPoolExecutor(
                    max_workers=min(DESIGN_NOTE_CONCURRENCY, len(wave)),
                    thread_name_prefix="design-note-maintenance",
                ) as executor:
                    future_by_id = {}
                    for projection in wave:
                        context = copy_context()
                        future = executor.submit(
                            context.run,
                            self._prepare_detection,
                            projection,
                            identity=identity,
                            workspace=workspace,
                            execution_guard=semantic_guard,
                        )
                        future_by_id[future] = str(
                            projection.get("processing_unit_id", "")
                        )
                    for future in as_completed(future_by_id):
                        processing_unit_id = future_by_id[future]
                        try:
                            detection_by_processing_unit[
                                processing_unit_id
                            ] = future.result()
                        except Exception as exc:
                            detection_errors[processing_unit_id] = exc

                # Provider calls above are parallel only for disjoint object
                # identities. Effects and cursor commits remain serialized.
                for projection in wave:
                    semantic_guard()
                    processing_unit_id = str(
                        projection.get("processing_unit_id", "")
                    )
                    error = detection_errors.get(processing_unit_id)
                    if error is not None:
                        handle_error(
                            projection,
                            error,
                            continuation_reason=(
                                "note_llm_start_window_insufficient"
                            ),
                        )
                        continue
                    try:
                        processed.append(
                            self._apply_prepared_detection(
                                detection_by_processing_unit[
                                    processing_unit_id
                                ],
                                identity=identity,
                                workspace=workspace,
                                policies=policies,
                                execution_guard=semantic_guard,
                            )
                        )
                    except Exception as exc:
                        handle_error(
                            projection,
                            exc,
                            continuation_reason=(
                                "note_effect_start_window_insufficient"
                            ),
                        )
        return {
            "processed": processed,
            "deferred": deferred,
            "continuations": continuations,
            "failed": failed,
            "note_maintenance_waves": len(waves),
            "note_maintenance_max_concurrency": max(
                (len(wave) for wave in waves),
                default=0,
            ),
            "stop_refill": bool(deferred or continuations or failed),
        }

    def _continue_projection(
        self,
        projection: Mapping[str, Any],
        *,
        reason: str,
    ) -> dict[str, Any]:
        """Release normal bounded work without turning it into a failure."""

        retry_at = (
            datetime.now(timezone.utc) + timedelta(seconds=1)
        ).astimezone().isoformat(timespec="seconds")
        processing_unit_id = str(projection.get("processing_unit_id", ""))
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
        }

    def _process_artifacts(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        result = self.artifact_indexer.process_pending(
            identity,
            workspace,
            policies,
            execution_guard=execution_guard,
        )
        guard = execution_guard or (lambda: None)
        scope_candidates = self._governed_scope_candidates(
            identity,
            workspace,
        )
        applier = DesignEffectApplier(
            self.state,
            self.generated_assets,
            self.generated_proposals,
            scope_candidates,
            self.scope_directory,
        )
        rebindings: list[dict[str, Any]] = []
        for item in result.get("processed", []):
            guard()
            classification = item.get("classification", {})
            if not isinstance(classification, Mapping):
                continue
            evolution_resource_id = str(
                classification.get(
                    "matched_evolution_resource_id", ""
                )
            )
            local_artifact_id = str(
                item.get("local_artifact_id", "")
            )
            if (
                item.get("status") != "ok"
                or classification.get("artifact_disposition")
                != "standalone_resource"
                or not evolution_resource_id
                or not local_artifact_id
            ):
                continue
            rebound = applier.rebind_note_to_artifact(
                evolution_resource_id=evolution_resource_id,
                local_artifact_id=local_artifact_id,
                identity=identity,
                workspace=workspace,
                policies=policies,
                execution_guard=guard,
            )
            rebindings.append(rebound)
            item["evolution_identity_rebind"] = rebound
        result["evolution_identity_rebindings"] = rebindings
        result["generated_proposal_ids"] = sorted(
            {
                str(item.get("proposal_id", ""))
                for item in rebindings
                if item.get("proposal_id")
            }
        )
        return result

    def process_projection(
        self,
        projection: dict[str, Any],
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        guard = execution_guard or (lambda: None)
        prepared = self._prepare_detection(
            projection,
            identity=identity,
            workspace=workspace,
            execution_guard=guard,
        )
        return self._apply_prepared_detection(
            prepared,
            identity=identity,
            workspace=workspace,
            policies=policies,
            execution_guard=guard,
        )

    def _prepare_detection(
        self,
        projection: dict[str, Any],
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        """Run semantic Note maintenance without applying any Route effects."""

        guard = execution_guard
        guard()
        self._validate_projection(projection, identity, workspace)
        materials, scope_candidates = self._projection_materials(
            projection,
            identity=identity,
            workspace=workspace,
            execution_guard=guard,
        )
        guard()
        processing_unit_id = str(projection["processing_unit_id"])
        stage = self.conversation_runtime.load_processing_stage(
            route_scope=self.route_scope,
            processing_unit_id=processing_unit_id,
            lease_token=str(projection["lease_token"]),
        )
        stage_reused = bool(stage.get("stage_name"))
        if stage_reused:
            if stage.get("stage_name") != DESIGN_ADMISSION_STAGE_NAME:
                raise DesignThinkingLLMError("design_projection_stage_invalid")
            admission = design_admission_from_stage(
                dict(stage.get("stage_payload", {}))
            )
        else:
            admission = self.llm.admit(materials)
            guard()
            self.conversation_runtime.save_processing_stage(
                route_scope=self.route_scope,
                processing_unit_id=processing_unit_id,
                lease_token=str(projection["lease_token"]),
                stage_name=DESIGN_ADMISSION_STAGE_NAME,
                stage_payload=to_plain(admission),
                execution_guard=guard,
            )
        admission = self._refresh_admission_matches(admission, materials)
        guard()
        detection = self.llm.maintain(materials, admission)
        guard()
        return {
            "projection": projection,
            "materials": materials,
            "scope_candidates": scope_candidates,
            "detection": detection,
            "stage_reused": stage_reused,
        }

    def _apply_prepared_detection(
        self,
        prepared: Mapping[str, Any],
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        """Serialize local effects and the durable cursor commit."""

        guard = execution_guard
        projection = dict(prepared["projection"])
        materials = prepared["materials"]
        scope_candidates = list(prepared["scope_candidates"])
        detection = prepared["detection"]
        stage_reused = bool(prepared["stage_reused"])
        processing_unit_id = str(projection["processing_unit_id"])
        guard()
        plans = DesignRouteRule().plan(detection, materials, identity, workspace)
        guard()
        effects = DesignEvolutionAbility().effects(plans, detection, materials, identity, workspace, policies)
        guard()
        applied = DesignEffectApplier(
            self.state,
            self.generated_assets,
            self.generated_proposals,
            scope_candidates,
            self.scope_directory,
        ).apply(
            effects,
            identity,
            workspace,
            policies,
            execution_guard=guard,
        )
        guard()
        receipt = {
            "store": "design_thinking",
            "effect": "projection_governed",
            "processing_unit_id": processing_unit_id,
            "projection_digest": str(projection["projection_digest"]),
            "resource_ids": applied["resource_ids"],
            "unbound_candidate_ids": applied["unbound_candidate_ids"],
            "generated_proposal_ids": applied["generated_proposal_ids"],
            "effect_counts": applied["effect_counts"],
            "unchanged_object_keys": sorted(detection.unchanged_object_keys),
        }
        guard()
        self.conversation_runtime.commit_processing_unit(
            route_scope=self.route_scope,
            processing_unit_id=processing_unit_id,
            lease_token=str(projection["lease_token"]),
            target_receipts=[receipt],
            execution_guard=guard,
        )
        return {
            "status": "ok",
            "processing_unit_id": processing_unit_id,
            "resource_ids": applied["resource_ids"],
            "unbound_candidate_ids": applied["unbound_candidate_ids"],
            "generated_proposal_ids": applied["generated_proposal_ids"],
            "design_activity": detection.is_design_activity,
            "admission_stage_reused": stage_reused,
            "plans": [item.action for item in plans],
            "effects": applied["effect_counts"],
            "receipt": receipt,
        }

    def _prepare_admission_stage(
        self,
        projection: dict[str, Any],
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        """Run only Admission and durably checkpoint it for later maintenance."""

        execution_guard()
        self._validate_projection(projection, identity, workspace)
        processing_unit_id = str(projection["processing_unit_id"])
        stage = self.conversation_runtime.load_processing_stage(
            route_scope=self.route_scope,
            processing_unit_id=processing_unit_id,
            lease_token=str(projection["lease_token"]),
        )
        if stage.get("stage_name"):
            if stage.get("stage_name") != DESIGN_ADMISSION_STAGE_NAME:
                raise DesignThinkingLLMError("design_projection_stage_invalid")
            admission = design_admission_from_stage(
                dict(stage.get("stage_payload", {}))
            )
            return {
                "status": "already_prepared",
                "processing_unit_id": processing_unit_id,
                "object_keys": formal_admission_object_keys(admission),
            }
        materials, _scope_candidates = self._projection_materials(
            projection,
            identity=identity,
            workspace=workspace,
            execution_guard=execution_guard,
        )
        admission = self.llm.admit(materials)
        execution_guard()
        saved = self.conversation_runtime.save_processing_stage(
            route_scope=self.route_scope,
            processing_unit_id=processing_unit_id,
            lease_token=str(projection["lease_token"]),
            stage_name=DESIGN_ADMISSION_STAGE_NAME,
            stage_payload=to_plain(admission),
            execution_guard=execution_guard,
        )
        return {
            "status": "prepared",
            "processing_unit_id": processing_unit_id,
            "stage": saved,
            "object_keys": formal_admission_object_keys(admission),
        }

    def _projection_materials(
        self,
        projection: dict[str, Any],
        *,
        identity: Identity,
        workspace: WorkspaceRecord,
        execution_guard: Callable[[], None],
    ) -> tuple[DesignMaterialBundle, list[dict[str, Any]]]:
        chunk = projection_as_chunk(projection, workspace.workspace_id)
        scope_candidates = self._governed_scope_candidates(identity, workspace)
        collector = DesignSourceCollector(
            self.state,
            self.generated_assets,
            scope_candidates,
        )
        source_material = collector.collect(workspace, chunk, identity)
        execution_guard()
        return (
            DesignMaterialBuilder().build(workspace, chunk, source_material),
            scope_candidates,
        )

    @staticmethod
    def _refresh_admission_matches(
        admission: DesignAdmission,
        materials: DesignMaterialBundle,
    ) -> DesignAdmission:
        """Bind a parallel Admission to a Note created earlier in this batch."""

        notes_by_key: dict[str, list[dict[str, Any]]] = {}
        for note in materials.existing_notes:
            notes_by_key.setdefault(str(note.get("object_key", "")), []).append(
                note
            )
        objects: list[DesignObjectCandidate] = []
        for item in admission.objects:
            if item.binding_status != "bound" or item.matched_resource_id:
                objects.append(item)
                continue
            exact_matches = [
                note
                for note in notes_by_key.get(item.object_key, [])
                if design_note_identity_partition_matches(item, note)
                and note.get("resource_id")
            ]
            semantic_matches = [
                note
                for note in materials.existing_notes
                if note.get("resource_id")
                and design_note_identity_partition_matches(item, note)
                and design_note_semantically_matches(item, note)
            ]
            matches = exact_matches or semantic_matches
            if len(matches) != 1:
                objects.append(item)
                continue
            matched = matches[0]
            resource_id = str(matched["resource_id"])
            objects.append(
                replace(
                    item,
                    object_key=str(matched.get("object_key", item.object_key)),
                    canonical_name=str(
                        matched.get("canonical_name", item.canonical_name)
                    ),
                    aliases=dedupe_strings(
                        [
                            *[str(value) for value in matched.get("aliases", [])],
                            *item.aliases,
                        ],
                        20,
                    ),
                    object_level=str(
                        matched.get("object_level", item.object_level)
                    ),
                    standalone_value=str(
                        matched.get(
                            "standalone_value", item.standalone_value
                        )
                    ),
                    parent_object_key=str(
                        matched.get(
                            "parent_object_key", item.parent_object_key
                        )
                    ),
                    matched_resource_id=resource_id,
                    scope_relation="existing_scope",
                    binding_basis=["existing_note"],
                    binding_evidence_refs=[f"existing_note:{resource_id}"],
                )
            )
        return replace(admission, objects=objects)

    def _validate_projection(
        self,
        projection: dict[str, Any],
        identity: Identity,
        workspace: WorkspaceRecord,
    ) -> None:
        self.conversation_runtime.validate_claimed_projection(
            projection,
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            endpoint_id=identity.local_device_id,
            projection_version=DESIGN_OWNER_DIALOGUE_PROFILE.profile_id,
        )
        if projection.get("speaker_role") != "conversation":
            raise ValueError("design_projection_speaker_role_invalid")
        if projection.get("attribution_status") != "verified_local_source":
            raise ValueError("design_projection_attribution_invalid")
        projected_messages = projection.get("projected_messages")
        if not isinstance(projected_messages, list) or not projected_messages:
            raise ValueError("design_projection_messages_required")

    def _governed_scope_candidates(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
    ) -> list[dict[str, Any]]:
        principal = AuthenticatedPrincipal.from_identity(identity)
        records: dict[str, dict[str, Any]] = {}
        try:
            project = self.scope_directory.resolve_workspace_project_scope(
                principal,
                workspace.workspace_id,
            )
            records[project.scope_ref] = to_plain(project)
        except (GovernanceAuthorizationError, GovernanceConflictError):
            pass
        owner = self.scope_directory.resolve_owner_private_scope(principal)
        records[owner.scope_ref] = to_plain(owner)
        page = self.scope_directory.collect_authorized_governed_scopes(
            principal,
            "propose",
        )
        for raw in page.get("items", []):
            if raw.get("scope_type") in {
                "project",
                "owner_private_professional",
            }:
                records[str(raw["scope_ref"])] = dict(raw)
        result: list[dict[str, Any]] = []
        current_workspace_ref = f"workspace:{workspace.workspace_id}"
        for raw in records.values():
            identity_refs = [str(item) for item in raw.get("identity_fact_refs", [])]
            current_workspace = current_workspace_ref in identity_refs
            result.append(
                {
                    "scope_type": str(raw.get("scope_type", "")),
                    "scope_id": str(raw.get("subject_id", "")),
                    "scope_ref": str(raw.get("scope_ref", "")),
                    "display_name": str(raw.get("subject_id", "")),
                    "aliases": [],
                    "source_workspace_id": workspace.workspace_id if current_workspace else "",
                    "source_workspace_ids": [
                        item.removeprefix("workspace:")
                        for item in identity_refs
                        if item.startswith("workspace:")
                    ],
                    "binding_evidence_refs": [],
                    "acl_version": int(raw.get("acl_version", 0) or 0),
                    "lifecycle_epoch": int(raw.get("lifecycle_epoch", 0) or 0),
                    "lifecycle_status": str(raw.get("lifecycle_status", "")),
                    "current_workspace": current_workspace,
                    "owner_private": raw.get("scope_type") == "owner_private_professional",
                }
            )
        result.sort(
            key=lambda item: (
                not bool(item["current_workspace"]),
                bool(item["owner_private"]),
                item["scope_ref"],
            )
        )
        return result

    def _prune_candidates(
        self,
        retention_days: int,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        days = max(1, int(retention_days))
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        removed = 0
        for name in ("candidates.json", "unbound-candidates.json"):
            guard()
            path = self.state.paths.runtime_design_thinking / name
            with self.state.store.lock():
                fence.force()
                data = self.state.store.read_json(path, {"candidates": {}})
                before = dict(data.get("candidates", {}))
                kept: dict[str, Any] = {}
                for key, item in before.items():
                    guard()
                    stamp = str(
                        item.get("last_seen_at")
                        or item.get("updated_at")
                        or item.get("first_seen_at")
                        or ""
                    )
                    try:
                        observed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                        if observed.tzinfo is None:
                            observed = observed.replace(tzinfo=timezone.utc)
                    except ValueError:
                        kept[key] = item
                        continue
                    if observed >= cutoff:
                        kept[key] = item
                removed += len(before) - len(kept)
                if len(kept) != len(before):
                    fence.force()
                    self.state.store.write_json(path, {"updated_at": now_iso(), "candidates": kept})
                    fence.force()
            if len(kept) != len(before):
                fence.force()
        fence.force()
        return {"status": "ok", "retention_days": days, "removed": removed}

    def _skipped(self, event: ContextEvent, reason: str, status: str = "skipped") -> dict[str, Any]:
        return {
            "status": status,
            "route_scope": self.route_scope,
            "source_event": event.action,
            "reason": reason,
            "runtime_summary": {"reason": reason},
        }

    def _reconcile_generated_proposals(
        self,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        applied_bindings = 0
        pending = self.generated_proposals.list_pending()
        pending_local_resource_ids = {
            proposal.local_resource_id for proposal in pending
        }
        fence.force()
        resources = self.state.list_resources()
        fence.force()
        for resource in resources:
            guard()
            metadata = resource.source.metadata
            if (
                resource.resource_type != "design_evolution"
                or metadata.get("manifest_kind") != "generated_route_asset"
                or metadata.get("identity_kind") != "local_generated_asset"
                or (
                    resource.workspace_id != workspace.workspace_id
                    and workspace.workspace_id not in metadata.get("source_workspace_ids", [])
                )
            ):
                continue
            binding = self.generated_assets.get_canonical_binding(self.route_scope, resource.resource_id)
            guard()
            proposal_state = (
                "queued"
                if resource.resource_id in pending_local_resource_ids
                else design_terminal_proposal_state(binding.binding_status)
            )
            expected = {
                "proposal_state": proposal_state,
                "canonical_binding_status": binding.binding_status,
                "canonical_resource_id": binding.canonical_resource_id,
                "accepted_canonical_revision": binding.accepted_canonical_revision,
                "accepted_canonical_content_hash": binding.accepted_canonical_content_hash,
                "generated_receipt_cursor": binding.receipt_cursor,
            }
            if any(metadata.get(key) != value for key, value in expected.items()):
                metadata.update(expected)
                resource.updated_at = now_iso()
                fence.force()
                self.state.upsert_resource(resource)
                fence.force()
                applied_bindings += 1
        fence.force()
        return {
            "status": "ok",
            "pending_proposal_count": len(pending),
            "applied_binding_count": applied_bindings,
        }


def design_terminal_proposal_state(binding_status: str) -> str:
    states = {
        "local_only": "local_only",
        "bound": "completed",
        "review_required": "review_required",
        "rejected": "rejected",
        "withdrawn": "withdrawn",
    }
    status = str(binding_status)
    if status not in states:
        raise ValueError("design_canonical_binding_status_invalid")
    return states[status]


class DesignSourceCollector:
    def __init__(
        self,
        state: LocalState,
        generated_assets: LocalGeneratedAssetRepository,
        scope_candidates: list[dict[str, Any]],
    ):
        self.state = state
        self.generated_assets = generated_assets
        self.scope_candidates = [dict(item) for item in scope_candidates]

    def collect(self, workspace: WorkspaceRecord, chunk, identity: Identity) -> dict[str, Any]:
        notes: list[dict[str, Any]] = []
        allowed_scope_refs = {
            str(item.get("scope_ref", ""))
            for item in self.scope_candidates
            if item.get("scope_ref")
        }
        for resource in self.state.list_resources():
            metadata = resource.source.metadata
            if (
                resource.resource_type != "design_evolution"
                or resource.owner_user_id != identity.user_id
                or metadata.get("binding_status") != "bound"
                or metadata.get("manifest_kind") != "generated_route_asset"
                or metadata.get("identity_kind") != "local_generated_asset"
                or metadata.get("governed_scope_ref") not in allowed_scope_refs
            ):
                continue
            revision = self.generated_assets.read_local_head(
                "design_thinking",
                resource.resource_id,
                "latest_local",
            )
            if revision is None:
                continue
            summary, evolution = split_design_content(revision.content)
            notes.append(
                {
                    "resource_id": resource.resource_id,
                    "subject": resource.title,
                    "summary": summary or resource.content_index.summary,
                    "evolution_text": evolution,
                    "revision": revision.revision,
                    "design_domain": str(metadata.get("design_domain", "")),
                    "object_kind": str(metadata.get("object_kind", "")),
                    "object_level": str(metadata.get("object_level", "")),
                    "standalone_value": str(metadata.get("standalone_value", "")),
                    "parent_object_key": str(metadata.get("parent_object_key", "")),
                    "object_key": str(metadata.get("design_object_key", "")),
                    "canonical_name": str(metadata.get("canonical_name", resource.title)),
                    "aliases": list(metadata.get("object_aliases", [])),
                    "governed_scope_type": str(metadata.get("governed_scope_type", "")),
                    "governed_scope_id": str(metadata.get("governed_scope_id", resource.workspace_id)),
                    "governed_scope_ref": str(metadata.get("governed_scope_ref", "")),
                    "scope_acl_version": int(metadata.get("scope_acl_version", 0) or 0),
                    "scope_lifecycle_epoch": int(metadata.get("scope_lifecycle_epoch", 0) or 0),
                    "scope_relation": str(metadata.get("scope_relation", "existing_scope")),
                    "binding_basis": list(metadata.get("binding_basis", ["existing_note"])),
                    "binding_status": "bound",
                    "source_workspace_ids": list(metadata.get("source_workspace_ids", [])),
                    "last_evidence_at": str(
                        metadata.get("last_evidence_at", "")
                    ),
                    "evidence_window_start": str(
                        metadata.get("evidence_window_start", "")
                    ),
                    "evidence_window_end": str(
                        metadata.get("evidence_window_end", "")
                    ),
                    "proposal_only": metadata.get("canonical_binding_status") != "bound",
                }
            )
        artifact_hints: list[dict[str, Any]] = []
        for resource in self.state.list_artifact_views(
            route_scope="design_thinking"
        ):
            if (
                resource.resource_type != "design_artifact"
                or resource.workspace_id != workspace.workspace_id
                or resource.status == "revoked"
                or resource.source.metadata.get("binding_status") != "bound"
            ):
                continue
            artifact_hints.append(
                {
                    "relative_path": resource.source.relative_path,
                    "resource_id": resource.resource_id,
                    "content_hash": resource.source.last_known_hash,
                    "design_domain": resource.source.metadata.get("design_domain", ""),
                    "object_kind": resource.source.metadata.get("object_kind", ""),
                    "object_level": resource.source.metadata.get("object_level", ""),
                    "standalone_value": resource.source.metadata.get("standalone_value", ""),
                    "parent_object_key": resource.source.metadata.get("parent_object_key", ""),
                    "design_object_key": resource.source.metadata.get("design_object_key", ""),
                    "canonical_name": resource.source.metadata.get("canonical_name", resource.title),
                    "object_aliases": resource.source.metadata.get("object_aliases", []),
                    "covered_object_keys": resource.source.metadata.get("covered_object_keys", []),
                    "module_terms": resource.source.metadata.get("module_terms", []),
                    "document_role": resource.source.metadata.get("document_role", "unknown"),
                    "lifecycle_state": resource.source.metadata.get("lifecycle_state", "unknown"),
                    "binding_status": "bound",
                    "governed_artifact": True,
                }
            )
        member_data = self.state.store.read_json(
            self.state.paths.runtime_design_thinking / "artifact-members.json",
            {
                "schema_version": DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION,
                "members": {},
            },
        )
        require_design_artifact_members_schema(member_data)
        for member in member_data.get("members", {}).values():
            if member.get("workspace_id") != workspace.workspace_id or member.get("status") != "active":
                continue
            artifact_hints.append(
                {
                    "relative_path": member.get("binding_display", ""),
                    "resource_id": dict(member.get("artifact_ref", {})).get("artifact_id", ""),
                    "content_hash": member.get("full_version_digest", ""),
                    "design_domain": member.get("design_domain", ""),
                    "object_kind": member.get("object_kind", ""),
                    "object_level": "child_detail",
                    "standalone_value": "insufficient",
                    "parent_object_key": member.get("parent_object_key", ""),
                    "design_object_key": member.get("design_object_key", ""),
                    "canonical_name": member.get("canonical_name", ""),
                    "module_terms": member.get("module_terms", []),
                    "document_role": member.get("document_role", "unknown"),
                    "lifecycle_state": member.get("lifecycle_state", "unknown"),
                    "binding_status": "bound",
                    "artifact_member": True,
                    "governed_artifact": True,
                }
            )
        artifact_hints = list({
            str(item.get("relative_path", "")): item
            for item in artifact_hints
            if item.get("relative_path")
        }.values())
        chunk_text = chunk.text.casefold()
        notes.sort(
            key=lambda item: (
                str(item.get("subject", "")).casefold() in chunk_text,
                workspace.workspace_id in item.get("source_workspace_ids", []),
                int(item.get("revision", 0)),
            ),
            reverse=True,
        )
        low_confidence_data = self.state.store.read_json(
            self.state.paths.runtime_design_thinking / "candidates.json",
            {"candidates": {}},
        )
        unbound_data = self.state.store.read_json(
            self.state.paths.runtime_design_thinking / "unbound-candidates.json",
            {"candidates": {}},
        )
        repo_fingerprint = repo_fingerprint_for_path(Path(workspace.root_path))
        scope_candidates = [dict(item) for item in self.scope_candidates]
        for candidate in scope_candidates:
            candidate["binding_evidence_refs"] = [
                f"artifact:{item['relative_path']}"
                for item in artifact_hints
                if item.get("governed_artifact")
            ][:50]
            candidate["workspace_identity_is_provenance_only"] = True
        return {
            "source_ref": {
                "source_type": "chat_window_delta",
                "source_id": chunk.source.source_id,
                "cursor_from": chunk.cursor_from,
                "cursor_to": chunk.cursor_to,
            },
            "existing_notes": notes,
            "artifact_hints": artifact_hints,
            "coverage": chunk.coverage,
            "pending_candidates": [
                *[
                    item
                    for item in unbound_data.get("candidates", {}).values()
                    if not item.get("owner_user_id") or item.get("owner_user_id") == identity.user_id
                ],
                *[
                    item
                    for item in low_confidence_data.get("candidates", {}).values()
                    if not item.get("owner_user_id") or item.get("owner_user_id") == identity.user_id
                ],
            ],
            "source_binding": {
                "source_workspace_id": workspace.workspace_id,
                "workspace_display_name": workspace.display_name,
                "source_id": chunk.source.source_id,
                "agent_name": chunk.source.agent_name,
                "source_binding_evidence": list(chunk.source.binding_evidence),
                "repo_fingerprint": repo_fingerprint,
                "does_not_imply_governed_scope": True,
            },
            "governed_scope_candidates": scope_candidates,
        }


class DesignMaterialBuilder:
    def build(self, workspace: WorkspaceRecord, chunk, collected: dict[str, Any]) -> DesignMaterialBundle:
        return DesignMaterialBundle(
            workspace_id=workspace.workspace_id,
            chunks=[chunk],
            existing_notes=collected["existing_notes"],
            artifact_hints=collected["artifact_hints"],
            coverage=collected["coverage"],
            pending_candidates=collected.get("pending_candidates", []),
            source_binding=collected.get("source_binding", {}),
            governed_scope_candidates=collected.get("governed_scope_candidates", []),
        )


class DesignActivityDetector:
    def __init__(self, llm: DesignThinkingLLM):
        self.llm = llm

    def detect(self, materials: DesignMaterialBundle) -> DesignDetection:
        return self.llm.analyze(materials)


class DesignRouteRule:
    def plan(
        self,
        detection: DesignDetection,
        materials: DesignMaterialBundle,
        identity: Identity,
        workspace: WorkspaceRecord,
    ) -> list[DesignPlan]:
        if not detection.admissions:
            return [DesignPlan(stable_id("plan", f"negative:{materials.chunks[0].content_hash}"), "write_negative_cache")]
        plans: list[DesignPlan] = []
        notes_by_object = {item.object_key: item for item in detection.notes}
        for admission in detection.admissions:
            if admission.object_key in detection.unchanged_object_keys:
                continue
            if admission.binding_status == "rejected":
                plans.append(
                    DesignPlan(
                        stable_id("plan", f"rejected:{admission.canonical_name}:{materials.chunks[0].content_hash}"),
                        "reject_non_persistent_candidate",
                        candidate=admission,
                    )
                )
                continue
            if admission.binding_status == "unbound":
                plans.append(
                    DesignPlan(
                        stable_unbound_candidate_id(identity.user_id, admission.design_domain, admission.object_key),
                        "retain_unbound_design_candidate",
                        candidate=admission,
                    )
                )
                continue
            if admission.confidence < 0.55:
                plans.append(
                    DesignPlan(
                        stable_id("plan", f"candidate:{admission.object_key}:{materials.chunks[0].content_hash}"),
                        "retain_low_confidence_candidate",
                        candidate=admission,
                    )
                )
                continue
            if admission.standalone_value != "high" or admission.object_level == "child_detail":
                plans.append(
                    DesignPlan(
                        stable_id("plan", f"child:{admission.object_key}:{materials.chunks[0].content_hash}"),
                        "reject_non_persistent_candidate",
                        candidate=admission,
                    )
                )
                continue
            candidate = notes_by_object.get(admission.object_key)
            if candidate is None:
                raise DesignThinkingLLMError("admitted_design_object_missing_note")
            if candidate.confidence < 0.55:
                plans.append(
                    DesignPlan(
                        stable_id("plan", f"candidate:{candidate.object_key}:{materials.chunks[0].content_hash}"),
                        "retain_low_confidence_candidate",
                        candidate=admission,
                    )
                )
                continue
            resource_id = (
                candidate.matched_resource_id
                or LocalGeneratedAssetRepository.allocate_local_resource_id()
            )
            plans.append(
                DesignPlan(
                    stable_id("plan", f"upsert:{resource_id}:{materials.chunks[0].content_hash}"),
                    "update_design_note" if candidate.matched_resource_id else "create_design_note",
                    candidate=candidate,
                    resource_id=resource_id,
                )
            )
        return plans


class DesignEvolutionAbility:
    def effects(
        self,
        plans: list[DesignPlan],
        detection: DesignDetection,
        materials: DesignMaterialBundle,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> list[DesignEffect]:
        effects: list[DesignEffect] = []
        for plan in plans:
            if plan.action == "write_negative_cache":
                effects.append(DesignEffect("WriteDesignNegativeCache", {"input_hash": materials.chunks[0].content_hash, "reason": detection.reason or "not_design_activity"}))
            elif plan.action == "reject_non_persistent_candidate" and isinstance(plan.candidate, DesignObjectCandidate):
                effects.append(
                    DesignEffect(
                        "WriteDesignNegativeCache",
                        {
                            "input_hash": materials.chunks[0].content_hash,
                            "reason": plan.candidate.rejection_reason or detection.reason or "non_persistent_design_object",
                            "object_key": plan.candidate.object_key,
                            "canonical_name": plan.candidate.canonical_name,
                            "admission_state": "rejected",
                        },
                    )
                )
            elif plan.action == "retain_unbound_design_candidate" and isinstance(plan.candidate, DesignObjectCandidate):
                effects.append(
                    DesignEffect(
                        "RetainUnboundDesignCandidate",
                        {
                            "candidate_id": plan.plan_id,
                            "owner_user_id": identity.user_id,
                            **to_plain(plan.candidate),
                            "input_hash": materials.chunks[0].content_hash,
                            "source_hashes": [chunk.content_hash for chunk in materials.chunks],
                            "source_refs": [chunk.source.source_id for chunk in materials.chunks],
                            "source_episode_refs": [
                                str(chunk.source.metadata.get("work_episode_ref", ""))
                                for chunk in materials.chunks
                                if chunk.source.metadata.get("work_episode_ref")
                            ],
                            "source_workspace_ids": [materials.workspace_id],
                        },
                    )
                )
            elif plan.action == "retain_low_confidence_candidate" and isinstance(plan.candidate, DesignObjectCandidate):
                effects.append(
                    DesignEffect(
                        "RetainDesignCandidate",
                        {
                            "candidate_id": plan.plan_id,
                            "owner_user_id": identity.user_id,
                            **to_plain(plan.candidate),
                            "input_hash": materials.chunks[0].content_hash,
                            "source_hashes": [
                                chunk.content_hash
                                for chunk in materials.chunks
                            ],
                            "source_refs": [
                                chunk.source.source_id
                                for chunk in materials.chunks
                            ],
                            "source_episode_refs": [
                                str(
                                    chunk.source.metadata.get(
                                        "work_episode_ref", ""
                                    )
                                )
                                for chunk in materials.chunks
                                if chunk.source.metadata.get(
                                    "work_episode_ref"
                                )
                            ],
                            "source_workspace_ids": [materials.workspace_id],
                        },
                    )
                )
            elif isinstance(plan.candidate, DesignNoteCandidate):
                effects.append(
                    DesignEffect(
                        "UpsertDesignEvolutionNote",
                        {
                            "resource_id": plan.resource_id,
                            "candidate": to_plain(plan.candidate),
                            "source_hashes": [chunk.content_hash for chunk in materials.chunks],
                            "source_refs": [chunk.source.source_id for chunk in materials.chunks],
                            "source_episode_refs": [
                                str(chunk.source.metadata.get("work_episode_ref", ""))
                                for chunk in materials.chunks
                                if chunk.source.metadata.get("work_episode_ref")
                            ],
                            "source_workspace_ids": [materials.workspace_id],
                            "coverage": materials.coverage,
                        },
                    )
                )
        return effects


class DesignEffectApplier:
    def __init__(
        self,
        state: LocalState,
        generated_assets: LocalGeneratedAssetRepository,
        generated_proposals: GeneratedProposalOutbox,
        scope_candidates: list[dict[str, Any]],
        scope_directory: GovernedScopeDirectory,
    ):
        self.state = state
        self.generated_assets = generated_assets
        self.generated_proposals = generated_proposals
        self.scope_candidates = [dict(item) for item in scope_candidates]
        self.scope_directory = scope_directory

    def apply(
        self,
        effects: list[DesignEffect],
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        guard = execution_guard or (lambda: None)
        resource_ids: list[str] = []
        proposal_ids: list[str] = []
        artifact_refs: list[str] = []
        unbound_candidate_ids: list[str] = []
        counts: dict[str, int] = {}
        for effect in effects:
            guard()
            counts[effect.effect_type] = counts.get(effect.effect_type, 0) + 1
            if effect.effect_type == "WriteDesignNegativeCache":
                self._negative_cache(effect.payload)
            elif effect.effect_type == "RetainDesignCandidate":
                self._retain_candidate(effect.payload)
            elif effect.effect_type == "RetainUnboundDesignCandidate":
                unbound_candidate_ids.append(self._retain_unbound_candidate(effect.payload))
            elif effect.effect_type == "UpsertDesignEvolutionNote":
                result = self._upsert_note(
                    effect.payload,
                    identity,
                    workspace,
                    policies,
                    execution_guard=guard,
                )
                if result.get("changed"):
                    resource_ids.append(result["resource_id"])
                    artifact_refs.extend(result.get("artifact_refs", []))
                    if result.get("proposal_id"):
                        proposal_ids.append(result["proposal_id"])
            guard()
        return {
            "resource_ids": sorted(set(resource_ids)),
            "generated_proposal_ids": sorted(set(proposal_ids)),
            "artifact_refs": sorted(set(artifact_refs)),
            "unbound_candidate_ids": sorted(set(unbound_candidate_ids)),
            "effect_counts": counts,
        }

    def rebind_note_to_artifact(
        self,
        *,
        evolution_resource_id: str,
        local_artifact_id: str,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Apply one closed-world Artifact identity correction to a Note.

        The Artifact classifier has already selected an exact existing local
        Evolution resource from its bounded candidate list.  This method
        re-authorizes both local objects and keeps the existing summary and
        evolution body while replacing only the governed design identity and
        adding the current-spec reference.
        """

        guard = execution_guard or (lambda: None)
        guard()
        note = self.state.find_resource(evolution_resource_id)
        if (
            note is None
            or note.resource_type != "design_evolution"
            or note.owner_user_id != identity.user_id
            or note.status == "revoked"
        ):
            raise ValueError(
                "artifact_evolution_rebind_target_invalid"
            )
        note_metadata = note.source.metadata
        if (
            note_metadata.get("manifest_kind")
            != "generated_route_asset"
            or note_metadata.get("identity_kind")
            != "local_generated_asset"
        ):
            raise ValueError(
                "artifact_evolution_rebind_target_plane_invalid"
            )
        artifact = next(
            (
                item
                for item in self.state.list_artifact_views(
                    route_scope="design_thinking"
                )
                if item.resource_id == local_artifact_id
                and item.resource_type == "design_artifact"
                and item.workspace_id == workspace.workspace_id
                and item.status != "revoked"
            ),
            None,
        )
        if artifact is None:
            raise ValueError(
                "artifact_evolution_rebind_artifact_invalid"
            )
        artifact_metadata = artifact.source.metadata
        if (
            artifact_metadata.get("binding_status") != "bound"
            or artifact_metadata.get("artifact_role")
            != "current_design_source"
            or artifact_metadata.get("governed_scope_ref")
            != note_metadata.get("governed_scope_ref")
        ):
            raise ValueError(
                "artifact_evolution_rebind_scope_mismatch"
            )
        latest = self.generated_assets.read_local_head(
            "design_thinking",
            evolution_resource_id,
            "latest_local",
        )
        if latest is None:
            raise ValueError(
                "artifact_evolution_rebind_revision_missing"
            )
        summary, evolution_text = split_design_content(latest.content)
        if not summary or not evolution_text:
            raise ValueError(
                "artifact_evolution_rebind_content_invalid"
            )
        artifact_ref = str(artifact.source.relative_path)
        candidate = {
            "binding_status": "bound",
            "design_domain": str(
                artifact_metadata.get("design_domain", "")
            ),
            "object_kind": str(
                artifact_metadata.get("object_kind", "")
            ),
            "object_level": str(
                artifact_metadata.get("object_level", "")
            ),
            "standalone_value": str(
                artifact_metadata.get("standalone_value", "")
            ),
            "parent_object_key": str(
                artifact_metadata.get("parent_object_key", "")
            ),
            "object_key": str(
                artifact_metadata.get("design_object_key", "")
            ),
            "canonical_name": str(
                artifact_metadata.get("canonical_name", artifact.title)
            ),
            "aliases": dedupe_strings(
                [
                    *note_metadata.get("object_aliases", []),
                    *artifact_metadata.get("object_aliases", []),
                    note.title,
                ],
                20,
            ),
            "persistence_reason": str(
                note_metadata.get("persistence_reason", "")
            ),
            "design_value_summary": str(
                note_metadata.get("design_value_summary", "")
            ),
            "governed_scope_type": str(
                artifact_metadata.get("governed_scope_type", "")
            ),
            "governed_scope_id": str(
                artifact_metadata.get("governed_scope_id", "")
            ),
            "governed_scope_ref": str(
                artifact_metadata.get("governed_scope_ref", "")
            ),
            "scope_acl_version": int(
                artifact_metadata.get("scope_acl_version", 0) or 0
            ),
            "scope_lifecycle_epoch": int(
                artifact_metadata.get("scope_lifecycle_epoch", 0) or 0
            ),
            "scope_relation": "current_scope",
            "binding_basis": ["existing_note", "governed_artifact"],
            "binding_evidence_refs": [f"artifact:{artifact_ref}"],
            "subject": str(
                artifact_metadata.get("canonical_name", artifact.title)
            ),
            "summary": summary,
            "evolution_text": evolution_text,
            "artifact_refs": dedupe_strings(
                [
                    *note_metadata.get("artifact_refs", []),
                    artifact_ref,
                ],
                50,
            ),
            "tags": list(note.content_index.tags),
            "intents": list(note.content_index.intents),
            "module_terms": dedupe_strings(
                [
                    *note_metadata.get("module_terms", []),
                    *artifact_metadata.get("module_terms", []),
                ],
                30,
            ),
            "confidence": max(
                float(note.quality.confidence),
                float(artifact.quality.confidence),
            ),
            "matched_resource_id": evolution_resource_id,
            "matched_candidate_id": "",
            "identity_rebind_kind": "governed_artifact",
        }
        coverage = {
            "evidence_window_start": str(
                note_metadata.get("evidence_window_start", "")
            ),
            "evidence_window_end": str(
                note_metadata.get("evidence_window_end", "")
            ),
            "history_since_at": str(
                note_metadata.get("history_since_at", "")
            ),
            "projection_version": str(
                note_metadata.get("source_projection_version", "")
            ),
        }
        result = self._upsert_note(
            {
                "resource_id": evolution_resource_id,
                "candidate": candidate,
                "source_hashes": [artifact.source.last_known_hash],
                "source_refs": [],
                "source_episode_refs": [],
                "source_workspace_ids": dedupe_strings(
                    [
                        *note_metadata.get("source_workspace_ids", []),
                        workspace.workspace_id,
                    ],
                    50,
                ),
                "coverage": coverage,
            },
            identity,
            workspace,
            policies,
            execution_guard=guard,
        )
        return {
            **result,
            "matched_evolution_resource_id": evolution_resource_id,
            "artifact_resource_id": local_artifact_id,
            "identity_rebind_kind": "governed_artifact",
        }

    def _upsert_note(
        self,
        payload: dict[str, Any],
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        guard = execution_guard or (lambda: None)
        guard()
        resource_id = str(payload["resource_id"])
        candidate = payload["candidate"]
        processing_unit_id = stable_id(
            "design_effect",
            json.dumps(
                {
                    "object_key": candidate.get("object_key", ""),
                    "source_hashes": sorted(payload.get("source_hashes", [])),
                    "source_workspace_ids": sorted(payload.get("source_workspace_ids", [])),
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
        replay_resource_id = self.generated_assets.resource_id_for_processing_unit(
            "design_thinking",
            processing_unit_id,
        )
        if replay_resource_id:
            resource_id = replay_resource_id
        if (
            candidate.get("binding_status") != "bound"
            or candidate.get("design_domain") not in {"product", "technology", "art"}
            or not candidate.get("object_key")
            or candidate.get("governed_scope_type") not in {
                "project",
                "owner_private_professional",
            }
            or not candidate.get("governed_scope_id")
            or candidate.get("scope_relation") not in {"current_scope", "existing_scope"}
            or not candidate.get("binding_basis")
            or not candidate.get("binding_evidence_refs")
        ):
            raise ValueError("formal_design_note_requires_bound_persistent_object")
        governed_scope_type = str(candidate["governed_scope_type"])
        governed_scope_id = str(candidate["governed_scope_id"])
        governed_scope_ref = str(candidate.get("governed_scope_ref", ""))
        scope_acl_version = int(candidate.get("scope_acl_version", 0) or 0)
        scope_lifecycle_epoch = int(candidate.get("scope_lifecycle_epoch", 0) or 0)
        scope_attestation = next(
            (
                item
                for item in self.scope_candidates
                if item.get("scope_ref") == governed_scope_ref
                and item.get("scope_type") == governed_scope_type
                and item.get("scope_id") == governed_scope_id
                and int(item.get("acl_version", 0) or 0) == scope_acl_version
                and int(item.get("lifecycle_epoch", 0) or 0) == scope_lifecycle_epoch
                and item.get("lifecycle_status") == "active"
            ),
            None,
        )
        if scope_attestation is None:
            raise ValueError("formal_design_note_scope_attestation_stale")
        self.scope_directory.authorize_governed_scope(
            AuthenticatedPrincipal.from_identity(identity),
            governed_scope_ref,
            "propose",
            scope_acl_version,
            scope_lifecycle_epoch,
        )
        guard()
        content = render_design_content(candidate["subject"], candidate["summary"], candidate["evolution_text"])
        content_hash = sha256_text(content)
        existing = self.state.find_resource(resource_id)
        asset = self.generated_assets.get_asset("design_thinking", resource_id)
        if asset is None:
            if existing is not None:
                raise ValueError("generated_asset_projection_without_durable_asset")
            guard()
            asset = self.generated_assets.create_asset(
                "design_thinking",
                "design_evolution",
                identity.user_id,
                local_resource_id=resource_id,
            )
        latest = self.generated_assets.read_local_head("design_thinking", resource_id, "latest_local")
        content_changed = latest is None or latest.content_hash != content_hash
        if content_changed:
            revision_number = (latest.revision + 1) if latest else 1
            guard()
            revision = self.generated_assets.append_local_revision(
                "design_thinking",
                resource_id,
                content,
                processing_unit_id=processing_unit_id,
                expected_parent_revision=latest.revision if latest else 0,
                expected_parent_content_hash=latest.content_hash if latest else "",
                governance_run_id=stable_id("governance", f"{resource_id}:{revision_number}:{content_hash}"),
                source_hashes=list(payload.get("source_hashes", [])),
                artifact_refs=list(candidate.get("artifact_refs", [])),
                route_payload={"coverage": dict(payload.get("coverage", {}))},
            )
            revision_number = revision.revision
        else:
            assert latest is not None
            revision_number = latest.revision
            revision = latest
        principals = [f"user:{identity.user_id}"]
        shared = bool(
            policies.share_enabled
            and governed_scope_type == "project"
            and not scope_attestation.get("owner_private")
        )
        if shared:
            principals.append(f"scope:{governed_scope_ref}")
        canonical_binding = self.generated_assets.get_canonical_binding("design_thinking", resource_id)
        proposal_state = (
            "queued"
            if policies.upload_enabled and policies.team_broker_enabled and content_changed
            else canonical_binding.binding_status
            if canonical_binding.binding_status != "local_only"
            else "local_only"
        )
        tags = dedupe_strings([*candidate.get("tags", []), "design-evolution", *candidate.get("module_terms", [])], 20)
        intents = dedupe_strings(
            [*candidate.get("intents", []), "当前方案", "设计原因", "模块改动原因"],
            12,
        )
        artifact_list = dedupe_strings(
            [
                *(list(existing.source.metadata.get("artifact_refs", [])) if existing else []),
                *candidate.get("artifact_refs", []),
            ],
            50,
        )
        artifact_members = self._artifact_members_for_refs(
            artifact_list,
            workspace.workspace_id,
            governed_scope_ref,
        )
        source_refs = dedupe_strings(
            [
                *(list(existing.source.metadata.get("source_refs", [])) if existing else []),
                *list(payload.get("source_refs", [])),
            ],
            100,
        )
        source_episode_refs = dedupe_strings(
            [
                *(list(existing.source.metadata.get("source_episode_refs", [])) if existing else []),
                *list(payload.get("source_episode_refs", [])),
            ],
            100,
        )
        source_workspace_ids = dedupe_strings(
            [
                *(list(existing.source.metadata.get("source_workspace_ids", [])) if existing else []),
                *list(payload.get("source_workspace_ids", [])),
            ],
            50,
        )
        binding_evidence_hashes = dedupe_strings(
            [
                *(list(existing.source.metadata.get("binding_evidence_hashes", [])) if existing else []),
                *[sha256_text(value) for value in candidate.get("binding_evidence_refs", [])],
            ],
            50,
        )
        object_aliases = dedupe_strings(
            [
                *(list(existing.source.metadata.get("object_aliases", [])) if existing else []),
                *candidate.get("aliases", []),
            ],
            20,
        )
        coverage = dict(payload.get("coverage", {}))
        incoming_window_start = str(coverage.get("evidence_window_start", ""))
        incoming_window_end = str(coverage.get("evidence_window_end", ""))
        existing_window_start = str(
            existing.source.metadata.get("evidence_window_start", "")
            if existing
            else ""
        )
        existing_window_end = str(
            existing.source.metadata.get("evidence_window_end", "")
            if existing
            else ""
        )
        evidence_window_start = min(
            [
                item
                for item in (existing_window_start, incoming_window_start)
                if item
            ],
            default="",
        )
        evidence_window_end = max(
            [
                item
                for item in (existing_window_end, incoming_window_end)
                if item
            ],
            default="",
        )
        resource = ResourceManifest(
            resource_id=resource_id,
            resource_type="design_evolution",
            title=candidate["subject"],
            description=compact_text(candidate["summary"], 280),
            owner_user_id=identity.user_id,
            space="workspace" if shared else "personal",
            workspace_id=governed_scope_id if governed_scope_type == "project" else "",
            visibility="workspace" if shared else "private",
            source=ResourceSource(
                source_type="generated_route_asset",
                last_known_hash=content_hash,
                metadata={
                    "manifest_kind": "generated_route_asset",
                    "identity_kind": "local_generated_asset",
                    "route_scope": "design_thinking",
                    "resource_ref": resource_id,
                    "design_domain": candidate["design_domain"],
                    "object_kind": candidate["object_kind"],
                    "design_object_key": candidate["object_key"],
                    "canonical_name": candidate["canonical_name"],
                    "object_aliases": object_aliases,
                    "governed_scope_type": governed_scope_type,
                    "governed_scope_id": governed_scope_id,
                    "governed_scope_ref": governed_scope_ref,
                    "scope_acl_version": scope_acl_version,
                    "scope_lifecycle_epoch": scope_lifecycle_epoch,
                    "scope_relation": candidate.get("scope_relation", ""),
                    "binding_basis": dedupe_strings(candidate.get("binding_basis", []), 8),
                    "binding_status": "bound",
                    "binding_evidence_hashes": binding_evidence_hashes,
                    "source_workspace_ids": source_workspace_ids,
                    "persistence_reason": compact_text(candidate.get("persistence_reason", ""), 600),
                    "design_value_summary": compact_text(candidate.get("design_value_summary", ""), 800),
                    "object_level": candidate.get("object_level", ""),
                    "standalone_value": candidate.get("standalone_value", ""),
                    "parent_object_key": candidate.get("parent_object_key", ""),
                    "proposal_kind": "generated_change_proposal",
                    "proposal_state": proposal_state,
                    "revision_ref": {
                        "local_revision": revision_number,
                        "local_content_hash": content_hash,
                    },
                    "parent_local_revision": revision.parent_revision,
                    "base_local_content_hash": revision.base_content_hash,
                    "exact_content_ref": (
                        f"generated:design_thinking:{resource_id}:{revision_number}:{content_hash}"
                    ),
                    "canonical_binding_status": canonical_binding.binding_status,
                    "canonical_resource_id": canonical_binding.canonical_resource_id,
                    "accepted_canonical_revision": canonical_binding.accepted_canonical_revision,
                    "accepted_canonical_content_hash": canonical_binding.accepted_canonical_content_hash,
                    "generated_receipt_cursor": canonical_binding.receipt_cursor,
                    "source_refs": source_refs,
                    "source_episode_refs": source_episode_refs,
                    "artifact_refs": artifact_list,
                    "artifact_members": artifact_members,
                    "module_terms": dedupe_strings(candidate.get("module_terms", []), 30),
                    "evolution_excerpt": compact_text(candidate["evolution_text"], 480),
                    "evidence_window_start": evidence_window_start,
                    "evidence_window_end": evidence_window_end,
                    "last_evidence_at": evidence_window_end,
                    "history_since_at": str(coverage.get("history_since_at", "")),
                    "source_projection_version": str(coverage.get("projection_version", "")),
                    "raw_transcript_included": False,
                    "reasoning_included": False,
                },
            ),
            content_strategy=ContentStrategy(
                mode="reference_only",
                snapshot_policy="none",
                max_bytes=max(262144, len(content.encode("utf-8")) + 1024),
                allowed_load_modes=["summary", "search", "line_range", "full_text"],
            ),
            access=AccessPolicy(
                discover=principals[:],
                read=principals[:],
                publish_state="shared" if shared else "private",
                permission_hint="owner and authorized workspace" if shared else "owner only",
            ),
            content_index=ContentIndex(
                summary=candidate["summary"],
                tags=tags,
                intents=intents,
                examples=[
                    f"当前 {candidate['subject']} 方案是怎么样的？",
                    f"当前 {candidate['subject']} 方案为什么这么设计？",
                ],
            ),
            quality=ResourceQuality(confidence=float(candidate.get("confidence", 0.0)), review_state="auto"),
            status="shared" if shared else "private",
            created_at=existing.created_at if existing else now_iso(),
            updated_at=now_iso(),
        )
        manifest_changed = (
            existing is None
            or existing.source.last_known_hash != content_hash
            or existing.title != resource.title
            or existing.access.discover != resource.access.discover
            or existing.access.read != resource.access.read
            or existing.source.metadata.get("source_refs", []) != source_refs
            or existing.source.metadata.get("source_episode_refs", []) != source_episode_refs
            or existing.source.metadata.get("source_workspace_ids", []) != source_workspace_ids
            or existing.source.metadata.get("binding_evidence_hashes", []) != binding_evidence_hashes
            or existing.source.metadata.get("design_domain", "") != candidate["design_domain"]
            or existing.source.metadata.get("object_kind", "") != candidate["object_kind"]
            or existing.source.metadata.get("design_object_key", "") != candidate["object_key"]
            or existing.source.metadata.get("canonical_name", "") != candidate["canonical_name"]
            or existing.source.metadata.get("object_aliases", []) != object_aliases
            or existing.source.metadata.get("governed_scope_type", "") != governed_scope_type
            or existing.source.metadata.get("governed_scope_id", "") != governed_scope_id
            or existing.source.metadata.get("governed_scope_ref", "") != governed_scope_ref
            or int(existing.source.metadata.get("scope_acl_version", 0) or 0) != scope_acl_version
            or int(existing.source.metadata.get("scope_lifecycle_epoch", 0) or 0) != scope_lifecycle_epoch
            or existing.source.metadata.get("artifact_refs", []) != artifact_list
            or existing.source.metadata.get("artifact_members", []) != artifact_members
            or existing.source.metadata.get("last_evidence_at", "") != evidence_window_end
            or existing.source.metadata.get("history_since_at", "") != str(coverage.get("history_since_at", ""))
        )
        should_propose = bool(
            policies.upload_enabled
            and policies.team_broker_enabled
            and (
                content_changed
                or manifest_changed
                or canonical_binding.binding_status != "bound"
                or canonical_binding.accepted_canonical_content_hash != content_hash
            )
        )
        resource.source.metadata["proposal_state"] = "queued" if should_propose else proposal_state
        proposal_projection_changed = (
            existing is None
            or existing.source.metadata.get("proposal_state") != resource.source.metadata["proposal_state"]
        )
        if manifest_changed or proposal_projection_changed:
            guard()
            asset = self.generated_assets.update_manifest(
                "design_thinking",
                resource_id,
                generated_manifest_payload(resource),
                expected_control_revision=asset.control_revision,
            )
        guard()
        self.state.upsert_resource(resource)
        proposal_id = ""
        if should_propose:
            guard()
            manifest_payload = generated_manifest_payload(resource)
            can_rebind_identity = (
                candidate.get("identity_rebind_kind") == "governed_artifact"
                and bool(canonical_binding.canonical_resource_id)
                and int(canonical_binding.accepted_canonical_revision or 0) >= 1
                and bool(manifest_payload.get("artifact_refs"))
            )
            route_payload = {
                "manifest": manifest_payload,
                "change_kind": (
                    "artifact_identity_rebind"
                    if can_rebind_identity
                    else "create"
                    if revision_number == 1 or not canonical_binding.canonical_resource_id
                    else "extend"
                ),
                "design_object": {
                    "design_domain": candidate["design_domain"],
                    "object_kind": candidate["object_kind"],
                    "object_level": candidate.get("object_level", ""),
                    "standalone_value": candidate.get("standalone_value", ""),
                    "parent_object_key": candidate.get("parent_object_key", ""),
                    "design_object_key": candidate["object_key"],
                    "canonical_name": candidate["canonical_name"],
                    "governed_scope_type": governed_scope_type,
                    "governed_scope_id": governed_scope_id,
                    "governed_scope_ref": governed_scope_ref,
                    "scope_acl_version": scope_acl_version,
                    "scope_lifecycle_epoch": scope_lifecycle_epoch,
                    "binding_evidence_hashes": binding_evidence_hashes,
                },
            }
            route_payload_digest = sha256_text(
                json.dumps(route_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            )
            proposal_id = stable_id(
                "generated_proposal",
                f"design_thinking:{resource_id}:{revision_number}:{content_hash}:{route_payload_digest}",
            )
            proposal = self.generated_proposals.enqueue(
                GeneratedChangeProposal(
                    proposal_id=proposal_id,
                    route_scope="design_thinking",
                    local_resource_id=resource_id,
                    local_revision=revision_number,
                    local_content_hash=content_hash,
                    proposed_content_body=revision.content,
                    resource_type="design_evolution",
                    owner_user_id=identity.user_id,
                    origin_endpoint_id=identity.local_device_id,
                    canonical_resource_id=canonical_binding.canonical_resource_id,
                    base_canonical_revision=canonical_binding.accepted_canonical_revision,
                    base_canonical_content_hash=canonical_binding.accepted_canonical_content_hash,
                    governed_scope_ref=governed_scope_ref,
                    expected_acl_version=scope_acl_version,
                    observed_scope_lifecycle_epoch=scope_lifecycle_epoch,
                    route_payload=route_payload,
                    source_fingerprints=list(payload.get("source_hashes", [])),
                )
            )
            proposal_id = proposal.proposal_id
        guard()
        self._remove_candidates_for_object(candidate["object_key"], candidate.get("matched_candidate_id", ""))
        return {
            "changed": content_changed or manifest_changed or proposal_projection_changed,
            "resource_id": resource_id,
            "artifact_refs": artifact_list,
            "proposal_id": proposal_id,
        }

    def _artifact_members_for_refs(
        self,
        refs: list[str],
        workspace_id: str,
        governed_scope_ref: str,
    ) -> list[dict[str, Any]]:
        by_path: dict[str, dict[str, Any]] = {}
        data = self.state.store.read_json(
            self.state.paths.runtime_design_thinking / "artifact-members.json",
            {
                "schema_version": DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION,
                "members": {},
            },
        )
        require_design_artifact_members_schema(data)
        for member in data.get("members", {}).values():
            relative = str(member.get("binding_display", ""))
            if (
                member.get("workspace_id") != workspace_id
                or member.get("governed_scope_ref") != governed_scope_ref
                or member.get("status") != "active"
                or relative not in refs
            ):
                continue
            by_path[relative] = {
                "artifact_ref": dict(member.get("artifact_ref", {})),
                "full_version_digest": member.get(
                    "full_version_digest", ""
                ),
                "governed_scope_ref": governed_scope_ref,
                "binding_display": relative,
                "title": member.get("title", ""),
                "document_role": member.get("document_role", "unknown"),
                "module_terms": member.get("module_terms", []),
            }
        for resource in self.state.list_artifact_views(
            route_scope="design_thinking"
        ):
            relative = resource.source.relative_path
            if (
                resource.resource_type != "design_artifact"
                or resource.workspace_id != workspace_id
                or resource.status == "revoked"
                or relative not in refs
                or resource.source.metadata.get("governed_view_scope_ref")
                != governed_scope_ref
            ):
                continue
            by_path[relative] = {
                "artifact_ref": {
                    "identity_kind": "local_artifact",
                    "artifact_id": str(
                        resource.source.metadata.get(
                            "local_artifact_id", resource.resource_id
                        )
                    ),
                    "artifact_view_id": str(
                        resource.source.metadata.get("artifact_view_id", "")
                    ),
                },
                "full_version_digest": resource.source.last_known_hash,
                "governed_scope_ref": governed_scope_ref,
                "binding_display": relative,
                "title": resource.title,
                "document_role": resource.source.metadata.get("document_role", "unknown"),
                "module_terms": resource.source.metadata.get("module_terms", []),
            }
        return [by_path[key] for key in sorted(by_path)][:50]

    def _negative_cache(self, payload: dict[str, Any]) -> None:
        path = self.state.paths.cache / "design-thinking" / "negative-cache.json"
        cache_key = (
            stable_id("negative", f"{payload['input_hash']}:{payload.get('object_key', '')}")
            if payload.get("object_key")
            else str(payload["input_hash"])
        )
        with self.state.store.lock():
            data = self.state.store.read_json(path, {"items": {}})
            items = dict(data.get("items", {}))
            items[cache_key] = {
                "input_hash": payload["input_hash"],
                "reason": payload.get("reason", "not_design_activity"),
                "object_key": payload.get("object_key", ""),
                "canonical_name": payload.get("canonical_name", ""),
                "admission_state": payload.get("admission_state", "rejected"),
                "route_scope": "design_thinking",
                "updated_at": now_iso(),
                "raw_text_persisted": False,
            }
            self.state.store.write_json(path, {"updated_at": now_iso(), "items": items})

    def _retain_candidate(self, payload: dict[str, Any]) -> None:
        path = self.state.paths.runtime_design_thinking / "candidates.json"
        with self.state.store.lock():
            data = self.state.store.read_json(path, {"candidates": {}})
            candidates = dict(data.get("candidates", {}))
            candidates[str(payload["candidate_id"])] = {
                **payload,
                "updated_at": now_iso(),
                "raw_transcript_persisted": False,
            }
            self.state.store.write_json(path, {"updated_at": now_iso(), "candidates": candidates})

    def _retain_unbound_candidate(self, payload: dict[str, Any]) -> str:
        path = self.state.paths.runtime_design_thinking / "unbound-candidates.json"
        candidate_id = str(payload["candidate_id"])
        with self.state.store.lock():
            data = self.state.store.read_json(path, {"candidates": {}})
            candidates = dict(data.get("candidates", {}))
            existing = dict(candidates.get(candidate_id, {}))
            candidates[candidate_id] = {
                "candidate_id": candidate_id,
                "owner_user_id": payload.get("owner_user_id", ""),
                "binding_status": "unbound",
                "scope_relation": payload.get("scope_relation", "unspecified"),
                "binding_basis": [],
                "design_domain": payload.get("design_domain", ""),
                "object_kind": payload.get("object_kind", ""),
                "object_level": payload.get("object_level", ""),
                "standalone_value": payload.get("standalone_value", ""),
                "parent_object_key": payload.get("parent_object_key", ""),
                "object_key": payload.get("object_key", ""),
                "canonical_name": payload.get("canonical_name", ""),
                "aliases": dedupe_strings([*existing.get("aliases", []), *payload.get("aliases", [])], 12),
                "persistence_reason": payload.get("persistence_reason", ""),
                "design_value_summary": payload.get("design_value_summary", ""),
                "missing_binding_evidence": payload.get("missing_binding_evidence", ""),
                "matched_candidate_id": payload.get("matched_candidate_id", ""),
                "confidence": payload.get("confidence", 0.0),
                "binding_evidence_refs": [],
                "artifact_refs": dedupe_strings([*existing.get("artifact_refs", []), *payload.get("artifact_refs", [])], 50),
                "source_hashes": dedupe_strings([*existing.get("source_hashes", []), *payload.get("source_hashes", [])], 100),
                "source_refs": dedupe_strings(
                    [*existing.get("source_refs", []), *payload.get("source_refs", [])],
                    100,
                ),
                "source_episode_refs": dedupe_strings(
                    [*existing.get("source_episode_refs", []), *payload.get("source_episode_refs", [])],
                    100,
                ),
                "source_workspace_ids": dedupe_strings(
                    [*existing.get("source_workspace_ids", []), *payload.get("source_workspace_ids", [])],
                    50,
                ),
                "input_hash": payload.get("input_hash", ""),
                "first_seen_at": existing.get("first_seen_at") or now_iso(),
                "last_seen_at": now_iso(),
                "times_seen": int(existing.get("times_seen", 0) or 0) + 1,
                "raw_transcript_persisted": False,
                "central_publish_allowed": False,
            }
            self.state.store.write_json(path, {"updated_at": now_iso(), "candidates": candidates})
        return candidate_id

    def _remove_candidates_for_object(self, object_key: str, matched_candidate_id: str = "") -> None:
        normalized = " ".join(str(object_key).casefold().split())
        for name in ("candidates.json", "unbound-candidates.json"):
            path = self.state.paths.runtime_design_thinking / name
            with self.state.store.lock():
                data = self.state.store.read_json(path, {"candidates": {}})
                before = dict(data.get("candidates", {}))
                candidates = {
                    key: value
                    for key, value in before.items()
                    if key != matched_candidate_id
                    and " ".join(str(value.get("object_key", "")).casefold().split()) != normalized
                }
                if len(candidates) != len(before):
                    self.state.store.write_json(path, {"updated_at": now_iso(), "candidates": candidates})


def projection_as_chunk(projection: dict[str, Any], workspace_id: str) -> TranscriptChunk:
    cursor_from, cursor_to = projection_cursor_bounds(str(projection.get("cursor_range", "")))
    text = str(projection["text"])
    source_ref_id = str(projection["source_ref_id"])
    occurred_at = str(projection.get("occurred_at", ""))
    content_hash = str(projection.get("content_digest", "")) or sha256_text(text)
    work_episode_ref = str(projection.get("work_episode_ref", "")).strip()
    if not work_episode_ref:
        raise ValueError("design_projection_work_episode_ref_required")
    source = TranscriptSource(
        source_id=source_ref_id,
        agent_name="governed_conversation",
        locator="",
        workspace_id=workspace_id,
        end_cursor=cursor_to,
        binding_evidence=[],
        metadata={
            "source_kind": "governed_projection",
            "projection_version": str(projection.get("projection_version", "")),
            "source_ref_is_opaque": True,
            "governance_slice_id": str(
                projection.get("governance_slice_id", "")
            ),
            "work_episode_ref": work_episode_ref,
            "origin_window_id_hash": str(
                projection.get("origin_window_id_hash", "")
            ),
        },
    )
    messages = [
        TranscriptMessage(
            cursor=int(item.get("cursor", cursor_to) or cursor_to),
            role=str(item.get("role", "conversation")),
            text=str(item.get("text", "")),
            content_hash=str(item.get("content_hash", "")) or sha256_text(str(item.get("text", ""))),
            timestamp=str(item.get("timestamp", occurred_at)),
            actor_user_id=str(projection.get("actor_user_id", "")),
            authenticated_endpoint_id=str(projection.get("authenticated_endpoint_id", "")),
            attribution_status=str(projection.get("attribution_status", "")),
            quoted_or_forwarded=bool(projection.get("quoted_or_forwarded", False)),
        )
        for item in projection.get("projected_messages", [])
        if isinstance(item, dict) and str(item.get("text", "")).strip()
    ]
    if not messages:
        messages = [
            TranscriptMessage(
                cursor=cursor_to,
                role="conversation",
                text=text,
                content_hash=content_hash,
                timestamp=occurred_at,
                actor_user_id=str(projection.get("actor_user_id", "")),
                authenticated_endpoint_id=str(projection.get("authenticated_endpoint_id", "")),
                attribution_status=str(projection.get("attribution_status", "")),
                quoted_or_forwarded=bool(projection.get("quoted_or_forwarded", False)),
            )
        ]
    return TranscriptChunk(
        source=source,
        cursor_from=cursor_from,
        cursor_to=cursor_to,
        messages=messages,
        content_hash=content_hash,
        coverage={
            **dict(projection.get("coverage", {})),
            "projection_digest": str(projection["projection_digest"]),
            "projection_version": str(projection.get("projection_version", "")),
        },
    )


def projection_cursor_bounds(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+):(\d+)", value.strip())
    if match is None:
        raise ValueError("design_projection_cursor_range_invalid")
    first = int(match.group(1))
    last = int(match.group(2))
    if first < 1 or last < first:
        raise ValueError("design_projection_cursor_range_invalid")
    return (first - 1, last)


def design_policy_epoch(
    policies: LocalPolicies,
    workspace: WorkspaceRecord,
    history_lookback_days: int,
) -> str:
    return sha256_text(
        json.dumps(
            {
                "route_scope": "design_thinking",
                "projection_profile": DESIGN_OWNER_DIALOGUE_PROFILE.profile_id,
                "route_enabled": bool(policies.route_enabled),
                "workspace_index_enabled": bool(policies.workspace_index_enabled),
                "artifact_index_enabled": bool(policies.artifact_index_enabled),
                "workspace_id": workspace.workspace_id,
                "workspace_updated_at": workspace.updated_at,
                "history_lookback_days": int(history_lookback_days),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def render_design_content(subject: str, summary: str, evolution_text: str) -> str:
    return f"# {subject.strip()}\n\n## 当前摘要\n\n{summary.strip()}\n\n## 演进过程\n\n{evolution_text.strip()}\n"


def split_design_content(content: str) -> tuple[str, str]:
    summary_match = re.search(r"##\s*当前摘要\s*\n+(.*?)(?=\n##\s*演进过程|\Z)", content, re.S)
    evolution_match = re.search(r"##\s*演进过程\s*\n+(.*)\Z", content, re.S)
    return (
        summary_match.group(1).strip() if summary_match else "",
        evolution_match.group(1).strip() if evolution_match else "",
    )


def generated_manifest_payload(resource: ResourceManifest) -> dict[str, Any]:
    metadata = resource.source.metadata
    return {
        "manifest_kind": "generated_route_asset",
        "identity_kind": "local_generated_asset",
        "route_scope": "design_thinking",
        "resource_type": "design_evolution",
        "resource_ref": resource.resource_id,
        "owner_user_id": resource.owner_user_id,
        "title": resource.title,
        "description": resource.description,
        "summary": resource.content_index.summary,
        "tags": list(resource.content_index.tags),
        "intents": list(resource.content_index.intents),
        "governed_scope_type": metadata.get("governed_scope_type", ""),
        "governed_scope_id": metadata.get("governed_scope_id", ""),
        "governed_scope_ref": metadata.get("governed_scope_ref", ""),
        "scope_acl_version": int(metadata.get("scope_acl_version", 0) or 0),
        "scope_lifecycle_epoch": int(metadata.get("scope_lifecycle_epoch", 0) or 0),
        "design_domain": metadata.get("design_domain", ""),
        "object_kind": metadata.get("object_kind", ""),
        "object_level": metadata.get("object_level", ""),
        "standalone_value": metadata.get("standalone_value", ""),
        "parent_object_key": metadata.get("parent_object_key", ""),
        "design_object_key": metadata.get("design_object_key", ""),
        "canonical_name": metadata.get("canonical_name", resource.title),
        "object_aliases": list(metadata.get("object_aliases", [])),
        "binding_evidence_hashes": list(metadata.get("binding_evidence_hashes", [])),
        "source_workspace_ids": list(metadata.get("source_workspace_ids", [])),
        "source_refs": list(metadata.get("source_refs", [])),
        "source_episode_refs": list(metadata.get("source_episode_refs", [])),
        "artifact_refs": list(metadata.get("artifact_refs", [])),
        "artifact_members": list(metadata.get("artifact_members", [])),
        "module_terms": list(metadata.get("module_terms", [])),
        "evolution_excerpt": metadata.get("evolution_excerpt", ""),
        "revision_ref": dict(metadata.get("revision_ref", {})),
        "allowed_load_modes": ["summary", "search", "line_range", "full_text"],
        "discover_principals": list(resource.access.discover),
        "read_principals": list(resource.access.read),
    }


def stable_unbound_candidate_id(owner_user_id: str, design_domain: str, object_key: str) -> str:
    normalized = re.sub(r"[^\w\u4e00-\u9fff]+", "-", object_key.casefold()).strip("-_")
    return stable_id("design_candidate", f"{owner_user_id}:{design_domain}:{normalized}")


def formal_admission_object_keys(admission: DesignAdmission) -> list[str]:
    """Return objects whose Note maintenance may read or update shared state."""

    keys: set[str] = set()
    for item in admission.objects:
        if (
            item.binding_status != "bound"
            or item.confidence < FORMAL_ADMISSION_CONFIDENCE
            or not item.object_key
        ):
            continue
        keys.add(f"object:{item.object_key}")
        if item.matched_resource_id:
            keys.add(f"resource:{item.matched_resource_id}")
        # Serialize admissions that share a complete normalized identity, not
        # merely a common word/bigram.  Broad token buckets such as “系统” or
        # “shared-context” accidentally serialized unrelated subsystems and
        # destroyed safe LLM concurrency.  Exact keys plus canonical names and
        # aliases catch the expected same-object drift; the later Note refresh
        # still performs the stricter semantic comparison against committed
        # Notes before creating anything new.
        for value in [
            item.object_key,
            item.canonical_name,
            *item.aliases,
        ]:
            unit = normalize_design_identity_text(value)
            if len(unit) < 4:
                continue
            keys.add(
                "semantic:"
                f"{item.governed_scope_type}:{item.governed_scope_id}:"
                f"{item.design_domain}:{item.object_kind}:{unit}"
            )
    return sorted(keys)


def design_note_identity_partition_matches(
    item: DesignObjectCandidate,
    note: Mapping[str, Any],
) -> bool:
    return bool(
        str(note.get("design_domain", "")) == item.design_domain
        and str(note.get("object_kind", "")) == item.object_kind
        and str(note.get("governed_scope_type", ""))
        == item.governed_scope_type
        and str(note.get("governed_scope_id", ""))
        == item.governed_scope_id
        and (not item.object_level or not note.get("object_level")
             or item.object_level == note["object_level"])
        and item.parent_object_key == str(note.get("parent_object_key") or "")
    )


def design_note_semantically_matches(
    item: DesignObjectCandidate,
    note: Mapping[str, Any],
) -> bool:
    """Conservatively repair same-object key drift inside a local batch."""

    incoming = {
        normalize_design_identity_text(value)
        for value in [item.object_key, item.canonical_name]
        if normalize_design_identity_text(value)
    }
    existing = {
        normalize_design_identity_text(value)
        for value in [
            note.get("object_key", ""),
            note.get("canonical_name", ""),
            note.get("subject", ""),
        ]
        if normalize_design_identity_text(value)
    }
    if item.object_key and item.object_key == note.get("object_key"):
        return True
    if incoming & existing:
        return design_identity_values_may_conflict(
            normalize_design_identity_text(item.object_key),
            normalize_design_identity_text(note.get("object_key", "")),
        )
    for left in incoming:
        for right in existing:
            shorter, longer = sorted((left, right), key=len)
            if (
                len(shorter) >= 8
                and shorter in longer
                and len(shorter) / max(1, len(longer)) >= 0.78
            ):
                return True
    incoming_units = design_identity_units(" ".join(incoming))
    existing_units = design_identity_units(" ".join(existing))
    shared = incoming_units & existing_units
    union = incoming_units | existing_units
    return bool(
        len(shared) >= 2
        and union
        and len(shared) / len(union) >= 0.82
    )


def disjoint_design_projection_waves(
    projections: list[dict[str, Any]],
    object_keys_by_processing_unit: Mapping[str, set[str]],
    *,
    concurrency: int,
) -> list[list[dict[str, Any]]]:
    """Preserve per-object order while allowing unrelated Notes in parallel."""

    maximum = max(1, int(concurrency))
    waves: list[list[dict[str, Any]]] = []
    wave_keys: list[set[str]] = []
    for projection in projections:
        processing_unit_id = str(projection.get("processing_unit_id", ""))
        object_keys = set(
            object_keys_by_processing_unit.get(processing_unit_id, set())
        )
        earliest = next(
            (index + 1 for index in reversed(range(len(waves)))
             if design_projection_keys_conflict(wave_keys[index], object_keys)),
            0,
        )
        for index in range(earliest, len(waves)):
            wave = waves[index]
            if len(wave) >= maximum:
                continue
            wave.append(projection)
            wave_keys[index].update(object_keys)
            break
        else:
            waves.append([projection])
            wave_keys.append(set(object_keys))
    return waves


def design_projection_keys_conflict(
    left: set[str],
    right: set[str],
) -> bool:
    if left & right:
        return True
    left_semantic = [
        item.rsplit(":", 1)
        for item in left
        if item.startswith("semantic:") and ":" in item
    ]
    right_semantic = [
        item.rsplit(":", 1)
        for item in right
        if item.startswith("semantic:") and ":" in item
    ]
    for left_partition, left_identity in left_semantic:
        for right_partition, right_identity in right_semantic:
            if left_partition != right_partition:
                continue
            if design_identity_values_may_conflict(
                left_identity,
                right_identity,
            ):
                return True
    return False


def design_identity_values_may_conflict(left: str, right: str) -> bool:
    """Conservatively serialize only near-complete Design identities."""

    if left == right:
        return True
    left_numbers = re.findall(r"\d+", left)
    right_numbers = re.findall(r"\d+", right)
    if left_numbers and right_numbers and left_numbers != right_numbers:
        return False
    shorter, longer = sorted((left, right), key=len)
    if len(shorter) < 8:
        return False
    if shorter in longer and len(shorter) / len(longer) >= 0.82:
        return True
    return SequenceMatcher(None, left, right).ratio() >= 0.90


def dedupe_strings(values: list[Any], limit: int) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = " ".join(str(value).strip().split())
        if not cleaned or cleaned.casefold() in seen:
            continue
        seen.add(cleaned.casefold())
        result.append(cleaned[:500])
        if len(result) >= limit:
            break
    return result


def compact_text(value: str, limit: int) -> str:
    normalized = " ".join(str(value).split())
    return normalized if len(normalized) <= limit else normalized[: limit - 1].rstrip() + "…"
