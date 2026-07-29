from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ...contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
)
from ...contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
    WorkspaceRecord,
)
from ...contracts.utils import stable_id, to_plain
from ..artifact_registry import (
    ArtifactHandle,
    ArtifactPrincipal,
    ArtifactRouteClaim,
    LocalArtifactRegistry,
    artifact_route_view_id,
    stable_full_file_version,
    workspace_file_observation,
    workspace_file_canonical_key,
)
from ..generated_assets import GeneratedProposalOutbox, LocalGeneratedAssetRepository
from ..execution_fence import ExecutionFence
from ..state import repo_fingerprint_for_path


class UserGeneratedAssetAdapter:
    """User-card facade over the single local Generated Asset repository."""

    def __init__(
        self,
        repository: LocalGeneratedAssetRepository,
        outbox: GeneratedProposalOutbox,
    ) -> None:
        self.repository = repository
        self.outbox = outbox

    def list_assets(self, route_scope: str) -> list[Any]:
        return self.repository.list_assets(route_scope)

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
    ) -> dict[str, Any]:
        effect_id = stable_id(
            "user-card-effect",
            f"{processing_unit_id}:{resource_type}:{metadata.get('candidate_identity', '')}",
        )
        recovered_id = self.repository.resource_id_for_processing_unit(route_scope, effect_id)
        actual_id = recovered_id or local_resource_id
        asset = self.repository.get_asset(route_scope, actual_id)
        if asset is None:
            asset = self.repository.create_asset(
                route_scope,
                resource_type,
                owner_user_id,
                local_resource_id=actual_id,
                manifest=metadata,
            )
        elif asset.resource_type != resource_type or asset.owner_user_id != owner_user_id:
            raise ValueError("user_generated_asset_identity_conflict")
        if asset.manifest != metadata:
            asset = self.repository.update_manifest(
                route_scope,
                actual_id,
                metadata,
                expected_control_revision=asset.control_revision,
            )
        revision = self.repository.append_local_revision(
            route_scope,
            actual_id,
            content,
            processing_unit_id=effect_id,
            governance_run_id=processing_unit_id,
            source_hashes=[str(metadata.get("candidate_anchor", ""))],
            artifact_refs=local_artifact_refs(metadata.get("method_components", [])),
            route_payload={"manifest": metadata, "based_on": based_on},
        )
        if revision.local_content_hash != content_hash:
            raise ValueError("user_generated_content_hash_mismatch")
        return {
            "store": "local_generated_assets",
            "effect": "append_local_revision",
            "processing_unit_id": effect_id,
            "route_scope": route_scope,
            "local_resource_id": actual_id,
            "local_revision": revision.local_revision,
            "local_content_hash": revision.local_content_hash,
        }

    def enqueue_proposal(self, payload: dict[str, Any]) -> dict[str, Any]:
        proposal = self.outbox.enqueue(payload)
        return {
            "store": "generated_proposal_outbox",
            "effect": "enqueue_proposal",
            "proposal_id": proposal.proposal_id,
            "proposal_payload_hash": proposal.proposal_payload_hash,
            "local_resource_id": proposal.local_resource_id,
            "local_revision": proposal.local_revision,
        }


class UserArtifactRegistryAdapter:
    """Indexes only method components actually observed in governed work."""

    route_scope = "user_distillation"

    def __init__(
        self,
        registry: LocalArtifactRegistry,
        state: Any,
        scope_directory: GovernedScopeDirectory,
    ) -> None:
        self.registry = registry
        self.state = state
        self.scope_directory = scope_directory

    def observe_referenced_components(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        source_ref_id: str,
        observations: list[dict[str, Any]],
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[dict[str, Any]]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        policies = self.state.get_policies()
        fence.force()
        if (
            not policies.route_enabled
            or not policies.distill_enabled
            or not policies.artifact_index_enabled
        ):
            return []
        root = Path(workspace.root_path).resolve()
        principal = ArtifactPrincipal(identity.user_id, identity.local_device_id)
        fence.force()
        owner_scope = self.scope_directory.resolve_owner_private_scope(
            AuthenticatedPrincipal.from_identity(identity)
        )
        fence.force()
        repo_fingerprint = repo_fingerprint_for_path(root)
        fence.force()
        allowed_extensions = set(policies.allowed_text_extensions)
        result: list[dict[str, Any]] = []
        excerpt_count = 0
        for index, value in enumerate(observations):
            guard()
            if index >= 50:
                break
            relative = str(value.get("relative_path", "")).replace("\\", "/").strip("/")
            if not relative or Path(relative).suffix.casefold() not in allowed_extensions:
                continue
            candidate = (root / Path(relative)).resolve(strict=False)
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            if not candidate.is_file() or blocked_relative_path(relative, policies.blocked_patterns):
                continue
            version = stable_full_file_version(
                candidate,
                cancel_check=guard,
            )
            fence.force()
            handle = self.registry.resolve_or_register(
                workspace_file_observation(
                    principal=principal,
                    workspace_root=root,
                    path=candidate,
                    binding_display=relative,
                ),
                version,
                ArtifactRouteClaim(
                    route_scope=self.route_scope,
                    claim_type="method_component_candidate",
                    metadata={
                        "source_ref_id": source_ref_id,
                        "component_kind": infer_component_kind(relative),
                        "content_strategy": "owner_read_through" if policies.owner_read_through_enabled else "local_only",
                    },
                ),
            )
            fence.force()
            component_kind = infer_component_kind(relative)
            content_strategy = (
                "owner_read_through"
                if policies.owner_read_through_enabled
                else "local_only"
            )
            fence.force()
            resource = ResourceManifest(
                    resource_id=handle.local_artifact_id,
                    resource_type=component_kind,
                    title=Path(relative).stem[:120],
                    description="Referenced method component; content remains on the owner endpoint.",
                    owner_user_id=identity.user_id,
                    space="personal",
                    workspace_id=workspace.workspace_id,
                    visibility="private",
                    source=ResourceSource(
                        source_type="local_artifact",
                        locator="",
                        path_display=relative,
                        repo_fingerprint=repo_fingerprint,
                        relative_path=relative,
                        owner_endpoint_id=identity.local_device_id,
                        last_known_hash=version.full_content_digest,
                        metadata={
                            "identity_kind": "local_artifact",
                            "local_artifact_id": handle.local_artifact_id,
                            "artifact_record_revision": handle.record_revision,
                            "binding_id": handle.binding_id,
                            "full_version_digest": version.full_content_digest,
                            "bytes_hashed": version.bytes_hashed,
                            "file_size": version.file_size,
                            "stable_read_proof": version.stable_read_proof,
                            "route_scope": self.route_scope,
                            "grant_scope_ref": owner_scope.scope_ref,
                            "grant_acl_version": int(owner_scope.acl_version),
                            "grant_scope_lifecycle_epoch": int(owner_scope.lifecycle_epoch),
                        },
                    ),
                    content_strategy=ContentStrategy(
                        mode=(
                            "owner_read_through"
                            if policies.owner_read_through_enabled
                            else "source_read"
                        ),
                        max_bytes=policies.max_read_bytes,
                        allowed_load_modes=["summary", "search", "line_range", "full_text"],
                    ),
                    access=AccessPolicy(
                        discover=[f"user:{identity.user_id}"],
                        read=[f"user:{identity.user_id}"],
                        publish_state="private",
                        permission_hint="artifact_registry_grant_required",
                    ),
                    content_index=ContentIndex(
                        summary="Referenced method component; content remains on the owner endpoint.",
                        tags=["method-component", component_kind],
                        intents=["reuse owner method component"],
                    ),
                    quality=ResourceQuality(confidence=1.0, review_state="auto"),
                    status="private",
                )
            self.state.upsert_artifact_view(
                handle,
                route_scope=self.route_scope,
                scope_ref=str(owner_scope.scope_ref),
                resource=resource,
            )
            fence.force()
            result.append(
                {
                    "artifact_candidate_ref": artifact_candidate_ref(handle.local_artifact_id),
                    "display_role": infer_component_kind(relative),
                    **(
                        owner_material_projection(
                            candidate,
                            expected_digest=version.full_content_digest,
                            change_kind=str(value.get("change_kind", "")),
                            provenance=str(value.get("provenance", "")),
                            execution_guard=guard,
                        )
                        if excerpt_count < 4
                        and str(value.get("change_kind", ""))
                        in {"created", "modified"}
                        else {}
                    ),
                }
            )
            if result[-1].get("safe_excerpt"):
                excerpt_count += 1
        fence.force()
        return result

    def resolve_component_candidate(
        self,
        *,
        principal: AuthenticatedPrincipal,
        candidate_ref: str,
        operation: str,
    ) -> dict[str, Any] | None:
        if operation != "reference":
            raise ValueError("unsupported_component_candidate_operation")
        cursor = ""
        while True:
            page = self.registry.list_records(cursor=cursor, limit=200)
            for record in page["items"]:
                if artifact_candidate_ref(str(record["local_artifact_id"])) != candidate_ref:
                    continue
                if (
                    record["principal_user_id"] != principal.user_id
                    or record["principal_endpoint_id"] != principal.endpoint_id
                    or record["lifecycle_status"] != "active"
                ):
                    return None
                binding = next(
                    (item for item in record.get("bindings", []) if item.get("binding_status") == "active"),
                    None,
                )
                if binding is None:
                    return None
                endpoint_ref = stable_id(
                    "endpoint-artifact-binding",
                    f"{principal.user_id}:{principal.endpoint_id}:{record['local_artifact_id']}",
                )
                route_views = [
                    dict(item)
                    for item in dict(
                        record.get("route_views", {})
                    ).values()
                    if str(item.get("route_scope", ""))
                    == self.route_scope
                    and str(item.get("lifecycle_status", "")) == "active"
                ]
                canonical_binding = (
                    dict(
                        dict(record.get("canonical_views", {})).get(
                            str(route_views[0]["artifact_view_id"]),
                            {},
                        )
                    )
                    if len(route_views) == 1
                    else {}
                )
                if canonical_binding and (
                    canonical_binding.get("status") != "bound"
                    or canonical_binding.get("artifact_view_id")
                    != route_views[0].get("artifact_view_id")
                    or int(
                        canonical_binding.get(
                            "artifact_view_revision", 0
                        )
                        or 0
                    )
                    != int(route_views[0].get("view_revision", 0) or 0)
                    or canonical_binding.get("route_scope")
                    != self.route_scope
                    or canonical_binding.get("view_scope_ref")
                    != route_views[0].get("scope_ref")
                    or int(
                        canonical_binding.get(
                            "accepted_local_record_revision", 0
                        )
                        or 0
                    )
                    != int(record["record_revision"])
                ):
                    canonical_binding = {}
                return {
                    "local_artifact_id": record["local_artifact_id"],
                    "record_revision": record["record_revision"],
                    "binding_id": binding["binding_id"],
                    "full_content_digest": record["source_version"]["full_content_digest"],
                    "canonical_resource_id": canonical_binding.get(
                        "canonical_resource_id", ""
                    ),
                    "canonical_record_revision": int(
                        canonical_binding.get("canonical_record_revision", 0)
                        or 0
                    ),
                    "canonical_view_id": canonical_binding.get(
                        "canonical_view_id", ""
                    ),
                    "canonical_view_revision": int(
                        canonical_binding.get("canonical_view_revision", 0)
                        or 0
                    ),
                    "route_scope": canonical_binding.get(
                        "route_scope", ""
                    ),
                    "governed_scope_ref": canonical_binding.get(
                        "view_scope_ref", ""
                    ),
                    "endpoint_scoped_binding_ref": endpoint_ref,
                }
            if not page.get("has_more"):
                return None
            cursor = str(page["next_cursor"])

    def attach_route_claim(
        self,
        *,
        principal: AuthenticatedPrincipal,
        local_artifact_id: str,
        route_scope: str,
        claim: dict[str, Any],
        expected_record_revision: int,
        processing_unit_id: str,
    ) -> dict[str, Any]:
        del processing_unit_id
        if route_scope != self.route_scope:
            raise ValueError("method_component_claim_route_scope_invalid")
        if set(claim) != {
            "claim_type",
            "component_ref_id",
            "content_strategy",
        }:
            raise ValueError("method_component_claim_fields_invalid")
        if claim["claim_type"] != "method_component_ref":
            raise ValueError("method_component_claim_type_invalid")
        content_strategy = str(claim["content_strategy"])
        if content_strategy not in {"owner_read_through", "local_only"}:
            raise ValueError("method_component_claim_content_strategy_invalid")
        record = self.registry.get_record(local_artifact_id)
        if not record:
            raise KeyError("local_artifact_not_found")
        if (
            str(record["principal_user_id"]) != principal.user_id
            or str(record["principal_endpoint_id"]) != principal.endpoint_id
            or str(record.get("lifecycle_status", "")) != "active"
        ):
            raise PermissionError("artifact_component_principal_mismatch")
        binding = next(
            (item for item in record.get("bindings", []) if item.get("binding_status") == "active"),
            None,
        )
        if binding is None:
            raise KeyError("local_artifact_binding_not_found")
        updated = self.registry.attach_route_claim(
            ArtifactHandle(
                local_artifact_id,
                int(record["record_revision"]),
                str(binding["binding_id"]),
                str(record["source_version"]["full_content_digest"]),
            ),
            ArtifactRouteClaim(
                route_scope=route_scope,
                claim_type=str(claim["claim_type"]),
                metadata={
                    key: value
                    for key, value in claim.items()
                    if key not in {"claim_type", "component_ref_id"}
                },
            ),
            expected_record_revision=expected_record_revision,
        )
        owner_scope = self.scope_directory.resolve_owner_private_scope(
            principal
        )
        resource = self.state.find_artifact_view(
            local_artifact_id,
            self.route_scope,
            str(owner_scope.scope_ref),
        )
        if resource is None:
            raise KeyError("local_artifact_projection_not_found")
        resource.source.metadata["artifact_record_revision"] = int(
            updated.record_revision
        )
        route_view = self.state.upsert_artifact_view(
            updated,
            route_scope=self.route_scope,
            scope_ref=str(owner_scope.scope_ref),
            resource=resource,
        )
        result = to_plain(updated)
        policies = self.state.get_policies()
        if not (
            policies.route_enabled
            and policies.distill_enabled
            and policies.upload_enabled
            and policies.team_broker_enabled
        ):
            return result
        refreshed = self.registry.get_record(local_artifact_id)
        if refreshed is None:
            raise KeyError("local_artifact_not_found")
        route_claims = {
            key: {"claim_type": str(value.get("claim_type", ""))}
            for key, value in dict(refreshed.get("route_claims", {})).items()
        }
        route_claim = dict(
            refreshed["route_claims"].get(self.route_scope, {})
        )
        route_claim_metadata = route_claim.get("metadata")
        if not isinstance(route_claim_metadata, dict):
            raise ValueError("method_component_claim_metadata_required")
        manifest_content_strategy = str(
            route_claim_metadata.get("content_strategy", "")
        )
        if manifest_content_strategy not in {
            "owner_read_through",
            "local_only",
        }:
            raise ValueError(
                "method_component_claim_content_strategy_required"
            )
        command = self.registry.enqueue_command(
            updated,
            "publish_manifest",
            ArtifactPrincipal(principal.user_id, principal.endpoint_id),
            payload={
                "bytes_hashed": int(
                    refreshed["source_version"]["bytes_hashed"]
                ),
                "file_size": int(refreshed["source_version"]["file_size"]),
                "visibility": "private",
                "scope_ref": "",
                "canonical_key": workspace_file_canonical_key(
                    resource.source.repo_fingerprint,
                    resource.source.relative_path,
                ),
                "manifest": {
                    "schema_version": "artifact_manifest.v1",
                    "resource_type": resource.resource_type,
                    "title": resource.title[:120],
                    "description": resource.description,
                    "content_strategy": manifest_content_strategy,
                    "route_scope": self.route_scope,
                    "route_claims": route_claims,
                    "repo_fingerprint": resource.source.repo_fingerprint,
                    "binding_display": resource.source.relative_path,
                    "does_not_include_raw_text": True,
                },
                "read_operations": [
                    "summary",
                    "search",
                    "line_range",
                    "full_text",
                ],
                "read_principals": [principal.user_id],
                "read_scopes": [owner_scope.scope_ref],
                "acl_version": int(owner_scope.acl_version),
                "scope_lifecycle_epoch": int(owner_scope.lifecycle_epoch),
                "does_not_include_raw_text": True,
                "artifact_view_id": artifact_route_view_id(
                    local_artifact_id,
                    self.route_scope,
                    str(owner_scope.scope_ref),
                ),
                "artifact_view_revision": int(route_view["view_revision"]),
                "route_scope": self.route_scope,
                "view_scope_ref": str(owner_scope.scope_ref),
            },
        )
        return {
            **result,
            "artifact_command_id": command.command_id,
            "artifact_command_payload_hash": command.command_payload_hash,
            "artifact_command_status": command.status,
        }


def artifact_candidate_ref(local_artifact_id: str) -> str:
    return stable_id("artifact-candidate", local_artifact_id)


def local_artifact_refs(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return sorted(
        {
            str(item.get("artifact_ref", {}).get("local_artifact_id", ""))
            for item in values
            if isinstance(item, dict) and isinstance(item.get("artifact_ref"), dict)
            and item.get("artifact_ref", {}).get("local_artifact_id")
        }
    )


def infer_component_kind(relative_path: str) -> str:
    value = relative_path.casefold()
    if "template" in value or "模板" in value:
        return "template"
    if "workflow" in value or "工作流" in value:
        return "workflow"
    if "agent" in value:
        return "agent_definition"
    return "method_document"


def owner_material_projection(
    path: Path,
    *,
    expected_digest: str,
    change_kind: str,
    provenance: str,
    execution_guard: Callable[[], None],
) -> dict[str, str]:
    """Return bounded local-only evidence only for a stable edited revision."""

    execution_guard()
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            excerpt = handle.read(8_000)
    except OSError:
        return {}
    execution_guard()
    verified = stable_full_file_version(
        path,
        cancel_check=execution_guard,
    )
    if verified.full_content_digest != expected_digest:
        return {}
    normalized = "\n".join(
        line.rstrip()
        for line in excerpt.splitlines()
        if line.strip()
    ).strip()
    if len(normalized) < 80:
        return {}
    return {
        "safe_excerpt": normalized[:8_000],
        "authorship_basis": "agent_tool_created_or_modified_under_owner_session",
        "observed_change_kind": change_kind,
        "provenance": provenance[:80],
    }


def blocked_relative_path(relative_path: str, patterns: list[str]) -> bool:
    value = relative_path.casefold()
    return any(str(pattern).casefold().strip("*/") in value for pattern in patterns if str(pattern).strip("*/"))
