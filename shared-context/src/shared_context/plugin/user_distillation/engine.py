from __future__ import annotations

import os
import re
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, ContextManager, Mapping, Protocol

from ...contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernanceAuthorizationError,
)
from ...contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from ...contracts.utils import make_id, now_iso, sha256_text, stable_id, to_plain
from ..plugin_llm import PluginLLMError
from ..event_definitions import is_hook_observation_event
from ..llm_budget import LLMBudgetExceeded, charge_active_llm_call
from ..lease_heartbeat import LeaseLostError
from ..generated_assets.proposals import proposal_payload_hash
from ..state import LocalState
from .admission import (
    MAX_CARD_BODY_CHARS,
    MAX_DEEP_CARDS,
    deterministic_candidate_identity,
    deterministic_rejection_reason,
    validate_admission_batch,
    validate_deep_cards_batch,
    validate_user_llm_output_limits,
)
from .llm import (
    UserDistillationLLM,
    admission_schema,
    deep_schema,
    user_distillation_input_token_upper_bound,
)
from .models import AdmissionDecision, EvidenceClaim, KnowledgeCardDraft, ScopeApplication, evidence_threshold
from .storage import (
    UserDistillationBudgetExceeded,
    UserDistillationConflict,
    UserDistillationSecretUnavailable,
    UserDistillationStore,
    admission_from_dict,
    canonical_json,
)


USER_DISTILLATION_LOOKBACK_DAYS = 14
USER_DISTILLATION_ROUTE_SCOPE = "user_distillation"
ADMISSION_SAFE_SLICE_CHARS = 800
ADMISSION_MAX_SAFE_SLICES = 128
ADMISSION_MAX_ANCHORS_PER_CALL = 20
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


class ConversationGovernancePort(Protocol):
    def ensure_adoption(
        self,
        *,
        route_scope: str,
        identity: Identity,
        workspace: WorkspaceRecord,
        lookback_days: int,
        policy_epoch: str,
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
    ) -> list[dict[str, Any]]: ...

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

    def reconcile(
        self,
        *,
        route_scope: str,
        identity: Identity,
        workspace: WorkspaceRecord,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]: ...


class GeneratedAssetPort(Protocol):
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


class UserDistillationRouteEngine:
    route_scope = USER_DISTILLATION_ROUTE_SCOPE
    subscriptions = USER_DISTILLATION_SUBSCRIPTIONS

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
        self.conversation_runtime = conversation_runtime
        self.generated_assets = generated_assets
        self.scope_directory = scope_directory or GovernedScopeDirectory(state.paths)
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
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        outer_guard = execution_guard or (lambda: None)
        policy_baseline = to_plain(policies)

        def guard() -> None:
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
            else {"admissions": 0, "candidates": 0}
        )
        guard()
        adoption = self.conversation_runtime.ensure_adoption(
            route_scope=self.route_scope,
            identity=identity,
            workspace=workspace,
            lookback_days=USER_DISTILLATION_LOOKBACK_DAYS,
            policy_epoch=policy_epoch(policies, workspace),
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
        }
        guard()
        adoption = {**adoption, "reconcile": reconciliation}
        batch = self.conversation_runtime.claim_projection_batch(
            route_scope=self.route_scope,
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            limit=cycle_batch_limit(),
        )
        claimed_count = len(batch)
        guard()
        processed: list[dict[str, Any]] = []
        deferred: list[dict[str, Any]] = []
        prepared: dict[str, list[AdmissionDecision]] = {}
        if batch:
            try:
                with self.conversation_runtime.projection_batch_lease(
                    batch,
                    execution_guard=guard,
                ) as admission_guard:
                    prepared = self._prepare_batch_admissions(
                        batch,
                        principal=principal,
                        workspace=workspace,
                        cycle_id=cycle_id,
                        execution_guard=admission_guard,
                    )
            except LeaseLostError:
                raise
            except (
                PluginLLMError,
                UserDistillationBudgetExceeded,
                UserDistillationSecretUnavailable,
                GovernanceAuthorizationError,
                ValueError,
            ) as exc:
                reason = f"{type(exc).__name__}:{exc}"
                retry_at = (datetime.now(timezone.utc) + timedelta(minutes=15)).astimezone().isoformat(timespec="seconds")
                for projection in batch:
                    self.conversation_runtime.defer_processing_unit(
                        route_scope=self.route_scope,
                        processing_unit_id=str(projection.get("processing_unit_id", "")),
                        lease_token=str(projection.get("lease_token", "")),
                        reason=reason,
                        retry_at=retry_at,
                    )
                    deferred.append({"processing_unit_id": projection.get("processing_unit_id", ""), "reason": reason})
                batch = []
        if batch:
            ready_batch: list[dict[str, Any]] = []
            retry_at = (
                datetime.now(timezone.utc) + timedelta(minutes=15)
            ).astimezone().isoformat(timespec="seconds")
            for projection in batch:
                digest = str(projection.get("projection_digest", ""))
                if digest in prepared:
                    ready_batch.append(projection)
                    continue
                processing_unit_id = str(
                    projection.get("processing_unit_id", "")
                )
                reason = "admission_subunits_pending"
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
            batch = ready_batch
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
                            execution_guard=projection_guard,
                        )
                    )
            except LeaseLostError:
                raise
            except (
                PluginLLMError,
                UserDistillationBudgetExceeded,
                UserDistillationSecretUnavailable,
                GovernanceAuthorizationError,
            ) as exc:
                processing_unit_id = str(projection.get("processing_unit_id", ""))
                reason = f"{type(exc).__name__}:{exc}"
                retry_at = (datetime.now(timezone.utc) + timedelta(minutes=15)).astimezone().isoformat(timespec="seconds")
                self.conversation_runtime.defer_processing_unit(
                    route_scope=self.route_scope,
                    processing_unit_id=processing_unit_id,
                    lease_token=str(projection.get("lease_token", "")),
                    reason=reason,
                    retry_at=retry_at,
                )
                deferred.append({"processing_unit_id": processing_unit_id, "reason": reason})
        guard()
        return {
            "status": "ok",
            "route_scope": self.route_scope,
            "route_action": "process_pending_user_knowledge",
            "adoption": adoption,
            "marker": marker,
            "retention": retention,
            "reconcile": reconciliation,
            "processed": processed,
            "deferred": deferred,
            "runtime_summary": {
                "processed": len(processed),
                "deferred": len(deferred),
                "claimed": claimed_count,
                "llm_cycle_id": cycle_id,
            },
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
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        return self._process_projection_batch(
            projection,
            principal=principal,
            workspace=workspace,
            policies=policies,
            cycle_id=cycle_id,
            prepared_decisions=prepared_decisions,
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
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        guard = execution_guard or (lambda: None)
        guard()
        self._validate_projection(projection, principal)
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
        admitted = [item for item in decisions if item.status == "admitted_work_candidate"]
        if not admitted:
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
        for decision in admitted:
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
                if evidence_threshold(card_type, ledger):
                    eligible_types.append(card_type)
                    continue
                candidate_identity = deterministic_candidate_identity(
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
            if eligible_types:
                eligible.append(AdmissionDecisionCopy.with_card_types(decision, eligible_types))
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
                    "anchors": [item.anchor_id for item in admitted],
                    "receipts": receipts,
                },
                execution_guard=guard,
            )

        all_evidence = list(
            {
                item.claim_id: item
                for admission in eligible
                for card_type in admission.card_types
                for item in evidence_by_key[(admission.anchor_id, card_type)]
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
            {str(item["card_ref_id"]): item for item in candidates if item.get("card_ref_id")}.values()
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
            execution_guard=guard,
        )
        guard()
        resolve_card_relations(cards, candidates)
        self._materialize_cards(
            cards,
            processing_unit_id=processing_unit_id,
            principal=principal,
            policies=policies,
            evidence=all_evidence,
            receipts=receipts,
            execution_guard=guard,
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
            execution_guard=guard,
        )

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
            if not cards:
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
        for effect in self.store.list_llm_effects_for_processing_unit(
            processing_unit_id,
            owner_user_id=principal.user_id,
            operation="deep_extraction",
        ):
            operation_key = str(effect["operation_key"])
            effect_keys.add(operation_key)
            replay_cards, replayed_anchors = self._replay_deep_effect(
                operation_key,
                principal.user_id,
            )
            shard_cards.extend(replay_cards)
            covered_anchor_ids.update(replayed_anchors)

        allowed_anchor_ids = {item.anchor_id for item in admissions}
        if not covered_anchor_ids.issubset(allowed_anchor_ids):
            raise UserDistillationConflict(
                "deep_shard_anchor_outside_current_admissions"
            )
        remaining = [
            item
            for item in admissions
            if item.anchor_id not in covered_anchor_ids
        ]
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
            output_tokens = deep_output_token_limit()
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
            try:
                guard()
                completion_limit = self._reserved_completion_limit(
                    reservation_id
                )
                self._charge_active_llm_or_defer(
                    task="user_knowledge_deep_extraction.v1",
                    reservation_id=reservation_id,
                    processing_unit_ids=[processing_unit_id],
                )
                self.store.mark_budget_inflight(reservation_id)
                guard()
                raw = self.llm.deep_extract(
                    llm_payload,
                    max_completion_tokens=completion_limit,
                )
                guard()
                validate_user_llm_output_limits(raw, task="deep")
                cards = validate_deep_cards_batch(
                    raw,
                    owner_user_id=principal.user_id,
                    admissions=selected,
                    evidence_refs={
                        key: [item.claim_id for item in value]
                        for key, value in evidence_by_key.items()
                        if key[0] in {item.anchor_id for item in selected}
                    },
                    source_workspace_ids=[workspace.workspace_id],
                    allowed_artifact_candidate_refs=(
                        allowed_artifact_candidate_refs
                    ),
                    allowed_relation_targets={
                        str(item["card_ref_id"])
                        for item in existing_candidates
                        if item.get("card_ref_id")
                    },
                )
                guard()
            except Exception:
                reservation = self.store.get_budget_reservation(
                    reservation_id
                )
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
                raise
            self.store.record_llm_effect(
                operation_key=operation_key,
                owner_user_id=principal.user_id,
                operation="deep_extraction",
                reservation_id=reservation_id,
                input_tokens=input_tokens,
                output_tokens=completion_limit,
                result={
                    "covered_anchor_ids": [
                        item.anchor_id for item in selected
                    ],
                    "cards": [asdict(card) for card in cards],
                },
                processing_unit_ids=[processing_unit_id],
            )
            self.store.settle_budget(
                reservation_id,
                input_tokens,
                completion_limit,
            )
            effect_keys.add(operation_key)
            covered_anchor_ids.update(item.anchor_id for item in selected)
            shard_cards.extend(cards)

        if covered_anchor_ids != allowed_anchor_ids:
            raise UserDistillationBudgetExceeded(
                "deep_subunits_pending"
            )
        merged_cards = merge_deep_card_shards(shard_cards)
        if not merged_cards:
            raise UserDistillationConflict("deep_shard_cards_missing")
        guard()
        self.store.advance_processing_unit(
            processing_unit_id,
            "deep_recorded",
            {"deep_cards": [asdict(card) for card in merged_cards]},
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
        input_limit = cycle_budget_limits()["max_input_tokens"]
        selected_card_count = 0
        for admission in admissions:
            admission_card_count = len(admission.card_types)
            if selected_card_count + admission_card_count > MAX_DEEP_CARDS:
                continue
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
                continue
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
        )
        return selected, payload, operation_key, selected_evidence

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
    ) -> dict[str, Any]:
        return {
            "operation_id": reservation_id,
            "admissions": [
                safe_admission_payload(item) for item in admissions
            ],
            "materials": [
                {
                    "anchor_id": item.anchor_id,
                    "safe_slice_ref": item.safe_slice_ref,
                    "text": str(
                        material_by_anchor[item.anchor_id]["text"]
                    ),
                }
                for item in admissions
            ],
            "evidence": [safe_evidence_payload(item) for item in evidence],
            "existing_card_candidates": existing_candidates,
            "artifact_candidates": artifact_candidates,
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
                    max_calls_per_cycle=cycle_budget_limits()[
                        "max_deep_calls"
                    ],
                    max_input_tokens_per_cycle=cycle_budget_limits()[
                        "max_input_tokens"
                    ],
                    max_output_tokens_per_cycle=cycle_budget_limits()[
                        "max_output_tokens"
                    ],
                    **daily_budget_limits(),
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
    ) -> tuple[list[KnowledgeCardDraft], set[str]]:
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
        if not isinstance(cards_raw, list) or not isinstance(
            anchors_raw,
            list,
        ):
            raise UserDistillationConflict("deep_llm_effect_invalid")
        anchors = {str(item) for item in anchors_raw if str(item)}
        if len(anchors) != len(anchors_raw):
            raise UserDistillationConflict(
                "deep_llm_effect_anchor_identity_invalid"
            )
        return (
            [knowledge_card_from_dict(item) for item in cards_raw],
            anchors,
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

            def append_card_effect(
                current_card: KnowledgeCardDraft = card,
            ) -> dict[str, Any]:
                return self.generated_assets.append_local_revision(
                    route_scope=self.route_scope,
                    local_resource_id=current_card.local_resource_id,
                    resource_type=current_card.resource_type,
                    owner_user_id=current_card.owner_user_id,
                    content=current_card.content_body,
                    content_hash=current_card.content_hash,
                    metadata=safe_card_metadata(current_card),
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
                    if policies.upload_enabled and policies.team_broker_enabled
                    else "local_only"
                ),
            )
            generated = dict(committed["generated"])
            local_revision = int(generated["local_revision"])
            receipts.append(generated)
            if not (policies.upload_enabled and policies.team_broker_enabled):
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
            card_claims = set(card.evidence_refs)
            proposal = build_proposal(
                card,
                local_revision,
                processing_unit_id,
                principal.endpoint_id,
                [item for item in evidence if item.claim_id in card_claims],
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
        reservation_id, llm_payload, input_tokens = self._reserve_admission_attempt(
            owner_user_id=owner_user_id,
            operation_key=operation_key,
            cycle_id=cycle_id,
            output_tokens=output_tokens,
            payload={
                "projections": [safe],
                "scope_candidates": {
                    source_digest: [scope_payload(scope) for scope in scopes]
                },
            },
        )
        try:
            guard()
            completion_limit = self._reserved_completion_limit(reservation_id)
            self._charge_active_llm_or_defer(
                task="user_work_knowledge_admission_batch.v1",
                reservation_id=reservation_id,
                processing_unit_ids=[processing_unit_id],
            )
            self.store.mark_budget_inflight(reservation_id)
            guard()
            raw = self.llm.admission_batch(
                llm_payload,
                max_completion_tokens=completion_limit,
            )
            guard()
            decisions = validate_admission_batch(
                raw,
                projections=[safe],
                scope_candidates={source_digest: scopes},
            )
            decisions = self._sanitize_admission_decisions(
                decisions,
                owner_user_id,
            )
        except Exception:
            reservation = self.store.get_budget_reservation(reservation_id)
            if reservation and reservation["state"] == "inflight":
                self.store.settle_budget(
                    reservation_id,
                    input_tokens,
                    output_tokens,
                    state="unknown",
                )
            elif reservation and reservation["state"] == "reserved":
                self.store.settle_budget(reservation_id, 0, 0, state="cancelled")
            raise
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
    ) -> dict[str, list[AdmissionDecision]]:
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
            self._validate_projection(projection, principal)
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
            return decisions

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
            return decisions

        (
            admission_windows,
            window_scope_map,
            operation_key,
            selected_processing_ids,
        ) = self._pack_admission_windows(
            incomplete,
            scope_map=scope_map,
            processing_by_digest=processing_by_digest,
            replayed_by_digest=replayed_by_digest,
            owner_user_id=principal.user_id,
        )
        anchor_count = sum(
            len(item.get("safe_slices", []))
            for item in admission_windows
        )
        output_tokens = min(4000, 600 + 400 * anchor_count)
        reservation_id, llm_payload, input_tokens = self._reserve_admission_attempt(
            owner_user_id=principal.user_id,
            operation_key=operation_key,
            cycle_id=cycle_id,
            output_tokens=output_tokens,
            payload={
                "projections": admission_windows,
                "scope_candidates": {
                    digest: [scope_payload(scope) for scope in values]
                    for digest, values in window_scope_map.items()
                },
            },
        )
        try:
            guard()
            completion_limit = self._reserved_completion_limit(reservation_id)
            self._charge_active_llm_or_defer(
                task="user_work_knowledge_admission_batch.v1",
                reservation_id=reservation_id,
                processing_unit_ids=selected_processing_ids,
            )
            self.store.mark_budget_inflight(reservation_id)
            guard()
            raw = self.llm.admission_batch(
                llm_payload,
                max_completion_tokens=completion_limit,
            )
            guard()
            validated = validate_admission_batch(
                raw,
                projections=admission_windows,
                scope_candidates=window_scope_map,
            )
            validated = self._sanitize_admission_decisions(
                validated,
                principal.user_id,
            )
        except Exception:
            reservation = self.store.get_budget_reservation(reservation_id)
            if reservation and reservation["state"] == "inflight":
                self.store.settle_budget(
                    reservation_id,
                    input_tokens,
                    output_tokens,
                    state="unknown",
                )
            elif reservation and reservation["state"] == "reserved":
                self.store.settle_budget(reservation_id, 0, 0, state="cancelled")
            raise
        guard()
        self.store.record_llm_effect(
            operation_key=operation_key,
            owner_user_id=principal.user_id,
            operation="admission_batch",
            reservation_id=reservation_id,
            input_tokens=input_tokens,
            output_tokens=completion_limit,
            result={"decisions": [asdict(item) for item in validated]},
            processing_unit_ids=selected_processing_ids,
        )
        self.store.settle_budget(
            reservation_id,
            input_tokens,
            completion_limit,
        )
        effect_keys.add(operation_key)
        for decision in validated:
            replayed_by_digest.setdefault(
                decision.source_projection_digest,
                [],
            ).append(decision)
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
        return decisions

    def _pack_admission_windows(
        self,
        pending: list[dict[str, Any]],
        *,
        scope_map: Mapping[str, list[ScopeApplication]],
        processing_by_digest: Mapping[str, str],
        replayed_by_digest: Mapping[str, list[AdmissionDecision]],
        owner_user_id: str,
    ) -> tuple[
        list[dict[str, Any]],
        dict[str, list[ScopeApplication]],
        str,
        list[str],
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
        for digest, projection in projection_by_digest.items():
            decided = {
                item.anchor_id
                for item in replayed_by_digest.get(digest, [])
            }
            remaining[digest] = [
                dict(item)
                for item in projection.get("safe_slices", [])
                if str(item.get("anchor_id", "")) not in decided
            ]
        selected: dict[str, list[dict[str, Any]]] = {
            digest: [] for digest in projection_by_digest
        }
        input_limit = cycle_budget_limits()["max_input_tokens"]
        selected_count = 0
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
                input_tokens = user_distillation_input_token_upper_bound(
                    "user_work_knowledge_admission_batch.v1",
                    {
                        "operation_id": reservation_id,
                        "projections": candidate_windows,
                        "scope_candidates": {
                            key: [scope_payload(scope) for scope in values]
                            for key, values in candidate_scopes.items()
                        },
                    },
                    admission_schema(),
                )
                if input_tokens > input_limit:
                    continue
                selected = candidate_selected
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
        return windows, window_scopes, operation_key, processing_ids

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
                    max_calls_per_cycle=cycle_budget_limits()[
                        "max_triage_calls"
                    ],
                    max_input_tokens_per_cycle=cycle_budget_limits()[
                        "max_input_tokens"
                    ],
                    max_output_tokens_per_cycle=cycle_budget_limits()[
                        "max_output_tokens"
                    ],
                    **daily_budget_limits(),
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
        processing_unit_ids: list[str],
    ) -> None:
        try:
            charge_active_llm_call(
                task,
                operation_id=reservation_id,
            )
        except LLMBudgetExceeded as exc:
            reservation = self.store.get_budget_reservation(reservation_id)
            if reservation and reservation["state"] == "reserved":
                self.store.settle_budget(
                    reservation_id,
                    0,
                    0,
                    state="cancelled",
                )
            for processing_unit_id in processing_unit_ids:
                if not processing_unit_id:
                    continue
                processing = self.store.get_processing_unit(processing_unit_id)
                if processing is None:
                    continue
                self.store.advance_processing_unit(
                    processing_unit_id,
                    str(processing["stage"]),
                    {
                        "budget_deferred": True,
                        "budget_deferred_reason": str(exc),
                        "budget_reservation_id": reservation_id,
                    },
                )
            raise UserDistillationBudgetExceeded(
                f"global_llm_budget_deferred:{exc}"
            ) from exc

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
        explicit = bool(projection.get("explicit_owner_statement", False))
        authored = bool(projection.get("owner_authored", False))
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
            semantic_value=str(
                projection.get("cluster_id")
                or stable_id("cluster", str(projection["source_ref_id"]))
            ),
        )
        source_cursor_from, source_cursor_to = parse_cursor_range(
            str(projection.get("cursor_range", ""))
        )
        for card_type in decision.card_types:
            guard()
            mode = (
                "explicit_owner_statement"
                if explicit
                else "owner_authored_material"
                if authored
                else "demonstrated_workflow"
                if card_type == "user_method_playbook"
                else "repeated_usage"
            )
            claim = EvidenceClaim(
                claim_id=make_id("claim"),
                owner_user_id=principal.user_id,
                candidate_anchor=candidate_subject,
                card_type=card_type,
                safe_summary=safe_evidence_summary(decision, projection, card_type),
                evidence_mode=mode,
                claim_basis="explicit_owner_statement" if explicit else "owner_authored" if authored else "observed_pattern",
                cluster_id=cluster_id,
                source_ref_id=str(projection["source_ref_id"]),
                source_generation=int(projection.get("source_generation", 1)),
                source_range_class=str(projection.get("source_range_class", "turn_range")),
                source_hmac_digest=source_digest,
                hmac_key_id=key_id,
                projection_version="user-work-anchor.v2",
                occurred_at=str(projection.get("occurred_at", now_iso())),
                scope_applications=decision.scope_applications,
                coverage=safe_evidence_coverage(projection.get("coverage", {})),
                source_cursor_from=source_cursor_from,
                source_cursor_to=source_cursor_to,
                source_projection_digest=str(projection["projection_digest"]),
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
        # Owner-private is the card's storage/ACL partition, not a work-scope
        # fact. Automatic evidence may only select the project scope projected
        # for this workspace. Without that fact the candidate stays unbound.
        project = self.scope_directory.resolve_workspace_project_scope(
            principal,
            workspace.workspace_id,
        )
        return [
            ScopeApplication(
                scope_ref=project.scope_ref,
                scope_role="primary",
                transfer_basis="current_work_application",
                expected_acl_version=project.acl_version,
                observed_scope_lifecycle_epoch=project.lifecycle_epoch,
            ),
        ]

    def _sanitize_admission_decisions(
        self,
        decisions: list[AdmissionDecision],
        owner_user_id: str,
    ) -> list[AdmissionDecision]:
        allowed_missing = {
            "work_scope",
            "owner_specific",
            "future_use",
            "reuse_horizon",
            "actionability",
            "transfer_safety",
            "governed_scope",
            "owner_specificity_or_repeated_evidence",
            "work_domain",
            "candidate_anchor",
        }
        for decision in decisions:
            if decision.candidate_anchor:
                decision.candidate_anchor = self.store.evidence_subject_ref(
                    owner_user_id=owner_user_id,
                    subject_kind="candidate_anchor",
                    semantic_value=decision.candidate_anchor,
                )
            if decision.status != "rejected":
                decision.reason = "bounded_work_knowledge_admission"
                decision.future_use_questions = categorical_future_use_questions(
                    decision.card_types,
                    decision.work_domain,
                )
                decision.missing_evidence = [
                    item
                    for item in decision.missing_evidence
                    if item in allowed_missing
                ]
        return decisions

    def _validate_projection(self, projection: dict[str, Any], principal: AuthenticatedPrincipal) -> None:
        required = {
            "processing_unit_id",
            "source_ref_id",
            "projection_digest",
            "projection_version",
            "text",
        }
        missing = required - set(projection)
        if missing:
            raise ValueError(f"projection_fields_missing:{','.join(sorted(missing))}")
        if projection.get("projection_version") != "user-work-anchor.v2":
            raise ValueError("user_work_anchor_projection_version_required")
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

    def _existing_card_candidates(
        self,
        owner_user_id: str,
        admission: AdmissionDecision,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for resource_type in admission.card_types:
            candidate_identity = deterministic_candidate_identity(
                owner_user_id=owner_user_id,
                resource_type=resource_type,
                work_domain=admission.work_domain,
                admission_anchor=admission.candidate_anchor,
            )
            value = self.store.find_card_control_by_candidate(
                owner_user_id,
                candidate_identity,
                resource_type,
            )
            if value is None or value.get("lifecycle_status") != "active":
                continue
            results.append(
                {
                    "card_ref_id": stable_id(
                        "card-ref", value["local_resource_id"]
                    ),
                    "resource_type": value["resource_type"],
                    "candidate_anchor": value["candidate_anchor"],
                    "candidate_identity": value["candidate_identity"],
                    "local_resource_id": value["local_resource_id"],
                    "canonical_resource_id": value["canonical_resource_id"],
                }
            )
        return results[:8]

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
    def with_card_types(decision: Any, card_types: list[str]) -> Any:
        from .models import AdmissionDecision

        copied = AdmissionDecision(**{**asdict(decision), "scope_applications": decision.scope_applications})
        copied.card_types = list(card_types)
        return copied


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
    slices = [
        {
            **item,
            "anchor_id": stable_id("anchor", f"{projection_ref_id}:{item['slice_ref']}"),
        }
        for item in engineering_safe_work_slices(str(projection.get("text", "")))
    ]
    return {
        "projection_ref_id": projection_ref_id,
        "safe_slices": slices,
        "occurred_at": projection.get("occurred_at", ""),
        "explicit_owner_statement": bool(projection.get("explicit_owner_statement", False)),
        "owner_authored": bool(projection.get("owner_authored", False)),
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
        return 0, 0
    start, end = int(match.group(1)), int(match.group(2))
    return (start, end) if end >= start else (0, 0)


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


def engineering_safe_work_slices(text: str) -> list[dict[str, str]]:
    """Pre-allocate complete bounded work-only slices from a mixed turn."""

    from .admission import infer_work_domain

    result: list[dict[str, str]] = []
    for index, clause in engineering_projection_clauses(text):
        if deterministic_rejection_reason(clause):
            continue
        for offset in range(0, len(clause), ADMISSION_SAFE_SLICE_CHARS):
            cleaned = clause[offset : offset + ADMISSION_SAFE_SLICE_CHARS]
            if not cleaned:
                continue
            result.append(
                {
                    "slice_ref": stable_id(
                        "safe-slice",
                        f"{index}:{offset}:{cleaned}",
                    ),
                    "text": cleaned,
                    "work_domain_hint": infer_work_domain(cleaned),
                }
            )
    if len(result) > ADMISSION_MAX_SAFE_SLICES:
        raise ValueError("projection_safe_slice_limit_exceeded")
    return result


def engineering_projection_clauses(text: str) -> list[tuple[int, str]]:
    values = [
        (index, item.strip())
        for index, item in enumerate(
            part
            for part in re.split(r"(?<=[。！？!?；;])|\n+", str(text or ""))
            if part.strip()
        )
    ]
    if len(values) > 512:
        raise ValueError("projection_clause_limit_exceeded")
    return values


def deterministic_projection_rejections(projection: dict[str, Any]) -> list[AdmissionDecision]:
    source_digest = str(projection["projection_digest"])
    result: list[AdmissionDecision] = []
    for index, clause in engineering_projection_clauses(str(projection.get("text", ""))):
        reason = deterministic_rejection_reason(clause)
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
        "source_availability": claim.source_availability,
    }


def safe_card_metadata(card: KnowledgeCardDraft) -> dict[str, Any]:
    return {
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


def safe_artifact_candidates(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, str]] = []
    for item in value[:20]:
        if isinstance(item, str) and item:
            result.append({"artifact_candidate_ref": item[:200]})
        elif isinstance(item, dict) and item.get("artifact_candidate_ref"):
            result.append(
                {
                    "artifact_candidate_ref": str(item["artifact_candidate_ref"])[:200],
                    "display_role": str(item.get("display_role", ""))[:100],
                }
            )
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
    coverage_digest = sha256_text(canonical_json(sorted({item.cluster_id for item in evidence})))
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
            "schema_version": "user_knowledge_change.v1",
            "manifest": central_card_manifest(card),
            "acl_partition": {"kind": "owner_private", "owner_user_id": card.owner_user_id},
            "change_kind": "extend" if card.based_on_canonical_resource_id else "create",
            "claim_basis": card.claim_basis,
            "proposed_maintenance_state": card.maintenance_state,
            "owner_action": "none",
            "candidate_match_keys": {
                "anchor": card.candidate_anchor,
                "domain": card.work_domain,
                "problem_types": card.problem_types,
                "question_types": card.question_types,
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
        for relation in card.relation_refs:
            candidate = allowed.get(str(relation.get("target_ref", "")))
            if candidate is None:
                raise ValueError("card_relation_target_outside_candidates")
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
        "problem_types": card.problem_types[:20],
        "question_types": card.question_types[:20],
        "future_use_questions": card.future_use_questions[:10],
        "relation_refs": canonical_safe_relation_refs(card.relation_refs),
        "claim_basis": card.claim_basis,
        "confirmation_state": "inferred",
        "maintenance_state": card.maintenance_state,
        "lifecycle_status": card.lifecycle_status,
    }


def scope_payload(scope: ScopeApplication) -> dict[str, Any]:
    return {
        "scope_ref": scope.scope_ref,
        "scope_role": scope.scope_role,
        "transfer_basis": scope.transfer_basis,
        "expected_acl_version": scope.expected_acl_version,
        "observed_scope_lifecycle_epoch": scope.observed_scope_lifecycle_epoch,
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
    return max(1, min(int(os.environ.get("SHARED_CONTEXT_USER_DISTILLATION_CYCLE_BATCH", "3")), 20))


def cycle_budget_limits() -> dict[str, int]:
    return {
        "max_triage_calls": bounded_positive_env(
            "SHARED_CONTEXT_USER_DISTILLATION_TRIAGE_CALLS_PER_CYCLE",
            2,
            20,
        ),
        "max_deep_calls": bounded_positive_env(
            "SHARED_CONTEXT_USER_DISTILLATION_DEEP_CALLS_PER_CYCLE",
            2,
            20,
        ),
        "max_input_tokens": bounded_positive_env(
            "SHARED_CONTEXT_USER_DISTILLATION_INPUT_TOKENS_PER_CYCLE",
            48_000,
            1_000_000,
        ),
        "max_output_tokens": bounded_positive_env(
            "SHARED_CONTEXT_USER_DISTILLATION_OUTPUT_TOKENS_PER_CYCLE",
            12_000,
            200_000,
        ),
    }


def bounded_positive_env(name: str, default: int, upper: int) -> int:
    try:
        return max(1, min(upper, int(os.environ.get(name, str(default)))))
    except ValueError:
        return default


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


def deep_output_token_limit() -> int:
    return max(
        512,
        min(4000, int(os.environ.get("SHARED_CONTEXT_USER_DISTILLATION_DEEP_OUTPUT_TOKENS", "3000"))),
    )


def daily_budget_limits() -> dict[str, int]:
    return {
        "max_calls_per_day": max(1, int(os.environ.get("SHARED_CONTEXT_USER_DISTILLATION_DAILY_CALLS", "32"))),
        "max_input_tokens_per_day": max(
            1000, int(os.environ.get("SHARED_CONTEXT_USER_DISTILLATION_DAILY_INPUT_TOKENS", "320000"))
        ),
        "max_output_tokens_per_day": max(
            1000, int(os.environ.get("SHARED_CONTEXT_USER_DISTILLATION_DAILY_OUTPUT_TOKENS", "80000"))
        ),
    }
