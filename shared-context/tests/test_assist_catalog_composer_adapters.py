from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping

import pytest

from shared_context.contracts.artifact_access import (
    artifact_read_grant_directive_digest,
    artifact_read_grant_id,
)
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    LocalPolicies,
    ResourceManifest,
    ResourceSource,
    WorkspaceRecord,
)
from shared_context.contracts.public_project_work import (
    PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
)
from shared_context.contracts.selectors import EXACT_RESOURCE_SELECTOR_VERSION
from shared_context.contracts.utils import now_iso, sha256_text, to_plain
from shared_context.plugin.artifact_registry import stable_full_file_version
from shared_context.plugin.artifact_registry import (
    ArtifactObservation,
    ArtifactPermissionDenied,
    ArtifactPrincipal,
    ArtifactRecordConflict,
    ArtifactRouteClaim,
    ArtifactRouteView,
    LocalArtifactRegistry,
)
from shared_context.plugin.assist_runtime.adapters.catalog_composer import (
    _closed_business_args,
    build_sidecar_work_catalog_composer,
)
from shared_context.plugin.assist_runtime.adapters.catalog_composer_extraction import (
    AuthorizedEvidenceWorkFactExtractor,
)
from shared_context.plugin.assist_runtime.adapters.catalog_composer_local_authority import (
    SQLiteComposerSourceAuthority,
    SealedSourceAttribution,
)
from shared_context.plugin.assist_runtime.adapters.catalog_composer_sources import (
    ArtifactRegistryHandleSealVerifier,
    ComposerAdapterError,
    SEALED_AUTHORITY_READ_SCHEMA,
    SealedAuthoritySourceReader,
    SidecarAuthorizedSourceHandleIssuer,
    SidecarArtifactExactReader,
    SidecarCatalogContextProvider,
    SidecarCentralExactReader,
    SidecarPrincipalContext,
    SidecarProgressExactReader,
)
from shared_context.plugin.assist_runtime.composer import (
    AUTHORIZED_SOURCE_HANDLE_SCHEMA,
    COMPOSITION_REQUEST_SCHEMA,
    AllowedRange,
    AuthorizedSourceHandle,
    CompositionSessionStore,
    CurrentTurnAnchorResolver,
    EvidenceGraphBuilder,
    ResolveContext,
    SourceResolutionError,
    SourceResolverRegistry,
    canonical_json,
    content_digest,
)
from shared_context.plugin.assist_runtime.composer.resolvers import (
    CallbackHandleSealVerifier,
)


PROJECT_ID = "project_adapter"
WORKSPACE_ID = "workspace_adapter"
SCOPE_REF = "scope_project_adapter"
NOW = "2026-07-29T10:00:00+00:00"


def _catalog_selector(revision: int = 3) -> dict[str, Any]:
    return {
        "selector_version": PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
        "object_kind": "catalog",
        "project_id": PROJECT_ID,
        "governed_scope_ref": SCOPE_REF,
        "acl_version": 7,
        "lifecycle_epoch": 4,
        "catalog_revision": revision,
        "feature_id": "",
        "work_package_id": "",
        "note_canonical_resource_id": "",
        "note_revision": 0,
        "note_content_hash": "",
        "feature_progress_revision": 0,
        "input_note_revision_set_digest": "",
        "object_read_digest": sha256_text(f"catalog:{revision}"),
        "query_view_generation": 11,
    }


def _feature_selector(feature_id: str = "feature_existing") -> dict[str, Any]:
    return {
        **_catalog_selector(),
        "object_kind": "feature",
        "feature_id": feature_id,
        "feature_progress_revision": 2,
        "input_note_revision_set_digest": sha256_text(
            "feature-input-note-revisions"
        ),
        "object_read_digest": sha256_text("feature-read-material"),
    }


class _State:
    def __init__(self, workspace_root: Path) -> None:
        self.identity = Identity(
            user_id="user_maintainer",
            team_id="team_adapter",
            local_device_id="endpoint_adapter",
        )
        self.workspace = WorkspaceRecord(
            workspace_id=WORKSPACE_ID,
            root_path=str(workspace_root),
            display_name="Adapter",
            enabled=True,
        )
        self.policies = LocalPolicies()

    def get_identity(self) -> Identity:
        return self.identity

    def find_workspace(self, workspace_id: str | None = None, **_: Any) -> Any:
        return self.workspace if workspace_id == WORKSPACE_ID else None

    def get_policies(self) -> LocalPolicies:
        return self.policies


class _Sidecar:
    def __init__(self, workspace_root: Path, catalog_items: list[dict[str, Any]]) -> None:
        self.state = _State(workspace_root)
        self.paths = SimpleNamespace(runtime=workspace_root / ".runtime")
        self.catalog_items = list(catalog_items)
        self.catalog_selector = _catalog_selector()
        self.local_artifact_registry: Any = LocalArtifactRegistry(
            workspace_root / ".artifact-registry"
        )
        self.context_reads: list[dict[str, Any]] = []
        self.catalog_apply_calls: list[dict[str, Any]] = []
        self.central_manifest: dict[str, Any] = {}
        self.central_content = ""

    def get_public_project_work_context(self, **_: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "route_scope": "public_project_work_progress",
            "project": {
                "project_id": PROJECT_ID,
                "display_name": "Adapter Project",
                "role": "maintainer",
                "governed_scope_ref": SCOPE_REF,
                "acl_version": 7,
                "lifecycle_epoch": 4,
            },
            "catalog_revision": 3,
            "relevant_work_items": [
                {
                    "object_kind": "catalog",
                    "exact_selector": dict(self.catalog_selector),
                }
            ],
            "principal_capabilities": {
                "can_read": True,
                "can_manage_catalog": True,
            },
        }

    def read_public_project_work_item(
        self, selector: Mapping[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        assert kwargs["workspace_path"] == self.state.workspace.root_path
        if selector["object_kind"] == "feature":
            return {
                "status": "readable_now",
                "route_scope": "public_project_work_progress",
                "object_kind": "feature",
                "project_id": PROJECT_ID,
                "feature_id": selector["feature_id"],
                "catalog_revision": selector["catalog_revision"],
                "feature_progress_revision": selector[
                    "feature_progress_revision"
                ],
                "exact_selector": dict(selector),
                "content": {
                    "feature_id": selector["feature_id"],
                    "status": "active",
                },
            }
        start = int(kwargs.get("start_line", 1))
        page = self.catalog_items[start - 1 : start - 1 + 100]
        next_start = start + len(page)
        has_more = next_start - 1 < len(self.catalog_items)
        return {
            "status": "readable_now",
            "route_scope": "public_project_work_progress",
            "object_kind": "catalog",
            "project_id": PROJECT_ID,
            "catalog_revision": 3,
            "exact_selector": dict(selector),
            "content": {
                "operation": "full_text",
                "catalog_revision": 3,
                "updated_at": NOW,
                "counts": {"total_objects": len(self.catalog_items)},
                "items": page,
                "continuation": {
                    "start_line": start,
                    "returned_count": len(page),
                    "total_count": len(self.catalog_items),
                    "has_more": has_more,
                    "next_start_line": next_start if has_more else None,
                },
            },
        }

    def inspect_context_resource(self, resource_id: str, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "resource": dict(self.central_manifest),
            "exact_selector": dict(kwargs["exact_selector"]),
        }

    def check_context_access(
        self, resource_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        return {
            "status": "readable_now",
            "resource_id": resource_id,
            "allowed_operations": [
                "summary",
                "search",
                "line_range",
                "full_text",
            ],
            "exact_selector": dict(kwargs["exact_selector"]),
        }

    def read_context_resource(self, resource_id: str, **kwargs: Any) -> dict[str, Any]:
        self.context_reads.append(
            {"resource_id": resource_id, **dict(kwargs)}
        )
        return {
            "status": "readable_now",
            "resource_id": resource_id,
            "operation": kwargs["operation"],
            "content": self.central_content,
            "content_hash": kwargs["exact_selector"]["content_digest"],
            "content_complete": True,
            "at_source_end": True,
            "truncated": False,
            "does_not_expose_path": True,
        }

    def apply_public_project_work_catalog(self, **kwargs: Any) -> dict[str, Any]:
        self.catalog_apply_calls.append(dict(kwargs))
        return {
            "status": "no_op",
            "normalized_business_result": {
                "dry_run": True,
                "catalog_changed": True,
            },
        }


def _catalog_items() -> list[dict[str, Any]]:
    values = [
        {
            "object_kind": "workstream",
            "workstream_id": f"workstream_{index}",
            "title": f"Stream {index}",
            "goal_and_boundary": "bounded",
        }
        for index in range(101)
    ]
    values.extend(
        [
            {
                "object_kind": "feature",
                "feature_id": "feature_existing",
                "workstream_id": "workstream_0",
                "title": "Existing Feature",
                "goal_and_boundary": "bounded feature",
            },
            {
                "object_kind": "work_package",
                "feature_id": "feature_existing",
                "work_package_id": "wp_existing",
                "title": "Existing Package",
                "goal_and_boundary": "bounded package",
                "primary_owner_user_id": "user_maintainer",
            },
        ]
    )
    return values


def _full_range() -> list[dict[str, Any]]:
    return [
        {
            "range_kind": "full",
            "range_ref": "full",
            "start": 0,
            "end": 0,
        }
    ]


def _current_handle(
    principal: str,
    content: Any,
    *,
    handle_id: str = "anchor_adapter",
) -> dict[str, Any]:
    return {
        "handle_schema": AUTHORIZED_SOURCE_HANDLE_SCHEMA,
        "handle_kind": "current_turn_anchor",
        "handle_id": handle_id,
        "principal_fingerprint": principal,
        "project_binding": PROJECT_ID,
        "authorization_basis": "host_attested_user_input",
        "actor_attribution_basis": "authenticated_user_message",
        "version_fence": {
            "request_ref": "host_request_adapter",
            "anchor_ref": "host_anchor_adapter",
            "host_event_nonce": "host_nonce_adapter",
            "turn_generation": 1,
        },
        "content_digest": content_digest(content),
        "allowed_ranges": _full_range(),
        "created_at": NOW,
    }


def _sealed_read(
    handle: AuthorizedSourceHandle,
    context: ResolveContext,
    content: Any,
) -> dict[str, Any]:
    return {
        "read_schema": SEALED_AUTHORITY_READ_SCHEMA,
        "handle_id": handle.handle_id,
        "handle_kind": handle.handle_kind,
        "principal_fingerprint": context.principal_fingerprint,
        "workspace_id": context.workspace_id,
        "project_id": context.project_id,
        "content": content,
        "source_content_digest": handle.content_digest,
        "actual_version_fence": dict(handle.version_fence),
        "actor_attribution_basis": handle.actor_attribution_basis,
        "actor_user_id": "user_maintainer",
        "authority_class": "maintainer_explicit",
        "route_scope": "current_turn",
        "observed_at": NOW,
        "resolved_ranges": [item.to_dict() for item in handle.allowed_ranges],
    }


def test_principal_fingerprint_is_endpoint_bound(tmp_path: Path) -> None:
    sidecar = _Sidecar(tmp_path, _catalog_items())
    first = SidecarPrincipalContext.load(sidecar)
    assert first.fingerprint.startswith("sha256:")
    sidecar.state.identity.local_device_id = "endpoint_other"
    second = SidecarPrincipalContext.load(sidecar)
    assert second.fingerprint != first.fingerprint


def test_catalog_business_boundary_rejects_implicit_coercion() -> None:
    valid = {
        "expected_catalog_revision": 3,
        "workstream_creates": [],
        "workstream_updates": [],
        "feature_creates": [],
        "feature_updates": [],
        "work_package_creates": [],
        "work_package_updates": [],
        "proposal_acceptances": ["proposal_adapter"],
        "proposal_rejections": [],
    }
    assert _closed_business_args(valid) == valid

    invalid_change = {**valid, "feature_creates": ["not-a-mapping"]}
    with pytest.raises(
        ComposerAdapterError,
        match="composer_catalog_business_item_mapping_required",
    ):
        _closed_business_args(invalid_change)

    invalid_acceptance = {**valid, "proposal_acceptances": [123]}
    with pytest.raises(
        ComposerAdapterError,
        match="composer_catalog_acceptance_id_invalid",
    ):
        _closed_business_args(invalid_acceptance)


def test_authorized_text_extractor_binds_authority_and_evidence_range(
    tmp_path: Path,
) -> None:
    sidecar = _Sidecar(tmp_path, _catalog_items())
    principal = SidecarPrincipalContext.load(sidecar).fingerprint
    content = "明确建立 Adapter Feature，目标是验证完整提取链路。"
    handle = AuthorizedSourceHandle.from_dict(
        _current_handle(principal, content, handle_id="anchor_text_adapter")
    )

    def authority(
        current: AuthorizedSourceHandle, context: ResolveContext
    ) -> dict[str, Any]:
        return _sealed_read(current, context, content)

    source = SourceResolverRegistry(
        [
            CurrentTurnAnchorResolver(
                SealedAuthoritySourceReader(sidecar, authority)
            )
        ],
        seal_verifiers=[
            CallbackHandleSealVerifier(
                "current_turn_anchor", lambda _handle, _context: None
            )
        ],
    ).resolve_one(
        handle,
        ResolveContext(
            principal, WORKSPACE_ID, PROJECT_ID, "text_extract_adapter"
        ),
    )
    analyzer_calls: list[dict[str, Any]] = []

    def analyzer(payload: Mapping[str, Any]) -> dict[str, Any]:
        analyzer_calls.append(dict(payload))
        return {
            "facts": [
                {
                    "fact_kind": "feature",
                    "object_kind": "feature",
                    "target_ref": "feature_adapter_text",
                    "parent_ref": "",
                    "fields_json": (
                        '{"title":"Adapter Feature",'
                        '"goal_and_boundary":"验证完整提取链路。"}'
                    ),
                    "evidence_range_refs": ["full"],
                    "promotion_signals": [],
                    "confidence": "high",
                }
            ]
        }

    graph = EvidenceGraphBuilder(
        AuthorizedEvidenceWorkFactExtractor(analyzer)
    ).build((source,), project_id=PROJECT_ID)
    fact, _node = graph.iter_facts()[0]
    assert len(analyzer_calls) == 1
    assert analyzer_calls[0]["source"]["resolved_content_digest"] == (
        source.receipt.resolved_content_digest
    )
    assert fact.authority_class == "maintainer_explicit"
    assert fact.actor_user_id == "user_maintainer"
    assert fact.evidence_range_refs == ("full",)


def test_sealed_authority_reader_rejects_locator_payload(tmp_path: Path) -> None:
    sidecar = _Sidecar(tmp_path, _catalog_items())
    principal = SidecarPrincipalContext.load(sidecar).fingerprint
    content = {"work_facts": []}
    handle = AuthorizedSourceHandle.from_dict(
        _current_handle(principal, content)
    )
    context = ResolveContext(
        principal, WORKSPACE_ID, PROJECT_ID, "request_adapter"
    )

    def unsafe(
        current: AuthorizedSourceHandle, resolved: ResolveContext
    ) -> dict[str, Any]:
        value = _sealed_read(current, resolved, content)
        value["content"] = {"locator": str(tmp_path / "secret.md")}
        value["source_content_digest"] = content_digest(value["content"])
        return value

    with pytest.raises(ComposerAdapterError, match="locator_forbidden"):
        SealedAuthoritySourceReader(sidecar, unsafe)(handle, context)


def test_exact_catalog_context_pages_full_catalog_and_builds_targets(
    tmp_path: Path,
) -> None:
    sidecar = _Sidecar(tmp_path, _catalog_items())
    principal = SidecarPrincipalContext.load(sidecar).fingerprint
    snapshot = SidecarCatalogContextProvider(sidecar).load_exact_catalog(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        principal_fingerprint=principal,
    )
    assert len(snapshot.workstreams) == 101
    assert len(snapshot.features) == 1
    assert len(snapshot.work_packages) == 1
    assert snapshot.can_manage_catalog is True
    assert snapshot.target_selectors["feature_existing"][
        "work_package_id"
    ] == ""
    assert snapshot.target_selectors["wp_existing"][
        "feature_id"
    ] == "feature_existing"


def test_progress_exact_reader_revalidates_selector_and_digest(
    tmp_path: Path,
) -> None:
    sidecar = _Sidecar(tmp_path, _catalog_items())
    principal = SidecarPrincipalContext.load(sidecar).fingerprint
    selector = _feature_selector()
    project_context = sidecar.get_public_project_work_context()
    project_context["relevant_work_items"].append(
        {"object_kind": "feature", "exact_selector": selector}
    )
    issuer = SidecarAuthorizedSourceHandleIssuer(sidecar)
    handle = issuer.issue_progress_item_from_context(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        project_context=project_context,
        exact_selector=selector,
    )
    assert issuer.issue_progress_item_from_context(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        project_context=project_context,
        exact_selector=selector,
    ).to_dict() == handle.to_dict()
    assert handle.principal_fingerprint == principal
    context = ResolveContext(
        principal, WORKSPACE_ID, PROJECT_ID, "progress_read_adapter"
    )
    issuer.source_authority.verify_public_work_item(handle, context)
    forged_value = handle.to_dict()
    forged_value["actor_attribution_basis"] = "unattributed_supporting"
    forged = AuthorizedSourceHandle.from_dict(forged_value)
    with pytest.raises(SourceResolutionError) as forged_error:
        issuer.source_authority.verify_public_work_item(forged, context)
    assert forged_error.value.category == "invalid_handle"
    result = SidecarProgressExactReader(sidecar)(handle, context)
    assert result.authority_class == "formal_project_resource"
    assert result.content["feature_id"] == "feature_existing"
    assert result.actual_version_fence == {"exact_selector": selector}


def test_central_exact_reader_uses_selector_not_bare_id(tmp_path: Path) -> None:
    sidecar = _Sidecar(tmp_path, _catalog_items())
    principal = SidecarPrincipalContext.load(sidecar).fingerprint
    digest = sha256_text("central design content")
    selector = {
        "selector_version": EXACT_RESOURCE_SELECTOR_VERSION,
        "plane": "generated",
        "resource_id": "generated_design_adapter",
        "canonical_resource_id": "generated_design_adapter",
        "canonical_revision": 5,
        "content_digest": digest,
        "scope_ref": SCOPE_REF,
        "grant_id": "grant_design_adapter",
    }
    sidecar.central_manifest = {
        "resource_id": selector["resource_id"],
        "resource_type": "design_artifact",
        "title": "Design",
        "owner_user_id": "user_maintainer",
        "space": "project",
        "workspace_id": WORKSPACE_ID,
        "visibility": "workspace",
        "source": {
            "source_type": "generated_asset",
            "last_known_hash": digest,
            "metadata": {
                "route_scope": "design_thinking",
                "governed_scope_ref": SCOPE_REF,
                "expected_acl_version": 7,
                "expected_scope_lifecycle_epoch": 4,
                "grant_revision": 6,
            },
        },
        "content_strategy": {
            "mode": "owner_read_through",
            "max_bytes": 65536,
            "allowed_load_modes": ["summary", "full_text"],
        },
        "access": {"discover": [], "read": []},
        "content_index": {"summary": "Design"},
        "quality": {},
        "status": "shared",
        "created_at": NOW,
        "updated_at": NOW,
        "description": "",
        "aliases": [],
        "tags": [],
        "examples": [],
        "version": 1,
    }
    sidecar.central_content = "central design content"
    issuer = SidecarAuthorizedSourceHandleIssuer(sidecar)
    handle = issuer.issue_central_exact_resource(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        exact_selector=selector,
    )
    assert issuer.issue_central_exact_resource(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        exact_selector=selector,
    ).to_dict() == handle.to_dict()
    assert handle.principal_fingerprint == principal
    assert handle.version_fence["grant_revision"] == 6
    context = ResolveContext(
        principal, WORKSPACE_ID, PROJECT_ID, "central_read_adapter"
    )
    issuer.source_authority.verify_central_exact_resource(handle, context)
    result = SidecarCentralExactReader(sidecar)(handle, context)
    assert result.content == "central design content"
    assert result.authority_class == "formal_project_resource"
    assert sidecar.context_reads[0]["resource_id"] == selector["resource_id"]
    assert sidecar.context_reads[0]["exact_selector"] == selector


def _install_artifact_authority(
    tmp_path: Path,
    *,
    epoch_clock: Callable[[], int] | None = None,
) -> tuple[
    _Sidecar,
    LocalArtifactRegistry,
    Path,
    Any,
    dict[str, Any],
    ResourceManifest,
]:
    document = tmp_path / "design.md"
    document.write_text("# Design\n\nBounded delivery.", encoding="utf-8")
    version = stable_full_file_version(document)
    sidecar = _Sidecar(tmp_path, _catalog_items())
    registry = LocalArtifactRegistry(
        tmp_path / "artifact-registry",
        epoch_clock=epoch_clock,
    )
    artifact_principal = ArtifactPrincipal(
        "user_maintainer", "endpoint_adapter"
    )
    observation = ArtifactObservation(
        principal=artifact_principal,
        resolver_kind="workspace_file",
        source_namespace_id="repo:adapter",
        locator=str(document),
        binding_display="design.md",
    )
    local_handle = registry.resolve_or_register(
        observation,
        version,
        ArtifactRouteClaim(
            "design_thinking", "design_artifact", {}
        ),
    )
    resource = ResourceManifest(
        resource_id=local_handle.local_artifact_id,
        resource_type="design_artifact",
        title="Design",
        owner_user_id="user_maintainer",
        space="workspace",
        workspace_id=WORKSPACE_ID,
        visibility="workspace",
        source=ResourceSource(
            source_type="local_artifact",
            locator="",
            owner_endpoint_id="endpoint_adapter",
            last_known_hash=version.full_content_digest,
            metadata={
                "identity_kind": "local_artifact",
                "local_artifact_id": local_handle.local_artifact_id,
                "route_scope": "design_thinking",
            },
        ),
        content_strategy=ContentStrategy(
            mode="source_read",
            max_bytes=65536,
            allowed_load_modes=["summary", "line_range", "full_text"],
        ),
        access=AccessPolicy(
            discover=["user:user_maintainer"],
            read=["user:user_maintainer"],
            publish_state="shared",
        ),
        content_index=ContentIndex(summary="Design"),
        status="shared",
    )
    view = registry.upsert_route_view(
        local_handle,
        ArtifactRouteView(
            "design_thinking",
            SCOPE_REF,
            to_plain(resource),
        ),
    )
    canonical_resource_id = "cart_adapter"
    canonical_view_id = "cview_adapter"
    canonical_view_revision = 10
    source_binding_id = "source_binding_adapter"
    source_binding_revision = 2
    command = registry.enqueue_command(
        local_handle,
        "publish_manifest",
        artifact_principal,
        {
            "manifest": {"route_scope": "design_thinking"},
            "read_scopes": [SCOPE_REF],
            "artifact_view_id": view["artifact_view_id"],
            "artifact_view_revision": view["view_revision"],
            "route_scope": "design_thinking",
            "view_scope_ref": SCOPE_REF,
        },
    )
    registry.apply_terminal_receipt(
        {
            "command_id": command.command_id,
            "command_payload_hash": command.command_payload_hash,
            "terminal_status": "completed",
            "action": "create",
            "canonical_resource_id": canonical_resource_id,
            "canonical_view_id": canonical_view_id,
            "accepted_canonical_view_revision": canonical_view_revision,
            "artifact_view_id": view["artifact_view_id"],
            "accepted_artifact_view_revision": view["view_revision"],
            "route_scope": "design_thinking",
            "view_scope_ref": SCOPE_REF,
            "accepted_canonical_record_revision": 8,
            "accepted_full_content_digest": version.full_content_digest,
            "local_artifact_id": local_handle.local_artifact_id,
            "local_binding_id": local_handle.binding_id,
            "accepted_local_record_revision": local_handle.record_revision,
            "source_binding_id": source_binding_id,
            "binding_revision": source_binding_revision,
            "read_grant_id": "agrant_adapter",
            "read_grant_revision": 4,
            "read_grant_scope_ref": SCOPE_REF,
            "binding_action": "created",
            "change_cursor": 8,
            "completed_at": NOW,
        }
    )
    grant_id = artifact_read_grant_id(
        artifact_principal.user_id,
        canonical_resource_id,
        canonical_view_id,
        SCOPE_REF,
    )
    grant_revision = 4
    operations = ["line_range", "full_text"]
    directive_digest = artifact_read_grant_directive_digest(
        grant_id=grant_id,
        grant_revision=grant_revision,
        canonical_resource_id=canonical_resource_id,
        canonical_view_id=canonical_view_id,
        canonical_view_revision=canonical_view_revision,
        artifact_view_id=str(view["artifact_view_id"]),
        expected_artifact_view_revision=int(view["view_revision"]),
        route_scope="design_thinking",
        governed_scope_ref=SCOPE_REF,
        source_binding_id=source_binding_id,
        owner_endpoint_id=artifact_principal.endpoint_id,
        scope_ref=SCOPE_REF,
        acl_version=7,
        scope_lifecycle_epoch=4,
        operations=operations,
        expected_source_binding_revision=source_binding_revision,
        expected_local_record_revision=local_handle.record_revision,
        expected_full_content_digest=local_handle.full_content_digest,
    )
    exact_view = {
        "canonical_resource_id": canonical_resource_id,
        "canonical_view_id": canonical_view_id,
        "canonical_view_revision": canonical_view_revision,
        "artifact_view_id": str(view["artifact_view_id"]),
        "artifact_view_revision": int(view["view_revision"]),
        "route_scope": "design_thinking",
        "governed_scope_ref": SCOPE_REF,
    }
    registry.install_scope_read_grant(
        local_handle,
        grant_id=grant_id,
        grant_revision=grant_revision,
        **exact_view,
        source_binding_id=source_binding_id,
        source_binding_revision=source_binding_revision,
        scope_ref=SCOPE_REF,
        acl_version=7,
        scope_lifecycle_epoch=4,
        operations=operations,
        directive_digest=directive_digest,
        command_id="install-adapter-grant",
        command_payload_hash=directive_digest,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    registry.activate_scope_read_grant(
        grant_id=grant_id,
        grant_revision=grant_revision,
        **exact_view,
        directive_digest=directive_digest,
    )
    sidecar.local_artifact_registry = registry
    return sidecar, registry, document, local_handle, view, resource


def test_artifact_issuer_to_exact_reader_uses_current_registry_authority(
    tmp_path: Path,
) -> None:
    sidecar, registry, _, _, view, _ = _install_artifact_authority(tmp_path)
    principal = SidecarPrincipalContext.load(sidecar).fingerprint
    handle = SidecarAuthorizedSourceHandleIssuer(
        sidecar
    ).issue_artifact_view(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        artifact_view_id=str(view["artifact_view_id"]),
    )
    assert SidecarAuthorizedSourceHandleIssuer(
        sidecar
    ).issue_artifact_view(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        artifact_view_id=str(view["artifact_view_id"]),
    ).to_dict() == handle.to_dict()
    assert handle.version_fence["record_revision"] > 0
    assert handle.version_fence["grant_revision"] == 4
    assert handle.actor_attribution_basis == "maintainer_authored_material"
    context = ResolveContext(
        principal, WORKSPACE_ID, PROJECT_ID, "artifact_read_adapter"
    )
    ArtifactRegistryHandleSealVerifier(sidecar).verify(handle, context)
    result = SidecarArtifactExactReader(sidecar)(handle, context)
    assert "Bounded delivery" in result.content
    assert result.authority_class == "maintainer_authored_material"


def test_artifact_composer_seal_schema_is_clean_v13(
    tmp_path: Path,
) -> None:
    registry = LocalArtifactRegistry(tmp_path / "artifact-registry")
    with sqlite3.connect(registry.db_path) as db:
        version = db.execute(
            "SELECT value FROM registry_meta WHERE key='schema_version'"
        ).fetchone()
        columns = {
            str(row[1])
            for row in db.execute(
                "PRAGMA table_info(artifact_composer_handle_seals)"
            ).fetchall()
        }
        indexes = {
            str(row[1])
            for row in db.execute(
                "PRAGMA index_list(artifact_composer_handle_seals)"
            ).fetchall()
        }
        assert version == ("local_artifact_registry.v13",)
        assert "expires_at_epoch" in columns
        assert "artifact_composer_handle_seals_by_expiry" in indexes
        db.execute(
            "UPDATE registry_meta SET value='local_artifact_registry.v12' "
            "WHERE key='schema_version'"
        )
    with pytest.raises(
        ArtifactRecordConflict,
        match="artifact_registry_schema_mismatch",
    ):
        LocalArtifactRegistry(tmp_path / "artifact-registry")


def test_artifact_composer_seal_expires_and_exact_reissue_renews_only_expiry(
    tmp_path: Path,
) -> None:
    epoch = [100]
    epoch_clock = lambda: epoch[0]
    sidecar, registry, _, _, view, _ = _install_artifact_authority(
        tmp_path,
        epoch_clock=epoch_clock,
    )
    source_authority = SQLiteComposerSourceAuthority(
        tmp_path / "source-authority.sqlite3",
        clock=lambda: NOW,
        epoch_clock=epoch_clock,
    )
    issuer = SidecarAuthorizedSourceHandleIssuer(
        sidecar,
        source_authority=source_authority,
        external_handle_ttl_seconds=10,
    )
    handle = issuer.issue_artifact_view(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        artifact_view_id=str(view["artifact_view_id"]),
    )
    with sqlite3.connect(registry.db_path) as db:
        original = db.execute(
            """SELECT artifact_view_id, principal_fingerprint, project_id,
                      handle_digest, created_at, expires_at_epoch
                 FROM artifact_composer_handle_seals WHERE handle_id=?""",
            (handle.handle_id,),
        ).fetchone()
    assert original is not None
    assert int(original[5]) == 110

    epoch[0] = 105
    renewed = issuer.issue_artifact_view(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        artifact_view_id=str(view["artifact_view_id"]),
    )
    assert renewed.to_dict() == handle.to_dict()
    with sqlite3.connect(registry.db_path) as db:
        current = db.execute(
            """SELECT artifact_view_id, principal_fingerprint, project_id,
                      handle_digest, created_at, expires_at_epoch
                 FROM artifact_composer_handle_seals WHERE handle_id=?""",
            (handle.handle_id,),
        ).fetchone()
    assert current is not None
    assert current[:5] == original[:5]
    assert int(current[5]) == 115
    with pytest.raises(
        ArtifactRecordConflict,
        match="artifact_composer_handle_id_conflict",
    ):
        registry.seal_composer_artifact_handle(
            handle_id=handle.handle_id,
            artifact_view_id=str(view["artifact_view_id"]),
            principal_fingerprint=str(original[1]),
            project_id="different_project",
            handle_digest=str(original[3]),
            expires_at_epoch=116,
        )
    with pytest.raises(
        ArtifactPermissionDenied,
        match="artifact_composer_handle_seal_invalid",
    ):
        registry.seal_composer_artifact_handle(
            handle_id=handle.handle_id,
            artifact_view_id=str(view["artifact_view_id"]),
            principal_fingerprint=str(original[1]),
            project_id=PROJECT_ID,
            handle_digest=str(original[3]),
            expires_at_epoch=105,
        )

    context = ResolveContext(
        SidecarPrincipalContext.load(sidecar).fingerprint,
        WORKSPACE_ID,
        PROJECT_ID,
        "artifact_seal_retention",
    )
    epoch[0] = 111
    ArtifactRegistryHandleSealVerifier(sidecar).verify(handle, context)
    assert "Bounded delivery" in SidecarArtifactExactReader(sidecar)(
        handle, context
    ).content
    epoch[0] = 115
    with pytest.raises(SourceResolutionError) as expired:
        ArtifactRegistryHandleSealVerifier(sidecar).verify(handle, context)
    assert expired.value.category == "invalid_handle"
    assert expired.value.reason == "composer_artifact_handle_not_issued"


def test_artifact_composer_seal_prune_is_bounded_and_authority_safe(
    tmp_path: Path,
) -> None:
    epoch = [200]
    epoch_clock = lambda: epoch[0]
    sidecar, registry, _, local_handle, view, _ = (
        _install_artifact_authority(
            tmp_path,
            epoch_clock=epoch_clock,
        )
    )
    issuer = SidecarAuthorizedSourceHandleIssuer(
        sidecar,
        source_authority=SQLiteComposerSourceAuthority(
            tmp_path / "source-authority.sqlite3",
            clock=lambda: NOW,
            epoch_clock=epoch_clock,
        ),
        external_handle_ttl_seconds=5,
    )
    issuer.issue_artifact_view(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        artifact_view_id=str(view["artifact_view_id"]),
    )
    issuer.issue_artifact_view(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        artifact_view_id=str(view["artifact_view_id"]),
        allowed_ranges=[
            {
                "range_kind": "line_range",
                "range_ref": "lines:1-2",
                "start": 1,
                "end": 2,
            }
        ],
    )
    record_before = registry.get_record(local_handle.local_artifact_id)
    grant_before = registry.get_active_scope_read_grant(
        str(view["artifact_view_id"]),
        governed_scope_ref=SCOPE_REF,
        acl_version=7,
        scope_lifecycle_epoch=4,
        required_operations=["full_text", "line_range"],
    )

    epoch[0] = 206
    live = issuer.issue_artifact_view(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        artifact_view_id=str(view["artifact_view_id"]),
        allowed_ranges=[
            {
                "range_kind": "line_range",
                "range_ref": "lines:2-3",
                "start": 2,
                "end": 3,
            }
        ],
    )
    assert registry.prune_composer_artifact_handle_seals(limit=1) == {
        "artifact_seals_deleted": 1
    }
    with sqlite3.connect(registry.db_path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM artifact_composer_handle_seals"
        ).fetchone() == (2,)
    assert registry.prune_composer_artifact_handle_seals(limit=10) == {
        "artifact_seals_deleted": 1
    }
    with sqlite3.connect(registry.db_path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM artifact_composer_handle_seals"
        ).fetchone() == (1,)
    assert registry.get_record(local_handle.local_artifact_id) == record_before
    assert registry.get_active_scope_read_grant(
        str(view["artifact_view_id"]),
        governed_scope_ref=SCOPE_REF,
        acl_version=7,
        scope_lifecycle_epoch=4,
        required_operations=["full_text", "line_range"],
    ) == grant_before
    ArtifactRegistryHandleSealVerifier(sidecar).verify(
        live,
        ResolveContext(
            SidecarPrincipalContext.load(sidecar).fingerprint,
            WORKSPACE_ID,
            PROJECT_ID,
            "artifact_seal_prune",
        ),
    )
    with pytest.raises(
        ArtifactRecordConflict,
        match="artifact_composer_handle_seal_prune_limit_invalid",
    ):
        registry.prune_composer_artifact_handle_seals(limit=0)
    with pytest.raises(
        ArtifactRecordConflict,
        match="artifact_composer_handle_seal_prune_limit_too_large",
    ):
        registry.prune_composer_artifact_handle_seals(limit=10_001)


def test_artifact_issuer_and_reader_fail_closed_on_stale_view(
    tmp_path: Path,
) -> None:
    sidecar, registry, _, local_handle, view, resource = (
        _install_artifact_authority(tmp_path)
    )
    principal = SidecarPrincipalContext.load(sidecar).fingerprint
    issuer = SidecarAuthorizedSourceHandleIssuer(sidecar)
    issued = issuer.issue_artifact_view(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        artifact_view_id=str(view["artifact_view_id"]),
    )
    resource.title = "Changed design"
    changed = registry.upsert_route_view(
        local_handle,
        ArtifactRouteView(
            "design_thinking", SCOPE_REF, to_plain(resource)
        ),
    )
    assert int(changed["view_revision"]) > int(view["view_revision"])
    with pytest.raises(
        ComposerAdapterError, match="active_grant_required"
    ):
        issuer.issue_artifact_view(
            workspace_id=WORKSPACE_ID,
            project_id=PROJECT_ID,
            artifact_view_id=str(view["artifact_view_id"]),
        )
    with pytest.raises(SourceResolutionError) as raised:
        SidecarArtifactExactReader(sidecar)(
            issued,
            ResolveContext(
                principal,
                WORKSPACE_ID,
                PROJECT_ID,
                "artifact_stale_read_adapter",
            ),
        )
    assert raised.value.category == "stale"


def test_artifact_issuer_rejects_permission_loss_and_reader_rejects_tampering(
    tmp_path: Path,
) -> None:
    sidecar, _, _, _, view, _ = _install_artifact_authority(tmp_path)
    principal = SidecarPrincipalContext.load(sidecar).fingerprint
    issuer = SidecarAuthorizedSourceHandleIssuer(sidecar)
    issued = issuer.issue_artifact_view(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        artifact_view_id=str(view["artifact_view_id"]),
        allowed_ranges=[
            {
                "range_kind": "line_range",
                "range_ref": "lines:1-3",
                "start": 1,
                "end": 3,
            }
        ],
    )
    forged_value = issued.to_dict()
    forged_value["actor_attribution_basis"] = "formal_resource_author"
    forged_value["allowed_ranges"] = _full_range()
    forged = AuthorizedSourceHandle.from_dict(forged_value)
    with pytest.raises(SourceResolutionError) as forged_error:
        ArtifactRegistryHandleSealVerifier(sidecar).verify(
            forged,
            ResolveContext(
                principal,
                WORKSPACE_ID,
                PROJECT_ID,
                "artifact_forged_read_adapter",
            ),
        )
    assert forged_error.value.category == "invalid_handle"
    assert forged_error.value.reason == (
        "composer_artifact_handle_semantic_mismatch"
    )

    original_identity = sidecar.state.identity
    sidecar.state.identity = Identity(
        user_id="different_user",
        team_id="team_adapter",
        local_device_id="endpoint_adapter",
    )
    with pytest.raises(SourceResolutionError) as principal_error:
        issuer.issue_artifact_view(
            workspace_id=WORKSPACE_ID,
            project_id=PROJECT_ID,
            artifact_view_id=str(view["artifact_view_id"]),
        )
    assert principal_error.value.category == "permission_denied"
    assert principal_error.value.reason == "composer_artifact_principal_mismatch"
    sidecar.state.identity = original_identity

    sidecar.state.policies.owner_read_through_enabled = False
    with pytest.raises(
        ComposerAdapterError, match="read_not_authorized"
    ):
        issuer.issue_artifact_view(
            workspace_id=WORKSPACE_ID,
            project_id=PROJECT_ID,
            artifact_view_id=str(view["artifact_view_id"]),
        )


def test_factory_composes_and_only_calls_existing_dry_run(
    tmp_path: Path,
) -> None:
    sidecar = _Sidecar(tmp_path, [])
    principal = SidecarPrincipalContext.load(sidecar).fingerprint
    work_content = {
        "work_facts": [
            {
                "fact_schema": "assist_work_fact.v1",
                "fact_id": "",
                "fact_kind": "feature",
                "object_kind": "feature",
                "target_ref": "feature_adapter_new",
                "parent_ref": "",
                "fields": {
                    "title": "Adapter Feature",
                    "goal_and_boundary": "End-to-end adapter boundary.",
                },
                "authority_class": "maintainer_explicit",
                "actor_user_id": "user_maintainer",
                "evidence_range_refs": ["full"],
                "promotion_signals": [],
                "contradicts_fact_ids": [],
                "confidence": "high",
            }
        ]
    }
    source_authority = SQLiteComposerSourceAuthority(
        tmp_path / "catalog-source-authority.sqlite3",
        clock=lambda: NOW,
        epoch_clock=lambda: 100,
    )
    handle_value = source_authority.issue_current_turn_anchor(
        request_id="issue_factory_anchor_adapter",
        content=work_content,
        principal_fingerprint=principal,
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        request_ref="factory-request-adapter",
        anchor_ref="factory-anchor-adapter",
        host_event_nonce="factory-nonce-adapter",
        turn_generation=1,
        authorization_basis="host_attested_user_input",
        attribution=SealedSourceAttribution(
            actor_attribution_basis="authenticated_user_message",
            actor_user_id="user_maintainer",
            authority_class="maintainer_explicit",
            route_scope="current_turn",
            observed_at=NOW,
        ),
        expires_at_epoch=200,
    ).to_dict()

    compile_calls: list[dict[str, Any]] = []

    def compile_catalog_business_request(**kwargs: Any) -> dict[str, Any]:
        compile_calls.append(dict(kwargs))
        assert kwargs["principal_user_id"] == "user_maintainer"
        return {"changes": [{"change_kind": "upsert"}]}

    runtime = build_sidecar_work_catalog_composer(
        sidecar=sidecar,
        session_store=CompositionSessionStore(tmp_path / "composer.sqlite3"),
        work_fact_extractor=AuthorizedEvidenceWorkFactExtractor(),
        compile_catalog_business_request=compile_catalog_business_request,
        source_authority=source_authority,
    )
    result = runtime.compose(
        {
            "schema": COMPOSITION_REQUEST_SCHEMA,
            "request_id": "compose_adapter_end_to_end",
            "operation": "compose",
            "workspace_ref": {
                "workspace_id": WORKSPACE_ID,
                "project_id": PROJECT_ID,
            },
            "composition_session_id": "",
            "expected_composition_revision": 0,
            "current_turn_anchors": [handle_value],
            "conversation_slice_handles": [],
            "artifact_view_handles": [],
            "central_resource_handles": [],
            "progress_item_handles": [],
            "decision_answers": [],
            "limits": {"max_sources": 32, "max_evidence_chars": 64000},
        }
    )
    assert result["status"] == "ready_for_confirmation"
    assert len(compile_calls) == 1
    assert len(sidecar.catalog_apply_calls) == 1
    dry_run = sidecar.catalog_apply_calls[0]
    assert dry_run["dry_run"] is True
    assert dry_run["confirmed_by_user"] is False
    assert "command_id" not in canonical_json(dry_run)
    maintenance = runtime.maintain(max_rows=4)
    assert set(maintenance) == {
        "source_authority",
        "artifact_seals",
        "composition_store",
    }
    assert maintenance["artifact_seals"] == {
        "artifact_seals_deleted": 0
    }
