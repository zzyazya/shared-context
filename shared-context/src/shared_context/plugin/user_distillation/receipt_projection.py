from __future__ import annotations

from typing import Any, Mapping

from ...contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
)
from ...contracts.utils import sha256_text, stable_id
from ...contracts.user_components import (
    apply_canonical_binding_to_local_components,
    bind_canonical_component,
    canonical_component_contract_hash,
    replace_method_component_section,
)
from ..generated_assets import (
    GeneratedChangeProposal,
    GeneratedProposalOutbox,
    GeneratedProposalReceipt,
    LocalGeneratedAssetRepository,
)
from .adapters import (
    UserArtifactRegistryAdapter,
    artifact_candidate_ref,
)
from .components import knowledge_card_from_local_asset
from .engine import (
    build_proposal,
    canonical_safe_method_component_refs,
    safe_card_metadata,
)
from .storage import (
    UserDistillationConflict,
    UserDistillationStore,
    canonical_json,
)


USER_DISTILLATION_ROUTE_SCOPE = "user_distillation"


class UserGeneratedReceiptProjector:
    """Project completed Generated receipts into the User card control view."""

    def __init__(
        self,
        store: UserDistillationStore,
        repository: LocalGeneratedAssetRepository,
    ) -> None:
        self.store = store
        self.repository = repository

    def __call__(
        self,
        principal: AuthenticatedPrincipal,
        proposal: GeneratedChangeProposal,
        receipt: GeneratedProposalReceipt,
    ) -> dict[str, Any]:
        try:
            return self._project(principal, proposal, receipt)
        except UserDistillationConflict as error:
            if str(error) != "user_receipt_projection_canonical_identity_conflict":
                raise
            return {
                "status": "conflict",
                "reason": str(error),
                "local_resource_id": proposal.local_resource_id,
                "proposal_id": proposal.proposal_id,
                "receipt_cursor": receipt.receipt_cursor,
            }

    def _project(
        self,
        principal: AuthenticatedPrincipal,
        proposal: GeneratedChangeProposal,
        receipt: GeneratedProposalReceipt,
    ) -> dict[str, Any]:
        if (
            proposal.route_scope != USER_DISTILLATION_ROUTE_SCOPE
            or receipt.route_scope != USER_DISTILLATION_ROUTE_SCOPE
        ):
            raise ValueError("user_receipt_projection_route_mismatch")
        if receipt.proposal_id != proposal.proposal_id:
            raise UserDistillationConflict(
                "user_receipt_projection_proposal_id_conflict"
            )
        if receipt.proposal_payload_hash != proposal.proposal_payload_hash:
            raise UserDistillationConflict(
                "user_receipt_projection_proposal_hash_conflict"
            )
        if (
            proposal.owner_user_id != principal.user_id
            or proposal.origin_endpoint_id != principal.endpoint_id
        ):
            raise PermissionError(
                "user_receipt_projection_principal_mismatch"
            )
        if (
            receipt.input_base_revision != proposal.base_canonical_revision
            or receipt.input_base_content_hash
            != proposal.base_canonical_content_hash
        ):
            raise UserDistillationConflict(
                "user_receipt_projection_input_base_conflict"
            )
        if (
            not isinstance(proposal.route_payload, dict)
            or proposal.route_payload.get("schema_version")
            != "user_knowledge_change.v2"
        ):
            raise ValueError("user_receipt_projection_schema_mismatch")

        asset = self.repository.get_asset(
            USER_DISTILLATION_ROUTE_SCOPE,
            proposal.local_resource_id,
        )
        if asset is None:
            raise KeyError("user_receipt_projection_asset_missing")
        if (
            asset.owner_user_id != proposal.owner_user_id
            or asset.resource_type != proposal.resource_type
        ):
            raise UserDistillationConflict(
                "user_receipt_projection_asset_identity_conflict"
            )
        local_revision = self.repository.read_local_revision(
            USER_DISTILLATION_ROUTE_SCOPE,
            proposal.local_resource_id,
            proposal.local_revision,
            proposal.local_content_hash,
        )
        if local_revision is None:
            raise KeyError("user_receipt_projection_local_revision_missing")
        if (
            local_revision.local_resource_id != proposal.local_resource_id
            or local_revision.local_revision != proposal.local_revision
            or local_revision.local_content_hash != proposal.local_content_hash
        ):
            raise UserDistillationConflict(
                "user_receipt_projection_local_revision_conflict"
            )

        generated_binding = self.repository.get_canonical_binding(
            USER_DISTILLATION_ROUTE_SCOPE,
            proposal.local_resource_id,
        )
        expected_binding_status = (
            "bound" if receipt.outcome == "completed" else receipt.outcome
        )
        if generated_binding.receipt_cursor < receipt.receipt_cursor:
            raise UserDistillationConflict(
                "user_receipt_projection_generated_binding_conflict"
            )
        if generated_binding.receipt_cursor == receipt.receipt_cursor and (
            generated_binding.binding_status != expected_binding_status
            or generated_binding.proposal_id != receipt.proposal_id
            or generated_binding.proposal_payload_hash
            != receipt.proposal_payload_hash
            or generated_binding.canonical_resource_id
            != receipt.canonical_resource_id
            or generated_binding.accepted_canonical_revision
            != receipt.accepted_canonical_revision
            or generated_binding.accepted_canonical_content_hash
            != receipt.accepted_canonical_content_hash
        ):
            raise UserDistillationConflict(
                "user_receipt_projection_generated_binding_conflict"
            )

        return self.store.project_generated_receipt(
            owner_user_id=proposal.owner_user_id,
            local_resource_id=proposal.local_resource_id,
            local_revision=proposal.local_revision,
            local_content_hash=proposal.local_content_hash,
            proposal_id=proposal.proposal_id,
            proposal_payload_hash=proposal.proposal_payload_hash,
            canonical_resource_id=receipt.canonical_resource_id,
            accepted_canonical_revision=(
                receipt.accepted_canonical_revision
            ),
            accepted_canonical_content_hash=(
                receipt.accepted_canonical_content_hash
            ),
            receipt_cursor=receipt.receipt_cursor,
            outcome=receipt.outcome,
        )


class UserArtifactBindingReconciler:
    """Promote newly bound method components into exact User card revisions.

    Artifact publication and User-card canonicalization are independent
    asynchronous commits.  This reconciler joins them only after both exact
    bases are durable, then appends one deterministic local revision and one
    normal User proposal.  The local manifest is updated last, so a crash at
    any earlier point leaves the original local artifact reference available
    for an idempotent retry.
    """

    def __init__(
        self,
        *,
        store: UserDistillationStore,
        repository: LocalGeneratedAssetRepository,
        proposal_outbox: GeneratedProposalOutbox,
        artifacts: UserArtifactRegistryAdapter,
        scope_directory: GovernedScopeDirectory,
    ) -> None:
        self.store = store
        self.repository = repository
        self.proposal_outbox = proposal_outbox
        self.artifacts = artifacts
        self.scope_directory = scope_directory

    def __call__(
        self,
        principal: AuthenticatedPrincipal,
    ) -> Mapping[str, Any]:
        items: list[dict[str, Any]] = []
        for asset in sorted(
            self.repository.list_assets(USER_DISTILLATION_ROUTE_SCOPE),
            key=lambda item: item.local_resource_id,
        ):
            if (
                asset.owner_user_id != principal.user_id
                or asset.resource_type != "user_method_playbook"
                or asset.manifest.get("lifecycle_status", "active")
                != "active"
            ):
                continue
            result = self._reconcile_asset(principal, asset)
            if result.get("status") != "not_applicable":
                items.append(dict(result))
        return {
            "status": "ok",
            "checked": len(
                self.repository.list_assets(
                    USER_DISTILLATION_ROUTE_SCOPE
                )
            ),
            "changed": sum(
                1 for item in items if item.get("status") == "queued"
            ),
            "items": items,
        }

    def _reconcile_asset(
        self,
        principal: AuthenticatedPrincipal,
        asset: Any,
    ) -> dict[str, Any]:
        local_id = str(asset.local_resource_id)
        current = self.repository.read_local_head(
            USER_DISTILLATION_ROUTE_SCOPE,
            local_id,
        )
        control = self.store.get_card_control(local_id)
        if current is None or control is None:
            return {
                "status": "not_applicable",
                "local_resource_id": local_id,
            }
        if (
            int(control["local_revision"]) != current.local_revision
            or str(control["local_content_hash"])
            != current.local_content_hash
        ):
            return {
                "status": "deferred",
                "reason": "user_component_card_control_not_at_local_head",
                "local_resource_id": local_id,
            }
        generated_binding = self.repository.get_canonical_binding(
            USER_DISTILLATION_ROUTE_SCOPE,
            local_id,
        )
        if (
            generated_binding.binding_status != "bound"
            or not generated_binding.canonical_resource_id
            or generated_binding.accepted_canonical_revision < 1
            or not generated_binding.accepted_canonical_content_hash
            or str(control["canonical_resource_id"])
            != generated_binding.canonical_resource_id
            or int(control["accepted_canonical_revision"])
            != generated_binding.accepted_canonical_revision
            or str(control["accepted_canonical_content_hash"])
            != generated_binding.accepted_canonical_content_hash
        ):
            return {
                "status": "deferred",
                "reason": "user_component_card_canonical_base_pending",
                "local_resource_id": local_id,
            }

        local_components = [
            dict(item)
            for item in asset.manifest.get("method_components", [])
            if isinstance(item, Mapping)
        ]
        canonical_components = canonical_safe_method_component_refs(
            local_components
        )
        bound_artifact_ids: list[str] = []
        exact_targets: list[dict[str, Any]] = []
        for component in list(local_components):
            artifact_ref = component.get("artifact_ref")
            if not isinstance(artifact_ref, Mapping):
                continue
            local_artifact_id = str(
                artifact_ref.get("local_artifact_id", "")
            )
            if not local_artifact_id:
                continue
            resolved = self.artifacts.resolve_component_candidate(
                principal=principal,
                candidate_ref=artifact_candidate_ref(local_artifact_id),
                operation="reference",
            )
            if not resolved or not resolved.get("canonical_resource_id"):
                continue
            if (
                str(component.get("expected_full_content_digest", ""))
                != str(resolved["full_content_digest"])
                or int(
                    component.get(
                        "expected_local_artifact_record_revision", 0
                    )
                    or 0
                )
                != int(resolved["record_revision"])
            ):
                return {
                    "status": "review_required",
                    "reason": "user_component_local_artifact_exact_version_stale",
                    "local_resource_id": local_id,
                    "component_ref_id": str(
                        component.get("component_ref_id", "")
                    ),
                }
            exact_target = {
                "component_ref_id": str(
                    component.get("component_ref_id", "")
                ),
                "local_artifact_id": local_artifact_id,
                "canonical_artifact_resource_id": str(
                    resolved["canonical_resource_id"]
                ),
                "canonical_artifact_view_id": str(
                    resolved["canonical_view_id"]
                ),
                "canonical_artifact_view_revision": int(
                    resolved["canonical_view_revision"]
                ),
                "route_scope": str(resolved["route_scope"]),
                "governed_scope_ref": str(
                    resolved["governed_scope_ref"]
                ),
                "expected_canonical_artifact_record_revision": int(
                    resolved["canonical_record_revision"]
                ),
                "expected_full_content_digest": str(
                    resolved["full_content_digest"]
                ),
            }
            existing_target = dict(
                next(
                    item
                    for item in canonical_components
                    if str(item.get("component_ref_id", ""))
                    == exact_target["component_ref_id"]
                ).get("component_target", {})
            )
            if (
                existing_target.get("kind")
                == "canonical_artifact_view"
                and str(
                    existing_target.get(
                        "canonical_artifact_resource_id", ""
                    )
                )
                == exact_target["canonical_artifact_resource_id"]
                and str(
                    existing_target.get(
                        "canonical_artifact_view_id", ""
                    )
                )
                == exact_target["canonical_artifact_view_id"]
                and int(
                    existing_target.get("canonical_view_revision", 0)
                    or 0
                )
                == exact_target["canonical_artifact_view_revision"]
                and int(
                    component.get(
                        "expected_canonical_artifact_record_revision", 0
                    )
                    or 0
                )
                == exact_target[
                    "expected_canonical_artifact_record_revision"
                ]
                and str(component.get("content_strategy", ""))
                == "owner_read_through"
            ):
                continue
            component_ref_id = exact_target["component_ref_id"]
            current_contract = next(
                item
                for item in canonical_components
                if str(item.get("component_ref_id", ""))
                == component_ref_id
            )
            canonical_components = bind_canonical_component(
                canonical_components,
                component_ref_id=component_ref_id,
                expected_contract_hash=canonical_component_contract_hash(
                    current_contract
                ),
                canonical_artifact_resource_id=exact_target[
                    "canonical_artifact_resource_id"
                ],
                canonical_artifact_view_id=exact_target[
                    "canonical_artifact_view_id"
                ],
                canonical_artifact_view_revision=exact_target[
                    "canonical_artifact_view_revision"
                ],
                route_scope=exact_target["route_scope"],
                governed_scope_ref=exact_target[
                    "governed_scope_ref"
                ],
                expected_canonical_artifact_record_revision=exact_target[
                    "expected_canonical_artifact_record_revision"
                ],
                expected_full_content_digest=exact_target[
                    "expected_full_content_digest"
                ],
                content_strategy="owner_read_through",
            )
            local_components = apply_canonical_binding_to_local_components(
                local_components,
                canonical_components,
                component_ref_id=component_ref_id,
            )
            bound_artifact_ids.append(local_artifact_id)
            exact_targets.append(exact_target)

        if not exact_targets:
            return {
                "status": "not_applicable",
                "local_resource_id": local_id,
            }

        binding_digest = sha256_text(
            canonical_json(sorted(exact_targets, key=lambda item: item["component_ref_id"]))
        )
        effect_id = stable_id(
            "user-component-binding",
            f"{local_id}:{binding_digest}",
        )
        based_on = {
            "canonical_resource_id": (
                generated_binding.canonical_resource_id
            ),
            "canonical_revision": (
                generated_binding.accepted_canonical_revision
            ),
            "canonical_content_hash": (
                generated_binding.accepted_canonical_content_hash
            ),
        }
        if current.processing_unit_id == effect_id:
            durable_based_on = current.route_payload.get("based_on")
            if not isinstance(durable_based_on, Mapping):
                raise UserDistillationConflict(
                    "user_component_binding_base_missing"
                )
            based_on = dict(durable_based_on)

        content = replace_method_component_section(
            current.content,
            canonical_components,
        )
        card = knowledge_card_from_local_asset(
            asset,
            content,
            local_components,
            current.generated_at,
        )
        card.based_on_canonical_resource_id = str(
            based_on["canonical_resource_id"]
        )
        card.based_on_canonical_revision = int(
            based_on["canonical_revision"]
        )
        card.based_on_canonical_content_hash = str(
            based_on["canonical_content_hash"]
        )
        metadata = {
            **safe_card_metadata(card),
            "lifecycle_epoch": int(
                asset.manifest.get("lifecycle_epoch", 1) or 1
            ),
        }
        revision = self.repository.append_local_revision(
            USER_DISTILLATION_ROUTE_SCOPE,
            local_id,
            content,
            processing_unit_id=effect_id,
            expected_parent_revision=current.local_revision,
            expected_parent_content_hash=current.local_content_hash,
            governance_run_id=effect_id,
            artifact_refs=sorted(set(bound_artifact_ids)),
            route_payload={
                "manifest": metadata,
                "based_on": based_on,
                "owner_action": "artifact_binding_reconcile",
                "method_component_refs": canonical_components,
            },
        )
        head = self.repository.read_local_head(
            USER_DISTILLATION_ROUTE_SCOPE,
            local_id,
        )
        if (
            head is None
            or head.local_revision != revision.local_revision
            or head.local_content_hash != revision.local_content_hash
        ):
            raise UserDistillationConflict(
                "user_component_binding_local_head_changed"
            )
        card.created_at = revision.generated_at
        evidence_by_id = {
            claim.claim_id: claim
            for claim in self.store.list_evidence(principal.user_id)
        }
        evidence_ref_ids = list(dict.fromkeys(card.evidence_refs))
        evidence = [
            evidence_by_id[claim_id]
            for claim_id in evidence_ref_ids
            if claim_id in evidence_by_id
        ]
        if len(evidence) != len(evidence_ref_ids) or not evidence:
            raise UserDistillationConflict(
                "user_component_binding_live_evidence_missing"
            )
        for scope in card.scope_applications:
            self.scope_directory.authorize_governed_scope(
                principal,
                scope.scope_ref,
                "propose",
                scope.expected_acl_version,
                scope.observed_scope_lifecycle_epoch,
            )
        proposal = build_proposal(
            card,
            revision.local_revision,
            effect_id,
            principal.endpoint_id,
            evidence,
        )
        queued = self.proposal_outbox.enqueue(proposal)
        latest_control = self.store.get_card_control(local_id)
        if not (
            latest_control
            and int(latest_control["local_revision"])
            == revision.local_revision
            and str(latest_control["local_content_hash"])
            == revision.local_content_hash
            and str(latest_control["binding_status"]) == "bound"
            and int(latest_control["accepted_canonical_revision"])
            > int(based_on["canonical_revision"])
        ):
            self.store.record_card_control(
                card,
                revision.local_revision,
                revision.local_content_hash,
                canonical_resource_id=str(
                    based_on["canonical_resource_id"]
                ),
                accepted_canonical_revision=int(
                    based_on["canonical_revision"]
                ),
                accepted_canonical_content_hash=str(
                    based_on["canonical_content_hash"]
                ),
                binding_status="pending",
            )
        latest_asset = self.repository.get_asset(
            USER_DISTILLATION_ROUTE_SCOPE,
            local_id,
        )
        if latest_asset is None:
            raise KeyError("user_component_binding_asset_missing")
        if latest_asset.manifest != metadata:
            self.repository.update_manifest(
                USER_DISTILLATION_ROUTE_SCOPE,
                local_id,
                metadata,
                expected_control_revision=latest_asset.control_revision,
            )
        return {
            "status": "queued",
            "local_resource_id": local_id,
            "local_revision": revision.local_revision,
            "local_content_hash": revision.local_content_hash,
            "proposal_id": queued.proposal_id,
            "proposal_payload_hash": queued.proposal_payload_hash,
            "component_ref_ids": sorted(
                item["component_ref_id"] for item in exact_targets
            ),
        }
