from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from helpers import (
    make_project as make_workspace_project,
    start_broker,
    stop_server,
    write_runtime_config,
)
from shared_context.central.artifact_registry import command_payload_hash
from shared_context.central.generated_assets import GeneratedRouteDecision
from shared_context.central.http_server import make_broker_server
from shared_context.contracts.artifact_access import (
    artifact_read_installation_proof_digest,
)
from shared_context.contracts.governance import AuthenticatedPrincipal
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    ProjectMaintainer,
    ProjectRecord,
    ResourceManifest,
    ResourceSource,
    WorkspaceRecord,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.storage import JsonStore
from shared_context.contracts.utils import sha256_text, to_plain
from shared_context.plugin.artifact_registry import artifact_route_view_id
from shared_context.plugin.generated_assets import proposal_payload_hash
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.plugin_llm import LocalExtractionHints
from shared_context.plugin.search_cache import CentralSearchResultCache
from shared_context.plugin.sidecar import LocalSidecar, context_pack_load_state
from test_user_handbook import user_proposal


DIGEST = "sha256:" + "a" * 64


def _project(
    broker,
    actor: Identity,
    *,
    project_id: str,
    workspace_id: str,
    members: list[str],
) -> None:
    created = broker.upsert_project(
        ProjectRecord(
            project_id=project_id,
            display_name=project_id,
            workspace_ids=[workspace_id],
            governance_state="private",
            maintainers=[ProjectMaintainer(user_id=actor.user_id)],
            member_user_ids=[actor.user_id],
            created_by=actor.user_id,
        ),
        actor,
    )
    assert created["status"] == "ok"
    updated = broker.set_project_members(
        project_id,
        [actor.user_id, *members],
        actor,
    )
    assert updated["status"] == "ok"


def _publish_artifact(
    governance,
    owner: AuthenticatedPrincipal,
    *,
    scope_ref: str,
    label: str,
) -> str:
    local_artifact_id = f"local-{label.casefold()}"
    scope = governance.scope_directory.get_governed_scope(scope_ref)
    assert scope is not None
    payload = {
        "operation": "publish_manifest",
        "local_artifact_id": local_artifact_id,
        "local_binding_id": f"binding-{label.casefold()}",
        "local_record_revision": 1,
        "full_content_digest": DIGEST,
        "bytes_hashed": 10,
        "file_size": 10,
        "canonical_resource_id": "",
        "base_canonical_record_revision": 0,
        "base_canonical_content_digest": "",
        "principal_user_id": owner.user_id,
        "principal_endpoint_id": owner.endpoint_id,
        "visibility": "project",
        "scope_ref": scope_ref,
        "canonical_key": f"workspace-scope-{label.casefold()}",
        "artifact_view_id": artifact_route_view_id(
            local_artifact_id,
            "project_context_assets",
            scope_ref,
        ),
        "artifact_view_revision": 1,
        "route_scope": "project_context_assets",
        "view_scope_ref": scope_ref,
        "manifest": {
            "schema_version": "artifact_manifest.v1",
            "resource_type": "context_asset",
            "title": f"{label}_SCOPE_TITLE",
            "description": f"shared-scope-token {label}",
            "route_scope": "project_context_assets",
            "content_index": {
                "summary": f"shared-scope-token {label}",
                "tags": ["shared-scope-token", label.casefold()],
                "intents": [],
                "examples": [],
            },
        },
        "read_operations": ["summary", "search", "full_text"],
        "read_principals": [owner.user_id],
        "read_scopes": [scope_ref],
        "acl_version": scope.acl_version,
        "scope_lifecycle_epoch": scope.lifecycle_epoch,
    }
    command_id = f"publish-{label.casefold()}"
    actor = governance.artifact_principal(owner)
    governance.artifact_registry.submit_command(
        command_id,
        command_payload_hash(payload),
        "publish_manifest",
        payload,
        actor,
    )
    receipt = governance.artifact_registry.process_submitted_command(
        command_id,
        actor,
    )
    assert receipt["terminal_status"] == "completed"
    directive = next(
        item
        for item in governance.artifact_registry.pending_read_grant_directives(
            actor
        )
        if item["canonical_view_id"] == receipt["canonical_view_id"]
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
    governance.artifact_registry.acknowledge_read_grant_directive(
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
    return str(receipt["canonical_view_id"])


def _publish_generic(
    broker,
    actor: Identity,
    *,
    project_id: str,
    workspace_id: str,
    label: str,
) -> None:
    result = broker.publish_resource(
        ResourceManifest(
            resource_id=f"generic-{label.casefold()}",
            resource_type="context_asset",
            title=f"GENERIC_{label}_SCOPE_TITLE",
            owner_user_id=actor.user_id,
            space="workspace",
            visibility="workspace",
            workspace_id=workspace_id,
            source=ResourceSource(
                source_type="remote_reference",
                repo_fingerprint=f"repo-{project_id}",
                relative_path=f"docs/{label.casefold()}.md",
                metadata={"workspace_display_name": workspace_id},
            ),
            content_strategy=ContentStrategy(mode="reference_only"),
            access=AccessPolicy(
                discover=[f"project:{project_id}"],
                read=[f"project:{project_id}"],
                publish_state="shared",
            ),
            content_index=ContentIndex(
                summary=f"shared-scope-token generic {label}",
                tags=["shared-scope-token", label.casefold()],
                intents=[],
                examples=[],
            ),
            status="shared",
        ),
        actor,
    )
    assert result["status"] == "ok"


def _publish_design_contribution(
    governance,
    owner: AuthenticatedPrincipal,
    *,
    scope_ref: str,
    label: str,
) -> str:
    scope = governance.scope_directory.get_governed_scope(scope_ref)
    assert scope is not None
    content = f"# {label}\n\n{label} design contribution body"
    proposal = {
        "proposal_id": f"design-{label.casefold()}",
        "route_scope": "design_thinking",
        "local_resource_id": f"local-design-{label.casefold()}",
        "local_revision": 1,
        "local_content_hash": sha256_text(content),
        "proposed_content_body": content,
        "resource_type": "design_evolution",
        "owner_user_id": owner.user_id,
        "origin_endpoint_id": owner.endpoint_id,
        "canonical_resource_id": "",
        "base_canonical_revision": 0,
        "base_canonical_content_hash": "",
        "governed_scope_ref": scope_ref,
        "expected_acl_version": scope.acl_version,
        "observed_scope_lifecycle_epoch": scope.lifecycle_epoch,
        "acl_partition": {
            "kind": "project",
            "scope_ref": scope_ref,
            "acl_version": scope.acl_version,
            "lifecycle_epoch": scope.lifecycle_epoch,
            "access_principals": sorted(scope.access_principals),
        },
        "route_payload": {
            "manifest": {
                "title": f"{label}_DESIGN_TITLE",
                "summary": f"{label} design summary",
                "governed_scope_ref": scope_ref,
            }
        },
        "source_fingerprints": [sha256_text(label)],
    }
    proposal["proposal_payload_hash"] = proposal_payload_hash(proposal)
    receipt = governance.generated_repository.commit_revision(
        owner,
        proposal,
        GeneratedRouteDecision(
            route_decision_code="new",
            content=content,
            manifest={
                "title": f"{label}_DESIGN_TITLE",
                "summary": f"{label} design summary",
            },
            search_projection={
                "subject": f"{label}_DESIGN_TITLE",
                "summary": f"{label} design summary",
            },
        ),
    )
    return str(receipt["canonical_resource_id"])


def _publish_shared_handbook_card(
    governance,
    owner: AuthenticatedPrincipal,
    *,
    label: str,
) -> str:
    governance.user_knowledge_strategy.route_permissions.set_enabled(
        owner,
        True,
    )
    proposal = user_proposal(
        governance.scope_directory,
        proposal_id=f"handbook-{label.casefold()}",
        owner=owner,
        local_id=f"local-handbook-{label.casefold()}",
        resource_type="user_lexicon_entry",
        title=f"{label}_HANDBOOK_TITLE",
        summary=f"{label} handbook summary",
        content=(
            f"# {label}_HANDBOOK_TITLE\n\n"
            f"{label} handbook exact read body"
        ),
        anchor=f"{label.casefold()} handbook anchor",
        work_domain="technology",
        problem_types=["communication_friction"],
        question_types=["interpret_expression"],
    )
    decision = governance.user_knowledge_strategy._decision(
        "new",
        proposal,
        None,
    )
    receipt = governance.generated_repository.commit_revision(
        owner,
        proposal,
        decision,
    )
    canonical_id = str(receipt["canonical_resource_id"])
    governance.user_knowledge_strategy.finalize_commit(
        proposal,
        receipt,
        owner,
    )
    return canonical_id


def _post(
    server,
    path: str,
    principal: AuthenticatedPrincipal,
    payload: dict,
) -> dict:
    return server.route_post(
        path,
        {
            **payload,
            "_authenticated_principal": to_plain(principal),
        },
    )


def _seed_two_projects(server) -> tuple[
    AuthenticatedPrincipal,
    AuthenticatedPrincipal,
    AuthenticatedPrincipal,
    str,
    str,
]:
    governance = server.governance_control_plane
    broker = governance.broker
    assert broker is not None
    owner = AuthenticatedPrincipal("gz1001", "owner-endpoint", "team-a")
    both = AuthenticatedPrincipal("gz1002", "both-endpoint", "team-a")
    only_a = AuthenticatedPrincipal("gz1003", "only-a-endpoint", "team-a")
    actor = Identity(
        owner.user_id,
        owner.endpoint_id,
        team_id=owner.team_id,
    )
    _project(
        broker,
        actor,
        project_id="project-a",
        workspace_id="workspace-a",
        members=[both.user_id, only_a.user_id],
    )
    _project(
        broker,
        actor,
        project_id="project-b",
        workspace_id="workspace-b",
        members=[both.user_id],
    )
    assert broker.set_project_access(
        "project-b",
        access_mode="restricted",
        allowed_user_ids=[both.user_id],
        actor=actor,
    )["status"] == "ok"
    scope_a = governance.scope_directory.resolve_workspace_project_scope(
        owner,
        "workspace-a",
    )
    scope_b = governance.scope_directory.resolve_workspace_project_scope(
        owner,
        "workspace-b",
    )
    _publish_generic(
        broker,
        actor,
        project_id="project-a",
        workspace_id="workspace-a",
        label="A_ALLOWED",
    )
    _publish_generic(
        broker,
        actor,
        project_id="project-b",
        workspace_id="workspace-b",
        label="B_SECRET",
    )
    _publish_artifact(
        governance,
        owner,
        scope_ref=scope_a.scope_ref,
        label="A_ALLOWED",
    )
    _publish_artifact(
        governance,
        owner,
        scope_ref=scope_b.scope_ref,
        label="B_SECRET",
    )
    return owner, both, only_a, scope_a.scope_ref, scope_b.scope_ref


def test_http_workspace_search_uses_one_exact_central_project_scope(
    tmp_path: Path,
) -> None:
    server = make_broker_server("127.0.0.1", 0, tmp_path / "team")
    try:
        _owner, both, _only_a, scope_a, _scope_b = _seed_two_projects(
            server
        )
        for requested_scope in ("workspace", "project"):
            result = _post(
                server,
                "/resources/search",
                both,
                {
                    "workspace": to_plain(
                        WorkspaceRecord(
                            workspace_id="workspace-a",
                            root_path="C:/forged/client/path",
                            display_name="Untrusted hint",
                        )
                    ),
                    "query": "shared-scope-token",
                    "scope": requested_scope,
                    "limit": 20,
                    "rerank": "off",
                },
            )
            artifact_items = [
                item
                for item in result["resources"]
                if dict(item.get("exact_selector", {})).get("plane")
                == "artifact"
            ]
            assert [item["title"] for item in artifact_items] == [
                "A_ALLOWED_SCOPE_TITLE"
            ]
            assert artifact_items[0]["exact_selector"]["scope_ref"] == (
                scope_a
            )
            assert {
                item["title"] for item in result["resources"]
            } == {
                "A_ALLOWED_SCOPE_TITLE",
                "GENERIC_A_ALLOWED_SCOPE_TITLE",
            }
        team_result = _post(
            server,
            "/resources/search",
            both,
            {
                "workspace": to_plain(
                    WorkspaceRecord(
                        workspace_id="workspace-a",
                        root_path="C:/still-untrusted",
                        display_name="Workspace A",
                    )
                ),
                "query": "shared-scope-token",
                "scope": "team",
                "limit": 20,
                "rerank": "off",
            },
        )
        assert {item["title"] for item in team_result["resources"]} == {
            "A_ALLOWED_SCOPE_TITLE",
            "B_SECRET_SCOPE_TITLE",
            "GENERIC_A_ALLOWED_SCOPE_TITLE",
            "GENERIC_B_SECRET_SCOPE_TITLE",
        }

        unmapped = _post(
            server,
            "/resources/search",
            both,
            {
                "workspace": to_plain(
                    WorkspaceRecord(
                        workspace_id="forged-workspace",
                        root_path="D:/also-forged",
                        display_name="Forged",
                    )
                ),
                "query": "shared-scope-token",
                "scope": "workspace",
                "limit": 20,
                "rerank": "off",
            },
        )
        assert not unmapped["resources"]
    finally:
        server.server_close()


def test_http_user_inspect_aggregates_only_acl_visible_artifact_contributions(
    tmp_path: Path,
) -> None:
    server = make_broker_server("127.0.0.1", 0, tmp_path / "team")
    try:
        owner, _both, only_a, scope_a, _scope_b = _seed_two_projects(
            server
        )
        generic_inspect = _post(
            server,
            "/users/inspect",
            only_a,
            {"target_user_id": owner.user_id, "limit": 20},
        )
        assert [
            item["title"] for item in generic_inspect["resources"]
        ] == ["GENERIC_A_ALLOWED_SCOPE_TITLE"]
        generic_selected = generic_inspect["resources"][0]
        exact_generic = _post(
            server,
            "/resources/get",
            only_a,
            {
                "resource_id": generic_selected["resource_id"],
                "exact_selector": generic_selected["exact_selector"],
            },
        )
        assert exact_generic["status"] == "ok"

        # A canonical Artifact may have multiple active source owners.  User
        # contribution inspection must use binding ownership, not only the
        # first canonical owner recorded when the Artifact was created.
        registry = server.governance_control_plane.artifact_registry
        with registry._transaction() as db:
            bindings = db.execute(
                "SELECT * FROM canonical_artifact_bindings "
                "ORDER BY source_binding_id"
            ).fetchall()
            for ordinal, binding in enumerate(bindings, start=1):
                db.execute(
                    """INSERT INTO canonical_artifact_bindings(
                           source_binding_id, canonical_resource_id,
                           owner_user_id, owner_endpoint_id,
                           local_artifact_id, local_binding_id,
                           local_record_revision, binding_key,
                           full_content_digest, binding_revision,
                           binding_status, endpoint_status,
                           created_at, updated_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,1,'active','online',?,?)""",
                    (
                        f"mirror-binding-{ordinal}",
                        str(binding["canonical_resource_id"]),
                        "gz1010",
                        "mirror-endpoint",
                        f"mirror-artifact-{ordinal}",
                        f"mirror-local-binding-{ordinal}",
                        int(binding["local_record_revision"]),
                        f"mirror-key-{ordinal}",
                        str(binding["full_content_digest"]),
                        str(binding["created_at"]),
                        str(binding["updated_at"]),
                    ),
                )
        result = _post(
            server,
            "/users/inspect",
            only_a,
            {
                "target_user_id": "gz1010",
                "limit": 20,
            },
        )
        assert result["status"] == "ok"
        assert result["partial_reasons"] == []
        assert [item["title"] for item in result["artifact_resources"]] == [
            "A_ALLOWED_SCOPE_TITLE"
        ]
        exact = result["artifact_resources"][0]["exact_selector"]
        assert exact["plane"] == "artifact"
        assert exact["scope_ref"] == scope_a
        assert result["counts"]["visible_artifact_resources"] == 1
        assert result["counts"]["visible_resources_total"] == 1
        assert result["counts"]["visible_artifact_projects"] == 1
        assert result["counts"]["visible_projects"] == 1
        contribution = result["artifact_project_contributions"][0]
        assert contribution["project_id"] == "project-a"
        assert contribution["relations"] == ["artifact_contributor"]
        assert contribution["visible_artifact_resource_count"] == 1
        serialized = json.dumps(result, ensure_ascii=False)
        assert "B_SECRET_SCOPE_TITLE" not in serialized
        assert "not_visible_artifact" not in serialized
        assert "full_text" not in result["artifact_resources"][0]
    finally:
        server.server_close()


def test_http_user_inspect_returns_design_and_handbook_planes_with_exact_acl_reads(
    tmp_path: Path,
) -> None:
    server = make_broker_server("127.0.0.1", 0, tmp_path / "team")
    try:
        governance = server.governance_control_plane
        broker = governance.broker
        assert broker is not None
        owner = AuthenticatedPrincipal(
            "gz1101", "inspect-owner", "team-a"
        )
        viewer_a = AuthenticatedPrincipal(
            "gz1102", "inspect-viewer-a", "team-a"
        )
        viewer_b = AuthenticatedPrincipal(
            "gz1103", "inspect-viewer-b", "team-a"
        )
        actor = Identity(
            owner.user_id,
            owner.endpoint_id,
            team_id=owner.team_id,
        )
        _project(
            broker,
            actor,
            project_id="inspect-project-a",
            workspace_id="inspect-workspace-a",
            members=[viewer_a.user_id],
        )
        _project(
            broker,
            actor,
            project_id="inspect-project-b",
            workspace_id="inspect-workspace-b",
            members=[viewer_b.user_id],
        )
        assert broker.set_project_access(
            "inspect-project-a",
            access_mode="restricted",
            allowed_user_ids=[viewer_a.user_id],
            actor=actor,
        )["status"] == "ok"
        assert broker.set_project_access(
            "inspect-project-b",
            access_mode="restricted",
            allowed_user_ids=[viewer_b.user_id],
            actor=actor,
        )["status"] == "ok"
        scope_a = governance.scope_directory.resolve_workspace_project_scope(
            owner,
            "inspect-workspace-a",
        )
        scope_b = governance.scope_directory.resolve_workspace_project_scope(
            owner,
            "inspect-workspace-b",
        )
        design_a = _publish_design_contribution(
            governance,
            owner,
            scope_ref=scope_a.scope_ref,
            label="VISIBLE_A",
        )
        _publish_design_contribution(
            governance,
            owner,
            scope_ref=scope_b.scope_ref,
            label="SECRET_B",
        )
        handbook_a = _publish_shared_handbook_card(
            governance,
            owner,
            label="VISIBLE_A",
        )
        _publish_shared_handbook_card(
            governance,
            owner,
            label="SECRET_B",
        )
        maintenance = governance.process_once(limit_per_route=20)
        assert maintenance["user_handbook_index"]["status"] in {
            "current",
            "rebuilt",
        }

        result = _post(
            server,
            "/users/inspect",
            viewer_a,
            {"target_user_id": owner.user_id, "limit": 20},
        )
        assert result["status"] == "ok"
        assert result["planes"]["generic"]["count"] == 0
        assert result["planes"]["artifact"]["count"] == 0
        assert [
            item["title"] for item in result["design_resources"]
        ] == ["VISIBLE_A_DESIGN_TITLE"]
        assert sorted(
            item["title"] for item in result["handbook_cards"]
        ) == ["SECRET_B_HANDBOOK_TITLE", "VISIBLE_A_HANDBOOK_TITLE"]
        assert result["counts"]["visible_design_resources"] == 1
        assert result["counts"]["visible_handbook_cards"] == 2
        assert result["counts"]["visible_projects"] == 1
        for plane_name in ("generic", "artifact", "design", "handbook"):
            plane = result["planes"][plane_name]
            assert "candidate_scan_budget" in plane
            assert "candidate_scanned" in plane
            assert "truncated" in plane
            assert "catalog_version" in plane
        serialized = json.dumps(result, ensure_ascii=False)
        assert "SECRET_B_DESIGN_TITLE" not in serialized
        assert "SECRET_B_HANDBOOK_TITLE" in serialized

        selected_design = result["design_resources"][0]
        assert selected_design["resource_id"] == design_a
        exact_design = _post(
            server,
            "/resources/get",
            viewer_a,
            {
                "resource_id": design_a,
                "exact_selector": selected_design["exact_selector"],
            },
        )
        assert exact_design["status"] == "ok"

        selected_handbook = next(
            item
            for item in result["handbook_cards"]
            if item["resource_id"] == handbook_a
        )
        assert selected_handbook["resource_id"] == handbook_a
        assert "exact_selector" not in selected_handbook
        handbook_selector = selected_handbook["handbook_read_selector"]
        exact_handbook = _post(
            server,
            "/user-handbook/read-exact",
            viewer_a,
            {
                "canonical_resource_id": handbook_selector[
                    "canonical_resource_id"
                ],
                "exact_revision": handbook_selector["exact_revision"],
                "expected_content_hash": handbook_selector[
                    "expected_content_hash"
                ],
                "scope_ref": handbook_selector["scope_ref"],
                "grant_id": handbook_selector["grant_id"],
                "operation": "summary",
            },
        )
        assert exact_handbook["status"] == "readable_now"
        assert exact_handbook["canonical_resource_id"] == handbook_a

        b_result = _post(
            server,
            "/users/inspect",
            viewer_b,
            {"target_user_id": owner.user_id, "limit": 20},
        )
        b_serialized = json.dumps(b_result, ensure_ascii=False)
        assert "VISIBLE_A_DESIGN_TITLE" not in b_serialized
        assert "VISIBLE_A_HANDBOOK_TITLE" in b_serialized
        assert "SECRET_B_DESIGN_TITLE" in b_serialized
        assert "SECRET_B_HANDBOOK_TITLE" in b_serialized
    finally:
        server.server_close()


def test_http_user_inspect_keeps_healthy_planes_when_one_plane_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    server = make_broker_server("127.0.0.1", 0, tmp_path / "team")
    try:
        governance = server.governance_control_plane
        broker = governance.broker
        assert broker is not None
        requester = AuthenticatedPrincipal(
            "gz1401", "inspect-requester", "team-a"
        )
        monkeypatch.setattr(
            broker,
            "inspect_user_context",
            lambda *_args, **_kwargs: {
                "status": "ok",
                "reason": "",
                "retryable": False,
                "target_user": {"user_id": "gz1402", "exists": True},
                "projects": [],
                "resources": [
                    {
                        "resource_id": "healthy-generic",
                        "title": "Healthy Generic",
                    }
                ],
                "capabilities": [],
                "counts": {},
                "candidate_scan_budget": 256,
                "candidate_scanned": 1,
                "truncated": False,
                "catalog_version": "generic-inspect",
                "index_kind": "central_user_inspect.v5",
            },
        )
        monkeypatch.setattr(
            governance.artifact_registry,
            "inspect_user_contributions",
            lambda *_args, **_kwargs: {
                "status": "not_found",
                "reason": "",
                "retryable": False,
                "resources": [],
                "candidate_scan_budget": 256,
                "candidate_scanned": 0,
                "truncated": False,
                "catalog_version": "artifact-inspect",
                "index_kind": "sqlite_sparse_token_postings.v1",
            },
        )

        def design_failure(*_args, **_kwargs):
            raise RuntimeError("design inspect unavailable")

        monkeypatch.setattr(
            governance.generated_repository,
            "inspect_user_contributions",
            design_failure,
        )
        monkeypatch.setattr(
            governance.user_handbook,
            "search",
            lambda *_args, **_kwargs: {
                "status": "unknown",
                "reason": "insufficient_owner_specific_evidence",
                "retryable": False,
                "results": [],
                "candidate_scan_budget": 256,
                "candidate_scanned": 0,
                "truncated": False,
                "catalog_version": "handbook-inspect",
                "index_kind": "user_collaboration_handbook_index.v11",
            },
        )

        result = _post(
            server,
            "/users/inspect",
            requester,
            {"target_user_id": "gz1402", "limit": 20},
        )

        assert result["status"] == "partial"
        assert result["reason"] == "user_inspect_planes_partial"
        assert result["retryable"] is True
        assert result["partial_reasons"] == [
            "design:design_inspect_unavailable:RuntimeError"
        ]
        assert [item["resource_id"] for item in result["resources"]] == [
            "healthy-generic"
        ]
        assert result["planes"]["generic"]["status"] == "ok"
        assert result["planes"]["artifact"]["status"] == "not_found"
        assert result["planes"]["handbook"]["status"] == "unknown"
        assert result["planes"]["design"] == {
            "status": "index_unavailable",
            "reason": "design_inspect_unavailable:RuntimeError",
            "retryable": True,
            "count": 0,
            "resources": [],
            "candidate_scan_budget": 256,
            "candidate_scanned": 0,
            "truncated": False,
            "catalog_version": "",
            "index_kind": "generated_route_search.v9",
            "does_not_return_raw_text": True,
        }
    finally:
        server.server_close()


def test_generic_user_inspect_applies_acl_partition_before_candidate_budget(
    tmp_path: Path,
) -> None:
    server = make_broker_server("127.0.0.1", 0, tmp_path / "team")
    try:
        broker = server.governance_control_plane.broker
        assert broker is not None
        target_user_id = "gz1201"
        viewer = AuthenticatedPrincipal(
            "gz1202", "bounded-viewer", "team-a"
        )
        for index in range(240):
            hidden = ResourceManifest(
                resource_id=f"hidden-{index:03d}",
                resource_type="context_asset",
                title=f"NEVER_VISIBLE_SECRET_{index:03d}",
                owner_user_id=target_user_id,
                space="personal",
                visibility="private",
                source=ResourceSource(source_type="remote_reference"),
                content_strategy=ContentStrategy(mode="reference_only"),
                access=AccessPolicy(
                    discover=["user:gz1999"],
                    read=["user:gz1999"],
                    publish_state="private",
                ),
                content_index=ContentIndex(
                    summary="hidden candidate",
                ),
                updated_at=f"2026-07-15T12:{index // 60:02d}:{index % 60:02d}+08:00",
            )
            broker.store.write_json(
                broker.paths.team_resources / f"{hidden.resource_id}.json",
                hidden,
            )
        visible = ResourceManifest(
            resource_id="visible-after-hidden-budget",
            resource_type="context_asset",
            title="VISIBLE_AFTER_HIDDEN_BUDGET",
            owner_user_id=target_user_id,
            space="personal",
            visibility="private",
            source=ResourceSource(source_type="remote_reference"),
            content_strategy=ContentStrategy(mode="reference_only"),
            access=AccessPolicy(
                discover=[f"user:{viewer.user_id}"],
                read=[f"user:{viewer.user_id}"],
                publish_state="shared",
            ),
            content_index=ContentIndex(summary="visible bounded candidate"),
            updated_at="2026-07-14T00:00:00+08:00",
        )
        broker.store.write_json(
            broker.paths.team_resources / f"{visible.resource_id}.json",
            visible,
        )
        broker.registry.rebuild_indexes(rebuild_overview=False)

        result = _post(
            server,
            "/users/inspect",
            viewer,
            {"target_user_id": target_user_id, "limit": 20},
        )
        assert [
            item["resource_id"]
            for item in result["planes"]["generic"]["resources"]
        ] == [visible.resource_id]
        assert result["planes"]["generic"]["candidate_scanned"] == 1
        assert result["planes"]["generic"]["truncated"] is False
        serialized = json.dumps(result, ensure_ascii=False)
        assert "NEVER_VISIBLE_SECRET" not in serialized
    finally:
        server.server_close()


def test_generic_user_inspect_catalog_version_changes_with_project_facts(
    tmp_path: Path,
) -> None:
    server = make_broker_server("127.0.0.1", 0, tmp_path / "team")
    try:
        broker = server.governance_control_plane.broker
        assert broker is not None
        owner = AuthenticatedPrincipal(
            "gz1301", "project-version-owner", "team-a"
        )
        actor = Identity(
            owner.user_id,
            owner.endpoint_id,
            team_id=owner.team_id,
        )
        first_project = ProjectRecord(
            project_id="versioned-project",
            display_name="Version One",
            workspace_ids=["versioned-workspace"],
            governance_state="public",
            created_by=owner.user_id,
            maintainers=[ProjectMaintainer(user_id=owner.user_id)],
            member_user_ids=[owner.user_id],
        )
        assert broker.upsert_project(first_project, actor)["status"] == "ok"
        first = _post(
            server,
            "/users/inspect",
            owner,
            {"target_user_id": owner.user_id, "limit": 20},
        )
        first_version = first["planes"]["generic"]["catalog_version"]

        second_project = ProjectRecord(
            project_id="versioned-project",
            display_name="Version Two",
            workspace_ids=["versioned-workspace"],
            governance_state="public",
            created_by=owner.user_id,
            maintainers=[ProjectMaintainer(user_id=owner.user_id)],
            member_user_ids=[owner.user_id],
        )
        assert broker.upsert_project(second_project, actor)["status"] == "ok"
        second = _post(
            server,
            "/users/inspect",
            owner,
            {"target_user_id": owner.user_id, "limit": 20},
        )
        assert second["planes"]["generic"]["catalog_version"] != (
            first_version
        )
        assert second["projects"][0]["display_name"] == "Version Two"
    finally:
        server.server_close()


def test_scope_revocation_changes_meta_and_invalidates_candidate_cache(
    tmp_path: Path,
) -> None:
    server = make_broker_server("127.0.0.1", 0, tmp_path / "team")
    try:
        owner, both, only_a, _scope_a, _scope_b = _seed_two_projects(
            server
        )
        workspace = WorkspaceRecord(
            workspace_id="workspace-a",
            root_path="D:/untrusted-client-path",
            display_name="Workspace A",
        )
        meta_before = _post(
            server,
            "/resources/search-meta",
            only_a,
            {"workspace": to_plain(workspace)},
        )
        found = _post(
            server,
            "/resources/search",
            only_a,
            {
                "workspace": to_plain(workspace),
                "query": "shared-scope-token",
                "scope": "workspace",
                "limit": 20,
                "rerank": "off",
            },
        )
        assert found["resources"]
        store = JsonStore(
            ContextPaths(tmp_path / "member-cache", tmp_path / "team")
        )
        cache = CentralSearchResultCache(store)
        identity = Identity(
            only_a.user_id,
            only_a.endpoint_id,
            team_id=only_a.team_id,
        )
        cache_key = cache.key(
            identity,
            workspace,
            "shared-scope-token",
            "workspace",
            20,
            "off",
        )
        cache.write(cache_key, found)

        governance = server.governance_control_plane
        assert governance.broker is not None
        removed = governance.broker.set_project_access(
            "project-a",
            access_mode="restricted",
            allowed_user_ids=[both.user_id],
            actor=Identity(
                owner.user_id,
                owner.endpoint_id,
                team_id=owner.team_id,
            ),
        )
        assert removed["status"] == "ok"
        meta_after = _post(
            server,
            "/resources/search-meta",
            only_a,
            {"workspace": to_plain(workspace)},
        )

        assert meta_after["permission_version"] != (
            meta_before["permission_version"]
        )
        cached, cache_status = cache.read(
            cache_key,
            str(meta_after["catalog_version"]),
            str(meta_after["permission_version"]),
        )
        assert cached is None
        assert cache_status == {
            "status": "stale",
            "reason": "version_changed",
        }
        denied = _post(
            server,
            "/resources/search",
            only_a,
            {
                "workspace": to_plain(workspace),
                "query": "shared-scope-token",
                "scope": "workspace",
                "limit": 20,
                "rerank": "off",
            },
        )
        assert not denied["resources"]
    finally:
        server.server_close()


def test_load_current_project_rules_runs_route1_sync_search_and_pack(
    tmp_path: Path,
) -> None:
    team = tmp_path / "central-team"
    home = tmp_path / "owner-home"
    project = make_workspace_project(tmp_path, "business-project")
    broker = start_broker(team)
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    owner_http = make_sidecar_server(
        "127.0.0.1",
        0,
        home,
        team,
        token="owner-endpoint-token",
    )
    owner_thread = threading.Thread(
        target=owner_http.serve_forever,
        daemon=True,
    )
    owner_thread.start()
    write_runtime_config(
        home,
        broker_url,
        owner_url=f"http://127.0.0.1:{owner_http.server_port}",
        owner_token="owner-endpoint-token",
    )
    sidecar = LocalSidecar(home, team)
    try:
        setup = sidecar.setup_workspace(
            str(project),
            user_id="gz1270",
            team_id="team-a",
            confirmed_by_user=True,
        )
        assert setup["status"] == "ready"
        sidecar.drain_context_event_outbox_once(
        )

        result = sidecar.route_shared_context_command(
            "@shared-context 加载当前项目规则",
            str(project),
            limit=10,
        )

        assert result["status"] == "partial"
        assert result["reason"] == "generated_convergence_unknown"
        assert result["central_convergence_status"] == (
            "generated_convergence_unknown"
        )
        assert result["capability_mode"] == "team_degraded"
        assert result["retry_required"] is True
        assert result["trigger_intent"] == "load_project_context"
        assert result["event_name"] == "index_workspace"
        assert result["index"]["routes_executed"] == 1
        assert result["governance_sync"]["status"] == "ok"
        assert result["resources"]
        assert len(result["resources"]) == 2
        assert all(
            str(item.get("resource_id", "")).startswith("aview_")
            and item.get("candidate_identity")
            == "exact_local_artifact_with_canonical_governance"
            and str(
                dict(item.get("canonical_governance", {})).get(
                    "canonical_view_id", ""
                )
            ).startswith("cview_")
            and "central_read_fallback" not in item
            for item in result["resources"]
        )
        assert result["load_status"] == "local_read_required"
        assert result["remote_content_loaded_count"] == 0
        assert result["local_file_read_required_count"] == 2
        assert result["local_read_required"] is True
        assert not result["context_pack"]["loaded_resources"]
        assert len(result["context_pack"]["local_file_references"]) == 2
        assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in (
            result["context_pack"]["pack"]
        )
    finally:
        owner_http.shutdown()
        owner_http.server_close()
        stop_server(broker)


def test_same_endpoint_artifact_in_another_workspace_uses_native_absolute_path(
    tmp_path: Path,
) -> None:
    team = tmp_path / "central-team"
    home = tmp_path / "owner-home"
    source_project = make_workspace_project(tmp_path, "source-project")
    consumer_project = tmp_path / "consumer-project"
    consumer_project.mkdir()
    source_file = source_project / "AGENTS.md"
    source_file.write_text(
        "# Source rules\n\nSAME_ENDPOINT_NATIVE_FILE_NEEDLE",
        encoding="utf-8",
    )
    broker = start_broker(team)
    owner_http = make_sidecar_server(
        "127.0.0.1",
        0,
        home,
        team,
        token="owner-endpoint-token",
    )
    owner_thread = threading.Thread(
        target=owner_http.serve_forever,
        daemon=True,
    )
    owner_thread.start()
    write_runtime_config(
        home,
        f"http://127.0.0.1:{broker.server_port}",
        owner_url=f"http://127.0.0.1:{owner_http.server_port}",
        owner_token="owner-endpoint-token",
    )
    sidecar = LocalSidecar(home, team)
    try:
        setup = sidecar.setup_workspace(
            str(source_project),
            user_id="gz1270",
            team_id="team-a",
            confirmed_by_user=True,
        )
        assert setup["status"] == "ready"
        sidecar.drain_context_event_outbox_once(
        )
        identity = sidecar.state.require_identity()
        for _ in range(40):
            broker.governance_control_plane.process_fast_once(limit=100)
            synced = sidecar.governance_sync.sync_once(identity)
            records = sidecar.local_artifact_registry.list_records()["items"]
            if records and all(
                item["canonical_binding"]["status"] == "bound"
                for item in records
            ):
                break
            time.sleep(0.05)
        assert synced["status"] == "ok"

        recommended = sidecar.recommend_context_resources(
            query="SAME_ENDPOINT_NATIVE_FILE_NEEDLE",
            workspace_path=str(consumer_project),
            scope="all",
            limit=10,
        )
        candidate = next(
            item
            for item in recommended["resources"]
            if item.get("source_display") == "AGENTS.md"
        )
        assert candidate["resource_id"].startswith("aview_")
        assert "central_read_fallback" not in candidate

        inspected = sidecar.inspect_context_resource(
            candidate["resource_id"],
            workspace_path=str(consumer_project),
        )
        guidance = inspected["usage_guidance"]
        assert guidance["read_path"] == "local_agent_file_tools_preferred"
        assert guidance["local_absolute_path"] == str(source_file.resolve())
        assert guidance["requires_agent_workspace_access"] is True

        read = sidecar.read_context_resource(
            candidate["resource_id"],
            operation="full_text",
            workspace_path=str(consumer_project),
        )
        assert read["status"] == "use_local_file_tools"
        assert read["local_absolute_path"] == str(source_file.resolve())
        assert read["requires_agent_workspace_access"] is True
        assert read["content"] == ""

        packed = sidecar.get_context_pack(
            [candidate["resource_id"]],
            task="Use native Agent file tools",
            workspace_path=str(consumer_project),
        )
        assert not packed["loaded_resources"]
        assert not packed["skipped_resources"]
        assert packed["local_file_references"][0][
            "local_absolute_path"
        ] == str(source_file.resolve())
        assert packed["local_file_references"][0][
            "requires_agent_workspace_access"
        ] is True
    finally:
        owner_http.shutdown()
        owner_http.server_close()
        stop_server(broker)


def test_route1_three_real_questions_hit_exact_cviews_and_load_boundaries(
    tmp_path: Path,
    monkeypatch,
) -> None:
    profiles = {
        "AGENTS.md": LocalExtractionHints(
            summary="当前项目开发必须先运行测试并使用中文回复。",
            tags=["项目规则", "开发约束"],
            intents=["当前项目开发要遵守什么规则"],
            examples=["开始修改代码前先检查项目规则"],
            project_context_role="project_rule",
            project_binding_evidence=["root AGENTS.md"],
        ),
        ".agents/deploy-workflow.md": LocalExtractionHints(
            summary="先构建，再运行 scripts/deploy.ps1 部署当前项目。",
            tags=["运行", "部署", "项目工作流"],
            intents=["如何运行或部署这个项目"],
            examples=["部署测试环境"],
            project_context_role="project_workflow",
            project_binding_evidence=["workspace deploy workflow"],
        ),
        ".cursor/skills/release-check/SKILL.md": LocalExtractionHints(
            summary="可复用 release-check Agent skill 检查发布质量。",
            tags=["Agent skill", "release-check", "可复用工作流"],
            intents=["有什么可复用的 Agent skill workflow"],
            examples=["发布前执行 release-check"],
            project_context_role="project_skill",
            project_binding_evidence=["workspace skill"],
        ),
    }

    def hints(**kwargs):
        return profiles[str(kwargs["source_display"])]

    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        hints,
    )
    team = tmp_path / "central-team"
    home = tmp_path / "owner-home"
    project = tmp_path / "business-project"
    (project / ".git").mkdir(parents=True)
    (project / "AGENTS.md").write_text(
        "# 项目规则\n\nRULE_SOUL_BODY：修改前先运行测试。",
        encoding="utf-8",
    )
    (project / ".agents").mkdir()
    (project / ".agents" / "deploy-workflow.md").write_text(
        "# 部署工作流\n\nDEPLOY_SOUL_BODY：运行 scripts/deploy.ps1。",
        encoding="utf-8",
    )
    skill = project / ".cursor" / "skills" / "release-check"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "# Release Check\n\nSKILL_SOUL_BODY：发布前检查质量门。",
        encoding="utf-8",
    )
    broker = start_broker(team)
    owner_http = make_sidecar_server(
        "127.0.0.1",
        0,
        home,
        team,
        token="owner-endpoint-token",
    )
    owner_thread = threading.Thread(
        target=owner_http.serve_forever,
        daemon=True,
    )
    owner_thread.start()
    write_runtime_config(
        home,
        f"http://127.0.0.1:{broker.server_port}",
        owner_url=f"http://127.0.0.1:{owner_http.server_port}",
        owner_token="owner-endpoint-token",
    )
    sidecar = LocalSidecar(home, team)
    try:
        setup = sidecar.setup_workspace(
            str(project),
            user_id="gz1270",
            team_id="team-a",
        )
        assert setup["status"] == "ready"
        sidecar.drain_context_event_outbox_once(
        )
        identity = sidecar.state.require_identity()
        workspace = sidecar.state.find_workspace(
            workspace_path=project,
            exact=True,
        )
        assert workspace is not None
        for _ in range(30):
            synced = sidecar.governance_sync.sync_once(identity)
            records = sidecar.local_artifact_registry.list_records()["items"]
            if records and all(
                item["canonical_binding"]["status"] == "bound"
                for item in records
            ):
                break
            time.sleep(0.1)
        assert synced["status"] == "ok"

        questions = {
            "当前项目开发要遵守什么规则？": "AGENTS.md",
            "如何运行或部署这个项目？": ".agents/deploy-workflow.md",
            "当前项目有什么可复用的 Agent skill 或 workflow？": (
                ".cursor/skills/release-check/SKILL.md"
            ),
        }
        remote_markers = {
            "AGENTS.md": "RULE_SOUL_BODY",
            ".agents/deploy-workflow.md": "DEPLOY_SOUL_BODY",
            ".cursor/skills/release-check/SKILL.md": "SKILL_SOUL_BODY",
        }
        for question, expected_path in questions.items():
            central = sidecar.team.search_resources(
                identity,
                workspace,
                query=question,
                scope="workspace",
                limit=10,
                rerank="off",
            )
            central_hit = next(
                item
                for item in central["resources"]
                if dict(item.get("source", {})).get("path_display")
                == expected_path
            )
            assert central_hit["resource_id"].startswith("cview_")
            assert central_hit["exact_selector"]["plane"] == "artifact"
            assert central_hit["exact_selector"]["resource_id"] == (
                central_hit["resource_id"]
            )

            fused = sidecar.recommend_context_resources(
                query=question,
                scope="workspace",
                workspace_path=str(project),
                limit=10,
            )
            local_hit = next(
                item
                for item in fused["resources"]
                if dict(item.get("canonical_governance", {})).get(
                    "canonical_view_id"
                )
                == central_hit["resource_id"]
            )
            assert local_hit["resource_id"].startswith("aview_")
            assert local_hit["candidate_identity"] == (
                "exact_local_artifact_with_canonical_governance"
            )
            local_pack = sidecar.get_context_pack(
                [local_hit["resource_id"]],
                task=question,
                workspace_path=str(project),
            )
            local_state = context_pack_load_state(local_pack)
            assert local_state["load_status"] == "local_read_required"
            assert local_state["local_read_required"] is True
            assert local_state["remote_content_loaded"] is False
            assert len(local_pack["local_file_references"]) == 1

            canonical_pack = sidecar.get_context_pack(
                [central_hit["resource_id"]],
                task=question,
                workspace_path=str(project),
                exact_selectors=[central_hit["exact_selector"]],
            )
            canonical_state = context_pack_load_state(canonical_pack)
            assert canonical_state["load_status"] == "local_read_required"
            assert canonical_state["remote_content_loaded"] is False
            assert canonical_state["local_read_required"] is True
            assert canonical_pack["local_file_references"][0]["hash_status"] == "match"
            assert remote_markers[expected_path] not in canonical_pack["pack"]
    finally:
        owner_http.shutdown()
        owner_http.server_close()
        stop_server(broker)
