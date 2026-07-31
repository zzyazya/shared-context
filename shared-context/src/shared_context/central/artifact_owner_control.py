from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ..contracts.governance import AuthenticatedPrincipal, GovernedScopeDirectory
from ..contracts.generated_proposal import generated_proposal_payload_hash
from ..contracts.utils import now_iso, sha256_text, stable_id
from ..contracts.user_components import (
    bind_canonical_component,
    replace_method_component_section,
)
from .artifact_registry import (
    AuthenticatedArtifactPrincipal,
    CentralArtifactConflict,
    CentralArtifactRegistry,
    artifact_command_scope_operations,
    command_payload_hash,
)
from .generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetConflictError,
    GeneratedRouteDecision,
)
from .user_control import normalize_central_component_control


class CentralArtifactOwnerControl:
    """Deterministic component binding and Artifact scope-grant control."""

    def __init__(
        self,
        *,
        artifacts: CentralArtifactRegistry,
        generated: CentralGeneratedAssetRepository,
        scopes: GovernedScopeDirectory,
        artifact_principal: Callable[
            [AuthenticatedPrincipal, str | tuple[str, ...]],
            AuthenticatedArtifactPrincipal,
        ],
    ) -> None:
        self.artifacts = artifacts
        self.generated = generated
        self.scopes = scopes
        self.artifact_principal = artifact_principal

    def apply_owner_operation(
        self,
        principal: AuthenticatedPrincipal,
        operation: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        normalized = dict(payload)
        normalized["component_control"] = normalize_central_component_control(
            payload.get("component_control"),
            operation,
        )
        if operation == "bind_component":
            return self._bind_component(principal, normalized)
        if operation == "grant_component_access":
            return self._set_component_access(principal, normalized)
        raise ValueError("artifact_owner_operation_invalid")

    def _bind_component(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        canonical_id = self._canonical_playbook_id(command)
        expected_revision = int(command.get("expected_revision", 0) or 0)
        expected_hash = str(command.get("expected_content_hash", ""))
        manifest = self._require_playbook_owner(principal, canonical_id)
        heads = self.generated.get_heads(canonical_id)
        if int(heads.get("generation", 0) or 0) != int(
            command.get("expected_head_generation", 0) or 0
        ):
            raise GeneratedAssetConflictError(
                "canonical_head_generation_conflict"
            )
        if int(manifest.get("lifecycle_epoch", 1) or 1) != int(
            command.get("expected_lifecycle_epoch", 0) or 0
        ):
            raise GeneratedAssetConflictError(
                "canonical_lifecycle_epoch_conflict"
            )
        scope_ref = str(
            dict(manifest.get("acl_partition", {})).get("scope_ref", "")
        )
        matching_grant_ids = [
            str(grant_id)
            for grant_id, raw in dict(
                heads.get("latest_shared", {})
            ).items()
            if isinstance(raw, Mapping)
            and raw.get("scope_ref") == scope_ref
            and raw.get("state") == "active"
            and int(raw.get("canonical_revision", 0) or 0)
            == expected_revision
            and str(raw.get("canonical_content_hash", ""))
            == expected_hash
        ]
        if len(matching_grant_ids) != 1:
            raise GeneratedAssetConflictError(
                "canonical_component_bind_shared_head_conflict"
            )
        grant_id = matching_grant_ids[0]
        read = self.generated.read(
            principal,
            canonical_id,
            exact_revision=expected_revision,
            operation="full_text",
            scope_ref=scope_ref,
            grant_id=grant_id,
        )
        if str(read.get("content_hash", "")) != expected_hash:
            raise GeneratedAssetConflictError(
                "canonical_component_bind_exact_revision_conflict"
            )
        metadata = self.generated.get_revision_metadata(
            canonical_id, expected_revision
        )
        snapshot = dict((metadata or {}).get("revision_manifest_snapshot", {}))
        values = [
            dict(item)
            for item in snapshot.get("method_component_refs", [])
            if isinstance(item, Mapping)
        ]
        control = dict(command["component_control"])
        artifact_id = str(control.get("canonical_artifact_resource_id", ""))
        artifact_view_id = str(
            control.get("canonical_artifact_view_id", "")
        )
        artifact_view_revision = int(
            control.get("canonical_artifact_view_revision", 0) or 0
        )
        route_scope = str(control.get("route_scope", ""))
        governed_scope_ref = str(control.get("governed_scope_ref", ""))
        artifact_revision = int(
            control.get("expected_canonical_artifact_record_revision", 0)
            or 0
        )
        artifact_digest = str(control.get("expected_full_content_digest", ""))
        artifact = self.artifacts.get_exact_record(
            artifact_id,
            self.artifact_principal(principal, "read"),
        )
        if artifact is None:
            raise FileNotFoundError("canonical_component_artifact_not_found")
        if (
            int(artifact.get("canonical_record_revision", 0) or 0)
            != artifact_revision
            or str(artifact.get("full_content_digest", ""))
            != artifact_digest
        ):
            raise CentralArtifactConflict(
                "canonical_component_artifact_version_stale"
            )
        exact_views = [
            dict(item)
            for item in artifact.get("views", [])
            if str(item.get("canonical_view_id", "")) == artifact_view_id
            and str(item.get("lifecycle_status", "")) == "active"
        ]
        if len(exact_views) != 1:
            raise CentralArtifactConflict(
                "canonical_component_exact_user_view_required"
            )
        exact_view = exact_views[0]
        if (
            route_scope != "user_distillation"
            or str(exact_view.get("route_scope", "")) != route_scope
            or str(exact_view.get("governed_scope_ref", ""))
            != governed_scope_ref
            or int(exact_view.get("view_revision", 0) or 0)
            != artifact_view_revision
        ):
            raise CentralArtifactConflict(
                "canonical_component_artifact_view_stale"
            )
        route_claim = dict(
            dict(exact_view.get("manifest", {}))
            .get("route_claims", {})
            .get("user_distillation", {})
        )
        if route_claim.get("claim_type") != "method_component_ref":
            raise CentralArtifactConflict(
                "canonical_component_artifact_route_claim_required"
            )
        updated_refs = bind_canonical_component(
            values,
            component_ref_id=str(control.get("component_ref_id", "")),
            expected_contract_hash=str(
                control.get("expected_component_contract_hash", "")
            ),
            canonical_artifact_resource_id=artifact_id,
            canonical_artifact_view_id=artifact_view_id,
            canonical_artifact_view_revision=artifact_view_revision,
            route_scope=route_scope,
            governed_scope_ref=governed_scope_ref,
            expected_canonical_artifact_record_revision=artifact_revision,
            expected_full_content_digest=artifact_digest,
            content_strategy=str(control["content_strategy"]),
        )
        content = replace_method_component_section(
            str(read.get("content", "")), updated_refs
        )
        manifest_after = dict(manifest)
        manifest_after["method_component_refs"] = updated_refs
        search_projection = dict(manifest_after.get("search_projection", {}))
        command_id = str(command["command_id"])
        proposal = {
            "proposal_id": stable_id("component-bind", command_id),
            "proposal_payload_hash": "",
            "route_scope": "user_distillation",
            "resource_type": "user_method_playbook",
            "owner_user_id": principal.user_id,
            "origin_endpoint_id": principal.endpoint_id,
            "local_resource_id": stable_id("component-control", command_id),
            "local_revision": expected_revision + 1,
            "local_content_hash": sha256_text(content),
            "canonical_resource_id": canonical_id,
            "base_canonical_revision": expected_revision,
            "base_canonical_content_hash": expected_hash,
            "proposed_content_body": content,
            "route_payload": {
                "manifest": manifest_after,
                "acl_partition": dict(manifest.get("acl_partition", {})),
            },
            "governance_run_id": command_id,
            "submitted_at": now_iso(),
        }
        proposal["proposal_payload_hash"] = generated_proposal_payload_hash(
            proposal
        )
        decision = GeneratedRouteDecision(
            route_decision_code="owner_component_bind",
            engine_action="create_revision",
            canonical_resource_id=canonical_id,
            content=content,
            manifest=manifest_after,
            search_projection=search_projection,
            head_name="latest_shared",
            stale_base_action="conflict",
            reason="owner_bound_exact_method_component",
        )
        receipt = self.generated.commit_revision(
            principal, proposal, decision
        )
        return {
            "operation": "bind_component",
            "canonical_resource_id": canonical_id,
            "component_ref_id": str(control.get("component_ref_id", "")),
            "canonical_artifact_resource_id": artifact_id,
            "canonical_artifact_view_id": artifact_view_id,
            "canonical_artifact_view_revision": artifact_view_revision,
            "route_scope": route_scope,
            "governed_scope_ref": governed_scope_ref,
            "expected_canonical_artifact_record_revision": artifact_revision,
            "expected_full_content_digest": artifact_digest,
            "applied_revision": int(
                receipt.get("accepted_canonical_revision", 0) or 0
            ),
            "applied_content_hash": str(
                receipt.get("accepted_canonical_content_hash", "")
            ),
            "change_feed_cursor": int(receipt.get("receipt_cursor", 0) or 0),
            "generated_receipt": receipt,
        }

    def _set_component_access(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        canonical_id = self._canonical_playbook_id(command)
        self._require_playbook_owner(principal, canonical_id)
        expected_revision = int(command.get("expected_revision", 0) or 0)
        expected_hash = str(command.get("expected_content_hash", ""))
        metadata = self.generated.get_revision_metadata(
            canonical_id, expected_revision
        )
        if not metadata or str(metadata.get("canonical_content_hash", "")) != expected_hash:
            raise GeneratedAssetConflictError(
                "component_access_playbook_revision_stale"
            )
        snapshot = dict(metadata.get("revision_manifest_snapshot", {}))
        control = dict(command["component_control"])
        component_ref_id = str(control.get("component_ref_id", ""))
        component = next(
            (
                dict(item)
                for item in snapshot.get("method_component_refs", [])
                if isinstance(item, Mapping)
                and str(item.get("component_ref_id", "")) == component_ref_id
            ),
            None,
        )
        if component is None:
            raise FileNotFoundError("component_access_slot_not_found")
        target = dict(component.get("component_target", {}))
        artifact_id = str(target.get("canonical_artifact_resource_id", ""))
        artifact_view_id = str(
            target.get("canonical_artifact_view_id", "")
        )
        artifact_view_revision = int(
            target.get("canonical_view_revision", 0) or 0
        )
        route_scope = str(target.get("route_scope", ""))
        governed_scope_ref = str(target.get("governed_scope_ref", ""))
        if (
            target.get("kind") != "canonical_artifact_view"
            or artifact_id
            != str(control.get("canonical_artifact_resource_id", ""))
            or artifact_view_id
            != str(control.get("canonical_artifact_view_id", ""))
            or artifact_view_revision
            != int(
                control.get("canonical_artifact_view_revision", 0) or 0
            )
            or route_scope != str(control.get("route_scope", ""))
            or governed_scope_ref
            != str(control.get("governed_scope_ref", ""))
            or int(
                component.get(
                    "expected_canonical_artifact_record_revision", 0
                )
                or 0
            )
            != int(
                control.get(
                    "expected_canonical_artifact_record_revision", 0
                )
                or 0
            )
            or str(component.get("expected_full_content_digest", ""))
            != str(control.get("expected_full_content_digest", ""))
        ):
            raise CentralArtifactConflict(
                "component_access_target_contract_stale"
            )
        scope_ref = str(command.get("scope_ref", ""))
        scope = self.scopes.authorize_governed_scope(
            principal,
            scope_ref,
            "share" if control["access_action"] == "grant" else "unshare",
            int(command.get("expected_acl_version", 0) or 0),
            int(command.get("expected_scope_lifecycle_epoch", 0) or 0),
        )
        del scope
        access_action = str(control["access_action"])
        operation = (
            "grant_read_access"
            if access_action == "grant"
            else "withdraw_read_access"
        )
        artifact_payload: dict[str, Any] = {
            "operation": operation,
            "canonical_resource_id": artifact_id,
            "canonical_view_id": artifact_view_id,
            "expected_canonical_view_revision": artifact_view_revision,
            "route_scope": route_scope,
            "scope_ref": scope_ref,
            "expected_grant_id": str(control["expected_grant_id"]),
            "expected_grant_revision": int(control["expected_grant_revision"]),
        }
        if operation == "grant_read_access":
            artifact_payload.update(
                {
                    "expected_canonical_record_revision": int(
                        control[
                            "expected_canonical_artifact_record_revision"
                        ]
                    ),
                    "expected_full_content_digest": str(
                        control["expected_full_content_digest"]
                    ),
                    "expected_acl_version": int(
                        command.get("expected_acl_version", 0) or 0
                    ),
                    "expected_scope_lifecycle_epoch": int(
                        command.get("expected_scope_lifecycle_epoch", 0)
                        or 0
                    ),
                    "read_operations": list(control["read_operations"]),
                    "initiating_source_binding_id": str(
                        control["initiating_source_binding_id"]
                    ),
                    "initiating_endpoint_installation": dict(
                        control["initiating_endpoint_installation"]
                    ),
                    "basis_playbook_resource_id": canonical_id,
                    "basis_playbook_revision": expected_revision,
                }
            )
            if "basis_playbook_grant_id" in control:
                artifact_payload["basis_playbook_grant_id"] = str(
                    control["basis_playbook_grant_id"]
                )
        nested_id = stable_id(
            "artifact-owner-control",
            f"{command['command_id']}:{operation}",
        )
        nested_hash = command_payload_hash(artifact_payload)
        scope_operations = artifact_command_scope_operations(operation)
        artifact_principal = self.artifact_principal(
            principal,
            scope_operations,
        )
        self.artifacts.submit_command(
            nested_id,
            nested_hash,
            operation,
            artifact_payload,
            artifact_principal,
        )
        artifact_principal = self.artifact_principal(
            principal,
            scope_operations,
        )
        receipt = self.artifacts.process_submitted_command(
            nested_id, artifact_principal
        )
        if receipt.get("terminal_status") in {"conflict", "review_required"}:
            raise CentralArtifactConflict(str(receipt.get("reason", "artifact_grant_conflict")))
        if receipt.get("terminal_status") != "completed":
            raise PermissionError(str(receipt.get("reason", "artifact_grant_rejected")))
        return {
            "operation": "grant_component_access",
            "access_action": access_action,
            "component_ref_id": component_ref_id,
            "artifact_receipt": receipt,
            "grant_id": str(receipt.get("grant_id", "")),
            "grant_revision": int(receipt.get("grant_revision", 0) or 0),
            "change_feed_cursor": int(receipt.get("change_cursor", 0) or 0),
        }

    def _require_playbook_owner(
        self,
        principal: AuthenticatedPrincipal,
        canonical_id: str,
    ) -> dict[str, Any]:
        manifest = self.generated.get_manifest(canonical_id)
        if not manifest:
            raise FileNotFoundError("canonical_playbook_not_found")
        partition = dict(manifest.get("acl_partition", {}))
        owner_scope = self.scopes.resolve_owner_team_handbook_scope(
            principal
        )
        if (
            manifest.get("route_scope") != "user_distillation"
            or manifest.get("resource_type") != "user_method_playbook"
            or str(manifest.get("owner_user_id", ""))
            != principal.user_id
            or partition.get("kind") != "project"
            or str(partition.get("scope_ref", ""))
            != owner_scope.scope_ref
            or int(partition.get("acl_version", 0) or 0)
            != owner_scope.acl_version
            or int(partition.get("lifecycle_epoch", 0) or 0)
            != owner_scope.lifecycle_epoch
            or set(partition.get("access_principals", []))
            != set(owner_scope.access_principals)
        ):
            raise PermissionError("canonical_playbook_owner_required")
        if manifest.get("lifecycle_status", "active") != "active":
            raise GeneratedAssetConflictError("canonical_playbook_inactive")
        return manifest

    @staticmethod
    def _canonical_playbook_id(command: Mapping[str, Any]) -> str:
        target = command.get("target_resource_ref", {})
        if not isinstance(target, Mapping) or target.get("identity_kind") != "canonical_generated_asset":
            raise ValueError("canonical_playbook_target_required")
        canonical_id = str(target.get("canonical_resource_id", ""))
        if not canonical_id:
            raise ValueError("canonical_playbook_target_required")
        return canonical_id

__all__ = ["CentralArtifactOwnerControl"]
