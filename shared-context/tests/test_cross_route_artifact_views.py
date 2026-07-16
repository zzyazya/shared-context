from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from shared_context.contracts.artifact_access import (
    artifact_read_installation_proof_digest,
)
from shared_context.central.artifact_registry import (
    AuthenticatedArtifactPrincipal,
    CentralArtifactRegistry,
    command_payload_hash,
)
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
)
from shared_context.plugin.artifact_registry import (
    ArtifactPrincipal,
    ArtifactRouteClaim,
    LocalArtifactRegistry,
    artifact_route_view_id,
    stable_full_file_version,
    workspace_file_observation,
)
from shared_context.plugin.state import LocalState


def _route_resource(
    artifact_id: str,
    binding_id: str,
    owner_user_id: str,
    endpoint_id: str,
    workspace_id: str,
    relative: str,
    digest: str,
    *,
    route_scope: str,
    resource_type: str,
    principals: list[str],
    private: bool,
) -> ResourceManifest:
    return ResourceManifest(
        resource_id=artifact_id,
        resource_type=resource_type,
        title=f"{route_scope}:{Path(relative).stem}",
        description=f"{route_scope} semantic view",
        owner_user_id=owner_user_id,
        space="personal" if private else "workspace",
        workspace_id=workspace_id,
        visibility="private" if private else "workspace",
        source=ResourceSource(
            source_type="local_artifact",
            path_display=relative,
            relative_path=relative,
            owner_endpoint_id=endpoint_id,
            last_known_hash=digest,
            metadata={
                "identity_kind": "local_artifact",
                "local_artifact_id": artifact_id,
                "binding_id": binding_id,
                "route_scope": route_scope,
            },
        ),
        content_strategy=ContentStrategy(
            mode="source_read",
            allowed_load_modes=[
                "summary",
                "search",
                "line_range",
                "full_text",
            ],
        ),
        access=AccessPolicy(
            discover=principals,
            read=principals,
            publish_state="private" if private else "shared",
            permission_hint="artifact_registry_grant_required",
        ),
        content_index=ContentIndex(
            summary=f"{route_scope} summary",
            tags=[route_scope],
        ),
        quality=ResourceQuality(confidence=1.0),
        status="private" if private else "shared",
    )


def _exercise_local_order(
    root: Path,
    order: list[str],
    *,
    concurrent: bool = False,
) -> tuple[LocalState, str, dict]:
    workspace_root = root / "workspace"
    workspace_root.mkdir(parents=True)
    source = workspace_root / ".cursor" / "workflows" / "learning.md"
    source.parent.mkdir(parents=True)
    source.write_text("# Learning workflow\nResearch, compare, verify.", encoding="utf-8")
    state = LocalState(root / "home", root / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace = state.enable_workspace(workspace_root, workspace_id="project-a")
    registry = LocalArtifactRegistry(state.paths.root)
    principal = ArtifactPrincipal(
        identity.user_id,
        identity.local_device_id,
    )
    version = stable_full_file_version(source)
    scopes = {
        "project_context_assets": "project:project-a",
        "design_thinking": "project:project-a",
        "user_distillation": "owner:gz1001",
    }

    def observe(route_scope: str) -> str:
        handle = registry.resolve_or_register(
            workspace_file_observation(
                principal=principal,
                workspace_root=workspace_root,
                path=source,
                binding_display=".cursor/workflows/learning.md",
            ),
            version,
            ArtifactRouteClaim(
                route_scope,
                {
                    "project_context_assets": "project_workflow",
                    "design_thinking": "design_artifact",
                    "user_distillation": "method_component_candidate",
                }[route_scope],
                {"workspace_id": workspace.workspace_id},
            ),
        )
        private = route_scope == "user_distillation"
        principals = [f"user:{identity.user_id}"]
        if not private:
            principals.append(f"workspace:{workspace.workspace_id}")
        state.upsert_artifact_view(
            handle,
            route_scope=route_scope,
            scope_ref=scopes[route_scope],
            resource=_route_resource(
                handle.local_artifact_id,
                handle.binding_id,
                identity.user_id,
                identity.local_device_id,
                workspace.workspace_id,
                ".cursor/workflows/learning.md",
                version.full_content_digest,
                route_scope=route_scope,
                resource_type={
                    "project_context_assets": "project_workflow",
                    "design_thinking": "design_artifact",
                    "user_distillation": "workflow",
                }[route_scope],
                principals=principals,
                private=private,
            ),
        )
        return handle.local_artifact_id

    if concurrent:
        with ThreadPoolExecutor(max_workers=3) as executor:
            artifact_ids = list(executor.map(observe, order))
    else:
        artifact_ids = [observe(item) for item in order]
    assert len(set(artifact_ids)) == 1
    artifact_id = artifact_ids[0]
    record = registry.get_record(artifact_id)
    assert record is not None
    return state, artifact_id, record


def _semantic_snapshot(state: LocalState, artifact_id: str, record: dict) -> dict:
    views = {}
    for route_scope, scope_ref in (
        ("project_context_assets", "project:project-a"),
        ("design_thinking", "project:project-a"),
        ("user_distillation", "owner:gz1001"),
    ):
        view = state.find_artifact_view(
            artifact_id,
            route_scope,
            scope_ref,
        )
        assert view is not None
        views[route_scope] = {
            "scope_ref": view.source.metadata["governed_view_scope_ref"],
            "resource_type": view.resource_type,
            "discover": list(view.access.discover),
            "read": list(view.access.read),
            "publish_state": view.access.publish_state,
        }
    return {
        "digest": record["source_version"]["full_content_digest"],
        "claims": sorted(record["route_claims"]),
        "views": views,
    }


def test_route1_then_user_and_user_then_route1_are_equivalent(tmp_path: Path) -> None:
    routes = ["project_context_assets", "user_distillation", "design_thinking"]
    first = _exercise_local_order(tmp_path / "first", routes)
    second = _exercise_local_order(tmp_path / "second", list(reversed(routes)))

    first_snapshot = _semantic_snapshot(first[0], first[1], first[2])
    second_snapshot = _semantic_snapshot(second[0], second[1], second[2])

    assert first_snapshot == second_snapshot
    base = first[0].find_resource(first[1])
    assert base is not None
    assert base.resource_type == "artifact"
    assert base.access.discover == ["user:gz1001"]
    assert base.content_index.summary == ""
    assert len(base.source.metadata["route_view_refs"]) == 3


def test_three_routes_concurrently_keep_one_base_and_every_acl(tmp_path: Path) -> None:
    state, artifact_id, record = _exercise_local_order(
        tmp_path,
        ["project_context_assets", "user_distillation", "design_thinking"],
        concurrent=True,
    )

    snapshot = _semantic_snapshot(state, artifact_id, record)
    assert snapshot["views"]["project_context_assets"]["publish_state"] == "shared"
    assert snapshot["views"]["design_thinking"]["publish_state"] == "shared"
    assert snapshot["views"]["user_distillation"] == {
        "scope_ref": "owner:gz1001",
        "resource_type": "workflow",
        "discover": ["user:gz1001"],
        "read": ["user:gz1001"],
        "publish_state": "private",
    }
    assert len(LocalArtifactRegistry(state.paths.root).list_records()["items"]) == 1


def _central_principal(user: str, *scopes: str) -> AuthenticatedArtifactPrincipal:
    grants = frozenset(scopes)
    return AuthenticatedArtifactPrincipal(
        user,
        f"endpoint-{user}",
        grants,
        frozenset(),
        False,
        {scope: 1 for scope in grants},
        {scope: 1 for scope in grants},
    )


def _publish(
    registry: CentralArtifactRegistry,
    actor: AuthenticatedArtifactPrincipal,
    *,
    command_id: str,
    local_id: str,
    binding_id: str,
    artifact_view_id: str,
    route_scope: str,
    view_scope_ref: str,
    visibility: str,
) -> dict:
    payload = {
        "operation": "publish_manifest",
        "local_artifact_id": local_id,
        "local_binding_id": binding_id,
        "local_record_revision": 1,
        "full_content_digest": "sha256:" + "a" * 64,
        "bytes_hashed": 10,
        "file_size": 10,
        "canonical_resource_id": "",
        "base_canonical_record_revision": 0,
        "base_canonical_content_digest": "",
        "principal_user_id": actor.user_id,
        "principal_endpoint_id": actor.endpoint_id,
        "visibility": visibility,
        "scope_ref": view_scope_ref if visibility == "project" else "",
        "canonical_key": "artifact_base_key_workspace-file-repo-a-learning-md",
        "artifact_view_id": artifact_view_id,
        "artifact_view_revision": 1,
        "route_scope": route_scope,
        "view_scope_ref": view_scope_ref,
        "manifest": {
            "schema_version": "artifact_manifest.v1",
            "route_scope": route_scope,
            "title": route_scope,
            "description": f"{route_scope} view",
            **(
                {"content_strategy": "owner_read_through"}
                if route_scope == "user_distillation"
                else {}
            ),
        },
        "read_operations": ["summary", "full_text"],
        "read_principals": [actor.user_id],
        "read_scopes": [view_scope_ref],
        "acl_version": 1,
        "scope_lifecycle_epoch": 1,
    }
    registry.submit_command(
        command_id,
        command_payload_hash(payload),
        "publish_manifest",
        payload,
        actor,
    )
    return registry.process_submitted_command(command_id, actor)


def _acknowledge_publish_grant(
    registry: CentralArtifactRegistry,
    actor: AuthenticatedArtifactPrincipal,
    canonical_view_id: str,
) -> None:
    directive = next(
        item
        for item in registry.pending_read_grant_directives(actor)
        if item["canonical_view_id"] == canonical_view_id
    )
    local_effect = {
        "grant_id": directive["grant_id"],
        "grant_revision": directive["grant_revision"],
        "canonical_resource_id": directive["canonical_resource_id"],
        "canonical_view_id": directive["canonical_view_id"],
        "canonical_view_revision": directive["canonical_view_revision"],
        "artifact_view_id": directive["artifact_view_id"],
        "artifact_view_revision": directive[
            "expected_artifact_view_revision"
        ],
        "route_scope": directive["route_scope"],
        "governed_scope_ref": directive["governed_scope_ref"],
        "source_binding_id": directive["source_binding_id"],
        "source_binding_revision": directive[
            "expected_source_binding_revision"
        ],
        "local_artifact_id": directive["local_artifact_id"],
        "local_binding_id": directive["local_binding_id"],
        "local_record_revision": directive[
            "expected_local_record_revision"
        ],
        "full_content_digest": directive["expected_full_content_digest"],
        "scope_ref": directive["scope_ref"],
        "acl_version": directive["acl_version"],
        "scope_lifecycle_epoch": directive["scope_lifecycle_epoch"],
        "operations": sorted(directive["operations"]),
        "directive_digest": directive["directive_digest"],
        "installation_state": "active",
    }
    local_effect["installation_proof_digest"] = (
        artifact_read_installation_proof_digest(local_effect)
    )
    registry.acknowledge_read_grant_directive(
        actor,
        {
            "grant_id": directive["grant_id"],
            "grant_revision": directive["grant_revision"],
            "source_binding_id": directive["source_binding_id"],
            "directive_digest": directive["directive_digest"],
            "canonical_resource_id": directive["canonical_resource_id"],
            "canonical_view_id": directive["canonical_view_id"],
            "canonical_view_revision": directive[
                "canonical_view_revision"
            ],
            "artifact_view_id": directive["artifact_view_id"],
            "artifact_view_revision": directive[
                "expected_artifact_view_revision"
            ],
            "route_scope": directive["route_scope"],
            "governed_scope_ref": directive["governed_scope_ref"],
            "effect": "installed",
            "local_effect": local_effect,
        },
    )


def test_central_keeps_one_canonical_base_with_private_and_project_views(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    owner = _central_principal("owner", "project:project-a", "owner:owner")
    local_id = "lart-one"
    binding_id = "bind-one"
    project_view = artifact_route_view_id(
        local_id,
        "project_context_assets",
        "project:project-a",
    )
    private_view = artifact_route_view_id(
        local_id,
        "user_distillation",
        "owner:owner",
    )
    project = _publish(
        registry,
        owner,
        command_id="publish-project",
        local_id=local_id,
        binding_id=binding_id,
        artifact_view_id=project_view,
        route_scope="project_context_assets",
        view_scope_ref="project:project-a",
        visibility="project",
    )
    _acknowledge_publish_grant(
        registry,
        owner,
        project["canonical_view_id"],
    )
    private = _publish(
        registry,
        owner,
        command_id="publish-private",
        local_id=local_id,
        binding_id=binding_id,
        artifact_view_id=private_view,
        route_scope="user_distillation",
        view_scope_ref="owner:owner",
        visibility="private",
    )

    assert project["canonical_resource_id"] == private["canonical_resource_id"]
    assert project["source_binding_id"] == private["source_binding_id"]
    assert project["canonical_view_id"] != private["canonical_view_id"]
    owner_record = registry.catalog_reconcile(owner)["items"][0]
    assert len(owner_record["views"]) == 2

    teammate = _central_principal("teammate", "project:project-a")
    teammate_record = registry.catalog_reconcile(teammate)["items"][0]
    assert [item["route_scope"] for item in teammate_record["views"]] == [
        "project_context_assets"
    ]
    outsider = _central_principal("outsider", "owner:outsider")
    assert registry.catalog_reconcile(outsider)["items"] == []

    assert registry.get_visible_resource(
        project["canonical_resource_id"], owner
    ) is None
    selected = registry.get_visible_resource(
        project["canonical_resource_id"],
        owner,
        canonical_view_id=private["canonical_view_id"],
    )
    assert selected is not None
    assert selected["source"]["metadata"]["route_scope"] == "user_distillation"
    assert selected["visibility"] == "private"
