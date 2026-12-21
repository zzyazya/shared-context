from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, fields, replace
from typing import Any, Callable, Mapping, Protocol

from ...contracts.governance import (
    AuthenticatedPrincipal,
    GovernanceAuthorizationError,
    GovernanceConflictError,
    GovernedScopeDirectory,
)
from ...contracts.artifact_access import (
    artifact_read_grant_directive_digest,
    artifact_read_grant_id,
    artifact_read_grant_withdrawal_digest,
)
from ...contracts.models import LocalPolicies
from ...contracts.paths import ContextPaths
from ...contracts.config import llm_budget_config, load_runtime_config
from ...contracts.utils import now_iso, sha256_text, stable_id
from ...contracts.user_components import (
    apply_canonical_binding_to_local_components,
    bind_canonical_component,
    replace_method_component_section,
)
from ..generated_assets import (
    GeneratedAssetConflictError,
    GeneratedAssetNotFoundError,
    GeneratedProposalConflictError,
    GeneratedProposalOutbox,
    GeneratedProposalReceipt,
    LocalGeneratedAssetRepository,
    proposal_payload_hash,
)
from ..artifact_registry import (
    ArtifactHandle,
    ArtifactPrincipal,
    ArtifactRouteClaim,
    ArtifactRouteView,
    LocalArtifactRegistry,
    artifact_route_view_id,
    workspace_file_canonical_key,
)
from .admission import (
    bounded_float,
    normalize_anchor,
    render_card_markdown,
    sanitize_method_components,
    sanitize_relations,
    string_list,
)
from .components import knowledge_card_from_local_asset
from .engine import (
    build_proposal,
    canonical_safe_method_component_refs,
    safe_card_metadata,
    user_card_central_publication_decision,
)
from .llm import (
    OWNER_DRAFT_MAX_COMPLETION_TOKENS,
    UserDistillationLLM,
    owner_draft_schema,
    user_distillation_input_token_upper_bound,
)
from .models import (
    CARD_TYPES,
    DELETE_EVIDENCE_CANONICAL_CONTROL_FIELDS,
    DELETE_EVIDENCE_LOCAL_CONTROL_FIELDS,
    EVIDENCE_MODES,
    EvidenceClaim,
    KnowledgeCardDraft,
    OwnerKnowledgeCommand,
    ScopeApplication,
    normalize_scope_applications,
)
from .storage import (
    UserDistillationBudgetExceeded,
    UserDistillationConflict,
    UserDistillationSecretUnavailable,
    UserDistillationStore,
    canonical_json,
)


USER_ROUTE_SCOPE = "user_distillation"
CANONICAL_SCOPE_APPLICATION_FIELDS = frozenset(
    {
        "scope_ref",
        "scope_role",
        "transfer_basis",
        "safety_generalization_hash",
    }
)
CANONICAL_SCOPE_ATTESTATION_FIELDS = frozenset(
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
SHA256_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
DEFAULT_RESERVED_EXPLICIT_OWNER_CALLS_PER_DAY = 8
DEFAULT_EXPLICIT_OWNER_INPUT_TOKENS_PER_DAY = 320_000
DEFAULT_EXPLICIT_OWNER_OUTPUT_TOKENS_PER_DAY = 32_000
SAFE_COMMAND_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$")
LOCAL_TARGET_KIND = "local_generated_asset"
CANONICAL_TARGET_KIND = "canonical_generated_asset"
COMPONENT_READ_OPERATIONS = frozenset(
    {"summary", "search", "line_range", "full_text"}
)
POLICY_BLOCKED_WHEN_ROUTE_DISABLED = {
    "teach",
    "correct",
    "confirm",
    "bind_component",
}
CARD_INPUT_FIELDS = {
    "title",
    "summary",
    "work_domain",
    "candidate_anchor",
    "candidate_identity",
    "normalized_candidate",
    "content_body",
    "structured_content",
    "scope_applications",
    "source_workspace_ids",
    "domain_tags",
    "problem_types",
    "question_types",
    "future_use_questions",
    "relation_refs",
    "method_components",
    "extraction_confidence",
    "change_kind",
}
COMPONENT_BIND_GENERATED_RECEIPT_FIELDS = frozenset(
    {
        "proposal_id",
        "proposal_payload_hash",
        "route_scope",
        "owner_user_id",
        "origin_endpoint_id",
        "local_resource_id",
        "local_revision",
        "local_content_hash",
        "outcome",
        "engine_action",
        "route_decision_code",
        "binding_action",
        "canonical_resource_id",
        "accepted_canonical_revision",
        "accepted_canonical_content_hash",
        "input_base_revision",
        "input_base_content_hash",
        "actual_committed_parent",
        "reason",
        "receipt_cursor",
        "completed_at",
    }
)
_LOCAL_COMPONENT_CANONICAL_FIELDS = frozenset(
    {
        "component_ref_id",
        "canonical_artifact_resource_id",
        "canonical_artifact_view_id",
        "canonical_artifact_view_revision",
        "route_scope",
        "governed_scope_ref",
        "expected_canonical_artifact_record_revision",
        "expected_full_content_digest",
    }
)
_LOCAL_COMPONENT_ARTIFACT_FIELDS = frozenset(
    {
        "local_artifact_id",
        "local_binding_id",
        "expected_local_artifact_record_revision",
    }
)
_LOCAL_BIND_COMPONENT_FIELDS = (
    _LOCAL_COMPONENT_CANONICAL_FIELDS
    | _LOCAL_COMPONENT_ARTIFACT_FIELDS
    | frozenset({"expected_component_contract_hash", "content_strategy"})
)
_LOCAL_GRANT_COMPONENT_FIELDS = (
    _LOCAL_COMPONENT_CANONICAL_FIELDS
    | _LOCAL_COMPONENT_ARTIFACT_FIELDS
    | frozenset(
        {
            "access_action",
            "read_operations",
            "expected_grant_id",
            "expected_grant_revision",
            "basis_playbook_grant_id",
        }
    )
)
_LOCAL_WITHDRAW_COMPONENT_FIELDS = (
    _LOCAL_COMPONENT_CANONICAL_FIELDS
    | _LOCAL_COMPONENT_ARTIFACT_FIELDS
    | frozenset(
        {"access_action", "expected_grant_id", "expected_grant_revision"}
    )
)
_CENTRAL_BIND_COMPONENT_FIELDS = _LOCAL_COMPONENT_CANONICAL_FIELDS | frozenset(
    {"expected_component_contract_hash", "content_strategy"}
)
_CENTRAL_GRANT_COMPONENT_FIELDS = _LOCAL_COMPONENT_CANONICAL_FIELDS | frozenset(
    {
        "access_action",
        "read_operations",
        "expected_grant_id",
        "expected_grant_revision",
        "initiating_source_binding_id",
        "initiating_endpoint_installation",
        "basis_playbook_grant_id",
    }
)
_CENTRAL_WITHDRAW_COMPONENT_FIELDS = _LOCAL_COMPONENT_CANONICAL_FIELDS | frozenset(
    {"access_action", "expected_grant_id", "expected_grant_revision"}
)


class CentralOwnerCommandPort(Protocol):
    """Authenticated transport for canonical owner controls.

    Identity is always the separate ``principal`` argument.  Implementations
    must not derive it from ``intent``.
    """

    def submit_owner_command(
        self,
        principal: AuthenticatedPrincipal,
        intent: Mapping[str, Any],
    ) -> dict[str, Any]: ...

    def retry_owner_command(
        self,
        principal: AuthenticatedPrincipal,
        command_id: str,
    ) -> dict[str, Any]: ...

    def owner_deletion_status(self, command_id: str) -> dict[str, Any]: ...

class UserKnowledgeCommandService:
    """Final local Owner Knowledge command boundary for User Distillation."""

    def __init__(
        self,
        paths: ContextPaths,
        *,
        repository: LocalGeneratedAssetRepository,
        proposal_outbox: GeneratedProposalOutbox,
        artifact_registry: LocalArtifactRegistry,
        scope_directory: GovernedScopeDirectory,
        policy_provider: Callable[[], LocalPolicies],
        central_port: CentralOwnerCommandPort | None = None,
        store: UserDistillationStore | None = None,
        llm: UserDistillationLLM | None = None,
    ) -> None:
        self.paths = paths
        self.repository = repository
        self.proposal_outbox = proposal_outbox
        self.artifact_registry = artifact_registry
        self.scope_directory = scope_directory
        self.policy_provider = policy_provider
        self.central_port = central_port
        self.store = store or UserDistillationStore(paths)
        self.llm = llm or UserDistillationLLM()
        self.ack_root = self.store.resource_root / "purge-acknowledgements"
        self.ack_root.mkdir(parents=True, exist_ok=True)

    def submit(
        self,
        principal: AuthenticatedPrincipal,
        intent: Mapping[str, Any],
    ) -> dict[str, Any]:
        self._require_principal(principal)
        command_id = str(intent.get("command_id", ""))
        self._require_command_id(command_id)
        existing = self.store.get_owner_command(command_id)
        command = self._normalize_command(
            principal,
            intent,
            existing_payload=dict(existing.get("payload", {})) if existing else None,
        )
        self.store.submit_owner_command(command)
        current = self.store.get_owner_command(command.command_id)
        if current and current.get("receipt"):
            return self._terminal_response(
                command,
                principal,
                dict(current["receipt"]),
            )

        policies = self.policy_provider()
        policy_rejection = self._policy_rejection_reason(command, policies)
        if policy_rejection:
            return self._complete(command, "rejected", policy_rejection)
        self._set_phase(command, "queued", "")
        try:
            return self._execute(command, principal, policies)
        except (GeneratedAssetConflictError, GeneratedProposalConflictError, UserDistillationConflict, GovernanceConflictError) as exc:
            return self._complete(command, "review_required", str(exc))
        except (
            GeneratedAssetNotFoundError,
            GovernanceAuthorizationError,
            KeyError,
            PermissionError,
            ValueError,
        ) as exc:
            return self._complete(command, "rejected", str(exc))
        except (ConnectionError, TimeoutError, OSError, UserDistillationSecretUnavailable) as exc:
            return self._retryable(command, exc)

    def retry(self, principal: AuthenticatedPrincipal, command_id: str) -> dict[str, Any]:
        self._require_principal(principal)
        self._require_command_id(command_id)
        current = self.store.get_owner_command(command_id)
        if not current or current.get("owner_user_id") != principal.user_id:
            raise FileNotFoundError("owner_command_not_found")
        payload = dict(current["payload"])
        if payload.get("endpoint_id") != principal.endpoint_id:
            raise PermissionError("owner_command_endpoint_mismatch")
        if current.get("receipt"):
            command = self._normalize_command(
                principal,
                payload,
                existing_payload=payload,
            )
            return self._terminal_response(
                command,
                principal,
                dict(current["receipt"]),
            )
        command = self._normalize_command(
            principal,
            payload,
            existing_payload=payload,
        )
        policies = self.policy_provider()
        policy_rejection = self._policy_rejection_reason(command, policies)
        if policy_rejection:
            return self._complete(command, "rejected", policy_rejection)
        try:
            return self._execute(command, principal, policies, retrying=True)
        except (GeneratedAssetConflictError, GeneratedProposalConflictError, UserDistillationConflict, GovernanceConflictError) as exc:
            return self._complete(command, "review_required", str(exc))
        except (
            GeneratedAssetNotFoundError,
            GovernanceAuthorizationError,
            KeyError,
            PermissionError,
            ValueError,
        ) as exc:
            return self._complete(command, "rejected", str(exc))
        except (ConnectionError, TimeoutError, OSError, UserDistillationSecretUnavailable) as exc:
            return self._retryable(command, exc)

    @staticmethod
    def _policy_rejection_reason(
        command: OwnerKnowledgeCommand,
        policies: LocalPolicies,
    ) -> str:
        """Block permission growth while keeping every contraction available.

        ``route_enabled`` controls whether this Route may create or expand User
        knowledge state. ``share_enabled`` applies only when a Playbook grants
        team access to a referenced Artifact component. Revocation, deletion,
        and component-grant withdrawal remain executable after either switch is
        turned off.
        """

        if command.operation == "grant_component_access":
            access_action = str(command.component_control["access_action"])
            if access_action == "withdraw":
                return ""
            if not policies.route_enabled:
                return "route_disabled_for_expansive_owner_operation"
            if not policies.share_enabled:
                return "share_disabled"
            return ""
        if (
            not policies.route_enabled
            and command.operation in POLICY_BLOCKED_WHEN_ROUTE_DISABLED
        ):
            return "route_disabled_for_expansive_owner_operation"
        return ""

    def reconcile_pending(
        self,
        principal: AuthenticatedPrincipal,
        *,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Resume durable component and deletion controls after sync."""

        self._require_principal(principal)
        page_limit = max(1, min(int(limit), 100))
        rows = self.store.list_owner_commands(
            owner_user_id=principal.user_id,
            endpoint_id=principal.endpoint_id,
            phases=["queued", "retryable", "submitted", "deleting"],
            limit=page_limit,
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            if row.get("operation") not in {
                "bind_component",
                "grant_component_access",
                "delete",
                "delete_evidence",
            }:
                continue
            command_id = str(row["command_id"])
            result = self.retry(principal, command_id)
            items.append(
                {
                    "command_id": command_id,
                    "operation": str(row.get("operation", "")),
                    "phase": str(result.get("phase", "terminal")),
                    "outcome": str(result.get("outcome", "")),
                    "reason": str(result.get("reason", "")),
                }
            )
        local_upload_items: list[dict[str, Any]] = []
        remaining = max(0, page_limit - len(items))
        policies = self.policy_provider()
        if (
            remaining
            and policies.route_enabled
            and policies.upload_enabled
            and policies.team_broker_enabled
        ):
            local_only = self.store.list_active_card_controls_by_binding(
                principal.user_id,
                "local_only",
                limit=remaining,
            )
            for control in local_only:
                upload = self._enqueue_local_only_card(principal, control)
                if upload is not None:
                    local_upload_items.append(upload)
        return {
            "status": "ok",
            "considered_count": len(rows) + len(local_upload_items),
            "resumed_count": len(items) + len(local_upload_items),
            "items": items,
            "local_only_uploads": local_upload_items,
            "local_only_upload_count": len(local_upload_items),
        }

    def _enqueue_local_only_card(
        self,
        principal: AuthenticatedPrincipal,
        control: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        local_id = str(control.get("local_resource_id", ""))
        asset = self.repository.get_asset(USER_ROUTE_SCOPE, local_id)
        current = self.repository.read_local_head(USER_ROUTE_SCOPE, local_id)
        if (
            asset is None
            or current is None
            or asset.owner_user_id != principal.user_id
            or int(control.get("local_revision", 0) or 0)
            != current.local_revision
            or str(control.get("local_content_hash", ""))
            != current.local_content_hash
        ):
            raise UserDistillationConflict(
                "local_only_upload_exact_head_conflict"
            )
        revision_manifest = current.route_payload.get("manifest", {})
        owner_edit = current.route_payload.get("owner_action") in {"teach", "correct"}
        for manifest in (revision_manifest, asset.manifest):
            gate = manifest.get("central_publication_gate")
            if gate is None and owner_edit:
                continue
            if not isinstance(gate, Mapping) or gate.get("eligible") is not True:
                self.store.hold_local_revision(control)
                return None
        card = self._card_from_local_asset(
            asset,
            current.content,
            [
                dict(item)
                for item in asset.manifest.get("method_components", [])
                if isinstance(item, Mapping)
            ],
            current.generated_at,
        )
        card.confirmation_state = str(
            control.get("confirmation_state", "inferred")
        )
        card.maintenance_state = str(
            control.get("maintenance_state", "clean")
        )
        card.lifecycle_status = str(
            control.get("lifecycle_status", "active")
        )
        card.based_on_canonical_resource_id = str(
            control.get("canonical_resource_id", "")
        )
        card.based_on_canonical_revision = int(
            control.get("accepted_canonical_revision", 0) or 0
        )
        card.based_on_canonical_content_hash = str(
            control.get("accepted_canonical_content_hash", "")
        )
        binding = self.repository.get_canonical_binding(
            USER_ROUTE_SCOPE,
            local_id,
        )
        if (
            binding.canonical_resource_id
            != card.based_on_canonical_resource_id
            or binding.accepted_canonical_revision
            != card.based_on_canonical_revision
            or binding.accepted_canonical_content_hash
            != card.based_on_canonical_content_hash
        ):
            raise UserDistillationConflict(
                "local_only_upload_canonical_base_conflict"
            )
        card.validate()
        evidence_by_id = {
            claim.claim_id: claim
            for claim in self.store.list_evidence(principal.user_id)
        }
        claim_ids = list(dict.fromkeys(card.evidence_refs))
        evidence = [
            evidence_by_id[claim_id]
            for claim_id in claim_ids
            if claim_id in evidence_by_id
        ]
        if len(evidence) != len(claim_ids) or not evidence:
            raise UserDistillationConflict(
                "local_only_upload_live_evidence_missing"
            )
        if not owner_edit and not user_card_central_publication_decision(card, evidence)["eligible"]:
            self.store.hold_local_revision(control)
            return None
        for scope in card.scope_applications:
            self.scope_directory.authorize_governed_scope(
                principal,
                scope.scope_ref,
                "propose",
                scope.expected_acl_version,
                scope.observed_scope_lifecycle_epoch,
            )
        processing_unit_id = stable_id(
            "local-only-upload",
            f"{local_id}:{current.local_revision}:{current.local_content_hash}",
        )
        proposal = build_proposal(
            card,
            current.local_revision,
            processing_unit_id,
            principal.endpoint_id,
            evidence,
        )
        queued = self.proposal_outbox.enqueue(proposal)
        self.store.record_card_control(
            card,
            current.local_revision,
            current.local_content_hash,
            canonical_resource_id=card.based_on_canonical_resource_id,
            accepted_canonical_revision=card.based_on_canonical_revision,
            accepted_canonical_content_hash=(
                card.based_on_canonical_content_hash
            ),
            binding_status="pending",
        )
        return {
            "local_resource_id": local_id,
            "local_revision": current.local_revision,
            "local_content_hash": current.local_content_hash,
            "proposal_id": queued.proposal_id,
            "proposal_payload_hash": queued.proposal_payload_hash,
            "status": "queued",
        }

    def execute_purge_directive(
        self,
        principal: AuthenticatedPrincipal,
        directive: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Execute one central purge directive and emit a verifiable endpoint ack."""

        self._require_principal(principal)
        command_id = str(directive.get("command_id", ""))
        self._require_command_id(command_id)
        targets = self._normalized_purge_targets(directive.get("target_refs", []))
        expected_digest = sha256_text(
            canonical_json(
                {
                    "command_id": command_id,
                    "endpoint_id": principal.endpoint_id,
                    "target_refs": targets,
                }
            )
        )
        directive_digest = str(directive.get("directive_digest", ""))
        if directive_digest != expected_digest:
            raise PermissionError("purge_directive_digest_invalid")
        ack_path = self.ack_root / f"{command_id}.json"
        existing = self.store.json_store.read_json(ack_path, None)
        if existing:
            if existing.get("directive_digest") != directive_digest:
                raise UserDistillationConflict("purge_directive_command_conflict")
            if existing.get("endpoint_id") != principal.endpoint_id or not self.verify_purge_ack(existing):
                raise UserDistillationConflict("purge_ack_integrity_conflict")
            return existing

        results: list[dict[str, Any]] = []
        evidence_claim_ids: list[str] = []
        for target in targets:
            kind = target["identity_kind"]
            if kind == LOCAL_TARGET_KIND:
                local_id = str(target["local_resource_id"])
                results.append(self._purge_local_target_from_directive(principal, command_id, directive_digest, local_id))
            elif kind == CANONICAL_TARGET_KIND:
                canonical_id = str(target["canonical_resource_id"])
                for asset in self.repository.find_assets_by_canonical_resource_id(USER_ROUTE_SCOPE, canonical_id):
                    if asset.owner_user_id != principal.user_id:
                        continue
                    results.append(
                        self._purge_local_target_from_directive(
                            principal,
                            command_id,
                            directive_digest,
                            asset.local_resource_id,
                        )
                    )
            elif kind == "evidence_claim":
                evidence_claim_ids.append(str(target["evidence_claim_id"]))
        if evidence_claim_ids:
            local_command = self.store.get_owner_command(command_id)
            local_payload = (
                dict(local_command.get("payload", {})) if local_command else {}
            )
            local_delete_evidence = (
                local_command is not None
                and local_command.get("owner_user_id") == principal.user_id
                and local_command.get("operation") == "delete_evidence"
            )
            if local_delete_evidence:
                expected_claim_ids = [
                    str(item)
                    for item in local_payload.get("evidence_claim_ids", [])
                ]
                if sorted(set(expected_claim_ids)) != sorted(
                    set(evidence_claim_ids)
                ):
                    raise UserDistillationConflict(
                        "purge_directive_evidence_claim_set_conflict"
                    )
                expected_ledger_revisions = [
                    int(item)
                    for item in local_payload.get(
                        "expected_ledger_revisions", []
                    )
                ]
                expected_card_controls = [
                    dict(item)
                    for item in local_payload.get(
                        "affected_card_controls", []
                    )
                ]
                if self.store.get_owner_command_effect(
                    command_id,
                    "delete_evidence",
                ) is None:
                    self.store.preflight_delete_evidence_claims(
                        owner_user_id=principal.user_id,
                        claim_ids=expected_claim_ids,
                        expected_ledger_revisions=expected_ledger_revisions,
                        expected_card_controls=expected_card_controls,
                    )
                    self._preflight_delete_evidence_repository(
                        principal,
                        expected_card_controls,
                    )
                evidence_result = self.store.delete_evidence_claims(
                    command_id=command_id,
                    command_payload_hash=str(
                        local_payload["command_payload_hash"]
                    ),
                    owner_user_id=principal.user_id,
                    claim_ids=expected_claim_ids,
                    expected_ledger_revisions=expected_ledger_revisions,
                    expected_card_controls=expected_card_controls,
                )
                local_controls = {
                    str(item["local_resource_id"]): dict(item)
                    for item in local_payload.get(
                        "affected_card_controls", []
                    )
                }
            else:
                evidence_result = self.store.purge_evidence_from_directive(
                    command_id=command_id,
                    directive_digest=directive_digest,
                    owner_user_id=principal.user_id,
                    claim_ids=evidence_claim_ids,
                )
                local_controls = {}
            repository_controls = []
            for local_id in evidence_result.get("affected_local_resource_ids", []):
                if (
                    evidence_result.get("card_maintenance_states", {}).get(
                        str(local_id)
                    )
                    != "needs_refresh"
                ):
                    continue
                expected_generation = (
                    int(
                        local_controls[str(local_id)][
                            "expected_local_head_generation"
                        ]
                    )
                    if str(local_id) in local_controls
                    else self.repository.get_heads(
                        USER_ROUTE_SCOPE,
                        str(local_id),
                    ).generation
                )
                repository_controls.append(
                    self.repository.mark_needs_refresh(
                        USER_ROUTE_SCOPE,
                        str(local_id),
                        expected_generation=expected_generation,
                        command_id=command_id,
                        command_payload_hash=directive_digest,
                    )
                )
            results.append(
                {
                    "evidence_purge": evidence_result,
                    "repository_controls": repository_controls,
                }
            )
        effect_digest = sha256_text(canonical_json(results))
        endpoint_subject_hash = sha256_text(f"{principal.user_id}:{principal.endpoint_id}")
        acknowledgement_digest = sha256_text(
            canonical_json(
                {
                    "command_id": command_id,
                    "endpoint_id": principal.endpoint_id,
                    "endpoint_subject_hash": endpoint_subject_hash,
                    "directive_digest": directive_digest,
                    "effect_digest": effect_digest,
                }
            )
        )
        ack = {
            "command_id": command_id,
            "endpoint_id": principal.endpoint_id,
            "endpoint_subject_hash": endpoint_subject_hash,
            "directive_digest": directive_digest,
            "effect_digest": effect_digest,
            "effect_results": results,
            "acknowledgement_digest": acknowledgement_digest,
            "acknowledged_at": now_iso(),
        }
        self.store.json_store.write_json(ack_path, ack)
        return ack

    @staticmethod
    def verify_purge_ack(ack: Mapping[str, Any]) -> bool:
        effect_results = ack.get("effect_results")
        if not isinstance(effect_results, list):
            return False
        expected_effect_digest = sha256_text(canonical_json(effect_results))
        if expected_effect_digest != ack.get("effect_digest"):
            return False
        expected = sha256_text(
            canonical_json(
                {
                    "command_id": ack.get("command_id", ""),
                    "endpoint_id": ack.get("endpoint_id", ""),
                    "endpoint_subject_hash": ack.get("endpoint_subject_hash", ""),
                    "directive_digest": ack.get("directive_digest", ""),
                    "effect_digest": ack.get("effect_digest", ""),
                }
            )
        )
        return expected == ack.get("acknowledgement_digest")

    def _execute(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        policies: LocalPolicies,
        *,
        retrying: bool = False,
    ) -> dict[str, Any]:
        if command.operation == "teach":
            return self._teach(command, principal, policies)
        if command.operation == "correct" and self._target_kind(command) == LOCAL_TARGET_KIND:
            return self._correct(command, principal, policies)
        if command.operation == "correct" and self._target_kind(command) == CANONICAL_TARGET_KIND:
            return self._correct_canonical(command, principal, policies)
        if command.operation == "review":
            return self._review(command, principal)
        if command.operation == "confirm" and self._target_kind(command) == LOCAL_TARGET_KIND:
            return self._confirm_local(command, principal)
        if command.operation == "delete_evidence":
            return self._delete_evidence(command, principal, retrying=retrying)
        if command.operation == "delete" and self._target_kind(command) == LOCAL_TARGET_KIND:
            return self._delete_local(command, principal)
        if command.operation == "bind_component":
            return self._bind_component(
                command,
                principal,
                policies,
                retrying=retrying,
            )
        if command.operation == "grant_component_access":
            return self._grant_component_access(
                command,
                principal,
                policies,
                retrying=retrying,
            )
        return self._forward_canonical(command, principal, retrying=retrying)

    def _teach(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        resolved_card, pending_reason = self._resolve_owner_card_draft(
            command,
            principal,
            resource_type=command.requested_resource_type,
            base_manifest=None,
            base_content="",
        )
        if pending_reason:
            return self._pending_owner_draft(command, pending_reason)
        allocation = self.store.get_owner_command_effect(command.command_id, "allocate_local_resource")
        if allocation:
            local_id = str(allocation["result"]["local_resource_id"])
        else:
            allocated = {"local_resource_id": self.repository.allocate_local_resource_id()}
            local_id = str(
                self.store.record_owner_command_effect(
                    command.command_id,
                    command.command_payload_hash,
                    "allocate_local_resource",
                    allocated,
                )["local_resource_id"]
            )
        claim_id = self._command_claim_id(command, command.requested_resource_type)
        card = self._build_card(
            command,
            principal,
            local_resource_id=local_id,
            resource_type=command.requested_resource_type,
            base_manifest=None,
            evidence_refs=[claim_id],
            claim_basis="explicit_owner_statement",
            explicit_card=resolved_card,
        )
        claim = self._ensure_command_evidence(command, card, "explicit_owner_statement")
        card.evidence_refs = [claim.claim_id]
        metadata = {**safe_card_metadata(card), "lifecycle_epoch": 1}
        asset = self.repository.create_asset(
            USER_ROUTE_SCOPE,
            card.resource_type,
            principal.user_id,
            local_resource_id=local_id,
            manifest=metadata,
        )
        if asset.manifest != metadata:
            self.repository.update_manifest(
                USER_ROUTE_SCOPE,
                local_id,
                metadata,
                expected_control_revision=asset.control_revision,
            )
        effect_id = stable_id("owner-command-effect", f"{command.command_id}:teach")
        revision = self.repository.append_local_revision(
            USER_ROUTE_SCOPE,
            local_id,
            card.content_body,
            processing_unit_id=effect_id,
            expected_parent_revision=0,
            expected_parent_content_hash="",
            governance_run_id=command.command_id,
            route_payload={"manifest": metadata, "owner_action": "teach"},
            generated_at=command.created_at,
        )
        proposal = self._persist_card_and_maybe_enqueue(
            command,
            principal,
            policies,
            card,
            claim,
            revision.local_revision,
            owner_action="teach",
            change_kind="create",
        )
        heads = self.repository.get_heads(USER_ROUTE_SCOPE, local_id)
        return self._complete(
            command,
            "completed",
            "local_draft_created",
            allocated_local_resource_id=local_id,
            applied_revision=revision.local_revision,
            applied_content_hash=revision.local_content_hash,
            applied_head_generation=heads.generation,
            lifecycle_epoch=1,
            proposal=proposal,
        )

    def _correct(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        local_id = self._local_target_id(command)
        asset = self._owned_active_asset(principal, local_id)
        control = self._owned_card_control(principal, local_id)
        effect_id = stable_id("owner-command-effect", f"{command.command_id}:correct")
        current = self.repository.read_local_head(USER_ROUTE_SCOPE, local_id)
        already_appended = current is not None and current.processing_unit_id == effect_id
        if not already_appended:
            heads = self.repository.get_heads(USER_ROUTE_SCOPE, local_id)
            if heads.generation != command.expected_head_generation:
                raise GeneratedAssetConflictError("generated_head_generation_conflict")
            if int(control["lifecycle_epoch"]) != command.expected_lifecycle_epoch:
                raise UserDistillationConflict("card_lifecycle_epoch_conflict")
            if (
                current is None
                or current.local_revision != command.expected_revision
                or current.local_content_hash != command.expected_content_hash
            ):
                raise GeneratedAssetConflictError("correct_exact_parent_conflict")
        resolved_card, pending_reason = self._resolve_owner_card_draft(
            command,
            principal,
            resource_type=asset.resource_type,
            base_manifest=asset.manifest,
            base_content=current.content if current is not None else "",
        )
        if pending_reason:
            return self._pending_owner_draft(command, pending_reason)
        claim_id = self._command_claim_id(command, asset.resource_type)
        card = self._build_card(
            command,
            principal,
            local_resource_id=local_id,
            resource_type=asset.resource_type,
            base_manifest=asset.manifest,
            evidence_refs=[*list(asset.manifest.get("evidence_refs", [])), claim_id],
            claim_basis="owner_correction",
            explicit_card=resolved_card,
        )
        claim = self._ensure_command_evidence(command, card, "owner_correction")
        card.evidence_refs = list(dict.fromkeys([*card.evidence_refs, claim.claim_id]))
        metadata = {
            **safe_card_metadata(card),
            "domain_tags": card.domain_tags,
            "problem_types": card.problem_types,
            "question_types": card.question_types,
            "relation_refs": card.relation_refs,
            "lifecycle_epoch": int(control["lifecycle_epoch"]),
        }
        revision = self.repository.append_local_revision(
            USER_ROUTE_SCOPE,
            local_id,
            card.content_body,
            processing_unit_id=effect_id,
            expected_parent_revision=command.expected_revision,
            expected_parent_content_hash=command.expected_content_hash,
            governance_run_id=command.command_id,
            route_payload={"manifest": metadata, "owner_action": "correct"},
            generated_at=command.created_at,
        )
        asset = self.repository.get_asset(USER_ROUTE_SCOPE, local_id)
        if asset and asset.manifest != metadata:
            self.repository.update_manifest(
                USER_ROUTE_SCOPE,
                local_id,
                metadata,
                expected_control_revision=asset.control_revision,
            )
        proposal = self._persist_card_and_maybe_enqueue(
            command,
            principal,
            policies,
            card,
            claim,
            revision.local_revision,
            owner_action="correct",
            change_kind=str(resolved_card.get("change_kind", "correct")),
        )
        heads = self.repository.get_heads(USER_ROUTE_SCOPE, local_id)
        return self._complete(
            command,
            "completed",
            "local_correction_draft_created",
            allocated_local_resource_id=local_id,
            applied_revision=revision.local_revision,
            applied_content_hash=revision.local_content_hash,
            applied_head_generation=heads.generation,
            lifecycle_epoch=int(control["lifecycle_epoch"]),
            proposal=proposal,
        )

    def _correct_canonical(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        """Create an exact local correction branch from an owner canonical read."""

        canonical = self._read_canonical_correction_base(command, principal)
        manifest = dict(canonical["revision_card_manifest"])
        scopes = self._canonical_correction_scopes(manifest, principal)
        local_id = self._canonical_correction_local_id(
            command,
            principal,
            str(canonical["canonical_resource_id"]),
        )
        asset = self.repository.get_asset(USER_ROUTE_SCOPE, local_id)
        existing_evidence_refs = [
            str(item)
            for item in (asset.manifest.get("evidence_refs", []) if asset else [])
            if str(item)
            and self.store.get_evidence_control(principal.user_id, str(item))
        ]
        resource_type = str(canonical["resource_type"])
        candidate_anchor = normalize_anchor(
            str(manifest.get("candidate_anchor", ""))
        )
        candidate_identity = str(
            (asset.manifest if asset else {}).get("candidate_identity", "")
        ) or stable_id(
            "sense",
            f"canonical:{principal.user_id}:"
            f"{canonical['canonical_resource_id']}",
        )
        hydration_claim_id = stable_id(
            "claim",
            f"canonical-base:{principal.user_id}:"
            f"{canonical['canonical_resource_id']}:"
            f"{canonical['resolved_revision']}:"
            f"{canonical['content_hash']}",
        )
        key_id, source_digest = self.store.source_hmac_digest(
            owner_user_id=principal.user_id,
            source_ref_id=stable_id(
                "canonical-source",
                str(canonical["canonical_resource_id"]),
            ),
            source_generation=int(canonical["resolved_revision"]),
            cursor_range="canonical-owner-exact-read",
            projection_digest=str(canonical["content_hash"]),
        )
        hydration_claim = EvidenceClaim(
            claim_id=hydration_claim_id,
            owner_user_id=principal.user_id,
            candidate_anchor=self.store.evidence_subject_ref(
                owner_user_id=principal.user_id,
                subject_kind="candidate_anchor",
                semantic_value=candidate_anchor,
            ),
            card_type=resource_type,
            safe_summary="Owner 已读取并选择一个正式工作知识 revision 作为修正依据。",
            evidence_mode="owner_authored_material",
            claim_basis="canonical_owner_revision",
            cluster_id=self.store.evidence_subject_ref(
                owner_user_id=principal.user_id,
                subject_kind="evidence_cluster",
                semantic_value=(
                    f"{canonical['canonical_resource_id']}:"
                    f"{canonical['resolved_revision']}"
                ),
            ),
            episode_id=self.store.evidence_subject_ref(
                owner_user_id=principal.user_id,
                subject_kind="work_episode",
                semantic_value=(
                    f"canonical-owner-base:{canonical['canonical_resource_id']}:"
                    f"{canonical['resolved_revision']}"
                ),
            ),
            episode_boundary_ref=stable_id(
                "canonical-owner-episode",
                (
                    f"{canonical['canonical_resource_id']}:"
                    f"{canonical['resolved_revision']}"
                ),
            ),
            episode_slice_ref=stable_id(
                "canonical-owner-episode",
                (
                    f"{canonical['canonical_resource_id']}:"
                    f"{canonical['resolved_revision']}"
                ),
            ),
            source_ref_id=stable_id(
                "canonical-source",
                str(canonical["canonical_resource_id"]),
            ),
            source_generation=int(canonical["resolved_revision"]),
            source_range_class="canonical_owner_exact_revision",
            source_hmac_digest=source_digest,
            hmac_key_id=key_id,
            projection_version="canonical-owner-base.v1",
            occurred_at=command.created_at,
            scope_applications=scopes,
            created_at=command.created_at,
            updated_at=command.created_at,
        )
        self.store.append_evidence(hydration_claim)
        card = KnowledgeCardDraft(
            local_resource_id=local_id,
            owner_user_id=principal.user_id,
            resource_type=resource_type,
            title=str(manifest.get("title", "")),
            summary=str(manifest.get("summary", "")),
            work_domain=str(manifest.get("work_domain", "")),
            candidate_anchor=candidate_anchor,
            candidate_identity=candidate_identity,
            content_body=str(canonical["content"]),
            scope_applications=scopes,
            evidence_refs=list(
                dict.fromkeys(
                    [*existing_evidence_refs, hydration_claim_id]
                )
            ),
            transferable_application_contexts=string_list(
                manifest.get("transferable_application_contexts"), 12, 80
            ),
            origin_examples=string_list(
                manifest.get("origin_examples"), 12, 80
            ),
            person_specific_delta=str(
                manifest.get("person_specific_delta", "")
            )[:600],
            domain_tags=string_list(manifest.get("domain_tags"), 20, 80),
            problem_types=string_list(
                manifest.get("problem_types"), 20, 100
            ),
            question_types=string_list(
                manifest.get("question_types"), 20, 80
            ),
            future_use_questions=string_list(
                manifest.get("future_use_questions"), 10, 240
            ),
            relation_refs=self._local_relations_from_canonical(
                manifest.get("relation_refs", [])
            ),
            method_components=self._local_components_from_canonical(
                manifest.get("method_component_refs", [])
            ),
            claim_basis="canonical_owner_revision",
            confirmation_state=str(
                canonical.get("confirmation_state", "inferred")
            ),
            maintenance_state=str(
                canonical.get("maintenance_state", "clean")
            ),
            lifecycle_status="active",
            extraction_confidence=1.0,
            based_on_canonical_resource_id=str(
                canonical["canonical_resource_id"]
            ),
            based_on_canonical_revision=int(canonical["resolved_revision"]),
            based_on_canonical_content_hash=str(canonical["content_hash"]),
            created_at=command.created_at,
        )
        card.validate()
        local_manifest = {
            **safe_card_metadata(card),
            "domain_tags": card.domain_tags,
            "problem_types": card.problem_types,
            "question_types": card.question_types,
            "relation_refs": card.relation_refs,
            "lifecycle_epoch": 1,
        }
        _asset, base_revision, _binding = self.repository.attach_canonical_base(
            USER_ROUTE_SCOPE,
            local_id,
            resource_type,
            principal.user_id,
            canonical_resource_id=str(canonical["canonical_resource_id"]),
            exact_canonical_revision=int(canonical["resolved_revision"]),
            exact_canonical_content_hash=str(canonical["content_hash"]),
            content=str(canonical["content"]),
            manifest=local_manifest,
            attachment_id=command.command_id,
        )
        control = self.store.record_card_control(
            card,
            base_revision.local_revision,
            base_revision.local_content_hash,
            canonical_resource_id=str(canonical["canonical_resource_id"]),
            accepted_canonical_revision=int(canonical["resolved_revision"]),
            accepted_canonical_content_hash=str(canonical["content_hash"]),
            binding_status="bound",
        )
        local_heads = self.repository.get_heads(USER_ROUTE_SCOPE, local_id)
        local_command = replace(
            command,
            target_resource_ref={
                "identity_kind": LOCAL_TARGET_KIND,
                "local_resource_id": local_id,
            },
            expected_revision=base_revision.local_revision,
            expected_content_hash=base_revision.local_content_hash,
            expected_head_generation=local_heads.generation,
            expected_lifecycle_epoch=int(control["lifecycle_epoch"]),
        )
        return self._correct(local_command, principal, policies)

    def _canonical_correction_scopes(
        self,
        manifest: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> list[ScopeApplication]:
        """Rehydrate only exact governed scope facts from a formal revision."""

        raw_applications = manifest.get("governed_scope_applications")
        raw_attestations = manifest.get("scope_application_attestations")
        if (
            not isinstance(raw_applications, list)
            or not raw_applications
            or len(raw_applications) > 20
        ):
            raise GeneratedAssetConflictError(
                "canonical_correct_scope_applications_missing"
            )
        if (
            not isinstance(raw_attestations, list)
            or not raw_attestations
            or len(raw_attestations) > 20
        ):
            raise GeneratedAssetConflictError(
                "canonical_correct_scope_attestations_missing"
            )

        applications: dict[str, dict[str, str]] = {}
        for raw in raw_applications:
            if not isinstance(raw, Mapping) or set(raw) != set(
                CANONICAL_SCOPE_APPLICATION_FIELDS
            ):
                raise GeneratedAssetConflictError(
                    "canonical_correct_scope_application_schema_invalid"
                )
            if any(not isinstance(raw[field], str) for field in raw):
                raise GeneratedAssetConflictError(
                    "canonical_correct_scope_application_schema_invalid"
                )
            application = {field: str(raw[field]) for field in raw}
            scope_ref = application["scope_ref"]
            role = application["scope_role"]
            transfer = application["transfer_basis"]
            safety_hash = application["safety_generalization_hash"]
            if not scope_ref or scope_ref in applications:
                raise GeneratedAssetConflictError(
                    "canonical_correct_scope_application_identity_invalid"
                )
            if role not in {"primary", "applicable"} or transfer not in {
                "current_work_application",
                "repeated_cross_task",
                "explicit_owner_transfer",
                "route_team_publication",
            }:
                raise GeneratedAssetConflictError(
                    "canonical_correct_scope_application_semantics_invalid"
                )
            if transfer == "current_work_application" and role != "primary":
                raise GeneratedAssetConflictError(
                    "canonical_correct_scope_application_semantics_invalid"
                )
            if (
                (transfer != "current_work_application" and not safety_hash)
                or (safety_hash and SHA256_DIGEST.fullmatch(safety_hash) is None)
            ):
                raise GeneratedAssetConflictError(
                    "canonical_correct_scope_application_semantics_invalid"
                )
            applications[scope_ref] = application

        primary = [
            value
            for value in applications.values()
            if value["scope_role"] == "primary"
        ]
        if len(primary) != 1 or primary[0]["transfer_basis"] != (
            "route_team_publication"
        ):
            raise GeneratedAssetConflictError(
                "canonical_correct_primary_scope_invalid"
            )

        attestations: dict[str, Mapping[str, Any]] = {}
        for raw in raw_attestations:
            if not isinstance(raw, Mapping) or set(raw) != set(
                CANONICAL_SCOPE_ATTESTATION_FIELDS
            ):
                raise GeneratedAssetConflictError(
                    "canonical_correct_scope_attestation_schema_invalid"
                )
            scope_ref = raw.get("scope_ref")
            if (
                not isinstance(scope_ref, str)
                or not scope_ref
                or scope_ref in attestations
            ):
                raise GeneratedAssetConflictError(
                    "canonical_correct_scope_attestation_identity_invalid"
                )
            for field in (
                "scope_ref",
                "scope_role",
                "transfer_basis",
                "safety_generalization_hash",
                "coverage_digest",
                "evidence_mode",
            ):
                if not isinstance(raw[field], str):
                    raise GeneratedAssetConflictError(
                        "canonical_correct_scope_attestation_schema_invalid"
                    )
            for field in (
                "expected_acl_version",
                "observed_scope_lifecycle_epoch",
                "evidence_count",
            ):
                if isinstance(raw[field], bool) or not isinstance(
                    raw[field], int
                ):
                    raise GeneratedAssetConflictError(
                        "canonical_correct_scope_attestation_schema_invalid"
                    )
            if (
                int(raw["expected_acl_version"]) < 1
                or int(raw["observed_scope_lifecycle_epoch"]) < 1
                or int(raw["evidence_count"]) < 1
                or raw["evidence_mode"] not in EVIDENCE_MODES
                or SHA256_DIGEST.fullmatch(raw["coverage_digest"]) is None
            ):
                raise GeneratedAssetConflictError(
                    "canonical_correct_scope_attestation_semantics_invalid"
                )
            application = applications.get(scope_ref)
            if application is None or any(
                str(raw[field]) != application[field]
                for field in (
                    "scope_role",
                    "transfer_basis",
                    "safety_generalization_hash",
                )
            ):
                raise GeneratedAssetConflictError(
                    "canonical_correct_scope_attestation_application_mismatch"
                )
            attestations[scope_ref] = raw

        if set(attestations) != set(applications):
            raise GeneratedAssetConflictError(
                "canonical_correct_scope_attestation_application_mismatch"
            )

        scopes: list[ScopeApplication] = []
        for scope_ref, application in applications.items():
            attestation = attestations[scope_ref]
            scope = ScopeApplication(
                scope_ref=scope_ref,
                scope_role=application["scope_role"],
                transfer_basis=application["transfer_basis"],
                safety_generalization_hash=application[
                    "safety_generalization_hash"
                ],
                expected_acl_version=int(
                    attestation["expected_acl_version"]
                ),
                observed_scope_lifecycle_epoch=int(
                    attestation["observed_scope_lifecycle_epoch"]
                ),
            )
            scope.validate()
            self.scope_directory.authorize_governed_scope(
                principal,
                scope.scope_ref,
                "propose",
                scope.expected_acl_version,
                scope.observed_scope_lifecycle_epoch,
            )
            scopes.append(scope)
        return scopes

    def _read_canonical_correction_base(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        if self.central_port is None:
            raise ConnectionError("central_owner_command_port_unavailable")
        canonical_id = str(
            command.target_resource_ref.get("canonical_resource_id", "")
        )
        result = self.central_port.submit_owner_command(
            principal,
            {
                "command_id": stable_id(
                    "canonical-correction-review",
                    command.command_id,
                ),
                "operation": "review",
                "target_resource_ref": {
                    "identity_kind": CANONICAL_TARGET_KIND,
                    "canonical_resource_id": canonical_id,
                },
                "expected_revision": command.expected_revision,
                "expected_content_hash": command.expected_content_hash,
            },
        )
        review = result.get("review") if isinstance(result, Mapping) else None
        if (
            not isinstance(result, Mapping)
            or result.get("outcome") != "completed"
            or not isinstance(review, Mapping)
            or review.get("status") != "readable_now"
        ):
            raise ConnectionError("canonical_owner_exact_read_invalid")
        if (
            str(review.get("canonical_resource_id", "")) != canonical_id
            or int(review.get("resolved_revision", 0) or 0)
            != command.expected_revision
            or str(review.get("content_hash", ""))
            != command.expected_content_hash
        ):
            raise GeneratedAssetConflictError(
                "canonical_correct_exact_revision_conflict"
            )
        heads = review.get("heads")
        manifest_record = review.get("manifest")
        if not isinstance(heads, Mapping) or not isinstance(
            manifest_record,
            Mapping,
        ):
            raise GeneratedAssetConflictError(
                "canonical_correct_control_snapshot_missing"
            )
        if int(heads.get("generation", 0) or 0) != int(
            command.expected_head_generation
        ):
            raise GeneratedAssetConflictError(
                "canonical_head_generation_conflict"
            )
        if int(manifest_record.get("lifecycle_epoch", 0) or 0) != int(
            command.expected_lifecycle_epoch
        ):
            raise GeneratedAssetConflictError(
                "canonical_lifecycle_epoch_conflict"
            )
        scope_ref = str(review.get("scope_ref", ""))
        grant_id = str(review.get("grant_id", ""))
        partition = dict(manifest_record.get("acl_partition", {}))
        current_grant = dict(
            dict(heads.get("latest_shared", {})).get(grant_id, {})
        )
        if (
            partition.get("kind") != "project"
            or not scope_ref
            or scope_ref != partition.get("scope_ref")
            or not grant_id
            or current_grant.get("scope_ref") != scope_ref
            or current_grant.get("state")
            not in {"active", "needs_refresh"}
            or int(current_grant.get("canonical_revision", 0) or 0)
            != command.expected_revision
            or str(current_grant.get("canonical_content_hash", ""))
            != command.expected_content_hash
        ):
            raise GeneratedAssetConflictError(
                "canonical_correct_current_grant_conflict"
            )
        manifest = review.get("revision_card_manifest")
        if not isinstance(manifest, Mapping):
            raise GeneratedAssetConflictError(
                "canonical_correct_revision_manifest_missing"
            )
        if (
            str(manifest_record.get("owner_user_id", ""))
            != principal.user_id
            or str(manifest.get("owner_user_id", "")) != principal.user_id
            or str(manifest.get("route_scope", "")) != USER_ROUTE_SCOPE
            or str(manifest_record.get("resource_type", "")) not in CARD_TYPES
            or str(manifest.get("resource_type", ""))
            != str(manifest_record.get("resource_type", ""))
        ):
            raise PermissionError("canonical_correct_owner_or_type_conflict")
        content = review.get("content")
        if (
            not isinstance(content, str)
            or not content
            or sha256_text(content) != command.expected_content_hash
        ):
            raise GeneratedAssetConflictError(
                "canonical_correct_content_hash_conflict"
            )
        return dict(review)

    def _canonical_correction_local_id(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        canonical_resource_id: str,
    ) -> str:
        assets = sorted(
            (
                asset
                for asset in self.repository.find_assets_by_canonical_resource_id(
                    USER_ROUTE_SCOPE,
                    canonical_resource_id,
                )
                if asset.owner_user_id == principal.user_id
                and asset.manifest.get("lifecycle_status", "active")
                == "active"
            ),
            key=lambda item: item.local_resource_id,
        )
        exact = [
            asset
            for asset in assets
            if (
                binding := self.repository.get_canonical_binding(
                    USER_ROUTE_SCOPE,
                    asset.local_resource_id,
                )
            ).accepted_canonical_revision
            == command.expected_revision
            and binding.accepted_canonical_content_hash
            == command.expected_content_hash
        ]
        if exact:
            return exact[0].local_resource_id
        if assets:
            return assets[0].local_resource_id
        projected = stable_id(
            "canonical-base",
            f"{principal.user_id}:{canonical_resource_id}",
        )
        if self.repository.get_tombstone(USER_ROUTE_SCOPE, projected):
            return stable_id(
                "canonical-base",
                f"{principal.user_id}:{canonical_resource_id}:"
                f"{command.command_id}",
            )
        return projected

    @staticmethod
    def _local_components_from_canonical(value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            raise ValueError("canonical_method_component_refs_invalid")
        copied = [dict(item) for item in value if isinstance(item, Mapping)]
        components = sanitize_method_components(copied)
        by_ref = {
            str(item.get("component_ref_id", "")): item
            for item in copied
        }
        for component in components:
            raw = by_ref.get(str(component.get("component_ref_id", "")), {})
            target = raw.get("component_target", {})
            if not isinstance(target, Mapping):
                continue
            kind = str(target.get("kind", ""))
            if kind == "canonical_artifact_view" and all(
                target.get(key)
                for key in (
                    "canonical_artifact_resource_id",
                    "canonical_artifact_view_id",
                    "canonical_view_revision",
                    "route_scope",
                    "governed_scope_ref",
                )
            ):
                component["artifact_ref"] = {
                    "identity_kind": "canonical_artifact",
                    "canonical_resource_id": str(
                        target["canonical_artifact_resource_id"]
                    ),
                    "canonical_view_id": str(
                        target["canonical_artifact_view_id"]
                    ),
                    "canonical_view_revision": int(
                        target["canonical_view_revision"]
                    ),
                    "route_scope": str(target["route_scope"]),
                    "governed_scope_ref": str(
                        target["governed_scope_ref"]
                    ),
                }
                component["resolution_state"] = "resolved"
            elif kind == "endpoint_scoped_binding_ref" and target.get(
                "binding_ref"
            ):
                component["artifact_ref"] = {
                    "identity_kind": "endpoint_scoped_binding",
                    "binding_ref": str(target["binding_ref"]),
                }
                component["resolution_state"] = "resolved"
        return components

    @staticmethod
    def _local_relations_from_canonical(value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            raise ValueError("canonical_relation_refs_invalid")
        relations: list[dict[str, Any]] = []
        for raw in value[:20]:
            if not isinstance(raw, Mapping):
                continue
            target = raw.get("target", {})
            if not isinstance(target, Mapping):
                continue
            target_ref = str(
                target.get("canonical_resource_id")
                or target.get("contract_ref")
                or ""
            )
            if not target_ref:
                continue
            relations.append(
                {
                    "relation_type": str(raw.get("relation_type", "")),
                    "target_ref": target_ref,
                    "resolved_target": dict(target),
                }
            )
        return relations

    def _persist_card_and_maybe_enqueue(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        policies: LocalPolicies,
        card: KnowledgeCardDraft,
        claim: EvidenceClaim,
        local_revision: int,
        *,
        owner_action: str,
        change_kind: str,
    ) -> dict[str, Any]:
        binding = self.repository.get_canonical_binding(USER_ROUTE_SCOPE, card.local_resource_id)
        card.based_on_canonical_resource_id = binding.canonical_resource_id
        card.based_on_canonical_revision = binding.accepted_canonical_revision
        card.based_on_canonical_content_hash = binding.accepted_canonical_content_hash
        should_upload = policies.upload_enabled and policies.team_broker_enabled
        self.store.record_card_control(
            card,
            local_revision,
            card.content_hash,
            canonical_resource_id=binding.canonical_resource_id,
            accepted_canonical_revision=binding.accepted_canonical_revision,
            accepted_canonical_content_hash=binding.accepted_canonical_content_hash,
            binding_status="pending" if should_upload else "local_only",
        )
        if not should_upload:
            return {"status": "local_only"}
        proposal = build_proposal(
            card,
            local_revision,
            stable_id("owner-command-proposal", command.command_id),
            principal.endpoint_id,
            [claim],
        )
        proposal["submitted_at"] = command.created_at
        proposal["route_payload"]["owner_action"] = owner_action
        proposal["route_payload"]["claim_basis"] = card.claim_basis
        proposal["route_payload"]["change_kind"] = change_kind
        proposal["proposal_payload_hash"] = proposal_payload_hash(proposal)
        queued = self.proposal_outbox.enqueue(proposal)
        return {
            "status": "queued",
            "proposal_id": queued.proposal_id,
            "proposal_payload_hash": queued.proposal_payload_hash,
        }

    def _confirm_local(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        local_id = self._local_target_id(command)
        committed = self.store.get_owner_command_effect(
            command.command_id,
            "confirm_local_card",
        )
        if committed:
            if committed["command_payload_hash"] != command.command_payload_hash:
                raise UserDistillationConflict(
                    "owner_command_effect_payload_conflict"
                )
            effect = dict(committed["result"])
            self._validate_confirm_local_effect(command, local_id, effect)
            self._owned_card_control(principal, local_id)
            return self._finish_confirm_local(command, principal, local_id, effect)

        asset = self._owned_active_asset(principal, local_id)
        control = self._owned_card_control(principal, local_id)
        if control["lifecycle_status"] != "active":
            raise UserDistillationConflict("card_control_inactive")
        if int(control["lifecycle_epoch"]) != command.expected_lifecycle_epoch:
            raise UserDistillationConflict("card_lifecycle_epoch_conflict")
        if int(control["head_generation"]) != command.expected_head_generation:
            raise UserDistillationConflict("card_head_generation_conflict")
        exact_revision = self.repository.read_local_revision(
            USER_ROUTE_SCOPE,
            local_id,
            command.expected_revision,
            command.expected_content_hash,
        )
        if exact_revision is None or command.expected_revision > int(
            control["local_revision"]
        ):
            raise UserDistillationConflict("card_exact_revision_conflict")
        heads = self.repository.confirm_local_revision(
            USER_ROUTE_SCOPE,
            local_id,
            command.expected_revision,
            command.expected_content_hash,
            expected_generation=command.expected_head_generation,
            command_id=command.command_id,
            command_payload_hash=command.command_payload_hash,
        )
        effect = self.store.confirm_card_control(
            command_id=command.command_id,
            command_payload_hash=command.command_payload_hash,
            owner_user_id=principal.user_id,
            local_resource_id=local_id,
            exact_revision=command.expected_revision,
            exact_content_hash=command.expected_content_hash,
            expected_head_generation=command.expected_head_generation,
            expected_lifecycle_epoch=command.expected_lifecycle_epoch,
            applied_head_generation=heads.generation,
        )
        self._validate_confirm_local_effect(command, local_id, effect)
        return self._finish_confirm_local(command, principal, local_id, effect)

    @staticmethod
    def _validate_confirm_local_effect(
        command: OwnerKnowledgeCommand,
        local_id: str,
        effect: Mapping[str, Any],
    ) -> None:
        if (
            str(effect.get("local_resource_id", "")) != local_id
            or int(effect.get("applied_revision", 0) or 0)
            != command.expected_revision
            or str(effect.get("applied_content_hash", ""))
            != command.expected_content_hash
            or int(effect.get("lifecycle_epoch", 0) or 0)
            != command.expected_lifecycle_epoch
        ):
            raise UserDistillationConflict("confirm_local_effect_conflict")
        applied_generation = int(effect.get("applied_head_generation", -1))
        if applied_generation not in {
            command.expected_head_generation,
            command.expected_head_generation + 1,
        }:
            raise UserDistillationConflict("confirm_local_effect_conflict")

    def _finish_confirm_local(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        local_id: str,
        effect: Mapping[str, Any],
    ) -> dict[str, Any]:
        asset_now = self.repository.get_asset(USER_ROUTE_SCOPE, local_id)
        if asset_now and asset_now.owner_user_id != principal.user_id:
            raise PermissionError("local_user_knowledge_target_forbidden")
        if (
            asset_now
            and asset_now.manifest.get("lifecycle_status", "active") == "active"
            and asset_now.manifest.get("confirmation_state")
            != str(effect["confirmation_state"])
        ):
            manifest = {
                **asset_now.manifest,
                "confirmation_state": str(effect["confirmation_state"]),
            }
            self.repository.update_manifest(
                USER_ROUTE_SCOPE,
                local_id,
                manifest,
                expected_control_revision=asset_now.control_revision,
            )
        return self._complete(
            command,
            "completed",
            "exact_local_revision_confirmed",
            **dict(effect),
        )

    def _review(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        if self._target_kind(command) == CANONICAL_TARGET_KIND:
            return self._forward_canonical(command, principal)
        local_id = self._local_target_id(command)
        asset = self.repository.get_asset(USER_ROUTE_SCOPE, local_id)
        if not asset or asset.owner_user_id != principal.user_id:
            raise PermissionError("local_user_knowledge_target_forbidden")
        control = self._owned_card_control(principal, local_id)
        heads = self.repository.get_heads(USER_ROUTE_SCOPE, local_id)
        revision = None
        if command.expected_revision:
            revision = self.repository.read_local_revision(
                USER_ROUTE_SCOPE,
                local_id,
                command.expected_revision,
                command.expected_content_hash,
            )
        elif heads.latest_local:
            revision = self.repository.read_local_revision(
                USER_ROUTE_SCOPE,
                local_id,
                heads.latest_local.revision,
                heads.latest_local.content_hash,
            )
        if revision is None:
            raise GeneratedAssetNotFoundError("local_review_revision_not_found")
        durable = self._complete(
            command,
            "completed",
            "local_card_reviewed",
            review_selector={
                "identity_kind": LOCAL_TARGET_KIND,
                "local_resource_id": local_id,
                "exact_revision": revision.local_revision,
                "content_hash": revision.local_content_hash,
            },
        )
        return {
            **durable,
            "review": self._local_review_payload(
                principal,
                dict(durable["review_selector"]),
            ),
        }

    def _local_review_payload(
        self,
        principal: AuthenticatedPrincipal,
        selector: Mapping[str, Any],
    ) -> dict[str, Any]:
        if set(selector) != {
            "identity_kind",
            "local_resource_id",
            "exact_revision",
            "content_hash",
        } or selector.get("identity_kind") != LOCAL_TARGET_KIND:
            raise UserDistillationConflict("local_review_selector_invalid")
        local_id = str(selector.get("local_resource_id", ""))
        exact_revision = int(selector.get("exact_revision", 0) or 0)
        content_hash = str(selector.get("content_hash", ""))
        if not local_id or exact_revision < 1 or not SHA256_DIGEST.fullmatch(
            content_hash
        ):
            raise UserDistillationConflict("local_review_selector_invalid")
        asset = self.repository.get_asset(USER_ROUTE_SCOPE, local_id)
        if not asset or asset.owner_user_id != principal.user_id:
            raise PermissionError("local_user_knowledge_target_forbidden")
        control = self._owned_card_control(principal, local_id)
        revision = self.repository.read_local_revision(
            USER_ROUTE_SCOPE,
            local_id,
            exact_revision,
            content_hash,
        )
        if revision is None:
            raise GeneratedAssetNotFoundError("local_review_revision_not_found")
        evidence = self.store.list_evidence(
            principal.user_id,
            self.store.evidence_subject_ref(
                owner_user_id=principal.user_id,
                subject_kind="candidate_anchor",
                semantic_value=str(control.get("candidate_anchor", "")),
            ),
            str(control.get("resource_type", "")),
            include_discarded=True,
        )
        return {
            "local_resource_id": local_id,
            "resource_type": asset.resource_type,
            "manifest": asset.manifest,
            "heads": asdict(
                self.repository.get_heads(USER_ROUTE_SCOPE, local_id)
            ),
            "control": control,
            "revision": {
                "local_revision": revision.local_revision,
                "local_content_hash": revision.local_content_hash,
                "content": revision.content,
            },
            "evidence": [
                {
                    "claim_id": item.claim_id,
                    "safe_summary": item.safe_summary,
                    "evidence_mode": item.evidence_mode,
                    "source_availability": item.source_availability,
                    "ledger_state": item.ledger_state,
                }
                for item in evidence
            ],
        }

    def _delete_evidence(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        *,
        retrying: bool = False,
    ) -> dict[str, Any]:
        local_result = self.store.get_owner_command_effect(
            command.command_id,
            "delete_evidence",
        )
        if local_result is None:
            self.store.preflight_delete_evidence_claims(
                owner_user_id=principal.user_id,
                claim_ids=command.evidence_claim_ids,
                expected_ledger_revisions=command.expected_ledger_revisions,
                expected_card_controls=command.affected_card_controls,
            )
            self._preflight_delete_evidence_repository(
                principal,
                command.affected_card_controls,
            )

        central_result = self._call_central(
            command,
            principal,
            retrying=retrying,
        )
        outcome = str(central_result.get("outcome", ""))
        if outcome:
            deletion_status = self._refresh_deletion_status(command)
            if outcome != "completed":
                return self._complete(
                    command,
                    outcome,
                    str(
                        central_result.get(
                            "reason", "central_evidence_control_failed"
                        )
                    ),
                    central_command_receipt=central_result,
                    deletion_status=deletion_status,
                )
            local_result = self.store.get_owner_command_effect(
                command.command_id,
                "delete_evidence",
            )
            if local_result is None:
                return self._set_phase(
                    command,
                    "deleting",
                    "local_evidence_purge_directive_pending",
                )
            return self._complete(
                command,
                "completed",
                str(
                    central_result.get(
                        "reason",
                        "central_and_local_evidence_purge_completed",
                    )
                ),
                deletion=dict(local_result["result"]),
                central_command_receipt=central_result,
                deletion_status=deletion_status,
            )
        self.store.record_deletion_status(command.command_id, central_result)
        return self._set_phase(
            command,
            "deleting",
            "central_evidence_control_committed_purge_pending",
        )

    def _preflight_delete_evidence_repository(
        self,
        principal: AuthenticatedPrincipal,
        controls: list[dict[str, Any]],
    ) -> None:
        for expected in controls:
            local_id = str(expected["local_resource_id"])
            asset = self._owned_active_asset(principal, local_id)
            if asset.owner_user_id != principal.user_id:
                raise PermissionError("local_user_knowledge_target_forbidden")
            expected_generation = int(
                expected["expected_local_head_generation"]
            )
            heads = self.repository.get_heads(USER_ROUTE_SCOPE, local_id)
            if heads.generation != expected_generation:
                raise GeneratedAssetConflictError(
                    "generated_head_generation_conflict"
                )
            revision = self.repository.read_local_head(
                USER_ROUTE_SCOPE,
                local_id,
            )
            if (
                revision is None
                or revision.local_revision
                != int(expected["exact_local_revision"])
                or revision.local_content_hash
                != str(expected["exact_local_content_hash"])
            ):
                raise GeneratedAssetConflictError(
                    "generated_exact_local_revision_conflict"
                )

    def _delete_local(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        local_id = self._local_target_id(command)
        asset = self.repository.get_asset(USER_ROUTE_SCOPE, local_id)
        if not asset or asset.owner_user_id != principal.user_id:
            raise PermissionError("local_user_knowledge_target_forbidden")
        control = self._owned_card_control(principal, local_id)
        tombstone = self.repository.get_tombstone(USER_ROUTE_SCOPE, local_id)
        if tombstone:
            if (
                tombstone.get("command_id") != command.command_id
                or tombstone.get("command_payload_hash") != command.command_payload_hash
            ):
                raise GeneratedAssetConflictError("generated_asset_already_tombstoned")
        else:
            if asset.manifest.get("lifecycle_status", "active") != "active":
                raise GeneratedAssetConflictError("generated_asset_inactive")
            if control["lifecycle_status"] != "active":
                raise UserDistillationConflict("card_control_inactive")
            if int(control["lifecycle_epoch"]) != command.expected_lifecycle_epoch:
                raise UserDistillationConflict("card_lifecycle_epoch_conflict")
            if int(control["head_generation"]) != command.expected_head_generation:
                raise UserDistillationConflict("card_head_generation_conflict")
            if (
                int(control["local_revision"]) != command.expected_revision
                or control["local_content_hash"] != command.expected_content_hash
            ):
                raise UserDistillationConflict("card_exact_revision_conflict")
            tombstone = self.repository.tombstone_asset(
                USER_ROUTE_SCOPE,
                local_id,
                owner_user_id=principal.user_id,
                exact_revision=command.expected_revision,
                exact_content_hash=command.expected_content_hash,
                expected_generation=command.expected_head_generation,
                expected_lifecycle_epoch=command.expected_lifecycle_epoch,
                command_id=command.command_id,
                command_payload_hash=command.command_payload_hash,
            )
        try:
            return self._finish_local_delete(command, principal, local_id, tombstone)
        except Exception as exc:
            current = self.store.get_owner_command(command.command_id)
            if current and current.get("receipt"):
                return dict(current["receipt"])
            return self._set_phase(
                command,
                "deleting",
                f"{type(exc).__name__}:{exc}",
            )

    def _finish_local_delete(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        local_id: str,
        tombstone: Mapping[str, Any],
    ) -> dict[str, Any]:
        card_tombstone = self.store.tombstone_card_control(
            command_id=command.command_id,
            command_payload_hash=command.command_payload_hash,
            owner_user_id=principal.user_id,
            local_resource_id=local_id,
            exact_revision=command.expected_revision,
            exact_content_hash=command.expected_content_hash,
            expected_head_generation=command.expected_head_generation,
            expected_lifecycle_epoch=command.expected_lifecycle_epoch,
            applied_head_generation=int(tombstone["head_generation"]),
            applied_lifecycle_epoch=int(tombstone["lifecycle_epoch"]),
            card_evidence_mode=command.card_evidence_mode,
        )
        proposal_purge = self.proposal_outbox.purge_local_resource_payloads(local_id)
        purge = self.repository.purge_tombstoned_asset(
            USER_ROUTE_SCOPE,
            local_id,
            command_id=command.command_id,
            command_payload_hash=command.command_payload_hash,
        )
        self.store.redact_owner_commands_for_local_resource(
            principal.user_id,
            local_id,
            excluding_command_id="",
        )
        deletion_status = {
            "command_id": command.command_id,
            "central_control": "not_applicable",
            "central_content_purge": "not_applicable",
            "initiating_endpoint_purge": "completed",
            "target_refs": [command.target_resource_ref],
            "updated_at": now_iso(),
        }
        self.store.record_deletion_status(command.command_id, deletion_status)
        return self._complete(
            command,
            "completed",
            "local_card_tombstoned_and_purged",
            applied_head_generation=int(tombstone["head_generation"]),
            lifecycle_epoch=int(tombstone["lifecycle_epoch"]),
            deletion_status_ref=command.command_id,
            card_control=card_tombstone,
            purge=purge,
            proposal_purge=proposal_purge,
        )

    def _bind_component(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        policies: LocalPolicies,
        *,
        retrying: bool,
    ) -> dict[str, Any]:
        if self._target_kind(command) != CANONICAL_TARGET_KIND:
            raise ValueError("canonical_playbook_target_required")
        resolved_control, pending = self._prepare_component_artifact(
            command,
            principal,
            policies,
        )
        if pending is not None:
            return pending
        assert resolved_control is not None
        result = self._call_central(
            command,
            principal,
            retrying=retrying,
            intent_override=self._central_component_intent(
                command,
                resolved_control,
            ),
        )
        if result.get("outcome"):
            outcome = str(result["outcome"])
            local_mirrors: dict[str, Any] = {"status": "not_applied"}
            if outcome == "completed":
                local_mirrors = self._apply_local_playbook_component_binding(
                    command,
                    principal,
                    resolved_control,
                    result,
                )
            return self._complete(
                command,
                outcome,
                str(result.get("reason", "central_component_bind_completed")),
                central_command_receipt=result,
                local_playbook_mirrors=local_mirrors,
                applied_revision=int(result.get("applied_revision", 0) or 0),
                applied_content_hash=str(
                    result.get("applied_content_hash", "")
                ),
                change_feed_cursor=int(
                    result.get("change_feed_cursor", 0) or 0
                ),
            )
        return self._central_pending_phase(command, result)

    def _prepare_component_artifact(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        policies: LocalPolicies,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        control = dict(command.component_control)
        local_artifact_id = str(control.get("local_artifact_id", ""))
        if not local_artifact_id:
            return self._canonical_component_control(
                control,
                "bind_component",
            ), None

        claim_effect = self.store.get_owner_command_effect(
            command.command_id,
            "component_artifact_claim",
        )
        record = self.artifact_registry.get_record(local_artifact_id)
        if record is None:
            raise KeyError("component_local_artifact_not_found")
        if (
            record.get("principal_user_id") != principal.user_id
            or record.get("principal_endpoint_id") != principal.endpoint_id
            or record.get("lifecycle_status") != "active"
        ):
            raise PermissionError("component_local_artifact_forbidden")
        expected_digest = str(control["expected_full_content_digest"])
        if record["source_version"]["full_content_digest"] != expected_digest:
            raise ValueError("component_local_artifact_digest_stale")
        supplied_canonical_id = str(
            control.get("canonical_artifact_resource_id", "")
        )
        if supplied_canonical_id:
            existing_binding = self._component_canonical_binding(record)
            if (
                existing_binding.get("status") != "bound"
                or existing_binding.get("canonical_resource_id")
                != supplied_canonical_id
                or existing_binding.get("canonical_view_id")
                != control.get("canonical_artifact_view_id")
                or int(
                    existing_binding.get("canonical_view_revision", 0)
                    or 0
                )
                != int(
                    control.get("canonical_artifact_view_revision", 0)
                    or 0
                )
                or existing_binding.get("route_scope")
                != control.get("route_scope")
                or existing_binding.get("view_scope_ref")
                != control.get("governed_scope_ref")
                or int(
                    existing_binding.get("canonical_record_revision", 0)
                    or 0
                )
                != int(
                    control.get(
                        "expected_canonical_artifact_record_revision", 0
                    )
                    or 0
                )
                or existing_binding.get("canonical_content_digest")
                != expected_digest
            ):
                raise ValueError("component_canonical_artifact_binding_stale")

        desired_strategy = str(control["content_strategy"])
        existing_claim = dict(
            dict(record.get("route_claims", {})).get(USER_ROUTE_SCOPE, {})
        )
        claim_metadata = dict(existing_claim.get("metadata", {}))
        claim_metadata.pop("component_ref_id", None)
        claim_metadata["content_strategy"] = desired_strategy
        claim_matches = (
            existing_claim.get("claim_type") == "method_component_ref"
            and dict(existing_claim.get("metadata", {})) == claim_metadata
        )
        if claim_effect is None:
            expected_local_revision = int(
                control.get("expected_local_artifact_record_revision", 0)
                or 0
            )
            current_revision = int(record["record_revision"])
            if current_revision == expected_local_revision:
                handle = self._artifact_handle(record, control)
                handle = self.artifact_registry.attach_route_claim(
                    handle,
                    ArtifactRouteClaim(
                        USER_ROUTE_SCOPE,
                        "method_component_ref",
                        claim_metadata,
                    ),
                    expected_record_revision=expected_local_revision,
                )
            elif (
                current_revision == expected_local_revision + 1
                and claim_matches
            ):
                # Crash recovery after the Registry transaction committed but
                # before the Owner Command effect mirror was written.
                handle = self._artifact_handle(record, control)
            else:
                raise ValueError("component_local_artifact_revision_stale")
            claim_result = {
                "local_artifact_id": handle.local_artifact_id,
                "record_revision": handle.record_revision,
                "binding_id": handle.binding_id,
                "full_content_digest": handle.full_content_digest,
            }
            self.store.record_owner_command_effect(
                command.command_id,
                command.command_payload_hash,
                "component_artifact_claim",
                claim_result,
            )
        else:
            claim_result = dict(claim_effect["result"])

        record = self.artifact_registry.get_record(local_artifact_id)
        if record is None or (
            int(record["record_revision"])
            != int(claim_result["record_revision"])
            or record["source_version"]["full_content_digest"]
            != claim_result["full_content_digest"]
        ):
            raise ValueError("component_artifact_changed_after_preparation")
        active_binding = next(
            (
                item
                for item in record.get("bindings", [])
                if item.get("binding_id") == claim_result["binding_id"]
                and item.get("binding_status") == "active"
            ),
            None,
        )
        if active_binding is None:
            raise ValueError("component_local_binding_stale")
        self._ensure_component_route_view(
            record,
            ArtifactHandle(
                local_artifact_id,
                int(record["record_revision"]),
                str(claim_result["binding_id"]),
                str(claim_result["full_content_digest"]),
            ),
            principal,
            desired_strategy,
        )
        record = self.artifact_registry.get_record(local_artifact_id)
        if record is None:
            raise KeyError("component_local_artifact_not_found")
        canonical = self._component_canonical_binding(record)
        canonical_ready = (
            canonical.get("status") == "bound"
            and int(canonical.get("accepted_local_record_revision", 0) or 0)
            == int(record["record_revision"])
            and canonical.get("canonical_resource_id")
            and canonical.get("canonical_view_id")
            and int(canonical.get("canonical_view_revision", 0) or 0) > 0
            and canonical.get("route_scope") == USER_ROUTE_SCOPE
            and canonical.get("view_scope_ref")
            == self._component_route_view(record).get("scope_ref")
            and canonical.get("artifact_view_id")
            == self._component_route_view(record).get("artifact_view_id")
            and int(canonical.get("artifact_view_revision", 0) or 0)
            == int(
                self._component_route_view(record).get("view_revision", 0)
                or 0
            )
            and int(canonical.get("canonical_record_revision", 0) or 0) > 0
            and canonical.get("canonical_content_digest")
            == expected_digest
            and canonical.get("source_binding_id")
            and int(canonical.get("source_binding_revision", 0) or 0) > 0
        )
        if not canonical_ready:
            pending = self._ensure_component_manifest_publication(
                command,
                principal,
                policies,
                record,
                desired_strategy,
            )
            if pending is not None:
                return None, pending
            record = self.artifact_registry.get_record(local_artifact_id)
            if record is None:
                raise KeyError("component_local_artifact_not_found")
            canonical = self._component_canonical_binding(record)
            canonical_ready = (
                canonical.get("status") == "bound"
                and int(
                    canonical.get("accepted_local_record_revision", 0) or 0
                )
                == int(record["record_revision"])
                and canonical.get("canonical_content_digest")
                == expected_digest
                and canonical.get("canonical_view_id")
                and int(
                    canonical.get("canonical_view_revision", 0) or 0
                )
                > 0
                and canonical.get("route_scope") == USER_ROUTE_SCOPE
                and canonical.get("view_scope_ref")
                == self._component_route_view(record).get("scope_ref")
                and canonical.get("artifact_view_id")
                == self._component_route_view(record).get(
                    "artifact_view_id"
                )
                and int(
                    canonical.get("artifact_view_revision", 0) or 0
                )
                == int(
                    self._component_route_view(record).get(
                        "view_revision", 0
                    )
                    or 0
                )
                and canonical.get("source_binding_id")
                and int(canonical.get("source_binding_revision", 0) or 0) > 0
            )
        if not canonical_ready:
            raise ValueError("component_canonical_binding_incomplete")
        resolved = {
            **control,
            "canonical_artifact_resource_id": str(
                canonical["canonical_resource_id"]
            ),
            "canonical_artifact_view_id": str(
                canonical["canonical_view_id"]
            ),
            "canonical_artifact_view_revision": int(
                canonical["canonical_view_revision"]
            ),
            "route_scope": str(canonical["route_scope"]),
            "governed_scope_ref": str(canonical["view_scope_ref"]),
            "expected_canonical_artifact_record_revision": int(
                canonical["canonical_record_revision"]
            ),
            "expected_full_content_digest": expected_digest,
            "expected_local_artifact_record_revision": int(
                record["record_revision"]
            ),
            "local_binding_id": str(claim_result["binding_id"]),
            "initiating_source_binding_id": str(
                canonical["source_binding_id"]
            ),
        }
        self.store.record_owner_command_effect(
            command.command_id,
            command.command_payload_hash,
            "component_artifact_resolution",
            resolved,
        )
        return self._canonical_component_control(
            resolved,
            "bind_component",
        ), None

    def _ensure_component_manifest_publication(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        policies: LocalPolicies,
        record: Mapping[str, Any],
        content_strategy: str,
    ) -> dict[str, Any] | None:
        if not (policies.upload_enabled and policies.team_broker_enabled):
            return self._complete(
                command,
                "rejected",
                "component_metadata_publication_disabled",
            )
        effect = self.store.get_owner_command_effect(
            command.command_id,
            "component_artifact_publish_command",
        )
        if effect is None:
            local_id = str(record["local_artifact_id"])
            latest = dict(
                self.artifact_registry.latest_command_payload(
                    local_id,
                    "publish_manifest",
                )
                or {}
            )
            route_view = self._component_route_view(record)
            projection = dict(route_view.get("projection", {}))
            projected_source = dict(projection.get("source", {}))
            manifest = {
                "schema_version": "artifact_manifest.v1",
                "resource_type": str(
                    projection.get("resource_type") or "artifact"
                ),
                "title": str(
                    projection.get("title") or "Method component"
                ),
                "description": str(
                    projection.get("description")
                    or "Method component; content remains independently governed."
                ),
                "content_strategy": content_strategy,
                "route_scope": USER_ROUTE_SCOPE,
                "route_claims": {
                    USER_ROUTE_SCOPE: {
                        "claim_type": "method_component_ref"
                    }
                },
                "repo_fingerprint": str(
                    projected_source.get("repo_fingerprint", "")
                ),
                "binding_display": str(
                    projected_source.get("relative_path", "")
                    or projected_source.get("path_display", "")
                ),
                "does_not_include_raw_text": True,
            }
            scope = self.scope_directory.resolve_owner_private_scope(
                principal
            )
            read_scopes = [scope.scope_ref]
            canonical_key = str(latest.get("canonical_key", ""))
            if not canonical_key:
                repo_fingerprint = str(manifest["repo_fingerprint"])
                binding_display = str(manifest["binding_display"])
                canonical_key = (
                    workspace_file_canonical_key(
                        repo_fingerprint,
                        binding_display,
                    )
                    if repo_fingerprint
                    else stable_id(
                        "artifact_base_key",
                        f"endpoint-file:{principal.user_id}:"
                        f"{principal.endpoint_id}:{record['local_artifact_id']}",
                    )
                )
            handle = self._artifact_handle(record, command.component_control)
            source = dict(record["source_version"])
            publish = self.artifact_registry.enqueue_command(
                handle,
                "publish_manifest",
                ArtifactPrincipal(principal.user_id, principal.endpoint_id),
                {
                    "bytes_hashed": int(source["bytes_hashed"]),
                    "file_size": int(source["file_size"]),
                    "visibility": "private",
                    "scope_ref": "",
                    "canonical_key": canonical_key,
                    "manifest": manifest,
                    "read_operations": list(
                        sorted(COMPONENT_READ_OPERATIONS)
                    ),
                    "read_principals": [principal.user_id],
                    "read_scopes": read_scopes,
                    "acl_version": int(scope.acl_version),
                    "scope_lifecycle_epoch": int(scope.lifecycle_epoch),
                    "artifact_view_id": str(
                        route_view["artifact_view_id"]
                    ),
                    "artifact_view_revision": int(
                        route_view["view_revision"]
                    ),
                    "route_scope": USER_ROUTE_SCOPE,
                    "view_scope_ref": str(scope.scope_ref),
                    "does_not_include_raw_text": True,
                },
            )
            effect_result = {
                "command_id": publish.command_id,
                "command_payload_hash": publish.command_payload_hash,
                "local_artifact_id": publish.local_artifact_id,
            }
            self.store.record_owner_command_effect(
                command.command_id,
                command.command_payload_hash,
                "component_artifact_publish_command",
                effect_result,
            )
        else:
            effect_result = dict(effect["result"])
        artifact_command_id = str(effect_result["command_id"])
        receipt = self.artifact_registry.get_receipt(artifact_command_id)
        if receipt is None:
            status = self.artifact_registry.get_command(artifact_command_id)
            if status and status.get("status") == "review_required":
                return self._complete(
                    command,
                    "review_required",
                    "component_artifact_manifest_review_required",
                    artifact_command=status,
                )
            return self._set_phase(
                command,
                "queued",
                "component_artifact_manifest_pending",
            )
        terminal = str(receipt.get("terminal_status", ""))
        if terminal != "completed":
            return self._complete(
                command,
                "review_required" if terminal == "conflict" else "rejected",
                str(
                    receipt.get(
                        "reason", "component_artifact_manifest_failed"
                    )
                ),
                artifact_command_receipt=receipt,
            )
        return None

    def _grant_component_access(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        policies: LocalPolicies,
        *,
        retrying: bool,
    ) -> dict[str, Any]:
        if self._target_kind(command) != CANONICAL_TARGET_KIND:
            raise ValueError("canonical_playbook_target_required")
        control = dict(command.component_control)
        action = str(control["access_action"])
        scope = self.scope_directory.authorize_governed_scope(
            principal,
            command.scope_ref,
            "share" if action == "grant" else "unshare",
            command.expected_acl_version,
            command.expected_scope_lifecycle_epoch,
        )
        prepared_control = self._canonical_component_control(
            control,
            "grant_component_access",
        )
        local_proof: dict[str, Any] | None = None
        if action == "grant":
            record = self._exact_component_local_record(
                principal,
                control,
            )
            canonical = self._component_canonical_binding(record)
            operations = list(control["read_operations"])
            expected_grant_id = str(control["expected_grant_id"])
            expected_grant_revision = int(control["expected_grant_revision"])
            projected_id = artifact_read_grant_id(
                principal.user_id,
                str(canonical["canonical_resource_id"]),
                str(canonical["canonical_view_id"]),
                command.scope_ref,
            )
            if expected_grant_id and expected_grant_id != projected_id:
                raise ValueError("component_access_grant_id_stale")
            projected_revision = expected_grant_revision + 1
            directive_digest = artifact_read_grant_directive_digest(
                grant_id=projected_id,
                grant_revision=projected_revision,
                canonical_resource_id=str(canonical["canonical_resource_id"]),
                canonical_view_id=str(canonical["canonical_view_id"]),
                canonical_view_revision=int(
                    canonical["canonical_view_revision"]
                ),
                artifact_view_id=str(canonical["artifact_view_id"]),
                expected_artifact_view_revision=int(
                    canonical["artifact_view_revision"]
                ),
                route_scope=str(canonical["route_scope"]),
                governed_scope_ref=str(canonical["view_scope_ref"]),
                source_binding_id=str(canonical["source_binding_id"]),
                owner_endpoint_id=principal.endpoint_id,
                scope_ref=command.scope_ref,
                acl_version=int(scope.acl_version),
                scope_lifecycle_epoch=int(scope.lifecycle_epoch),
                operations=operations,
                expected_source_binding_revision=int(
                    canonical["source_binding_revision"]
                ),
                expected_local_record_revision=int(record["record_revision"]),
                expected_full_content_digest=str(
                    record["source_version"]["full_content_digest"]
                ),
            )
            local_proof = self.artifact_registry.install_scope_read_grant(
                self._artifact_handle(record, control),
                grant_id=projected_id,
                grant_revision=projected_revision,
                canonical_resource_id=str(canonical["canonical_resource_id"]),
                canonical_view_id=str(canonical["canonical_view_id"]),
                canonical_view_revision=int(
                    canonical["canonical_view_revision"]
                ),
                artifact_view_id=str(canonical["artifact_view_id"]),
                artifact_view_revision=int(
                    canonical["artifact_view_revision"]
                ),
                route_scope=str(canonical["route_scope"]),
                governed_scope_ref=str(canonical["view_scope_ref"]),
                source_binding_id=str(canonical["source_binding_id"]),
                source_binding_revision=int(
                    canonical["source_binding_revision"]
                ),
                scope_ref=command.scope_ref,
                acl_version=int(scope.acl_version),
                scope_lifecycle_epoch=int(scope.lifecycle_epoch),
                operations=operations,
                directive_digest=directive_digest,
                command_id=command.command_id,
                command_payload_hash=command.command_payload_hash,
                workspace_index_enabled=policies.workspace_index_enabled,
                artifact_index_enabled=policies.artifact_index_enabled,
                owner_read_through_enabled=policies.owner_read_through_enabled,
            )
            prepared_control.update(
                {
                    "expected_grant_id": expected_grant_id,
                    "expected_grant_revision": expected_grant_revision,
                    "read_operations": operations,
                    "initiating_source_binding_id": str(
                        canonical["source_binding_id"]
                    ),
                    "initiating_endpoint_installation": local_proof,
                }
            )
        result = self._call_central(
            command,
            principal,
            retrying=retrying,
            intent_override=self._central_component_intent(
                command,
                prepared_control,
            ),
        )
        if not result.get("outcome"):
            return self._central_pending_phase(command, result)
        outcome = str(result["outcome"])
        local_grant: dict[str, Any] | None = None
        if outcome == "completed":
            artifact_control = dict(result.get("artifact_receipt", {}))
            artifact_receipt = dict(
                artifact_control.get("artifact_receipt", {})
            )
            grant_id = str(artifact_control.get("grant_id", ""))
            grant_revision = int(
                artifact_control.get("grant_revision", 0) or 0
            )
            if (
                not grant_id
                or grant_revision < 1
                or str(artifact_receipt.get("grant_id", "")) != grant_id
                or int(artifact_receipt.get("grant_revision", 0) or 0)
                != grant_revision
            ):
                raise ValueError("component_access_central_receipt_invalid")
            if action == "grant":
                if local_proof is None:
                    raise ValueError("component_access_local_proof_missing")
                if (
                    grant_id != local_proof["grant_id"]
                    or grant_revision != local_proof["grant_revision"]
                ):
                    raise ValueError("component_access_grant_projection_mismatch")
                local_grant = self.artifact_registry.activate_scope_read_grant(
                    grant_id=grant_id,
                    grant_revision=grant_revision,
                    canonical_resource_id=str(
                        local_proof["canonical_resource_id"]
                    ),
                    canonical_view_id=str(local_proof["canonical_view_id"]),
                    canonical_view_revision=int(
                        local_proof["canonical_view_revision"]
                    ),
                    artifact_view_id=str(local_proof["artifact_view_id"]),
                    artifact_view_revision=int(
                        local_proof["artifact_view_revision"]
                    ),
                    route_scope=str(local_proof["route_scope"]),
                    governed_scope_ref=str(
                        local_proof["governed_scope_ref"]
                    ),
                    directive_digest=str(local_proof["directive_digest"]),
                )
            else:
                local_artifact_id = str(control.get("local_artifact_id", ""))
                if local_artifact_id:
                    record = self._exact_component_local_record(
                        principal,
                        control,
                        require_current_canonical=False,
                    )
                    canonical = self._component_canonical_binding(record)
                    withdrawal_digest = artifact_read_grant_withdrawal_digest(
                        grant_id=grant_id,
                        grant_revision=grant_revision,
                        canonical_resource_id=str(
                            canonical["canonical_resource_id"]
                        ),
                        canonical_view_id=str(
                            canonical["canonical_view_id"]
                        ),
                        canonical_view_revision=int(
                            canonical["canonical_view_revision"]
                        ),
                        artifact_view_id=str(canonical["artifact_view_id"]),
                        artifact_view_revision=int(
                            canonical["artifact_view_revision"]
                        ),
                        route_scope=str(canonical["route_scope"]),
                        governed_scope_ref=str(
                            canonical["view_scope_ref"]
                        ),
                        scope_ref=command.scope_ref,
                        source_binding_id=str(canonical["source_binding_id"]),
                        owner_endpoint_id=principal.endpoint_id,
                    )
                    local_grant = (
                        self.artifact_registry.withdraw_scope_read_grant(
                            grant_id=grant_id,
                            grant_revision=grant_revision,
                            canonical_resource_id=str(
                                canonical["canonical_resource_id"]
                            ),
                            canonical_view_id=str(
                                canonical["canonical_view_id"]
                            ),
                            canonical_view_revision=int(
                                canonical["canonical_view_revision"]
                            ),
                            artifact_view_id=str(
                                canonical["artifact_view_id"]
                            ),
                            artifact_view_revision=int(
                                canonical["artifact_view_revision"]
                            ),
                            route_scope=str(canonical["route_scope"]),
                            governed_scope_ref=str(
                                canonical["view_scope_ref"]
                            ),
                            directive_digest=withdrawal_digest,
                        )
                    )
        return self._complete(
            command,
            outcome,
            str(result.get("reason", "central_component_access_completed")),
            central_command_receipt=result,
            local_scope_grant=local_grant,
            grant_id=str(result.get("grant_id", "")),
            grant_revision=int(result.get("grant_revision", 0) or 0),
            change_feed_cursor=int(
                result.get("change_feed_cursor", 0) or 0
            ),
        )

    def _exact_component_local_record(
        self,
        principal: AuthenticatedPrincipal,
        control: Mapping[str, Any],
        *,
        require_current_canonical: bool = True,
    ) -> dict[str, Any]:
        local_id = str(control.get("local_artifact_id", ""))
        record = self.artifact_registry.get_record(local_id)
        if record is None:
            raise KeyError("component_local_artifact_not_found")
        if (
            record.get("principal_user_id") != principal.user_id
            or record.get("principal_endpoint_id") != principal.endpoint_id
            or record.get("lifecycle_status") != "active"
        ):
            raise PermissionError("component_local_artifact_forbidden")
        if (
            int(record["record_revision"])
            != int(
                control.get("expected_local_artifact_record_revision", 0)
                or 0
            )
            or record["source_version"]["full_content_digest"]
            != control.get("expected_full_content_digest")
        ):
            raise ValueError("component_local_artifact_version_stale")
        self._artifact_handle(record, control)
        canonical = self._component_canonical_binding(record)
        if (
            canonical.get("status") != "bound"
            or canonical.get("canonical_resource_id")
            != control.get("canonical_artifact_resource_id")
            or canonical.get("canonical_view_id")
            != control.get("canonical_artifact_view_id")
            or int(canonical.get("canonical_view_revision", 0) or 0)
            != int(
                control.get("canonical_artifact_view_revision", 0) or 0
            )
            or canonical.get("route_scope") != control.get("route_scope")
            or canonical.get("view_scope_ref")
            != control.get("governed_scope_ref")
            or not canonical.get("artifact_view_id")
            or int(canonical.get("artifact_view_revision", 0) or 0) < 1
            or int(canonical.get("canonical_record_revision", 0) or 0)
            != int(
                control.get(
                    "expected_canonical_artifact_record_revision", 0
                )
                or 0
            )
            or canonical.get("canonical_content_digest")
            != control.get("expected_full_content_digest")
            or not canonical.get("source_binding_id")
            or int(canonical.get("source_binding_revision", 0) or 0) < 1
            or (
                require_current_canonical
                and int(
                    canonical.get("accepted_local_record_revision", 0) or 0
                )
                != int(record["record_revision"])
            )
        ):
            raise ValueError("component_canonical_artifact_binding_stale")
        return record

    @staticmethod
    def _artifact_handle(
        record: Mapping[str, Any],
        control: Mapping[str, Any],
    ) -> ArtifactHandle:
        binding_id = str(control.get("local_binding_id", ""))
        binding = next(
            (
                item
                for item in record.get("bindings", [])
                if item.get("binding_id") == binding_id
                and item.get("binding_status") == "active"
            ),
            None,
        )
        if binding is None:
            raise ValueError("component_local_binding_stale")
        return ArtifactHandle(
            str(record["local_artifact_id"]),
            int(record["record_revision"]),
            binding_id,
            str(record["source_version"]["full_content_digest"]),
        )

    @staticmethod
    def _component_route_view(
        record: Mapping[str, Any],
    ) -> dict[str, Any]:
        matches = [
            dict(item)
            for item in dict(record.get("route_views", {})).values()
            if str(item.get("route_scope", "")) == USER_ROUTE_SCOPE
            and str(item.get("lifecycle_status", "")) == "active"
        ]
        if len(matches) != 1:
            raise ValueError("component_artifact_exact_user_view_required")
        return matches[0]

    def _ensure_component_route_view(
        self,
        record: Mapping[str, Any],
        handle: ArtifactHandle,
        principal: AuthenticatedPrincipal,
        content_strategy: str,
    ) -> None:
        matches = [
            item
            for item in dict(record.get("route_views", {})).values()
            if str(item.get("route_scope", "")) == USER_ROUTE_SCOPE
            and str(item.get("lifecycle_status", "")) == "active"
        ]
        if len(matches) == 1:
            return
        if matches:
            raise ValueError("component_artifact_exact_user_view_required")
        binding = next(
            (
                dict(item)
                for item in record.get("bindings", [])
                if str(item.get("binding_id", "")) == handle.binding_id
            ),
            None,
        )
        if binding is None:
            raise ValueError("component_local_binding_stale")
        scope = self.scope_directory.resolve_owner_private_scope(principal)
        display = str(binding.get("binding_display", ""))
        digest = str(record["source_version"]["full_content_digest"])
        projection = {
            "resource_id": handle.local_artifact_id,
            "resource_type": "method_document",
            "title": (display.rsplit("/", 1)[-1].rsplit(".", 1)[0])[
                :120
            ],
            "description": (
                "Method component; content remains on the owner endpoint."
            ),
            "owner_user_id": principal.user_id,
            "space": "personal",
            "workspace_id": "",
            "visibility": "private",
            "source": {
                "source_type": "local_artifact",
                "path_display": display,
                "repo_fingerprint": "",
                "relative_path": display,
                "owner_endpoint_id": principal.endpoint_id,
                "last_known_hash": digest,
                "metadata": {
                    "identity_kind": "local_artifact",
                    "local_artifact_id": handle.local_artifact_id,
                    "binding_id": handle.binding_id,
                    "route_scope": USER_ROUTE_SCOPE,
                    "grant_scope_ref": scope.scope_ref,
                    "grant_acl_version": int(scope.acl_version),
                    "grant_scope_lifecycle_epoch": int(
                        scope.lifecycle_epoch
                    ),
                },
            },
            "content_strategy": {
                "mode": content_strategy,
                "snapshot_policy": "none",
                "max_bytes": 32768,
                "allowed_load_modes": [
                    "summary",
                    "search",
                    "line_range",
                    "full_text",
                ],
            },
            "access": {
                "discover": [f"user:{principal.user_id}"],
                "read": [f"user:{principal.user_id}"],
                "publish_state": "private",
                "permission_hint": "artifact_registry_grant_required",
            },
            "content_index": {
                "summary": "Method component on the owner endpoint.",
                "tags": ["method-component"],
                "intents": ["reuse owner method component"],
                "examples": [],
            },
            "quality": {
                "confidence": 1.0,
                "review_state": "auto",
            },
            "status": "private",
        }
        self.artifact_registry.upsert_route_view(
            handle,
            ArtifactRouteView(
                USER_ROUTE_SCOPE,
                scope.scope_ref,
                projection,
            ),
        )

    @classmethod
    def _component_canonical_binding(
        cls,
        record: Mapping[str, Any],
    ) -> dict[str, Any]:
        route_view = cls._component_route_view(record)
        binding = dict(
            dict(record.get("canonical_views", {})).get(
                str(route_view["artifact_view_id"]),
                {},
            )
        )
        if binding and (
            str(binding.get("artifact_view_id", ""))
            != str(route_view["artifact_view_id"])
            or int(binding.get("artifact_view_revision", 0) or 0)
            != int(route_view.get("view_revision", 0) or 0)
            or str(binding.get("route_scope", "")) != USER_ROUTE_SCOPE
            or str(binding.get("view_scope_ref", ""))
            != str(route_view.get("scope_ref", ""))
        ):
            raise ValueError(
                "component_artifact_exact_canonical_user_view_required"
            )
        return binding

    @staticmethod
    def _canonical_component_control(
        control: Mapping[str, Any],
        operation: str,
    ) -> dict[str, Any]:
        if operation == "bind_component":
            allowed = _CENTRAL_BIND_COMPONENT_FIELDS
        elif operation == "grant_component_access":
            allowed = (
                _CENTRAL_GRANT_COMPONENT_FIELDS
                if control["access_action"] == "grant"
                else _CENTRAL_WITHDRAW_COMPONENT_FIELDS
            )
        else:
            raise ValueError("component_control_operation_invalid")
        return {
            key: value
            for key, value in dict(control).items()
            if key in allowed
        }

    @staticmethod
    def _central_component_intent(
        command: OwnerKnowledgeCommand,
        component_control: Mapping[str, Any],
    ) -> dict[str, Any]:
        value = UserKnowledgeCommandService._central_owner_intent(command)
        value["component_control"] = dict(component_control)
        return value

    @staticmethod
    def _central_owner_intent(
        command: OwnerKnowledgeCommand,
    ) -> dict[str, Any]:
        """Build the sole operation-specific canonical command payload."""

        operation = command.operation
        if operation in {"teach", "correct"}:
            raise ValueError("owner_draft_operation_is_local_only")
        value: dict[str, Any] = {
            "command_id": command.command_id,
            "operation": operation,
        }
        if operation != "delete_evidence":
            value["target_resource_ref"] = dict(
                command.target_resource_ref
            )
        exact_operations = {
            "confirm",
            "revoke",
            "delete",
            "bind_component",
            "grant_component_access",
        }
        if operation in exact_operations or (
            operation == "review" and command.expected_revision > 0
        ):
            value.update(
                {
                    "expected_revision": command.expected_revision,
                    "expected_content_hash": command.expected_content_hash,
                }
            )
        if operation in {
            "confirm",
            "revoke",
            "delete",
            "bind_component",
        }:
            value.update(
                {
                    "expected_head_generation": (
                        command.expected_head_generation
                    ),
                    "expected_lifecycle_epoch": (
                        command.expected_lifecycle_epoch
                    ),
                }
            )
        if operation == "grant_component_access":
            value.update(
                {
                    "scope_ref": command.scope_ref,
                    "expected_acl_version": command.expected_acl_version,
                    "expected_scope_lifecycle_epoch": (
                        command.expected_scope_lifecycle_epoch
                    ),
                }
            )
        if operation == "delete_evidence":
            value.update(
                {
                    "evidence_claim_ids": list(
                        command.evidence_claim_ids
                    ),
                    "expected_ledger_revisions": list(
                        command.expected_ledger_revisions
                    ),
                    "affected_card_controls": [
                        dict(item)
                        for item in command.affected_card_controls
                    ],
                }
            )
        return value

    def _central_pending_phase(
        self,
        command: OwnerKnowledgeCommand,
        result: Mapping[str, Any],
    ) -> dict[str, Any]:
        phase = str(result.get("phase", "retryable"))
        if phase not in {
            "submitted",
            "queued",
            "deleting",
            "retryable",
        }:
            phase = "retryable"
        return self._set_phase(
            command,
            phase,
            str(result.get("reason", "central_owner_control_pending")),
        )

    def _apply_local_playbook_component_binding(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        resolved_control: Mapping[str, Any],
        central_result: Mapping[str, Any],
    ) -> dict[str, Any]:
        canonical_playbook_id = str(
            command.target_resource_ref["canonical_resource_id"]
        )
        artifact_control = dict(central_result.get("artifact_receipt", {}))
        generated = dict(artifact_control.get("generated_receipt", {}))
        if set(generated) != COMPONENT_BIND_GENERATED_RECEIPT_FIELDS:
            raise ValueError(
                "component_bind_generated_receipt_fields_invalid"
            )
        applied_revision = int(
            artifact_control.get("applied_revision", 0) or 0
        )
        applied_hash = str(artifact_control.get("applied_content_hash", ""))
        receipt_cursor = int(generated["receipt_cursor"])
        if (
            applied_revision < 1
            or re.fullmatch(r"sha256:[0-9a-f]{64}", applied_hash) is None
            or re.fullmatch(
                r"sha256:[0-9a-f]{64}",
                str(generated["proposal_payload_hash"]),
            )
            is None
            or str(generated["route_scope"]) != USER_ROUTE_SCOPE
            or str(generated["owner_user_id"]) != principal.user_id
            or str(generated["origin_endpoint_id"]) != principal.endpoint_id
            or not str(generated["proposal_id"])
            or not str(generated["local_resource_id"])
            or int(generated["local_revision"]) != command.expected_revision + 1
            or str(generated["local_content_hash"]) != applied_hash
            or str(generated["outcome"]) != "completed"
            or str(generated["engine_action"]) != "create_revision"
            or str(generated["route_decision_code"])
            != "owner_component_bind"
            or str(generated["binding_action"]) != "bound"
            or str(generated["canonical_resource_id"])
            != canonical_playbook_id
            or int(generated["accepted_canonical_revision"])
            != applied_revision
            or str(generated["accepted_canonical_content_hash"])
            != applied_hash
            or int(generated["input_base_revision"])
            != command.expected_revision
            or str(generated["input_base_content_hash"])
            != command.expected_content_hash
            or int(generated["actual_committed_parent"])
            != command.expected_revision
            or receipt_cursor < 1
            or int(artifact_control.get("change_feed_cursor", 0) or 0)
            != receipt_cursor
            or not str(generated["reason"])
            or not str(generated["completed_at"])
        ):
            raise ValueError("component_bind_central_receipt_invalid")
        candidates = []
        for asset in self.repository.find_assets_by_canonical_resource_id(
            USER_ROUTE_SCOPE,
            canonical_playbook_id,
        ):
            if asset.owner_user_id != principal.user_id:
                continue
            binding = self.repository.get_canonical_binding(
                USER_ROUTE_SCOPE,
                asset.local_resource_id,
            )
            if (
                binding.accepted_canonical_revision
                == command.expected_revision
                and binding.accepted_canonical_content_hash
                == command.expected_content_hash
            ):
                candidates.append(asset)
        if not candidates:
            return {
                "status": "not_present_on_initiating_endpoint",
                "updated_count": 0,
            }
        results: list[dict[str, Any]] = []
        for asset in sorted(candidates, key=lambda item: item.local_resource_id):
            local_id = asset.local_resource_id
            effect_id = stable_id(
                "owner-component-bind-local",
                f"{command.command_id}:{local_id}",
            )
            current = self.repository.read_local_head(
                USER_ROUTE_SCOPE,
                local_id,
            )
            if current is None:
                raise GeneratedAssetNotFoundError(
                    "component_bind_local_playbook_revision_missing"
                )
            if current.processing_unit_id != effect_id:
                if current.local_content_hash != command.expected_content_hash:
                    raise GeneratedAssetConflictError(
                        "component_bind_local_playbook_base_stale"
                    )
                local_components = [
                    dict(item)
                    for item in asset.manifest.get("method_components", [])
                    if isinstance(item, Mapping)
                ]
                canonical_components = canonical_safe_method_component_refs(
                    local_components
                )
                bound_components = bind_canonical_component(
                    canonical_components,
                    component_ref_id=str(
                        resolved_control["component_ref_id"]
                    ),
                    expected_contract_hash=str(
                        resolved_control["expected_component_contract_hash"]
                    ),
                    canonical_artifact_resource_id=str(
                        resolved_control["canonical_artifact_resource_id"]
                    ),
                    canonical_artifact_view_id=str(
                        resolved_control["canonical_artifact_view_id"]
                    ),
                    canonical_artifact_view_revision=int(
                        resolved_control[
                            "canonical_artifact_view_revision"
                        ]
                    ),
                    route_scope=str(resolved_control["route_scope"]),
                    governed_scope_ref=str(
                        resolved_control["governed_scope_ref"]
                    ),
                    expected_canonical_artifact_record_revision=int(
                        resolved_control[
                            "expected_canonical_artifact_record_revision"
                        ]
                    ),
                    expected_full_content_digest=str(
                        resolved_control["expected_full_content_digest"]
                    ),
                    content_strategy=str(resolved_control["content_strategy"]),
                )
                local_components = apply_canonical_binding_to_local_components(
                    local_components,
                    bound_components,
                    component_ref_id=str(
                        resolved_control["component_ref_id"]
                    ),
                )
                content = replace_method_component_section(
                    current.content,
                    bound_components,
                )
                if sha256_text(content) != applied_hash:
                    raise GeneratedAssetConflictError(
                        "component_bind_local_canonical_content_diverged"
                    )
                card = self._card_from_local_asset(
                    asset,
                    content,
                    local_components,
                    command.created_at,
                )
                metadata = {
                    **safe_card_metadata(card),
                    "lifecycle_epoch": int(
                        asset.manifest.get("lifecycle_epoch", 1) or 1
                    ),
                }
                current = self.repository.append_local_revision(
                    USER_ROUTE_SCOPE,
                    local_id,
                    content,
                    processing_unit_id=effect_id,
                    expected_parent_revision=current.local_revision,
                    expected_parent_content_hash=current.local_content_hash,
                    governance_run_id=command.command_id,
                    artifact_refs=[
                        str(resolved_control.get("local_artifact_id", ""))
                    ],
                    route_payload={
                        "manifest": metadata,
                        "owner_action": "bind_component",
                        "method_component_refs": bound_components,
                    },
                    generated_at=command.created_at,
                )
                latest_asset = self.repository.get_asset(
                    USER_ROUTE_SCOPE,
                    local_id,
                )
                if latest_asset and latest_asset.manifest != metadata:
                    asset = self.repository.update_manifest(
                        USER_ROUTE_SCOPE,
                        local_id,
                        metadata,
                        expected_control_revision=latest_asset.control_revision,
                    )
                else:
                    asset = latest_asset or asset
            else:
                card = self._card_from_local_asset(
                    asset,
                    current.content,
                    [
                        dict(item)
                        for item in asset.manifest.get(
                            "method_components", []
                        )
                        if isinstance(item, Mapping)
                    ],
                    command.created_at,
                )
            generated_binding = GeneratedProposalReceipt(
                proposal_id=str(generated["proposal_id"]),
                proposal_payload_hash=str(
                    generated["proposal_payload_hash"]
                ),
                route_scope=str(generated["route_scope"]),
                outcome=str(generated["outcome"]),
                engine_action=str(generated["engine_action"]),
                route_decision_code=str(
                    generated["route_decision_code"]
                ),
                binding_action=str(generated["binding_action"]),
                owner_user_id=str(generated["owner_user_id"]),
                origin_endpoint_id=str(
                    generated["origin_endpoint_id"]
                ),
                local_resource_id=str(generated["local_resource_id"]),
                local_revision=int(generated["local_revision"]),
                local_content_hash=str(generated["local_content_hash"]),
                canonical_resource_id=str(
                    generated["canonical_resource_id"]
                ),
                accepted_canonical_revision=int(
                    generated["accepted_canonical_revision"]
                ),
                accepted_canonical_content_hash=str(
                    generated["accepted_canonical_content_hash"]
                ),
                input_base_revision=int(generated["input_base_revision"]),
                input_base_content_hash=str(
                    generated["input_base_content_hash"]
                ),
                actual_committed_parent=int(
                    generated["actual_committed_parent"]
                ),
                reason=str(generated["reason"]),
                receipt_cursor=receipt_cursor,
                completed_at=str(generated["completed_at"]),
            )
            self.repository.apply_receipt_binding(local_id, generated_binding)
            self.store.record_card_control(
                card,
                current.local_revision,
                current.local_content_hash,
                canonical_resource_id=canonical_playbook_id,
                accepted_canonical_revision=applied_revision,
                accepted_canonical_content_hash=applied_hash,
                binding_status="bound",
            )
            results.append(
                {
                    "local_resource_id": local_id,
                    "local_revision": current.local_revision,
                    "local_content_hash": current.local_content_hash,
                    "head_generation": self.repository.get_heads(
                        USER_ROUTE_SCOPE,
                        local_id,
                    ).generation,
                }
            )
        return {
            "status": "updated",
            "updated_count": len(results),
            "items": results,
        }

    @staticmethod
    def _card_from_local_asset(
        asset: Any,
        content: str,
        method_components: list[dict[str, Any]],
        created_at: str,
    ) -> KnowledgeCardDraft:
        return knowledge_card_from_local_asset(
            asset,
            content,
            method_components,
            created_at,
        )

    def _forward_canonical(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        *,
        retrying: bool = False,
    ) -> dict[str, Any]:
        if self._target_kind(command) != CANONICAL_TARGET_KIND:
            raise ValueError("canonical_target_required")
        result = self._call_central(command, principal, retrying=retrying)
        if result.get("outcome"):
            deletion_status = (
                self._refresh_deletion_status(command)
                if command.operation in {"delete", "delete_evidence"}
                else None
            )
            durable_central = {
                key: value
                for key, value in result.items()
                if key != "review"
            }
            completed = self._complete(
                command,
                str(result["outcome"]),
                str(result.get("reason", "central_owner_control_completed")),
                central_command_receipt=durable_central,
                deletion_status=deletion_status,
            )
            if command.operation == "review" and isinstance(
                result.get("review"),
                Mapping,
            ):
                return {
                    **completed,
                    "review": dict(result["review"]),
                }
            return completed
        if result.get("central_control") or command.operation in {"delete", "delete_evidence"}:
            self.store.record_deletion_status(command.command_id, result)
            return self._set_phase(command, "deleting", "central_deletion_pending")
        phase = str(result.get("phase", "retryable"))
        if phase not in {"submitted", "queued", "deleting", "retryable"}:
            phase = "retryable"
        return self._set_phase(command, phase, str(result.get("reason", "central_owner_control_pending")))

    def _call_central(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        *,
        retrying: bool = False,
        intent_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.central_port is None:
            raise ConnectionError("central_owner_command_port_unavailable")
        prepared_effect = self.store.get_owner_command_effect(
            command.command_id,
            "central_owner_intent",
        )
        if prepared_effect is None:
            if intent_override is None:
                intent = self._central_owner_intent(command)
            else:
                intent = dict(intent_override)
            prepared = self.store.record_owner_command_effect(
                command.command_id,
                command.command_payload_hash,
                "central_owner_intent",
                {"intent": intent},
            )
        else:
            prepared = dict(prepared_effect["result"])
        intent = dict(prepared.get("intent", {}))
        if intent.get("command_id") != command.command_id:
            raise UserDistillationConflict("central_owner_intent_invalid")
        submitted = self.store.get_owner_command_effect(
            command.command_id,
            "central_owner_submission",
        )
        if retrying and submitted is not None:
            result = self.central_port.retry_owner_command(
                principal,
                command.command_id,
            )
        else:
            result = self.central_port.submit_owner_command(principal, intent)
            self.store.record_owner_command_effect(
                command.command_id,
                command.command_payload_hash,
                "central_owner_submission",
                {"submitted": True},
            )
        if not isinstance(result, dict):
            raise ConnectionError("central_owner_command_response_invalid")
        if result.get("command_id") and result.get("command_id") != command.command_id:
            raise ConnectionError("central_owner_command_response_mismatch")
        return result

    def _refresh_deletion_status(
        self,
        command: OwnerKnowledgeCommand,
    ) -> dict[str, Any] | None:
        if self.central_port is None:
            raise ConnectionError("central_owner_command_port_unavailable")
        status = self.central_port.owner_deletion_status(command.command_id)
        if not isinstance(status, dict):
            raise ConnectionError("central_deletion_status_response_invalid")
        if status.get("command_id") != command.command_id:
            return None
        self.store.record_deletion_status(command.command_id, status)
        return status

    def _resolve_owner_card_draft(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        *,
        resource_type: str,
        base_manifest: Mapping[str, Any] | None,
        base_content: str,
    ) -> tuple[dict[str, Any], str]:
        payload = self._structured_payload(command)
        structured_card = payload.get("card")
        owner_text = str(payload.get("owner_text", "")).strip()
        if (
            isinstance(structured_card, Mapping)
            and structured_card
            and (not owner_text or self._is_complete_owner_draft(structured_card))
        ):
            # Exact structured edits are deterministic and never spend an LLM call.
            return dict(structured_card), ""
        if not owner_text:
            return {}, ""

        effect = self.store.get_owner_command_effect(command.command_id, "owner_text_draft")
        if effect:
            result = dict(effect.get("result", {}))
            draft = result.get("draft_card")
            reservation_id = str(result.get("reservation_id", ""))
            actual_input_tokens = int(result.get("actual_input_tokens", 0) or 0)
            actual_output_tokens = int(result.get("actual_output_tokens", 0) or 0)
            if (
                not isinstance(draft, Mapping)
                or not reservation_id
                or actual_input_tokens <= 0
                or actual_output_tokens <= 0
            ):
                raise UserDistillationConflict("owner_text_draft_effect_invalid")
            reservation = self.store.get_explicit_owner_call(reservation_id)
            if reservation and reservation.get("state") in {
                "reserved",
                "inflight",
            }:
                self.store.settle_explicit_owner_call(
                    reservation_id,
                    "succeeded",
                    actual_input_tokens,
                    actual_output_tokens,
                )
            elif not reservation or reservation.get("state") != "succeeded":
                raise UserDistillationConflict("owner_text_draft_budget_effect_conflict")
            return dict(draft), ""

        reservation_id = self._next_explicit_owner_draft_reservation_id(
            command,
            principal,
        )
        llm_payload = {
            "operation_id": reservation_id,
            "command_id": command.command_id,
            "operation": command.operation,
            "requested_resource_type": resource_type,
            "owner_text": owner_text,
            "draft_hints": (
                dict(structured_card) if isinstance(structured_card, Mapping) else None
            ),
            "base_card": (
                {
                    **{
                        key: value
                        for key, value in dict(base_manifest or {}).items()
                        if key in CARD_INPUT_FIELDS
                    },
                    "resource_type": resource_type,
                    "content_body": base_content,
                }
                if base_manifest
                else None
            ),
            "requirements": {
                "complete_draft_required": True,
                "preserve_candidate_identity": bool(base_manifest),
                "do_not_invent_scope_or_artifact_refs": True,
                "professional_work_knowledge_only": True,
            },
        }
        input_tokens = user_distillation_input_token_upper_bound(
            "explicit_owner_knowledge_draft.v1",
            llm_payload,
            owner_draft_schema(),
        )
        try:
            reservation = self._reserve_explicit_owner_draft_call(
                command,
                principal,
                reservation_id=reservation_id,
                input_tokens=input_tokens,
            )
        except UserDistillationBudgetExceeded:
            return {}, "explicit_owner_draft_budget_exhausted"
        completion_limit = int(reservation["reserved_output_tokens"])
        try:
            self.store.mark_explicit_owner_call_inflight(reservation_id)
            response = self.llm.owner_draft(llm_payload)
        except Exception:
            self.store.settle_explicit_owner_call(
                reservation_id,
                "unknown",
                int(reservation["reserved_input_tokens"]),
                completion_limit,
                failure_reason="owner_draft_llm_outcome_unknown",
            )
            return {}, "explicit_owner_draft_llm_unavailable"
        # The provider response does not expose trusted usage through this
        # boundary.  Charge the complete reserved cap so daily output can
        # never be exceeded through a low local estimate and repeated calls.
        actual_output_tokens = completion_limit
        try:
            draft = self._validate_owner_llm_draft(
                command,
                principal,
                response,
                resource_type=resource_type,
                base_manifest=base_manifest,
            )
        except Exception:
            self.store.settle_explicit_owner_call(
                reservation_id,
                "failed",
                input_tokens,
                actual_output_tokens,
                failure_reason="owner_draft_schema_invalid",
            )
            return {}, "explicit_owner_draft_schema_invalid"

        # The effect is committed before settlement.  A crash on either side is
        # replayed with the same reservation/Idempotency-Key and cannot charge a
        # second call.
        self.store.record_owner_command_effect(
            command.command_id,
            command.command_payload_hash,
            "owner_text_draft",
            {
                "reservation_id": reservation_id,
                "actual_input_tokens": input_tokens,
                "actual_output_tokens": actual_output_tokens,
                "draft_card": draft,
                "schema_version": "explicit_owner_knowledge_draft.v1",
            },
        )
        self.store.settle_explicit_owner_call(
            reservation_id,
            "succeeded",
            input_tokens,
            actual_output_tokens,
        )
        return draft, ""

    @staticmethod
    def _is_complete_owner_draft(value: Mapping[str, Any]) -> bool:
        return (
            all(
                isinstance(value.get(field_name), str)
                and bool(str(value[field_name]).strip())
                for field_name in (
                    "title",
                    "summary",
                    "work_domain",
                    "candidate_anchor",
                    "content_body",
                )
            )
            and isinstance(value.get("future_use_questions"), list)
            and bool(value.get("future_use_questions"))
        )

    def _next_explicit_owner_draft_reservation_id(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
    ) -> str:
        attempts = self.store.list_explicit_owner_calls(command.command_id)
        reserved = [item for item in attempts if item.get("state") == "reserved"]
        if reserved:
            return str(reserved[-1]["reservation_id"])
        for item in attempts:
            if item.get("state") != "inflight":
                continue
            self.store.settle_explicit_owner_call(
                str(item["reservation_id"]),
                "unknown",
                int(item["reserved_input_tokens"]),
                int(item["reserved_output_tokens"]),
                failure_reason="owner_draft_dispatch_recovery_unknown",
            )
        attempt_number = len(attempts) + 1
        return stable_id(
            "explicit-owner-call",
            f"{principal.user_id}:{command.command_id}:{attempt_number}",
        )

    def _reserve_explicit_owner_draft_call(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        *,
        reservation_id: str,
        input_tokens: int,
    ) -> dict[str, Any]:
        return self.store.reserve_explicit_owner_call(
            owner_user_id=principal.user_id,
            command_id=command.command_id,
            operation=f"owner_{command.operation}_draft",
            reservation_id=reservation_id,
            estimated_input_tokens=input_tokens,
            estimated_output_tokens=OWNER_DRAFT_MAX_COMPLETION_TOKENS,
            **explicit_owner_budget_limits(self.store.paths),
        )

    def _validate_owner_llm_draft(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        response: Mapping[str, Any],
        *,
        resource_type: str,
        base_manifest: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if not isinstance(response, Mapping) or set(response) != {"draft_card"}:
            raise ValueError("owner_draft_response_schema_invalid")
        raw = response.get("draft_card")
        if not isinstance(raw, Mapping):
            raise ValueError("owner_draft_card_object_required")
        allowed_fields = {
            "resource_type",
            "title",
            "summary",
            "work_domain",
            "candidate_anchor",
            "candidate_identity",
            "normalized_candidate",
            "content_body",
            "structured_content",
            "domain_tags",
            "transferable_application_contexts",
            "origin_examples",
            "person_specific_delta",
            "problem_types",
            "question_types",
            "future_use_questions",
            "relation_refs",
            "method_components",
            "extraction_confidence",
            "change_kind",
        }
        if set(raw) - allowed_fields:
            raise ValueError("owner_draft_card_fields_invalid")
        draft = dict(raw)
        if str(draft.get("resource_type", "")) != resource_type:
            raise ValueError("owner_draft_resource_type_mismatch")
        draft.pop("resource_type", None)
        for field_name in (
            "title",
            "summary",
            "work_domain",
            "candidate_anchor",
            "content_body",
            "person_specific_delta",
        ):
            if not isinstance(draft.get(field_name), str) or not str(draft[field_name]).strip():
                raise ValueError(f"owner_draft_{field_name}_required")
        for field_name in (
            "domain_tags",
            "transferable_application_contexts",
            "origin_examples",
            "problem_types",
            "question_types",
            "future_use_questions",
            "relation_refs",
            "method_components",
        ):
            if field_name in draft and not isinstance(draft[field_name], list):
                raise ValueError(f"owner_draft_{field_name}_array_required")
        for field_name in (
            "domain_tags",
            "transferable_application_contexts",
            "origin_examples",
            "problem_types",
            "question_types",
            "future_use_questions",
        ):
            if any(not isinstance(item, str) for item in draft.get(field_name, [])):
                raise ValueError(f"owner_draft_{field_name}_string_items_required")
        if "structured_content" in draft and not isinstance(draft["structured_content"], Mapping):
            raise ValueError("owner_draft_structured_content_object_required")
        if "extraction_confidence" in draft and not isinstance(
            draft["extraction_confidence"], (int, float)
        ):
            raise ValueError("owner_draft_extraction_confidence_number_required")
        expected_change_kind = "correct" if command.operation == "correct" else "create"
        if draft.get("change_kind") not in {None, "", expected_change_kind}:
            raise ValueError("owner_draft_change_kind_invalid")
        if not draft.get("future_use_questions"):
            raise ValueError("owner_draft_future_use_questions_required")
        allowed_artifact_refs = {
            str(item.get("artifact_candidate_ref", ""))
            for item in (base_manifest or {}).get("method_components", [])
            if isinstance(item, Mapping) and item.get("artifact_candidate_ref")
        }
        for component in draft.get("method_components", []):
            if not isinstance(component, Mapping):
                raise ValueError("owner_draft_method_component_object_required")
            artifact_ref = str(component.get("artifact_candidate_ref", ""))
            if artifact_ref and artifact_ref not in allowed_artifact_refs:
                raise ValueError("owner_draft_artifact_ref_not_supplied")
        allowed_relation_targets = {
            str(item.get("target_ref", ""))
            for item in (base_manifest or {}).get("relation_refs", [])
            if isinstance(item, Mapping) and item.get("target_ref")
        }
        for relation in draft.get("relation_refs", []):
            if not isinstance(relation, Mapping):
                raise ValueError("owner_draft_relation_object_required")
            if str(relation.get("target_ref", "")) not in allowed_relation_targets:
                raise ValueError("owner_draft_relation_ref_not_supplied")
        if base_manifest:
            expected_anchor = normalize_anchor(str(base_manifest.get("candidate_anchor", "")))
            if normalize_anchor(str(draft.get("candidate_anchor", ""))) != expected_anchor:
                raise ValueError("correct_cannot_change_candidate_identity")
            supplied_identity = str(draft.get("candidate_identity", ""))
            if supplied_identity and supplied_identity != str(base_manifest.get("candidate_identity", "")):
                raise ValueError("correct_cannot_change_candidate_identity")
        elif draft.get("candidate_identity"):
            raise ValueError("owner_draft_teach_candidate_identity_forbidden")
        # Run the same final card validator before the LLM effect becomes durable.
        self._build_card(
            command,
            principal,
            local_resource_id=stable_id("draft-validation", command.command_id),
            resource_type=resource_type,
            base_manifest=base_manifest,
            evidence_refs=[stable_id("draft-evidence", command.command_id)],
            claim_basis=(
                "owner_correction" if command.operation == "correct" else "explicit_owner_statement"
            ),
            explicit_card=draft,
        )
        return draft

    def _pending_owner_draft(
        self,
        command: OwnerKnowledgeCommand,
        reason: str,
    ) -> dict[str, Any]:
        status = self._set_phase(command, "pending_draft", reason)
        return {
            **status,
            "owner_text_retained": True,
            "required_action": "retry_when_llm_available_or_submit_complete_draft_with_new_command_id",
        }

    def _build_card(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        *,
        local_resource_id: str,
        resource_type: str,
        base_manifest: Mapping[str, Any] | None,
        evidence_refs: list[str],
        claim_basis: str,
        explicit_card: Mapping[str, Any] | None = None,
    ) -> KnowledgeCardDraft:
        if resource_type not in CARD_TYPES:
            raise ValueError("invalid_card_type")
        payload = self._structured_payload(command)
        card_patch = dict(explicit_card if explicit_card is not None else payload.get("card", {}))
        card_input = dict(base_manifest or {})
        card_input.update(card_patch)
        title = str(card_input.get("title", "")).strip()
        summary = str(card_input.get("summary", "")).strip()
        work_domain = str(card_input.get("work_domain", "")).strip()
        anchor = normalize_anchor(str(card_input.get("candidate_anchor", "")))
        if base_manifest and anchor != str(base_manifest.get("candidate_anchor", "")):
            raise ValueError("correct_cannot_change_candidate_identity")
        normalized_candidate = normalize_anchor(
            str(card_input.get("normalized_candidate", "")) or anchor or title
        )
        candidate_identity = str(card_input.get("candidate_identity", "")) or stable_id(
            "sense",
            f"{principal.user_id}:{resource_type}:{normalized_candidate}",
        )
        if base_manifest and candidate_identity != str(base_manifest.get("candidate_identity", "")):
            raise ValueError("correct_cannot_change_candidate_identity")
        scopes = self._scope_applications(principal, card_input)
        validate_scope_expansion(base_manifest, scopes)
        future_questions = string_list(card_input.get("future_use_questions"), 10, 240)
        raw_components = list(card_input.get("method_components", [])) if isinstance(card_input.get("method_components"), list) else []
        for index, component in enumerate(raw_components):
            if isinstance(component, dict) and not component.get("component_ref_id"):
                component["component_ref_id"] = stable_id(
                    "component-slot",
                    f"{command.command_id}:{index}:{component.get('component_role', '')}",
                )
        components = sanitize_method_components(raw_components)
        raw_components_by_ref = {
            str(item.get("component_ref_id", "")): item
            for item in raw_components
            if isinstance(item, Mapping)
        }
        for component in components:
            original = raw_components_by_ref.get(
                str(component.get("component_ref_id", "")), {}
            )
            artifact_ref = original.get("artifact_ref", {})
            if isinstance(artifact_ref, Mapping) and artifact_ref.get(
                "identity_kind"
            ) in {
                "canonical_artifact",
                "endpoint_scoped_binding",
                "local_artifact",
            }:
                component["artifact_ref"] = dict(artifact_ref)
                component["resolution_state"] = str(
                    original.get("resolution_state", "resolved")
                )
        structured = card_input.get("structured_content") if isinstance(card_input.get("structured_content"), dict) else {}
        content_body = str(card_patch.get("content_body", "")).strip()
        if not content_body:
            content_body = render_card_markdown(
                resource_type,
                title,
                summary,
                str(card_input.get("person_specific_delta", ""))[:600],
                structured,
                components,
            )
        raw_relations = card_input.get("relation_refs", [])
        relations = sanitize_relations(raw_relations)
        if isinstance(raw_relations, list):
            resolved_by_key = {
                (
                    str(item.get("relation_type", "")),
                    str(item.get("target_ref", "")),
                ): dict(item["resolved_target"])
                for item in raw_relations
                if isinstance(item, Mapping)
                and isinstance(item.get("resolved_target"), Mapping)
                and item["resolved_target"].get("kind")
                in {"canonical_user_card", "unresolved_relation_contract"}
            }
            for relation in relations:
                resolved = resolved_by_key.get(
                    (
                        str(relation.get("relation_type", "")),
                        str(relation.get("target_ref", "")),
                    )
                )
                if resolved:
                    relation["resolved_target"] = resolved
        card = KnowledgeCardDraft(
            local_resource_id=local_resource_id,
            owner_user_id=principal.user_id,
            resource_type=resource_type,
            title=title,
            summary=summary,
            work_domain=work_domain,
            candidate_anchor=anchor,
            candidate_identity=candidate_identity,
            content_body=content_body,
            scope_applications=scopes,
            evidence_refs=list(dict.fromkeys(evidence_refs)),
            source_workspace_ids=string_list(card_input.get("source_workspace_ids"), 20, 200),
            transferable_application_contexts=string_list(
                card_input.get("transferable_application_contexts"), 12, 80
            ),
            origin_examples=string_list(
                card_input.get("origin_examples"), 12, 80
            ),
            person_specific_delta=str(
                card_input.get("person_specific_delta", "")
            )[:600],
            domain_tags=string_list(card_input.get("domain_tags"), 20, 80),
            problem_types=string_list(card_input.get("problem_types"), 20, 100),
            question_types=string_list(card_input.get("question_types"), 20, 80),
            future_use_questions=future_questions,
            relation_refs=relations,
            method_components=components,
            claim_basis=claim_basis,
            confirmation_state="inferred",
            maintenance_state="clean",
            lifecycle_status="active",
            extraction_confidence=bounded_float(card_input.get("extraction_confidence", 1.0)),
            created_at=command.created_at,
        )
        card.validate()
        if not card.summary:
            raise ValueError("card_summary_required")
        return card

    def _scope_applications(
        self,
        principal: AuthenticatedPrincipal,
        card_input: Mapping[str, Any],
    ) -> list[ScopeApplication]:
        del card_input
        owner_scope = (
            self.scope_directory.resolve_owner_team_handbook_scope(principal)
        )
        scopes = [
            ScopeApplication(
                scope_ref=owner_scope.scope_ref,
                scope_role="primary",
                transfer_basis="route_team_publication",
                expected_acl_version=owner_scope.acl_version,
                observed_scope_lifecycle_epoch=owner_scope.lifecycle_epoch,
                safety_generalization_hash=sha256_text(
                    "route3-team-handbook-scope.v1:"
                    f"{principal.team_id}:{principal.user_id}"
                ),
            )
        ]
        for scope in scopes:
            scope.validate()
            self.scope_directory.authorize_governed_scope(
                principal,
                scope.scope_ref,
                "propose",
                scope.expected_acl_version,
                scope.observed_scope_lifecycle_epoch,
            )
        return scopes

    def _ensure_command_evidence(
        self,
        command: OwnerKnowledgeCommand,
        card: KnowledgeCardDraft,
        evidence_mode: str,
    ) -> EvidenceClaim:
        key_id, digest = self.store.source_hmac_digest(
            owner_user_id=card.owner_user_id,
            source_ref_id=stable_id("owner-command-source", command.command_id),
            source_generation=1,
            cursor_range="owner-command",
            projection_digest=command.command_payload_hash,
        )
        claim = EvidenceClaim(
            claim_id=self._command_claim_id(command, card.resource_type),
            owner_user_id=card.owner_user_id,
            candidate_anchor=self.store.evidence_subject_ref(
                owner_user_id=card.owner_user_id,
                subject_kind="candidate_anchor",
                semantic_value=card.candidate_anchor,
            ),
            card_type=card.resource_type,
            safe_summary=(
                "Owner 显式提交或修正了一项专业工作知识；"
                "Ledger 不复制原始文本或项目细节。"
            ),
            evidence_mode=evidence_mode,
            claim_basis=evidence_mode,
            cluster_id=self.store.evidence_subject_ref(
                owner_user_id=card.owner_user_id,
                subject_kind="evidence_cluster",
                semantic_value=command.command_id,
            ),
            episode_id=self.store.evidence_subject_ref(
                owner_user_id=card.owner_user_id,
                subject_kind="work_episode",
                semantic_value=command.command_id,
            ),
            episode_boundary_ref=stable_id(
                "owner-command-episode", command.command_id
            ),
            episode_slice_ref=stable_id(
                "owner-command-episode", command.command_id
            ),
            source_ref_id=stable_id("owner-command-source", command.command_id),
            source_generation=1,
            source_range_class="owner_command",
            source_hmac_digest=digest,
            hmac_key_id=key_id,
            projection_version="owner-command.v1",
            occurred_at=command.created_at,
            scope_applications=card.scope_applications,
            # Explicit teach/correct drafts have already passed the complete
            # card-shape validator.  Preserve that fact in the Evidence
            # Ledger so later deletion/recalculation does not downgrade a
            # still-complete card merely because another observation vanished.
            structure_complete=True,
            created_at=command.created_at,
            updated_at=command.created_at,
        )
        result = self.store.append_evidence(claim)
        if result.get("claim_id") == claim.claim_id:
            return claim
        existing = self.store.list_evidence(
            card.owner_user_id,
            claim.candidate_anchor,
            card.resource_type,
            True,
        )
        matched = next((item for item in existing if item.claim_id == result.get("claim_id")), None)
        if matched is None:
            raise UserDistillationConflict("owner_command_evidence_replay_missing")
        return matched

    def _purge_local_target_from_directive(
        self,
        principal: AuthenticatedPrincipal,
        command_id: str,
        directive_digest: str,
        local_id: str,
    ) -> dict[str, Any]:
        asset = self.repository.get_asset(USER_ROUTE_SCOPE, local_id)
        if not asset or asset.owner_user_id != principal.user_id:
            raise PermissionError("purge_target_forbidden")
        tombstone = self.repository.get_tombstone(USER_ROUTE_SCOPE, local_id)
        directive_command_id = stable_id("purge-directive", f"{command_id}:{local_id}")
        if not tombstone:
            heads = self.repository.get_heads(USER_ROUTE_SCOPE, local_id)
            control = self._owned_card_control(principal, local_id)
            tombstone = self.repository.tombstone_asset(
                USER_ROUTE_SCOPE,
                local_id,
                owner_user_id=principal.user_id,
                exact_revision=int(control["local_revision"]),
                exact_content_hash=str(control["local_content_hash"]),
                expected_generation=heads.generation,
                expected_lifecycle_epoch=int(control["lifecycle_epoch"]),
                command_id=directive_command_id,
                command_payload_hash=directive_digest,
            )
        self.store.tombstone_card_control(
            command_id=str(tombstone["command_id"]),
            command_payload_hash=str(tombstone["command_payload_hash"]),
            owner_user_id=principal.user_id,
            local_resource_id=local_id,
            exact_revision=int(tombstone["exact_local_revision"]),
            exact_content_hash=str(tombstone["exact_local_content_hash"]),
            expected_head_generation=int(tombstone["expected_head_generation"]),
            expected_lifecycle_epoch=int(tombstone["expected_lifecycle_epoch"]),
            applied_head_generation=int(tombstone["head_generation"]),
            applied_lifecycle_epoch=int(tombstone["lifecycle_epoch"]),
            card_evidence_mode="detach_only",
        )
        tombstone_command_id = str(tombstone["command_id"])
        tombstone_hash = str(tombstone["command_payload_hash"])
        proposal_purge = self.proposal_outbox.purge_local_resource_payloads(local_id)
        purge = self.repository.purge_tombstoned_asset(
            USER_ROUTE_SCOPE,
            local_id,
            command_id=tombstone_command_id,
            command_payload_hash=tombstone_hash,
        )
        self.store.redact_owner_commands_for_local_resource(
            principal.user_id,
            local_id,
            excluding_command_id="",
        )
        return {"local_resource_id": local_id, "purge": purge, "proposal_purge": proposal_purge}

    def _normalize_command(
        self,
        principal: AuthenticatedPrincipal,
        intent: Mapping[str, Any],
        *,
        existing_payload: Mapping[str, Any] | None,
    ) -> OwnerKnowledgeCommand:
        allowed_intent_fields = {
            "command_id",
            "operation",
            "target_resource_ref",
            "requested_resource_type",
            "expected_revision",
            "expected_content_hash",
            "expected_head_generation",
            "expected_lifecycle_epoch",
            "scope_ref",
            "expected_acl_version",
            "expected_scope_lifecycle_epoch",
            "structured_patch_or_owner_text",
            "draft_card",
            "evidence_claim_ids",
            "expected_ledger_revisions",
            "affected_card_controls",
            "component_control",
            "card_evidence_mode",
            "created_at",
            "command_payload_hash",
            "owner_user_id",
            "endpoint_id",
            "team_id",
            "semantic_payload_deleted",
        } | CARD_INPUT_FIELDS
        unknown = sorted(set(intent) - allowed_intent_fields)
        if unknown:
            raise ValueError(
                f"owner_knowledge_intent_unknown_fields:{','.join(unknown)}"
            )
        operation = str(intent.get("operation", ""))
        affected_controls = intent.get("affected_card_controls", [])
        if not isinstance(affected_controls, list) or any(
            not isinstance(item, Mapping) for item in affected_controls
        ):
            raise ValueError("delete_evidence_affected_control_object_required")
        structured = (
            self._normalize_structured_intent(intent)
            if operation in {"teach", "correct", "bind_component", "grant_component_access"}
            else ""
        )
        created_at = str(intent.get("created_at", ""))
        if not created_at and existing_payload:
            created_at = str(existing_payload.get("created_at", ""))
        created_at = created_at or now_iso()
        command = OwnerKnowledgeCommand(
            command_id=str(intent.get("command_id", "")),
            command_payload_hash="",
            operation=operation,
            owner_user_id=principal.user_id,
            endpoint_id=principal.endpoint_id,
            target_resource_ref=self._normalize_target_ref(intent.get("target_resource_ref", {})),
            requested_resource_type=str(intent.get("requested_resource_type", "")),
            expected_revision=int(intent.get("expected_revision", 0) or 0),
            expected_content_hash=str(intent.get("expected_content_hash", "")),
            expected_head_generation=int(intent.get("expected_head_generation", 0) or 0),
            expected_lifecycle_epoch=int(intent.get("expected_lifecycle_epoch", 0) or 0),
            scope_ref=str(intent.get("scope_ref", "")),
            expected_acl_version=int(intent.get("expected_acl_version", 0) or 0),
            expected_scope_lifecycle_epoch=int(intent.get("expected_scope_lifecycle_epoch", 0) or 0),
            structured_patch_or_owner_text=structured,
            evidence_claim_ids=[str(item) for item in intent.get("evidence_claim_ids", [])],
            expected_ledger_revisions=[int(item) for item in intent.get("expected_ledger_revisions", [])],
            affected_card_controls=[
                self._normalize_affected_card_control(item)
                for item in affected_controls
            ],
            component_control=self._normalize_component_control(
                intent.get("component_control", {}),
                operation,
            ),
            card_evidence_mode=str(intent.get("card_evidence_mode", "detach_only")),
            created_at=created_at,
        )
        body = asdict(command)
        body.pop("command_payload_hash", None)
        command.command_payload_hash = sha256_text(canonical_json(body))
        command.validate()
        return command

    def _normalize_structured_intent(self, intent: Mapping[str, Any]) -> str:
        raw = intent.get("structured_patch_or_owner_text", "")
        if isinstance(raw, Mapping):
            payload: dict[str, Any] = dict(raw)
        elif isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                parsed = None
            payload = dict(parsed) if isinstance(parsed, dict) else ({"owner_text": raw} if raw else {})
        else:
            raise ValueError("structured_patch_or_owner_text_invalid")
        explicit_card = intent.get("draft_card")
        card = dict(explicit_card) if isinstance(explicit_card, Mapping) else dict(payload.get("card", {}))
        for key in CARD_INPUT_FIELDS:
            if key in intent:
                card[key] = intent[key]
        if card:
            payload["card"] = card
        return canonical_json(payload) if payload else ""

    @staticmethod
    def _normalize_target_ref(value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            return {}
        target = dict(value)
        kind = str(target.get("identity_kind", ""))
        if kind == LOCAL_TARGET_KIND:
            return {
                "identity_kind": kind,
                "local_resource_id": str(target.get("local_resource_id", "")),
            }
        if kind == CANONICAL_TARGET_KIND:
            return {
                "identity_kind": kind,
                "canonical_resource_id": str(target.get("canonical_resource_id", "")),
            }
        return target

    @classmethod
    def _normalize_affected_card_control(cls, value: Mapping[str, Any]) -> dict[str, Any]:
        if not set(value).issubset(DELETE_EVIDENCE_LOCAL_CONTROL_FIELDS):
            raise ValueError("delete_evidence_local_control_fields_invalid")
        normalized: dict[str, Any] = {
            "local_resource_id": str(value.get("local_resource_id", "")),
            "exact_local_revision": int(
                value.get("exact_local_revision", 0) or 0
            ),
            "exact_local_content_hash": str(
                value.get("exact_local_content_hash", "")
            ),
            "expected_local_control_revision": int(
                value.get("expected_local_control_revision", 0) or 0
            ),
            "expected_local_head_generation": int(
                value.get("expected_local_head_generation", 0) or 0
            ),
            "expected_local_lifecycle_epoch": int(
                value.get("expected_local_lifecycle_epoch", 0) or 0
            ),
        }
        if "canonical_control" in value:
            canonical = value["canonical_control"]
            if (
                not isinstance(canonical, Mapping)
                or set(canonical)
                != DELETE_EVIDENCE_CANONICAL_CONTROL_FIELDS
            ):
                raise ValueError(
                    "delete_evidence_canonical_control_fields_invalid"
                )
            revoked_refs = canonical.get("revoked_attestation_refs")
            if (
                not isinstance(revoked_refs, list)
                or any(
                    not isinstance(item, str) or not item
                    for item in revoked_refs
                )
                or len(set(revoked_refs)) != len(revoked_refs)
            ):
                raise ValueError(
                    "delete_evidence_canonical_attestation_refs_invalid"
                )
            normalized["canonical_control"] = {
                "canonical_resource_id": str(
                    canonical.get("canonical_resource_id", "")
                ),
                "exact_canonical_revision": int(
                    canonical.get("exact_canonical_revision", 0) or 0
                ),
                "exact_canonical_content_hash": str(
                    canonical.get("exact_canonical_content_hash", "")
                ),
                "expected_canonical_head_generation": int(
                    canonical.get("expected_canonical_head_generation", 0)
                    or 0
                ),
                "expected_canonical_lifecycle_epoch": int(
                    canonical.get("expected_canonical_lifecycle_epoch", 0)
                    or 0
                ),
                "revoked_attestation_refs": sorted(revoked_refs),
            }
        return normalized

    @staticmethod
    def _normalize_component_control(
        value: Any,
        operation: str,
    ) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            raise ValueError("component_control_object_required")
        if operation not in {"bind_component", "grant_component_access"}:
            if value:
                raise ValueError("component_control_not_allowed")
            return {}
        action = ""
        if operation == "bind_component":
            allowed = _LOCAL_BIND_COMPONENT_FIELDS
            required = frozenset(
                {
                    "component_ref_id",
                    "expected_component_contract_hash",
                    "expected_full_content_digest",
                    "content_strategy",
                }
            )
        else:
            if "access_action" not in value or not isinstance(
                value["access_action"], str
            ):
                raise ValueError("component_access_action_required")
            action = str(value["access_action"])
            if action == "grant":
                allowed = _LOCAL_GRANT_COMPONENT_FIELDS
                required = (
                    _LOCAL_COMPONENT_CANONICAL_FIELDS
                    | _LOCAL_COMPONENT_ARTIFACT_FIELDS
                    | frozenset(
                        {
                            "access_action",
                            "read_operations",
                            "expected_grant_id",
                            "expected_grant_revision",
                        }
                    )
                )
            elif action == "withdraw":
                allowed = _LOCAL_WITHDRAW_COMPONENT_FIELDS
                required = _LOCAL_COMPONENT_CANONICAL_FIELDS | frozenset(
                    {
                        "access_action",
                        "expected_grant_id",
                        "expected_grant_revision",
                    }
                )
            else:
                raise ValueError("component_access_action_invalid")
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise ValueError(
                "component_control_field_invalid:" + ",".join(unknown)
            )
        missing = sorted(required - set(value))
        if missing:
            raise ValueError(
                "component_control_field_required:" + ",".join(missing)
            )
        normalized = {
            key: (
                list(item)
                if key == "read_operations" and isinstance(item, list)
                else item
            )
            for key, item in value.items()
        }
        if operation == "bind_component":
            if normalized["content_strategy"] != "owner_read_through":
                raise ValueError("component_content_strategy_invalid")
        else:
            grant_id = str(normalized["expected_grant_id"])
            grant_revision = int(normalized["expected_grant_revision"])
            if action == "grant":
                operations = normalized["read_operations"]
                if (
                    not isinstance(operations, list)
                    or not operations
                    or any(
                        not isinstance(item, str)
                        or item not in COMPONENT_READ_OPERATIONS
                        for item in operations
                    )
                    or len(set(operations)) != len(operations)
                ):
                    raise ValueError("component_access_operations_invalid")
                normalized["read_operations"] = sorted(operations)
                if bool(grant_id) != bool(grant_revision) or grant_revision < 0:
                    raise ValueError("component_access_grant_cas_invalid")
            elif not grant_id or grant_revision < 1:
                raise ValueError("component_access_withdraw_grant_required")
            normalized["expected_grant_id"] = grant_id
            normalized["expected_grant_revision"] = grant_revision
        return normalized

    @staticmethod
    def _structured_payload(command: OwnerKnowledgeCommand) -> dict[str, Any]:
        raw = command.structured_patch_or_owner_text
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return {"owner_text": raw}
        return dict(value) if isinstance(value, dict) else {}

    @staticmethod
    def _command_claim_id(command: OwnerKnowledgeCommand, resource_type: str) -> str:
        return stable_id("claim", f"{command.owner_user_id}:{command.command_id}:{resource_type}")

    @staticmethod
    def _target_kind(command: OwnerKnowledgeCommand) -> str:
        return str(command.target_resource_ref.get("identity_kind", ""))

    def _local_target_id(self, command: OwnerKnowledgeCommand) -> str:
        if self._target_kind(command) != LOCAL_TARGET_KIND:
            raise ValueError("local_generated_asset_target_required")
        local_id = str(command.target_resource_ref.get("local_resource_id", ""))
        if not local_id:
            raise ValueError("local_resource_id_required")
        return local_id

    def _owned_active_asset(self, principal: AuthenticatedPrincipal, local_id: str):
        asset = self.repository.get_asset(USER_ROUTE_SCOPE, local_id)
        if (
            not asset
            or asset.owner_user_id != principal.user_id
            or asset.manifest.get("lifecycle_status", "active") != "active"
        ):
            raise PermissionError("local_user_knowledge_target_forbidden")
        return asset

    def _owned_card_control(self, principal: AuthenticatedPrincipal, local_id: str) -> dict[str, Any]:
        control = self.store.get_card_control(local_id)
        if not control or control.get("owner_user_id") != principal.user_id:
            raise PermissionError("local_user_knowledge_target_forbidden")
        return control

    def _set_phase(
        self,
        command: OwnerKnowledgeCommand,
        phase: str,
        reason: str,
    ) -> dict[str, Any]:
        current = self.store.get_owner_command(command.command_id)
        if not current:
            raise KeyError("owner_command_not_found")
        if (
            current.get("phase") == phase
            and str(current.get("reason", "")) == reason
        ):
            return {
                "command_id": command.command_id,
                "command_payload_hash": command.command_payload_hash,
                "phase": phase,
                "status_cursor": int(current["status_cursor"]),
                "reason": reason,
                "updated_at": str(current.get("updated_at", "")),
            }
        return self.store.set_command_status(
            command.command_id,
            int(current["status_cursor"]),
            phase,
            reason,
        )

    def _retryable(self, command: OwnerKnowledgeCommand, exc: Exception) -> dict[str, Any]:
        return self._set_phase(command, "retryable", f"{type(exc).__name__}:{exc}")

    def _terminal_response(
        self,
        command: OwnerKnowledgeCommand,
        principal: AuthenticatedPrincipal,
        receipt: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Return an ephemeral review body without changing the receipt."""

        value = dict(receipt)
        if command.operation != "review" or value.get("outcome") != "completed":
            return value
        if self._target_kind(command) == LOCAL_TARGET_KIND:
            selector = value.get("review_selector")
            if not isinstance(selector, Mapping):
                raise UserDistillationConflict("local_review_selector_invalid")
            try:
                review = self._local_review_payload(principal, selector)
            except (
                GeneratedAssetNotFoundError,
                PermissionError,
                UserDistillationConflict,
            ):
                return value
            return {**value, "review": review}
        central_receipt = value.get("central_command_receipt")
        if not isinstance(central_receipt, Mapping):
            raise UserDistillationConflict("central_review_receipt_invalid")
        if self.central_port is None:
            return value
        try:
            hydrated = self.central_port.retry_owner_command(
                principal,
                command.command_id,
            )
        except (ConnectionError, TimeoutError, OSError):
            return value
        if not isinstance(hydrated, Mapping):
            raise ConnectionError("central_owner_command_response_invalid")
        if (
            hydrated.get("command_id") != command.command_id
            or hydrated.get("command_payload_hash")
            != central_receipt.get("command_payload_hash")
        ):
            raise UserDistillationConflict("central_review_receipt_conflict")
        ephemeral = dict(hydrated)
        if "review" not in ephemeral:
            return value
        review = ephemeral["review"]
        if not isinstance(review, Mapping):
            raise UserDistillationConflict("central_review_receipt_invalid")
        return {**value, "review": dict(review)}

    def _complete(
        self,
        command: OwnerKnowledgeCommand,
        outcome: str,
        reason: str,
        **values: Any,
    ) -> dict[str, Any]:
        current = self.store.get_owner_command(command.command_id)
        if current and current.get("receipt"):
            return dict(current["receipt"])
        return self.store.complete_owner_command(
            command.command_id,
            {
                "command_payload_hash": command.command_payload_hash,
                "operation": command.operation,
                "outcome": outcome,
                "reason": reason,
                **values,
            },
        )

    @staticmethod
    def _normalized_purge_targets(value: Any) -> list[dict[str, str]]:
        if not isinstance(value, list) or not value:
            raise ValueError("purge_target_refs_required")
        result: list[dict[str, str]] = []
        for item in value:
            if not isinstance(item, Mapping):
                raise ValueError("purge_target_invalid")
            kind = str(item.get("identity_kind", ""))
            if kind == LOCAL_TARGET_KIND and item.get("local_resource_id"):
                result.append({"identity_kind": kind, "local_resource_id": str(item["local_resource_id"])})
            elif kind == CANONICAL_TARGET_KIND and item.get("canonical_resource_id"):
                result.append({"identity_kind": kind, "canonical_resource_id": str(item["canonical_resource_id"])})
            elif kind == "evidence_claim" and item.get("evidence_claim_id"):
                result.append({"identity_kind": kind, "evidence_claim_id": str(item["evidence_claim_id"])})
            else:
                raise ValueError("purge_target_invalid")
        return result

    @staticmethod
    def _require_principal(principal: AuthenticatedPrincipal) -> None:
        if not principal.user_id or not principal.endpoint_id or not principal.team_id:
            raise PermissionError("authenticated_principal_required")

    @staticmethod
    def _require_command_id(command_id: str) -> None:
        if not SAFE_COMMAND_ID.fullmatch(command_id):
            raise ValueError("owner_command_id_invalid")


def validate_scope_expansion(
    base_manifest: Mapping[str, Any] | None,
    scopes: list[ScopeApplication],
) -> None:
    if not base_manifest:
        return
    previous = {
        str(item.get("scope_ref", ""))
        for item in base_manifest.get("scope_applications", [])
        if isinstance(item, Mapping) and item.get("scope_ref")
    }
    for scope in scopes:
        if scope.scope_ref in previous:
            continue
        if scope.transfer_basis not in {
            "repeated_cross_task",
            "explicit_owner_transfer",
            "route_team_publication",
        } or not re.fullmatch(
            r"sha256:[0-9a-f]{64}",
            scope.safety_generalization_hash,
        ):
            raise ValueError("scope_expansion_requires_safe_owner_transfer")


def reserved_explicit_owner_calls_per_day(
    paths: ContextPaths | None = None,
) -> int:
    if paths is not None:
        return int(
            llm_budget_config(load_runtime_config(paths))[
                "explicit_owner_daily_calls"
            ]
        )
    raw = os.environ.get(
        "SHARED_CONTEXT_USER_DISTILLATION_EXPLICIT_OWNER_CALLS_PER_DAY",
        str(DEFAULT_RESERVED_EXPLICIT_OWNER_CALLS_PER_DAY),
    )
    try:
        return max(1, min(100, int(raw)))
    except ValueError:
        return DEFAULT_RESERVED_EXPLICIT_OWNER_CALLS_PER_DAY


def explicit_owner_budget_limits(
    paths: ContextPaths | None = None,
) -> dict[str, int]:
    if paths is not None:
        budget = llm_budget_config(load_runtime_config(paths))
        return {
            "max_calls_per_day": int(budget["explicit_owner_daily_calls"]),
            "max_input_tokens_per_day": int(
                budget["explicit_owner_daily_input_tokens"]
            ),
            "max_output_tokens_per_day": int(
                budget["explicit_owner_daily_output_tokens"]
            ),
        }
    return {
        "max_calls_per_day": reserved_explicit_owner_calls_per_day(),
        "max_input_tokens_per_day": _positive_env_limit(
            "SHARED_CONTEXT_USER_DISTILLATION_EXPLICIT_OWNER_DAILY_INPUT_TOKENS",
            DEFAULT_EXPLICIT_OWNER_INPUT_TOKENS_PER_DAY,
        ),
        "max_output_tokens_per_day": _positive_env_limit(
            "SHARED_CONTEXT_USER_DISTILLATION_EXPLICIT_OWNER_DAILY_OUTPUT_TOKENS",
            DEFAULT_EXPLICIT_OWNER_OUTPUT_TOKENS_PER_DAY,
        ),
    }


def _positive_env_limit(name: str, default: int) -> int:
    try:
        return max(1, min(10_000_000, int(os.environ.get(name, str(default)))))
    except ValueError:
        return default


__all__ = [
    "CentralOwnerCommandPort",
    "UserKnowledgeCommandService",
    "explicit_owner_budget_limits",
    "reserved_explicit_owner_calls_per_day",
]
