from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from shared_context.contracts.artifact_access import (
    artifact_read_grant_directive_digest,
    artifact_read_grant_id,
    artifact_read_installation_proof_digest,
)
from shared_context.central.artifact_registry import (
    AuthenticatedArtifactPrincipal,
    CentralArtifactConflict,
    CentralArtifactPermissionDenied,
    CentralArtifactRegistry,
    command_payload_hash,
)
import shared_context.central.artifact_registry as artifact_registry_module
from shared_context.central.control_plane import CentralGovernanceControlPlane
from shared_context.contracts.governance import (
    AuthenticatedPrincipal as TransportPrincipal,
    GovernedScopeRecord,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.plugin.artifact_registry import (
    ArtifactObservation,
    ArtifactPrincipal,
    ArtifactRouteClaim,
    ArtifactRouteView,
    LocalArtifactRegistry,
    artifact_route_view_id,
    stable_full_file_version,
)


DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64


def prepared_installation_proof(
    created: dict,
    actor: AuthenticatedArtifactPrincipal,
    scope_ref: str,
    operations: list[str],
    *,
    grant_revision: int = 1,
    artifact_view_revision: int = 1,
) -> dict:
    canonical_view_id = created["canonical_view_id"]
    canonical_view_revision = created["accepted_canonical_view_revision"]
    route_scope = created["route_scope"]
    governed_scope_ref = created["view_scope_ref"]
    artifact_view_id = artifact_route_view_id(
        created["local_artifact_id"],
        route_scope,
        governed_scope_ref,
    )
    grant_id = artifact_read_grant_id(
        actor.user_id,
        created["canonical_resource_id"],
        canonical_view_id,
        scope_ref,
    )
    directive_digest = artifact_read_grant_directive_digest(
        grant_id=grant_id,
        grant_revision=grant_revision,
        canonical_resource_id=created["canonical_resource_id"],
        canonical_view_id=canonical_view_id,
        canonical_view_revision=canonical_view_revision,
        artifact_view_id=artifact_view_id,
        expected_artifact_view_revision=artifact_view_revision,
        route_scope=route_scope,
        governed_scope_ref=governed_scope_ref,
        source_binding_id=created["source_binding_id"],
        owner_endpoint_id=actor.endpoint_id,
        scope_ref=scope_ref,
        acl_version=1,
        scope_lifecycle_epoch=1,
        operations=operations,
        expected_source_binding_revision=created["binding_revision"],
        expected_local_record_revision=created[
            "accepted_local_record_revision"
        ],
        expected_full_content_digest=created[
            "accepted_full_content_digest"
        ],
    )
    proof = {
        "grant_id": grant_id,
        "grant_revision": grant_revision,
        "canonical_resource_id": created["canonical_resource_id"],
        "canonical_view_id": canonical_view_id,
        "canonical_view_revision": canonical_view_revision,
        "artifact_view_id": artifact_view_id,
        "artifact_view_revision": artifact_view_revision,
        "route_scope": route_scope,
        "governed_scope_ref": governed_scope_ref,
        "source_binding_id": created["source_binding_id"],
        "source_binding_revision": created["binding_revision"],
        "local_artifact_id": created["local_artifact_id"],
        "local_binding_id": created["local_binding_id"],
        "local_record_revision": created["accepted_local_record_revision"],
        "full_content_digest": created["accepted_full_content_digest"],
        "scope_ref": scope_ref,
        "acl_version": 1,
        "scope_lifecycle_epoch": 1,
        "operations": sorted(operations),
        "directive_digest": directive_digest,
        "installation_state": "prepared",
    }
    proof["installation_proof_digest"] = (
        artifact_read_installation_proof_digest(proof)
    )
    return proof


def principal(
    user: str = "gz1270",
    endpoint: str = "endpoint-a",
    *,
    scopes: tuple[str, ...] = ("workspace:w",),
    maintain: tuple[str, ...] = (),
) -> AuthenticatedArtifactPrincipal:
    actual_scopes = frozenset({*scopes, f"owner:{user}"})
    return AuthenticatedArtifactPrincipal(
        user,
        endpoint,
        actual_scopes,
        frozenset(maintain),
        False,
        {scope: 1 for scope in actual_scopes},
        {scope: 1 for scope in actual_scopes},
    )


def admin_principal() -> AuthenticatedArtifactPrincipal:
    return AuthenticatedArtifactPrincipal(
        "admin",
        "admin-endpoint",
        is_admin=True,
    )


def publish_payload(
    *,
    user: str = "gz1270",
    endpoint: str = "endpoint-a",
    local_id: str = "lart-a",
    local_binding_id: str = "bind-a",
    local_record_revision: int = 1,
    key: str = "artifact-a",
    digest: str = DIGEST_A,
    visibility: str = "project",
    scope: str = "workspace:w",
    canonical_id: str = "",
    base_revision: int = 0,
    base_digest: str = "",
    title: str = "A",
    route_scope: str = "project_context_assets",
    view_scope_ref: str = "",
    artifact_view_revision: int = 1,
    read_operations: tuple[str, ...] = ("summary", "full_text"),
) -> dict:
    exact_view_scope = view_scope_ref or (
        scope if visibility == "project" else f"owner:{user}"
    )
    artifact_view_id = artifact_route_view_id(
        local_id,
        route_scope,
        exact_view_scope,
    )
    return {
        "operation": "publish_manifest",
        "local_artifact_id": local_id,
        "local_binding_id": local_binding_id,
        "local_record_revision": local_record_revision,
        "full_content_digest": digest,
        "bytes_hashed": 10,
        "file_size": 10,
        "canonical_resource_id": canonical_id,
        "base_canonical_record_revision": base_revision,
        "base_canonical_content_digest": base_digest,
        "principal_user_id": user,
        "principal_endpoint_id": endpoint,
        "visibility": visibility,
        "scope_ref": scope if visibility == "project" else "",
        "canonical_key": key,
        "artifact_view_id": artifact_view_id,
        "artifact_view_revision": artifact_view_revision,
        "route_scope": route_scope,
        "view_scope_ref": exact_view_scope,
        "manifest": {
            "schema_version": "artifact_manifest.v1",
            "resource_type": {
                "project_context_assets": "context_asset",
                "design_thinking": "design_artifact",
                "user_distillation": "method_component",
            }[route_scope],
            "title": title,
            "route_scope": route_scope,
            **(
                {"content_strategy": "owner_read_through"}
                if route_scope == "user_distillation"
                else {}
            ),
        },
        "read_operations": list(read_operations),
        "read_principals": [user],
        "read_scopes": [exact_view_scope],
        "acl_version": 1,
        "scope_lifecycle_epoch": 1,
    }


def design_manifest(
    scope_ref: str,
    *,
    role: str,
    object_key: str,
    title: str,
    summary: str,
    digest: str,
    parent_object_key: str = "",
    module_terms: tuple[str, ...] = (),
    source_observed_at: str = "2026-07-17T09:00:00+00:00",
) -> dict:
    return {
        "schema_version": "artifact_manifest.v1",
        "resource_type": "design_artifact",
        "route_scope": "design_thinking",
        "title": title,
        "description": summary,
        "artifact_role": role,
        "binding_display": f"docs/{object_key}.md",
        "repo_fingerprint": "repo:test",
        "governed_scope_type": "owner_private_professional",
        "governed_scope_id": "gz1270",
        "governed_scope_ref": scope_ref,
        "scope_acl_version": 1,
        "scope_lifecycle_epoch": 1,
        "design_domain": "technology",
        "object_kind": "system" if role == "design_artifact" else "module",
        "object_level": "top_level" if role == "design_artifact" else "child_detail",
        "design_object_key": object_key,
        "parent_object_key": parent_object_key,
        "canonical_name": title,
        "summary": summary,
        "module_terms": list(module_terms),
        "document_role": "current_spec" if role == "design_artifact" else "subsystem_spec",
        "lifecycle_state": "current",
        "full_version_digest": digest,
        "source_observed_at": source_observed_at,
        "does_not_include_raw_text": True,
    }


def submit_inline(
    registry: CentralArtifactRegistry,
    command_id: str,
    payload: dict,
    actor: AuthenticatedArtifactPrincipal,
) -> dict:
    registry.submit_command(
        command_id,
        command_payload_hash(payload),
        str(payload["operation"]),
        payload,
        actor,
    )
    return registry.process_submitted_command(command_id, actor)


def test_design_member_binding_is_deferred_then_resolves_exact_cview(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    scope_ref = "owner:gz1270"
    payload = publish_payload(
        visibility="private",
        scope="",
        route_scope="design_thinking",
        view_scope_ref=scope_ref,
        local_id="lart_member_a",
        key="design-member-a",
        digest=DIGEST_A,
    )
    payload["manifest"].update(
        {
            "description": "Member selector",
            "artifact_role": "design_artifact_member",
            "binding_display": "docs/member.md",
            "repo_fingerprint": "repo:test",
            "governed_scope_type": "owner_private_professional",
            "governed_scope_id": "gz1270",
            "governed_scope_ref": scope_ref,
            "scope_acl_version": 1,
            "scope_lifecycle_epoch": 1,
            "design_domain": "technology",
            "object_kind": "module",
            "object_level": "child_detail",
            "design_object_key": "member-a",
            "parent_object_key": "system-a",
            "canonical_name": "Member A",
            "summary": "A child design document.",
            "module_terms": ["member"],
            "document_role": "subsystem_spec",
            "lifecycle_state": "current",
            "full_version_digest": DIGEST_A,
            "does_not_include_raw_text": True,
        }
    )

    with pytest.raises(
        CentralArtifactConflict,
        match="design_artifact_member_binding_deferred",
    ):
        registry.resolve_generated_design_member(
            actor,
            origin_endpoint_id=actor.endpoint_id,
            local_artifact_id="lart_member_a",
            artifact_view_id=payload["artifact_view_id"],
            full_version_digest=DIGEST_A,
            governed_scope_ref=scope_ref,
        )

    receipt = submit_inline(registry, "cmd-design-member", payload, actor)
    resolved = registry.resolve_generated_design_member(
        actor,
        origin_endpoint_id=actor.endpoint_id,
        local_artifact_id="lart_member_a",
        artifact_view_id=payload["artifact_view_id"],
        full_version_digest=DIGEST_A,
        governed_scope_ref=scope_ref,
    )

    assert resolved["artifact_ref"] == {
        "identity_kind": "canonical_artifact",
        "artifact_id": receipt["canonical_resource_id"],
        "artifact_view_id": receipt["canonical_view_id"],
    }
    assert resolved["full_version_digest"] == DIGEST_A
    assert resolved["governed_scope_ref"] == scope_ref
    assert resolved["binding_display"] == "docs/member.md"
    assert registry.search_resources(actor, query="member")["resources"] == []


def test_current_design_object_search_aggregates_members_without_revision_coupling(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    scope_ref = "owner:gz1270"
    parent_payload = publish_payload(
        visibility="private",
        scope="",
        route_scope="design_thinking",
        view_scope_ref=scope_ref,
        local_id="lart_aimc2_parent",
        local_binding_id="bind-aimc2-parent",
        key="aimc2-parent",
        digest=DIGEST_A,
        title="AIMC2 Current Architecture",
        read_operations=("summary", "search", "line_range", "full_text"),
    )
    parent_payload["manifest"] = design_manifest(
        scope_ref,
        role="design_artifact",
        object_key="aimc2",
        title="AIMC2 Current Architecture",
        summary="The current authoritative AIMC2 design object.",
        digest=DIGEST_A,
        module_terms=("aimc2", "round authority"),
    )
    parent = submit_inline(
        registry, "publish-aimc2-parent", parent_payload, actor
    )
    acknowledge_publish_grant(
        registry,
        actor,
        canonical_view_id=parent["canonical_view_id"],
    )
    parent_binding_before = registry.select_current_read_binding(
        parent["canonical_view_id"],
        actor,
        "full_text",
        expected_full_content_digest=DIGEST_A,
        expected_record_revision=parent["accepted_canonical_record_revision"],
        expected_canonical_view_revision=parent[
            "accepted_canonical_view_revision"
        ],
    )
    assert parent_binding_before.allowed is True

    member_payload = publish_payload(
        visibility="private",
        scope="",
        route_scope="design_thinking",
        view_scope_ref=scope_ref,
        local_id="lart_aimc2_situation",
        local_binding_id="bind-aimc2-situation",
        key="aimc2-situation-member",
        digest=DIGEST_B,
        title="AIMC2 Situation Detector",
        read_operations=("summary", "search", "line_range", "full_text"),
    )
    member_payload["manifest"] = design_manifest(
        scope_ref,
        role="design_artifact_member",
        object_key="aimc2.situation-detector",
        parent_object_key="aimc2",
        title="AIMC2 Situation Detector",
        summary="Detects round situations before ability planning.",
        digest=DIGEST_B,
        module_terms=("situation-detector-unique", "ability planning"),
    )
    member = submit_inline(
        registry, "publish-aimc2-member", member_payload, actor
    )
    # A private owner can discover their own top-level Artifact metadata, but
    # a child selector is advertised only after its exact read grant is live.
    assert registry.search_resources(
        actor, query="situation-detector-unique"
    )["resources"] == []
    acknowledge_publish_grant(
        registry,
        actor,
        canonical_view_id=member["canonical_view_id"],
    )

    searched = registry.search_resources(
        actor, query="situation-detector-unique"
    )
    assert [item["resource_id"] for item in searched["resources"]] == [
        parent["canonical_view_id"]
    ]
    selected = searched["resources"][0]
    assert selected["design_artifact_member_count"] == 1
    assert selected["design_artifact_members_truncated"] is False
    assert selected["design_object_bundle"] == {
        "design_object_key": "aimc2",
        "current_spec_resource_id": parent["canonical_view_id"],
        "member_count": 1,
        "design_evolution_state": "search_separately",
    }
    disclosed = selected["design_artifact_members"][0]
    assert disclosed["canonical_view_id"] == member["canonical_view_id"]
    assert disclosed["title"] == "AIMC2 Situation Detector"
    assert disclosed["document_role"] == "subsystem_spec"
    assert disclosed["source_observed_at"] == (
        "2026-07-17T09:00:00+00:00"
    )
    assert disclosed["central_indexed_at"]
    assert disclosed["central_indexed_at"] != disclosed[
        "source_observed_at"
    ]
    assert selected["central_indexed_at"]
    assert disclosed["allowed_read_operations"] == [
        "full_text",
        "line_range",
        "search",
        "summary",
    ]
    assert disclosed["exact_selector"] == {
        "selector_version": "exact_resource_selector.v1",
        "plane": "artifact",
        "resource_id": member["canonical_view_id"],
        "canonical_resource_id": member["canonical_resource_id"],
        "canonical_view_id": member["canonical_view_id"],
        "canonical_record_revision": member[
            "accepted_canonical_record_revision"
        ],
        "canonical_view_revision": member[
            "accepted_canonical_view_revision"
        ],
        "content_digest": DIGEST_B,
        "scope_ref": scope_ref,
    }
    with sqlite3.connect(registry.db_path) as db:
        db.row_factory = sqlite3.Row
        search_documents = db.execute(
            "SELECT canonical_view_id FROM artifact_search_documents"
        ).fetchall()
        assert [str(row["canonical_view_id"]) for row in search_documents] == [
            parent["canonical_view_id"]
        ]

    digest_c = "sha256:" + "c" * 64
    updated_member_payload = publish_payload(
        visibility="private",
        scope="",
        route_scope="design_thinking",
        view_scope_ref=scope_ref,
        local_id="lart_aimc2_situation",
        local_binding_id="bind-aimc2-situation",
        local_record_revision=2,
        key="aimc2-situation-member",
        digest=digest_c,
        canonical_id=member["canonical_resource_id"],
        base_revision=member["accepted_canonical_record_revision"],
        base_digest=member["accepted_full_content_digest"],
        artifact_view_revision=2,
        title="AIMC2 Situation Detector",
        read_operations=("summary", "search", "line_range", "full_text"),
    )
    updated_member_payload["manifest"] = design_manifest(
        scope_ref,
        role="design_artifact_member",
        object_key="aimc2.situation-detector",
        parent_object_key="aimc2",
        title="AIMC2 Situation Detector",
        summary="Detects round situations and emits planning facts.",
        digest=digest_c,
        module_terms=("situation-detector-v2-unique", "ability planning"),
        source_observed_at="2026-07-17T10:00:00+00:00",
    )
    updated_member = submit_inline(
        registry,
        "update-aimc2-member",
        updated_member_payload,
        actor,
    )
    acknowledge_publish_grant(
        registry,
        actor,
        canonical_view_id=updated_member["canonical_view_id"],
    )
    parent_binding_after = registry.select_current_read_binding(
        parent["canonical_view_id"],
        actor,
        "full_text",
        expected_full_content_digest=DIGEST_A,
        expected_record_revision=parent["accepted_canonical_record_revision"],
        expected_canonical_view_revision=parent[
            "accepted_canonical_view_revision"
        ],
    )
    assert parent_binding_after.allowed is True
    assert parent_binding_after.canonical_view_revision == (
        parent_binding_before.canonical_view_revision
    )
    refreshed_search = registry.search_resources(
        actor, query="situation-detector-v2-unique"
    )
    refreshed_member = refreshed_search["resources"][0][
        "design_artifact_members"
    ][0]
    assert refreshed_member["exact_selector"]["content_digest"] == digest_c
    assert refreshed_member["exact_selector"][
        "canonical_view_revision"
    ] == updated_member["accepted_canonical_view_revision"]

    withdrawn = submit_inline(
        registry,
        "withdraw-aimc2-member",
        {
            "operation": "withdraw_read_access",
            "canonical_resource_id": updated_member[
                "canonical_resource_id"
            ],
            "canonical_view_id": updated_member["canonical_view_id"],
            "expected_canonical_view_revision": updated_member[
                "accepted_canonical_view_revision"
            ],
            "route_scope": updated_member["route_scope"],
            "scope_ref": scope_ref,
            "expected_grant_id": updated_member["read_grant_id"],
            "expected_grant_revision": updated_member[
                "read_grant_revision"
            ],
        },
        actor,
    )
    assert withdrawn["terminal_status"] == "completed"
    assert registry.search_resources(
        actor, query="situation-detector-v2-unique"
    )["resources"] == []
    parent_only = registry.search_resources(actor, query="round authority")[
        "resources"
    ][0]
    assert parent_only["design_artifact_member_count"] == 0
    assert parent_only["design_artifact_members"] == []


def acknowledge_publish_grant(
    registry: CentralArtifactRegistry,
    actor: AuthenticatedArtifactPrincipal,
    *,
    canonical_view_id: str = "",
) -> dict:
    directives = registry.pending_read_grant_directives(actor)
    directive = next(
        item
        for item in directives
        if not canonical_view_id
        or item["canonical_view_id"] == canonical_view_id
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
    return registry.acknowledge_read_grant_directive(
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


def test_publish_catalog_change_feed_and_exact_acl_read(tmp_path: Path) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    owner = principal()
    payload = publish_payload()
    receipt = submit_inline(registry, "cmd-create", payload, owner)
    acknowledge_publish_grant(registry, owner)

    catalog = registry.catalog_reconcile(owner, limit=1)
    changes = registry.list_change_feed(owner, limit=1)
    allowed = registry.select_read_binding(
        receipt["canonical_view_id"],
        owner,
        "full_text",
        DIGEST_A,
        "1",
        expected_canonical_view_revision=receipt[
            "accepted_canonical_view_revision"
        ],
    )
    stale_acl = registry.select_read_binding(
        receipt["canonical_view_id"],
        owner,
        "full_text",
        DIGEST_A,
        "2",
        expected_canonical_view_revision=receipt[
            "accepted_canonical_view_revision"
        ],
    )

    assert receipt["terminal_status"] == "completed"
    assert catalog["items"][0]["canonical_resource_id"] == receipt["canonical_resource_id"]
    assert changes["items"][0]["change_cursor"] == receipt["change_cursor"]
    assert allowed.allowed is True
    assert allowed.local_artifact_id == "lart-a"
    assert allowed.local_binding_id == "bind-a"
    assert allowed.local_record_revision == 1
    assert allowed.source_binding_revision == 1
    assert allowed.governed_scope_ref == "workspace:w"
    assert allowed.acl_version == "1"
    assert stale_acl.allowed is False
    assert registry.get_terminal_receipt("cmd-create", owner) == receipt
    assert registry.process_submitted_command("cmd-create", owner) == receipt


def test_exact_cview_blocks_sibling_grant_borrow_bare_cart_and_stale_revision(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    owner = principal()
    route1 = submit_inline(
        registry,
        "publish-route1",
        publish_payload(
            local_id="lart-route1",
            local_binding_id="bind-route1",
            route_scope="project_context_assets",
            read_operations=("summary",),
            title="Route 1 summary view",
        ),
        owner,
    )
    acknowledge_publish_grant(
        registry,
        owner,
        canonical_view_id=route1["canonical_view_id"],
    )
    design = submit_inline(
        registry,
        "publish-design",
        publish_payload(
            local_id="lart-design",
            local_binding_id="bind-design",
            canonical_id=route1["canonical_resource_id"],
            base_revision=route1["accepted_canonical_record_revision"],
            base_digest=route1["accepted_full_content_digest"],
            route_scope="design_thinking",
            read_operations=("full_text",),
            title="Design full-text view",
        ),
        owner,
    )
    acknowledge_publish_grant(
        registry,
        owner,
        canonical_view_id=design["canonical_view_id"],
    )

    assert design["canonical_resource_id"] == route1["canonical_resource_id"]
    assert design["canonical_view_id"] != route1["canonical_view_id"]
    route1_full_text = registry.select_current_read_binding(
        route1["canonical_view_id"],
        owner,
        "full_text",
        expected_full_content_digest=route1["accepted_full_content_digest"],
        expected_record_revision=route1["accepted_canonical_record_revision"],
        expected_canonical_view_revision=route1[
            "accepted_canonical_view_revision"
        ],
    )
    design_full_text = registry.select_current_read_binding(
        design["canonical_view_id"],
        owner,
        "full_text",
        expected_full_content_digest=design["accepted_full_content_digest"],
        expected_record_revision=design["accepted_canonical_record_revision"],
        expected_canonical_view_revision=design[
            "accepted_canonical_view_revision"
        ],
    )
    bare_cart = registry.select_current_read_binding(
        route1["canonical_resource_id"],
        owner,
        "summary",
        expected_full_content_digest=route1["accepted_full_content_digest"],
        expected_record_revision=route1["accepted_canonical_record_revision"],
        expected_canonical_view_revision=route1[
            "accepted_canonical_view_revision"
        ],
    )

    assert route1_full_text.allowed is False
    assert design_full_text.allowed is True
    assert design_full_text.canonical_view_id == design["canonical_view_id"]
    assert design_full_text.artifact_view_id == design["artifact_view_id"]
    assert design_full_text.route_scope == "design_thinking"
    assert bare_cart.allowed is False
    assert bare_cart.reason == "artifact_exact_canonical_view_required"

    advanced = submit_inline(
        registry,
        "advance-route1-view",
        publish_payload(
            local_id="lart-route1",
            local_binding_id="bind-route1",
            canonical_id=route1["canonical_resource_id"],
            base_revision=route1["accepted_canonical_record_revision"],
            base_digest=route1["accepted_full_content_digest"],
            route_scope="project_context_assets",
            artifact_view_revision=2,
            read_operations=("summary",),
            title="Route 1 summary view v2",
        ),
        owner,
    )
    acknowledge_publish_grant(
        registry,
        owner,
        canonical_view_id=advanced["canonical_view_id"],
    )
    stale_view = registry.select_current_read_binding(
        route1["canonical_view_id"],
        owner,
        "summary",
        expected_full_content_digest=advanced["accepted_full_content_digest"],
        expected_record_revision=advanced["accepted_canonical_record_revision"],
        expected_canonical_view_revision=route1[
            "accepted_canonical_view_revision"
        ],
    )
    assert advanced["canonical_view_id"] == route1["canonical_view_id"]
    assert advanced["accepted_canonical_view_revision"] == 2
    assert stale_view.allowed is False
    assert stale_view.reason == "artifact_expected_view_revision_stale"


def test_ingress_rejects_payload_authority_claims_before_persistence(tmp_path: Path) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal(scopes=())
    payload = publish_payload(scope="workspace:forged")
    payload["scope_grants"] = ["workspace:forged"]
    payload["maintainer_scopes"] = ["workspace:forged"]
    payload["is_admin"] = True
    with pytest.raises(CentralArtifactConflict, match="unknown_field"):
        registry.submit_command(
            "cmd-forged",
            command_payload_hash(payload),
            "publish_manifest",
            payload,
            actor,
        )
    with pytest.raises(CentralArtifactConflict, match="not_found"):
        registry.get_status("cmd-forged", actor)


def test_user_artifact_manifest_requires_explicit_content_strategy_before_persistence(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal(scopes=())
    payload = publish_payload(
        route_scope="user_distillation",
        visibility="private",
        scope="",
    )
    payload["manifest"].pop("content_strategy")

    with pytest.raises(
        CentralArtifactConflict,
        match="artifact_manifest_content_strategy_required",
    ):
        registry.submit_command(
            "cmd-user-missing-strategy",
            command_payload_hash(payload),
            "publish_manifest",
            payload,
            actor,
        )
    with pytest.raises(CentralArtifactConflict, match="not_found"):
        registry.get_status("cmd-user-missing-strategy", actor)


def test_visibility_pagination_does_not_stall_behind_invisible_rows(tmp_path: Path) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    for index in range(12):
        other = principal(f"gz{2000 + index}", f"endpoint-{index}", scopes=())
        payload = publish_payload(
            user=other.user_id,
            endpoint=other.endpoint_id,
            local_id=f"other-{index}",
            key=f"private-{index}",
            visibility="private",
        )
        submit_inline(registry, f"cmd-other-{index}", payload, other)
    owner = principal(scopes=())
    own_payload = publish_payload(visibility="private", key="mine")
    own_receipt = submit_inline(registry, "cmd-mine", own_payload, owner)

    catalog = registry.catalog_reconcile(owner, limit=1)
    feed = registry.list_change_feed(owner, limit=1)

    assert [item["canonical_resource_id"] for item in catalog["items"]] == [own_receipt["canonical_resource_id"]]
    assert [item["canonical_resource_id"] for item in feed["items"]] == [own_receipt["canonical_resource_id"]]
    assert catalog["has_more"] is False
    assert feed["has_more"] is False


def test_manifest_change_with_same_digest_advances_only_the_exact_view(tmp_path: Path) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    created = submit_inline(registry, "cmd-create", publish_payload(), actor)
    acknowledge_publish_grant(registry, actor)
    changed = publish_payload(
        canonical_id=created["canonical_resource_id"],
        base_revision=created["accepted_canonical_record_revision"],
        base_digest=created["accepted_full_content_digest"],
        title="Updated metadata",
    )
    updated = submit_inline(registry, "cmd-update", changed, actor)
    acknowledge_publish_grant(
        registry,
        actor,
        canonical_view_id=updated["canonical_view_id"],
    )

    assert updated["action"] == "touch"
    assert updated["accepted_full_content_digest"] == DIGEST_A
    assert updated["accepted_canonical_record_revision"] == 1
    assert updated["accepted_canonical_view_revision"] == 2
    views = registry.catalog_reconcile(actor)["items"][0]["views"]
    assert views[0]["manifest"]["title"] == "Updated metadata"


def test_review_withdraw_and_resolve_are_durable(tmp_path: Path) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    maintainer = principal(maintain=("workspace:w",))
    created = submit_inline(registry, "cmd-create", publish_payload(), actor)
    stale = publish_payload(
        digest=DIGEST_B,
        canonical_id=created["canonical_resource_id"],
        title="stale update",
    )
    registry.submit_command("cmd-stale", command_payload_hash(stale), "publish_manifest", stale, actor)
    status = registry.process_submitted_command("cmd-stale", actor)
    assert status["status"] == "review_required"
    withdrawn = registry.withdraw_command(
        "cmd-stale",
        status["status_cursor"],
        actor,
    )
    assert withdrawn["terminal_status"] == "cancelled"
    assert registry.get_terminal_receipt("cmd-stale", actor) == withdrawn

    second = publish_payload(
        local_id="lart-b",
        digest=DIGEST_B,
        canonical_id=created["canonical_resource_id"],
        title="stale update",
    )
    registry.submit_command("cmd-review", command_payload_hash(second), "publish_manifest", second, actor)
    second_status = registry.process_submitted_command("cmd-review", actor)
    assert second_status["status"] == "review_required"
    resolved = registry.resolve_review(
        "cmd-review",
        "accept",
        second_status["status_cursor"],
        maintainer,
        actor,
    )
    assert resolved["terminal_status"] == "completed"
    assert resolved["accepted_canonical_record_revision"] == 2


def test_review_accept_rechecks_submitter_current_scope_authority(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    maintainer = principal(maintain=("workspace:w",))
    created = submit_inline(registry, "review-current-create", publish_payload(), actor)
    acknowledge_publish_grant(registry, actor)
    changed = publish_payload(
        local_id="lart-review-current",
        digest=DIGEST_B,
        canonical_id=created["canonical_resource_id"],
        title="current authority required",
    )
    registry.submit_command(
        "review-current-update",
        command_payload_hash(changed),
        "publish_manifest",
        changed,
        actor,
    )
    review_status = registry.process_submitted_command(
        "review-current-update",
        actor,
    )
    assert review_status["status"] == "review_required"
    withdrawn_actor = principal(scopes=())

    with pytest.raises(
        CentralArtifactPermissionDenied,
        match="artifact_project_scope_grant_required",
    ):
        registry.resolve_review(
            "review-current-update",
            "accept",
            review_status["status_cursor"],
            maintainer,
            withdrawn_actor,
        )

    assert registry.get_status("review-current-update", actor)["status"] == (
        "review_required"
    )
    current = registry.catalog_reconcile(actor)["items"][0]
    assert current["canonical_record_revision"] == 1
    accepted = registry.resolve_review(
        "review-current-update",
        "accept",
        review_status["status_cursor"],
        maintainer,
        actor,
    )
    assert accepted["terminal_status"] == "completed"


def test_command_status_cursor_retry_schedule_and_attempts_are_durable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1_000.0]

    class FakeTime:
        @staticmethod
        def time() -> float:
            return clock[0]

    monkeypatch.setattr(artifact_registry_module, "time", FakeTime)
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    payload = publish_payload(title="retry state")
    submitted = registry.submit_command(
        "cmd-retry-state",
        command_payload_hash(payload),
        "publish_manifest",
        payload,
        actor,
    )
    assert submitted["status_cursor"] == 1
    assert submitted["attempt_count"] == 0

    first = registry.claim_commands("worker-retry", limit=1)
    assert first[0]["status_cursor"] == 2
    assert first[0]["attempt_count"] == 1
    retry = registry.retry_claimed_command(
        "cmd-retry-state",
        "worker-retry",
        "provider_temporarily_unavailable",
        now_epoch=clock[0],
    )
    assert retry["status_cursor"] == 3
    assert retry["retry_at"] == 1_030.0
    assert registry.claim_commands("worker-too-early", limit=1) == []

    clock[0] = 1_030.0
    second = registry.claim_commands("worker-second", limit=1)
    assert second[0]["status_cursor"] == 4
    assert second[0]["attempt_count"] == 2
    second_retry = registry.retry_claimed_command(
        "cmd-retry-state",
        "worker-second",
        "provider_still_unavailable",
        now_epoch=clock[0],
    )
    assert second_retry["status_cursor"] == 5
    assert second_retry["retry_at"] == 1_090.0


def test_review_cursor_cas_and_all_deadline_entrypoints_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]

    class FakeTime:
        @staticmethod
        def time() -> float:
            return clock[0]

    monkeypatch.setattr(artifact_registry_module, "time", FakeTime)
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    maintainer = principal(maintain=("workspace:w",))
    created = submit_inline(
        registry,
        "deadline-base",
        publish_payload(),
        actor,
    )

    reviews: dict[str, dict] = {}
    for index, command_id in enumerate(
        (
            "deadline-resolve",
            "deadline-recover",
            "deadline-list",
            "deadline-claim",
        )
    ):
        clock[0] = 100.0 + index * 1_000.0
        payload = publish_payload(
            local_id=f"deadline-{index}",
            local_binding_id=f"deadline-binding-{index}",
            digest=DIGEST_B,
            canonical_id=created["canonical_resource_id"],
            title=command_id,
        )
        registry.submit_command(
            command_id,
            command_payload_hash(payload),
            "publish_manifest",
            payload,
            actor,
        )
        reviews[command_id] = registry.process_submitted_command(
            command_id,
            actor,
        )
        assert reviews[command_id]["review_id"].startswith("areview_")
        assert reviews[command_id]["review_reason"] == "canonical_base_conflict"
        assert "payload" not in reviews[command_id]

    active = reviews["deadline-resolve"]
    with pytest.raises(
        CentralArtifactConflict,
        match="artifact_command_status_cursor_conflict",
    ):
        registry.resolve_review(
            "deadline-resolve",
            "reject",
            active["status_cursor"] - 1,
            maintainer,
        )
    assert registry.get_status("deadline-resolve", actor)["status_cursor"] == active[
        "status_cursor"
    ]

    clock[0] = active["review_deadline_at"]
    expired_by_resolve = registry.resolve_review(
        "deadline-resolve",
        "accept",
        active["status_cursor"],
        maintainer,
        actor,
    )
    assert expired_by_resolve["terminal_status"] == "rejected"
    assert expired_by_resolve["reason"] == "artifact_review_deadline_expired"

    recover_review = reviews["deadline-recover"]
    clock[0] = recover_review["review_deadline_at"]
    recovered = registry.recover(now_epoch=clock[0])
    assert "deadline-recover" in recovered["expired_review_command_ids"]

    list_review = reviews["deadline-list"]
    clock[0] = list_review["review_deadline_at"]
    listed = registry.list_reviews(
        {"publish_manifest": maintainer},
        limit=20,
    )
    assert "deadline-list" not in {
        item["command_id"] for item in listed["items"]
    }

    claim_review = reviews["deadline-claim"]
    clock[0] = claim_review["review_deadline_at"]
    assert registry.claim_commands("deadline-worker", limit=20) == []
    for command_id in reviews:
        receipt = registry.get_terminal_receipt(command_id, actor)
        assert receipt is not None
        assert receipt["terminal_status"] == "rejected"
        assert receipt["reason"] == "artifact_review_deadline_expired"


def test_review_listing_uses_bounded_scan_cursor_past_hidden_rows(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    hidden_actor = principal(scopes=("workspace:hidden",))
    hidden_created = submit_inline(
        registry,
        "hidden-review-base",
        publish_payload(scope="workspace:hidden"),
        hidden_actor,
    )
    hidden_payload = publish_payload(
        local_id="hidden-review-template",
        local_binding_id="hidden-review-template-binding",
        digest=DIGEST_B,
        scope="workspace:hidden",
        canonical_id=hidden_created["canonical_resource_id"],
    )
    registry.submit_command(
        "hidden-review-template",
        command_payload_hash(hidden_payload),
        "publish_manifest",
        hidden_payload,
        hidden_actor,
    )
    assert registry.process_submitted_command(
        "hidden-review-template",
        hidden_actor,
    )["status"] == "review_required"

    with registry._transaction() as db:
        template = db.execute(
            "SELECT * FROM artifact_commands WHERE command_id=?",
            ("hidden-review-template",),
        ).fetchone()
        assert template is not None
        columns = list(template.keys())
        placeholders = ",".join("?" for _ in columns)
        insert_sql = (
            f"INSERT INTO artifact_commands({','.join(columns)}) "
            f"VALUES({placeholders})"
        )
        for index in range(511):
            values = dict(template)
            values["command_id"] = f"hidden-review-{index:04d}"
            values["submit_sequence"] = registry._next_submit_sequence(db)
            values["command_payload_hash"] = f"hidden-hash-{index:04d}"
            values["review_id"] = f"areview_hidden_{index:04d}"
            db.execute(insert_sql, tuple(values[column] for column in columns))
        visible_values = dict(template)
        visible_values["command_id"] = "visible-review-after-hidden"
        visible_values["submit_sequence"] = registry._next_submit_sequence(db)
        visible_values["command_payload_hash"] = "visible-review-hash"
        visible_values["review_id"] = "areview_visible_after_hidden"
        visible_payload = json.loads(str(visible_values["payload_json"]))
        visible_payload["scope_ref"] = "workspace:visible"
        visible_payload["view_scope_ref"] = "workspace:visible"
        visible_values["payload_json"] = json.dumps(
            visible_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        db.execute(
            insert_sql,
            tuple(visible_values[column] for column in columns),
        )

    reviewer = principal(
        scopes=("workspace:visible",),
        maintain=("workspace:visible",),
    )
    first = registry.list_reviews(
        {"publish_manifest": reviewer},
        limit=10,
    )
    assert first["items"] == []
    assert first["cursor"] > 0
    assert first["has_more"] is True

    second = registry.list_reviews(
        {"publish_manifest": reviewer},
        after_sequence=first["cursor"],
        limit=10,
    )
    assert [item["command_id"] for item in second["items"]] == [
        "visible-review-after-hidden"
    ]
    assert second["has_more"] is False


def test_v11_schema_rejects_extra_legacy_command_columns(
    tmp_path: Path,
) -> None:
    root = tmp_path / "central"
    registry = CentralArtifactRegistry(root)
    with sqlite3.connect(registry.db_path) as db:
        db.execute(
            "ALTER TABLE artifact_commands ADD COLUMN legacy_review_state TEXT"
        )

    with pytest.raises(
        CentralArtifactConflict,
        match="central_artifact_registry_schema_invalid:artifact_commands",
    ):
        CentralArtifactRegistry(root)


def test_claimed_command_cannot_use_submit_time_scope_after_withdrawal(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    payload = publish_payload(title="queued current authority")
    registry.submit_command(
        "queued-current-authority",
        command_payload_hash(payload),
        "publish_manifest",
        payload,
        actor,
    )
    claimed = registry.claim_commands("worker-current-authority", limit=1)
    assert [item["command_id"] for item in claimed] == [
        "queued-current-authority"
    ]

    with pytest.raises(
        CentralArtifactPermissionDenied,
        match="artifact_project_scope_grant_required",
    ):
        registry.process_command(
            "queued-current-authority",
            "worker-current-authority",
            principal(scopes=()),
        )
    rejected = registry.reject_claimed_command(
        "queued-current-authority",
        "worker-current-authority",
        "artifact_current_authority_denied",
    )

    assert rejected["terminal_status"] == "rejected"
    assert registry.catalog_reconcile(actor)["items"] == []


def test_read_only_governed_scope_cannot_publish_or_share_artifact(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    control = CentralGovernanceControlPlane(paths)
    transport = TransportPrincipal("gz1270", "endpoint-a", "team-a")
    control.scope_directory._upsert_projected_scope(
        GovernedScopeRecord(
            scope_ref="workspace:w",
            scope_type="project",
            subject_id="w",
            owner_user_ids=[transport.user_id],
            access_principals=[f"user:{transport.user_id}"],
            identity_fact_refs=["workspace:w"],
            binding_source="test_project_projection",
            allowed_operations=["discover", "read", "search"],
        ),
        expected_acl_version=0,
    )

    reader = control.artifact_principal(transport, "read")
    publisher = control.artifact_command_principal(
        transport,
        "publish_manifest",
    )
    sharer = control.artifact_command_principal(
        transport,
        "grant_read_access",
    )

    assert "workspace:w" in reader.scope_grants
    assert "workspace:w" not in publisher.scope_grants
    assert "workspace:w" not in sharer.scope_grants
    payload = publish_payload(title="read only scope")
    control.artifact_registry.submit_command(
        "read-only-publish",
        command_payload_hash(payload),
        "publish_manifest",
        payload,
        publisher,
    )
    with pytest.raises(
        CentralArtifactPermissionDenied,
        match="artifact_project_scope_grant_required",
    ):
        control.artifact_registry.process_submitted_command(
            "read-only-publish",
            publisher,
        )


def test_artifact_search_ignores_forged_auxiliary_scope_maps(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    owner = principal()
    created = submit_inline(
        registry,
        "search-aux-create",
        publish_payload(title="auxiliary partition secret"),
        owner,
    )
    acknowledge_publish_grant(registry, owner)
    outsider = AuthenticatedArtifactPrincipal(
        user_id="outsider",
        endpoint_id="outsider-endpoint",
        scope_grants=frozenset(),
        maintainer_scopes=frozenset({"workspace:w"}),
        is_admin=False,
        scope_acl_versions={"workspace:w": 1},
        scope_lifecycle_epochs={"workspace:w": 1},
    )
    admin_without_scope = AuthenticatedArtifactPrincipal(
        user_id="admin",
        endpoint_id="admin-endpoint",
        scope_grants=frozenset(),
        maintainer_scopes=frozenset({"workspace:w"}),
        is_admin=True,
        scope_acl_versions={"workspace:w": 1},
        scope_lifecycle_epochs={"workspace:w": 1},
    )

    assert registry.search_resources(
        outsider,
        query="auxiliary partition secret",
    )["resources"] == []
    assert registry.search_resources(
        admin_without_scope,
        query="auxiliary partition secret",
    )["resources"] == []
    assert [
        item["resource_id"]
        for item in registry.search_resources(
            owner,
            query="auxiliary partition secret",
        )["resources"]
    ] == [created["canonical_view_id"]]


def test_catalog_projects_only_callers_source_bindings(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    first = principal("gz1270", "endpoint-a")
    second = principal("gz2001", "endpoint-b")
    created = submit_inline(
        registry,
        "binding-projection-first",
        publish_payload(title="shared canonical binding"),
        first,
    )
    acknowledge_publish_grant(registry, first)
    mirrored = submit_inline(
        registry,
        "binding-projection-second",
        publish_payload(
            user=second.user_id,
            endpoint=second.endpoint_id,
            local_id="lart-second",
            local_binding_id="bind-second",
            key="artifact-a",
            digest=DIGEST_A,
            title="shared canonical binding",
            canonical_id=created["canonical_resource_id"],
            base_revision=created["accepted_canonical_record_revision"],
            base_digest=created["accepted_full_content_digest"],
        ),
        second,
    )
    acknowledge_publish_grant(registry, second)
    assert mirrored["canonical_resource_id"] == created[
        "canonical_resource_id"
    ]

    first_record = registry.catalog_reconcile(first)["items"][0]
    second_record = registry.catalog_reconcile(second)["items"][0]
    admin_record = registry.catalog_reconcile(admin_principal())["items"][0]

    assert {
        item["owner_user_id"] for item in first_record["source_bindings"]
    } == {first.user_id}
    assert {
        item["owner_user_id"] for item in second_record["source_bindings"]
    } == {second.user_id}
    assert first_record["visible_source_binding_count"] == 1
    assert second_record["visible_source_binding_count"] == 1
    assert {
        item["owner_user_id"] for item in admin_record["source_bindings"]
    } == {first.user_id, second.user_id}


def test_revoke_guard_requires_cas_and_no_project_bindings(tmp_path: Path) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal(maintain=("workspace:w",))
    created = submit_inline(registry, "cmd-create", publish_payload(), actor)
    revoke = {
        "operation": "revoke_canonical",
        "local_artifact_id": "lart-a",
        "local_binding_id": "bind-a",
        "local_record_revision": 1,
        "full_content_digest": DIGEST_A,
        "canonical_resource_id": created["canonical_resource_id"],
        "base_canonical_record_revision": created["accepted_canonical_record_revision"],
        "base_canonical_content_digest": created["accepted_full_content_digest"],
        "principal_user_id": actor.user_id,
        "principal_endpoint_id": actor.endpoint_id,
        "scope_ref": "workspace:w",
    }
    registry.submit_command("cmd-revoke", command_payload_hash(revoke), "revoke_canonical", revoke, actor)
    guarded = registry.process_submitted_command("cmd-revoke", actor)
    assert guarded["status"] == "review_required"

    unregister = {
        "operation": "unregister_binding",
        "local_artifact_id": "lart-a",
        "local_binding_id": "bind-a",
        "local_record_revision": 2,
        "full_content_digest": DIGEST_A,
        "canonical_resource_id": created["canonical_resource_id"],
        "base_canonical_record_revision": created["accepted_canonical_record_revision"],
        "base_canonical_content_digest": created["accepted_full_content_digest"],
        "principal_user_id": actor.user_id,
        "principal_endpoint_id": actor.endpoint_id,
    }
    assert submit_inline(registry, "cmd-unregister", unregister, actor)["action"] == "unregister_binding"
    revoked = registry.resolve_review(
        "cmd-revoke",
        "accept",
        guarded["status_cursor"],
        actor,
        actor,
    )

    assert revoked["terminal_status"] == "completed"
    assert revoked["binding_action"] == "revoked"
    assert revoked["accepted_canonical_record_revision"] == 2
    assert registry.catalog_reconcile(actor)["items"] == []
    assert registry.catalog_reconcile(admin_principal())["items"][0][
        "lifecycle_status"
    ] == "revoked"


def test_locator_fields_are_rejected_from_central_manifest(tmp_path: Path) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    payload = publish_payload()
    payload["manifest"]["source"] = {"locator": "C:/secret/project/AGENTS.md"}
    with pytest.raises(CentralArtifactConflict, match="forbidden_field"):
        registry.submit_command(
            "cmd-locator",
            command_payload_hash(payload),
            "publish_manifest",
            payload,
            actor,
        )
    with pytest.raises(CentralArtifactConflict, match="not_found"):
        registry.get_status("cmd-locator", actor)


def test_source_binding_keeps_exact_local_binding_and_revision_progress(tmp_path: Path) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    created = submit_inline(registry, "cmd-create", publish_payload(), actor)
    acknowledge_publish_grant(registry, actor)
    move = {
        "operation": "move_binding",
        "local_artifact_id": "lart-a",
        "local_binding_id": "bind-a",
        "local_record_revision": 2,
        "full_content_digest": DIGEST_A,
        "source_binding_id": created["source_binding_id"],
        "principal_user_id": actor.user_id,
        "principal_endpoint_id": actor.endpoint_id,
    }

    moved = submit_inline(registry, "cmd-move", move, actor)
    stale_binding_grant = registry.select_read_binding(
        created["canonical_view_id"],
        actor,
        "full_text",
        DIGEST_A,
        "1",
        expected_canonical_view_revision=created[
            "accepted_canonical_view_revision"
        ],
    )
    refreshed = submit_inline(
        registry,
        "cmd-refresh-binding-grant",
        publish_payload(
            canonical_id=created["canonical_resource_id"],
            base_revision=created["accepted_canonical_record_revision"],
            base_digest=created["accepted_full_content_digest"],
            local_record_revision=2,
        ),
        actor,
    )
    acknowledge_publish_grant(
        registry,
        actor,
        canonical_view_id=refreshed["canonical_view_id"],
    )
    selected = registry.select_read_binding(
        refreshed["canonical_view_id"],
        actor,
        "full_text",
        DIGEST_A,
        "1",
        expected_canonical_view_revision=refreshed[
            "accepted_canonical_view_revision"
        ],
    )
    regressed = publish_payload(
        canonical_id=created["canonical_resource_id"],
        base_revision=created["accepted_canonical_record_revision"],
        base_digest=created["accepted_full_content_digest"],
        local_record_revision=1,
    )
    regression_receipt = submit_inline(registry, "cmd-regressed", regressed, actor)

    assert moved["accepted_local_record_revision"] == 2
    assert stale_binding_grant.allowed is False
    assert stale_binding_grant.reason == "artifact_view_discovery_not_granted"
    assert selected.allowed is True
    assert selected.local_binding_id == "bind-a"
    assert selected.local_record_revision == 2
    assert selected.source_binding_revision == 2
    assert regression_receipt["terminal_status"] == "conflict"
    assert regression_receipt["reason"] == "local_artifact_revision_regressed"


def test_unregister_removes_unbacked_view_from_search_without_revoking_history(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    created = submit_inline(
        registry,
        "publish-searchable-before-delete",
        publish_payload(title="route1-delete-search-needle"),
        actor,
    )
    acknowledge_publish_grant(registry, actor)
    assert registry.search_resources(
        actor,
        query="route1-delete-search-needle",
    )["resources"]

    removed = submit_inline(
        registry,
        "unregister-last-search-backing",
        {
            "operation": "unregister_binding",
            "local_artifact_id": "lart-a",
            "local_binding_id": "bind-a",
            "local_record_revision": 2,
            "full_content_digest": DIGEST_A,
            "principal_user_id": actor.user_id,
            "principal_endpoint_id": actor.endpoint_id,
        },
        actor,
    )

    assert removed["binding_action"] == "unregistered"
    assert registry.search_resources(
        actor,
        query="route1-delete-search-needle",
    )["resources"] == []
    denied = registry.select_current_read_binding(
        created["canonical_view_id"],
        actor,
        "full_text",
        expected_full_content_digest=DIGEST_A,
        expected_record_revision=created["accepted_canonical_record_revision"],
        expected_canonical_view_revision=created[
            "accepted_canonical_view_revision"
        ],
    )
    assert denied.allowed is False
    assert denied.reason == "artifact_view_discovery_not_granted"
    assert registry.catalog_reconcile(actor)["items"] == []
    audit_catalog = registry.catalog_reconcile(admin_principal())["items"]
    assert audit_catalog[0]["lifecycle_status"] == "active"
    assert audit_catalog[0]["views"][0]["lifecycle_status"] == "active"
    grants = registry.list_read_grants(
        created["canonical_resource_id"],
        actor,
    )
    assert grants[0]["state"] == "withdrawn"
    assert grants[0]["bindings"][0]["installation_state"] == "withdrawn"


def test_unregister_one_mirror_keeps_exact_acknowledged_sibling_backing_searchable(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    first_actor = principal()
    # A mirror is the same owner on another registered endpoint, not another
    # user's coincidentally identical Artifact.
    second_actor = principal(first_actor.user_id, "endpoint-b")
    first = submit_inline(
        registry,
        "publish-first-search-mirror",
        publish_payload(title="route1-mirror-search-needle"),
        first_actor,
    )
    acknowledge_publish_grant(registry, first_actor)
    mirrored = submit_inline(
        registry,
        "publish-second-search-mirror",
        publish_payload(
            user=second_actor.user_id,
            endpoint=second_actor.endpoint_id,
            local_id="lart-b",
            local_binding_id="bind-b",
            key="artifact-a",
            title="route1-mirror-search-needle",
        ),
        second_actor,
    )
    acknowledge_publish_grant(registry, second_actor)
    assert mirrored["canonical_view_id"] == first["canonical_view_id"]

    submit_inline(
        registry,
        "unregister-only-first-mirror",
        {
            "operation": "unregister_binding",
            "local_artifact_id": "lart-a",
            "local_binding_id": "bind-a",
            "local_record_revision": 2,
            "full_content_digest": DIGEST_A,
            "principal_user_id": first_actor.user_id,
            "principal_endpoint_id": first_actor.endpoint_id,
        },
        first_actor,
    )

    found = registry.search_resources(
        second_actor,
        query="route1-mirror-search-needle",
    )["resources"]
    assert [item["resource_id"] for item in found] == [
        first["canonical_view_id"]
    ]
    selected = registry.select_current_read_binding(
        first["canonical_view_id"],
        second_actor,
        "full_text",
        expected_full_content_digest=DIGEST_A,
        expected_record_revision=first["accepted_canonical_record_revision"],
        expected_canonical_view_revision=first[
            "accepted_canonical_view_revision"
        ],
    )
    assert selected.allowed is True
    assert selected.owner_endpoint_id == second_actor.endpoint_id


def test_unregister_preserves_exact_backed_sibling_view_and_canonical_history(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    route1 = submit_inline(
        registry,
        "publish-route1-before-sibling-delete",
        publish_payload(
            local_id="lart-route1-sibling",
            local_binding_id="bind-route1-sibling",
            title="route1retiredtoken",
        ),
        actor,
    )
    acknowledge_publish_grant(
        registry,
        actor,
        canonical_view_id=route1["canonical_view_id"],
    )
    sibling = submit_inline(
        registry,
        "publish-design-sibling-before-route1-delete",
        publish_payload(
            local_id="lart-design-sibling",
            local_binding_id="bind-design-sibling",
            canonical_id=route1["canonical_resource_id"],
            base_revision=route1["accepted_canonical_record_revision"],
            base_digest=route1["accepted_full_content_digest"],
            route_scope="design_thinking",
            title="designsurvivortoken",
        ),
        actor,
    )
    acknowledge_publish_grant(
        registry,
        actor,
        canonical_view_id=sibling["canonical_view_id"],
    )

    submit_inline(
        registry,
        "unregister-only-route1-sibling-binding",
        {
            "operation": "unregister_binding",
            "local_artifact_id": "lart-route1-sibling",
            "local_binding_id": "bind-route1-sibling",
            "local_record_revision": 2,
            "full_content_digest": DIGEST_A,
            "principal_user_id": actor.user_id,
            "principal_endpoint_id": actor.endpoint_id,
        },
        actor,
    )

    assert registry.search_resources(
        actor,
        query="route1retiredtoken",
    )["resources"] == []
    assert [
        item["resource_id"]
        for item in registry.search_resources(
            actor,
            query="designsurvivortoken",
        )["resources"]
    ] == [sibling["canonical_view_id"]]
    sibling_read = registry.select_current_read_binding(
        sibling["canonical_view_id"],
        actor,
        "full_text",
        expected_full_content_digest=DIGEST_A,
        expected_record_revision=sibling["accepted_canonical_record_revision"],
        expected_canonical_view_revision=sibling[
            "accepted_canonical_view_revision"
        ],
    )
    assert sibling_read.allowed is True
    catalog = registry.catalog_reconcile(actor)["items"]
    assert catalog[0]["canonical_resource_id"] == route1[
        "canonical_resource_id"
    ]
    assert catalog[0]["lifecycle_status"] == "active"
    assert {
        item["canonical_view_id"]: item["lifecycle_status"]
        for item in catalog[0]["views"]
    } == {
        sibling["canonical_view_id"]: "active",
    }
    audit_catalog = registry.catalog_reconcile(admin_principal())["items"]
    assert {
        item["canonical_view_id"]: item["lifecycle_status"]
        for item in audit_catalog[0]["views"]
    } == {
        route1["canonical_view_id"]: "active",
        sibling["canonical_view_id"]: "active",
    }


def test_move_hides_stale_view_until_republish_grant_is_acknowledged(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    created = submit_inline(
        registry,
        "publish-before-search-move",
        publish_payload(title="route1-move-search-needle"),
        actor,
    )
    acknowledge_publish_grant(registry, actor)
    assert registry.search_resources(
        actor,
        query="route1-move-search-needle",
    )["resources"]

    submit_inline(
        registry,
        "move-invalidates-search-backing",
        {
            "operation": "move_binding",
            "local_artifact_id": "lart-a",
            "local_binding_id": "bind-a",
            "local_record_revision": 2,
            "full_content_digest": DIGEST_A,
            "source_binding_id": created["source_binding_id"],
            "principal_user_id": actor.user_id,
            "principal_endpoint_id": actor.endpoint_id,
            "binding_display": "renamed/AGENTS.md",
        },
        actor,
    )
    assert registry.search_resources(
        actor,
        query="route1-move-search-needle",
    )["resources"] == []
    moved_read = registry.select_current_read_binding(
        created["canonical_view_id"],
        actor,
        "full_text",
        expected_full_content_digest=DIGEST_A,
        expected_record_revision=created["accepted_canonical_record_revision"],
        expected_canonical_view_revision=created[
            "accepted_canonical_view_revision"
        ],
    )
    assert moved_read.allowed is False
    assert moved_read.reason == "artifact_view_discovery_not_granted"

    refreshed = submit_inline(
        registry,
        "republish-after-search-move",
        publish_payload(
            canonical_id=created["canonical_resource_id"],
            base_revision=created["accepted_canonical_record_revision"],
            base_digest=created["accepted_full_content_digest"],
            local_record_revision=2,
            artifact_view_revision=2,
            title="route1-move-search-needle",
        ),
        actor,
    )
    assert refreshed["canonical_resource_id"] == created[
        "canonical_resource_id"
    ]
    assert registry.search_resources(
        actor,
        query="route1-move-search-needle",
    )["resources"] == []
    pending_read = registry.select_current_read_binding(
        refreshed["canonical_view_id"],
        actor,
        "full_text",
        expected_full_content_digest=DIGEST_A,
        expected_record_revision=refreshed["accepted_canonical_record_revision"],
        expected_canonical_view_revision=refreshed[
            "accepted_canonical_view_revision"
        ],
    )
    assert pending_read.allowed is False
    assert pending_read.reason == "artifact_view_discovery_not_granted"
    acknowledge_publish_grant(
        registry,
        actor,
        canonical_view_id=refreshed["canonical_view_id"],
    )
    assert [
        item["resource_id"]
        for item in registry.search_resources(
            actor,
            query="route1-move-search-needle",
        )["resources"]
    ] == [refreshed["canonical_view_id"]]
    restored_read = registry.select_current_read_binding(
        refreshed["canonical_view_id"],
        actor,
        "full_text",
        expected_full_content_digest=DIGEST_A,
        expected_record_revision=refreshed["accepted_canonical_record_revision"],
        expected_canonical_view_revision=refreshed[
            "accepted_canonical_view_revision"
        ],
    )
    assert restored_read.allowed is True
    assert restored_read.local_record_revision == 2
    assert restored_read.source_binding_revision == 2


def test_move_reactivates_a_previously_unregistered_source_binding(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    created = submit_inline(registry, "cmd-create", publish_payload(), actor)
    unregister = {
        "operation": "unregister_binding",
        "local_artifact_id": "lart-a",
        "local_binding_id": "bind-a",
        "local_record_revision": 2,
        "full_content_digest": DIGEST_A,
        "principal_user_id": actor.user_id,
        "principal_endpoint_id": actor.endpoint_id,
    }
    removed = submit_inline(
        registry,
        "cmd-unregister-before-move",
        unregister,
        actor,
    )
    move = {
        "operation": "move_binding",
        "local_artifact_id": "lart-a",
        "local_binding_id": "bind-a",
        "local_record_revision": 3,
        "full_content_digest": DIGEST_A,
        "source_binding_id": created["source_binding_id"],
        "principal_user_id": actor.user_id,
        "principal_endpoint_id": actor.endpoint_id,
        "binding_display": "renamed/AGENTS.md",
    }
    moved = submit_inline(
        registry,
        "cmd-move-after-unregister",
        move,
        actor,
    )
    assert registry.catalog_reconcile(actor)["items"] == []
    record = registry.catalog_reconcile(admin_principal())["items"][0]
    binding = record["source_bindings"][0]

    assert removed["binding_action"] == "unregistered"
    assert moved["action"] == "move"
    assert moved["binding_action"] == "bound"
    assert binding["binding_status"] == "active"
    assert binding["binding_revision"] == moved["binding_revision"]
    assert binding["binding_revision"] == removed["binding_revision"] + 1


def test_local_command_and_central_receipt_share_exact_binding_without_revision_drift(tmp_path: Path) -> None:
    source = tmp_path / "AGENTS.md"
    source.write_text("# Rules", encoding="utf-8")
    local = LocalArtifactRegistry(tmp_path / "home")
    local_principal = ArtifactPrincipal("gz1270", "endpoint-a")
    handle = local.resolve_or_register(
        ArtifactObservation(
            local_principal,
            "workspace_file",
            "repo:test",
            str(source),
            "AGENTS.md",
        ),
        stable_full_file_version(source),
        ArtifactRouteClaim("project_context_assets", "project_rule", {}),
    )
    route_view = local.upsert_route_view(
        handle,
        ArtifactRouteView(
            route_scope="project_context_assets",
            scope_ref="workspace:w",
            projection={
                "resource_id": handle.local_artifact_id,
                "title": "Rules",
                "source": {
                    "metadata": {
                        "identity_kind": "local_artifact",
                        "local_artifact_id": handle.local_artifact_id,
                    }
                },
                "access": {
                    "discover": ["user:gz1270"],
                    "read": ["workspace:w"],
                },
            },
        ),
    )
    command_handle = local.enqueue_command(
        handle,
        "publish_manifest",
        local_principal,
        {
            "bytes_hashed": source.stat().st_size,
            "file_size": source.stat().st_size,
            "visibility": "project",
            "scope_ref": "workspace:w",
            "canonical_key": "artifact-a",
            "artifact_view_id": route_view["artifact_view_id"],
            "artifact_view_revision": route_view["view_revision"],
            "route_scope": route_view["route_scope"],
            "view_scope_ref": route_view["scope_ref"],
            "manifest": {
                "title": "Rules",
                "route_scope": route_view["route_scope"],
            },
            "read_operations": ["summary", "full_text"],
            "read_principals": ["gz1270"],
            "read_scopes": ["workspace:w"],
            "acl_version": 1,
            "scope_lifecycle_epoch": 1,
        },
    )
    command = local.get_command(command_handle.command_id)
    assert command is not None
    central = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    central.submit_command(
        command["command_id"],
        command["command_payload_hash"],
        command["operation"],
        command["payload"],
        actor,
    )

    receipt = central.process_submitted_command(command["command_id"], actor)
    local.apply_terminal_receipt(receipt)
    record = local.get_record(handle.local_artifact_id)

    assert receipt["local_artifact_id"] == handle.local_artifact_id
    assert receipt["local_binding_id"] == handle.binding_id
    assert receipt["accepted_local_record_revision"] == handle.record_revision
    assert record["record_revision"] == handle.record_revision
    assert record["canonical_binding"]["canonical_resource_id"] == receipt["canonical_resource_id"]


def test_superseded_publish_receipt_does_not_poison_pending_unregister(
    tmp_path: Path,
) -> None:
    source = tmp_path / "AGENTS.md"
    source.write_text("# Rules", encoding="utf-8")
    local = LocalArtifactRegistry(tmp_path / "home")
    local_principal = ArtifactPrincipal("gz1270", "endpoint-a")
    handle = local.resolve_or_register(
        ArtifactObservation(
            local_principal,
            "workspace_file",
            "repo:test",
            str(source),
            "AGENTS.md",
        ),
        stable_full_file_version(source),
        ArtifactRouteClaim(
            "project_context_assets",
            "project_rule",
            {},
        ),
    )
    route_view = local.upsert_route_view(
        handle,
        ArtifactRouteView(
            route_scope="project_context_assets",
            scope_ref="workspace:w",
            projection={
                "resource_id": handle.local_artifact_id,
                "title": "Rules",
                "source": {
                    "metadata": {
                        "identity_kind": "local_artifact",
                        "local_artifact_id": handle.local_artifact_id,
                    }
                },
                "access": {
                    "discover": ["user:gz1270"],
                    "read": ["workspace:w"],
                },
            },
        ),
    )
    publish = local.enqueue_command(
        handle,
        "publish_manifest",
        local_principal,
        {
            "bytes_hashed": source.stat().st_size,
            "file_size": source.stat().st_size,
            "visibility": "project",
            "scope_ref": "workspace:w",
            "canonical_key": "artifact-delete-race",
            "artifact_view_id": route_view["artifact_view_id"],
            "artifact_view_revision": route_view["view_revision"],
            "route_scope": route_view["route_scope"],
            "view_scope_ref": route_view["scope_ref"],
            "manifest": {
                "title": "Rules",
                "route_scope": route_view["route_scope"],
            },
            "read_operations": ["summary", "full_text"],
            "read_principals": ["gz1270"],
            "read_scopes": ["workspace:w"],
            "acl_version": 1,
            "scope_lifecycle_epoch": 1,
        },
    )
    missing_handle, unregister = local.ensure_missing_with_unregister(
        handle,
        local_principal,
        {
            "operation": "unregister_binding",
            "binding_display": "AGENTS.md",
            "reason": "deleted_before_publish_receipt",
            "does_not_include_raw_text": True,
        },
    )
    assert missing_handle.record_revision == handle.record_revision + 1

    central = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    publish_command = local.get_command(publish.command_id)
    assert publish_command is not None
    central.submit_command(
        publish.command_id,
        publish.command_payload_hash,
        "publish_manifest",
        publish_command["payload"],
        actor,
    )
    publish_receipt = central.process_submitted_command(
        publish.command_id,
        actor,
    )
    historical_application = local.apply_terminal_receipt(
        publish_receipt
    )
    assert historical_application["local_projection_status"] == (
        "skipped_superseded"
    )
    assert historical_application["local_projection_reason"] == (
        "newer_local_record_revision_preserved"
    )
    assert local.apply_terminal_receipt(historical_application) == (
        historical_application
    )
    after_historical_publish = local.get_record(handle.local_artifact_id)
    assert after_historical_publish is not None
    assert after_historical_publish["lifecycle_status"] == "missing"
    assert after_historical_publish["record_revision"] == missing_handle.record_revision
    assert after_historical_publish["canonical_binding"][
        "canonical_resource_id"
    ] == ""
    assert local.get_command(publish.command_id)["status"] == "completed"

    unregister_command = local.get_command(unregister.command_id)
    assert unregister_command is not None
    central.submit_command(
        unregister.command_id,
        unregister.command_payload_hash,
        "unregister_binding",
        unregister_command["payload"],
        actor,
    )
    unregister_receipt = central.process_submitted_command(
        unregister.command_id,
        actor,
    )
    unregister_application = local.apply_terminal_receipt(
        unregister_receipt
    )
    assert unregister_application["local_projection_status"] == "applied"
    assert local.apply_terminal_receipt(unregister_application) == (
        unregister_application
    )
    converged = local.get_record(handle.local_artifact_id)
    assert converged is not None
    assert converged["lifecycle_status"] == "missing"
    assert converged["canonical_binding"]["canonical_resource_id"] == (
        publish_receipt["canonical_resource_id"]
    )
    assert converged["canonical_binding"]["status"] == "unregistered"


def test_multi_scope_read_grants_coexist_and_withdraw_isolated_scope(tmp_path: Path) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    owner = principal(scopes=("workspace:w", "project:a", "project:b"))
    created = submit_inline(
        registry,
        "publish",
        publish_payload(visibility="private"),
        owner,
    )

    def grant(scope_ref: str, command_id: str) -> dict:
        payload = {
            "operation": "grant_read_access",
            "canonical_resource_id": created["canonical_resource_id"],
            "canonical_view_id": created["canonical_view_id"],
            "expected_canonical_view_revision": created[
                "accepted_canonical_view_revision"
            ],
            "route_scope": created["route_scope"],
            "expected_canonical_record_revision": created["accepted_canonical_record_revision"],
            "expected_full_content_digest": created["accepted_full_content_digest"],
            "scope_ref": scope_ref,
            "expected_acl_version": 1,
            "expected_scope_lifecycle_epoch": 1,
            "read_operations": ["summary", "full_text"],
            "expected_grant_id": "",
            "expected_grant_revision": 0,
            "initiating_source_binding_id": created["source_binding_id"],
            "initiating_endpoint_installation": prepared_installation_proof(
                created,
                owner,
                scope_ref,
                ["summary", "full_text"],
            ),
            "basis_playbook_resource_id": "playbook-a",
            "basis_playbook_revision": 1,
            "basis_playbook_grant_id": f"playbook-{scope_ref}",
        }
        return submit_inline(registry, command_id, payload, owner)

    grant_a = grant("project:a", "grant-a")
    grant_b = grant("project:b", "grant-b")
    grants = registry.list_read_grants(created["canonical_resource_id"], owner)
    assert {item["scope_ref"] for item in grants} == {
        "owner:gz1270",
        "project:a",
        "project:b",
    }
    reader_a = principal("gz2001", "reader-a", scopes=("project:a",))
    reader_b = principal("gz2002", "reader-b", scopes=("project:b",))
    selected_a = registry.select_current_read_binding(
        created["canonical_view_id"], reader_a, "full_text",
        expected_full_content_digest=created["accepted_full_content_digest"],
        expected_record_revision=created["accepted_canonical_record_revision"],
        expected_canonical_view_revision=created[
            "accepted_canonical_view_revision"
        ],
    )
    selected_b = registry.select_current_read_binding(
        created["canonical_view_id"], reader_b, "full_text",
        expected_full_content_digest=created["accepted_full_content_digest"],
        expected_record_revision=created["accepted_canonical_record_revision"],
        expected_canonical_view_revision=created[
            "accepted_canonical_view_revision"
        ],
    )
    assert selected_a.grant_id == grant_a["grant_id"]
    assert selected_b.grant_id == grant_b["grant_id"]
    assert selected_a.governed_scope_ref == "owner:gz1270"
    assert selected_a.grant_scope_ref == "project:a"
    assert selected_b.governed_scope_ref == "owner:gz1270"
    assert selected_b.grant_scope_ref == "project:b"
    reader_a_snapshot = registry.catalog_reconcile(reader_a, limit=1)
    assert [
        item["canonical_resource_id"]
        for item in reader_a_snapshot["items"]
    ] == [created["canonical_resource_id"]]

    withdrawn = submit_inline(
        registry,
        "withdraw-a",
        {
            "operation": "withdraw_read_access",
            "canonical_resource_id": created["canonical_resource_id"],
            "canonical_view_id": created["canonical_view_id"],
            "expected_canonical_view_revision": created[
                "accepted_canonical_view_revision"
            ],
            "route_scope": created["route_scope"],
            "scope_ref": "project:a",
            "expected_grant_id": grant_a["grant_id"],
            "expected_grant_revision": grant_a["grant_revision"],
        },
        owner,
    )
    assert withdrawn["grant_revision"] == grant_a["grant_revision"] + 1
    assert not registry.select_current_read_binding(
        created["canonical_view_id"], reader_a, "full_text",
        expected_full_content_digest=created["accepted_full_content_digest"],
        expected_record_revision=created["accepted_canonical_record_revision"],
        expected_canonical_view_revision=created[
            "accepted_canonical_view_revision"
        ],
    ).allowed
    replayed = registry.catalog_reconcile(
        reader_a,
        limit=1,
        catalog_snapshot_id=reader_a_snapshot["catalog_snapshot_id"],
    )
    assert replayed["items"] == []
    assert registry.select_current_read_binding(
        created["canonical_view_id"], reader_b, "full_text",
        expected_full_content_digest=created["accepted_full_content_digest"],
        expected_record_revision=created["accepted_canonical_record_revision"],
        expected_canonical_view_revision=created[
            "accepted_canonical_view_revision"
        ],
    ).allowed


def test_read_grant_exact_acl_lifecycle_and_version_are_fail_closed(tmp_path: Path) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    owner = principal(scopes=("workspace:w", "project:a"))
    created = submit_inline(
        registry,
        "publish",
        publish_payload(visibility="private"),
        owner,
    )
    base = {
        "operation": "grant_read_access",
        "canonical_resource_id": created["canonical_resource_id"],
        "canonical_view_id": created["canonical_view_id"],
        "expected_canonical_view_revision": created[
            "accepted_canonical_view_revision"
        ],
        "route_scope": created["route_scope"],
        "expected_canonical_record_revision": created["accepted_canonical_record_revision"],
        "expected_full_content_digest": created["accepted_full_content_digest"],
        "scope_ref": "project:a",
        "expected_acl_version": 1,
        "expected_scope_lifecycle_epoch": 1,
        "read_operations": ["full_text"],
        "initiating_source_binding_id": created["source_binding_id"],
        "initiating_endpoint_installation": prepared_installation_proof(
            created,
            owner,
            "project:a",
            ["full_text"],
        ),
    }
    assert submit_inline(
        registry,
        "stale-version",
        {**base, "expected_canonical_record_revision": 99},
        owner,
    )["terminal_status"] == "conflict"
    stale_acl_owner = AuthenticatedArtifactPrincipal(
        owner.user_id, owner.endpoint_id, owner.scope_grants, owner.maintainer_scopes,
        False, {**owner.scope_acl_versions, "project:a": 2}, owner.scope_lifecycle_epochs,
    )
    with pytest.raises(CentralArtifactPermissionDenied, match="acl_stale"):
        submit_inline(registry, "stale-acl", base, stale_acl_owner)
    stale_lifecycle_owner = AuthenticatedArtifactPrincipal(
        owner.user_id, owner.endpoint_id, owner.scope_grants, owner.maintainer_scopes,
        False, owner.scope_acl_versions, {**owner.scope_lifecycle_epochs, "project:a": 2},
    )
    with pytest.raises(CentralArtifactPermissionDenied, match="lifecycle_stale"):
        submit_inline(registry, "stale-life", base, stale_lifecycle_owner)


def test_loose_installed_flag_cannot_acknowledge_a_read_binding(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    owner = principal(scopes=("workspace:w", "project:a"))
    created = submit_inline(
        registry,
        "publish",
        publish_payload(visibility="private"),
        owner,
    )
    forged = {
        "operation": "grant_read_access",
        "canonical_resource_id": created["canonical_resource_id"],
        "canonical_view_id": created["canonical_view_id"],
        "expected_canonical_view_revision": created[
            "accepted_canonical_view_revision"
        ],
        "route_scope": created["route_scope"],
        "expected_canonical_record_revision": created[
            "accepted_canonical_record_revision"
        ],
        "expected_full_content_digest": created[
            "accepted_full_content_digest"
        ],
        "scope_ref": "project:a",
        "expected_acl_version": 1,
        "expected_scope_lifecycle_epoch": 1,
        "read_operations": ["full_text"],
        "expected_grant_id": "",
        "expected_grant_revision": 0,
        "initiating_source_binding_id": created["source_binding_id"],
        "initiating_endpoint_installation": {
            "installed": True,
            "source_binding_id": created["source_binding_id"],
            "source_binding_revision": created["binding_revision"],
            "local_record_revision": created[
                "accepted_local_record_revision"
            ],
            "full_content_digest": created[
                "accepted_full_content_digest"
            ],
        },
    }

    with pytest.raises(CentralArtifactConflict, match="unknown_field"):
        registry.submit_command(
            "forged-installation",
            command_payload_hash(forged),
            "grant_read_access",
            forged,
            owner,
        )
    with pytest.raises(CentralArtifactConflict, match="not_found"):
        registry.get_status("forged-installation", owner)


def test_terminal_receipt_skips_newer_route_view_for_same_record_revision(
    tmp_path: Path,
) -> None:
    source = tmp_path / "AGENTS.md"
    source.write_text("# Rules", encoding="utf-8")
    local = LocalArtifactRegistry(tmp_path / "home")
    local_principal = ArtifactPrincipal("gz1270", "endpoint-a")
    handle = local.resolve_or_register(
        ArtifactObservation(
            local_principal,
            "workspace_file",
            "repo:test",
            str(source),
            "AGENTS.md",
        ),
        stable_full_file_version(source),
        ArtifactRouteClaim(
            "project_context_assets",
            "project_rule",
            {},
        ),
    )
    first_view = local.upsert_route_view(
        handle,
        ArtifactRouteView(
            route_scope="project_context_assets",
            scope_ref="workspace:w",
            projection={
                "resource_id": handle.local_artifact_id,
                "title": "Rules v1",
                "source": {
                    "metadata": {
                        "identity_kind": "local_artifact",
                        "local_artifact_id": handle.local_artifact_id,
                    }
                },
                "access": {
                    "discover": ["user:gz1270"],
                    "read": ["workspace:w"],
                },
            },
        ),
    )
    publish = local.enqueue_command(
        handle,
        "publish_manifest",
        local_principal,
        {
            "bytes_hashed": source.stat().st_size,
            "file_size": source.stat().st_size,
            "visibility": "project",
            "scope_ref": "workspace:w",
            "canonical_key": "artifact-route-view-race",
            "artifact_view_id": first_view["artifact_view_id"],
            "artifact_view_revision": first_view["view_revision"],
            "route_scope": first_view["route_scope"],
            "view_scope_ref": first_view["scope_ref"],
            "manifest": {
                "title": "Rules v1",
                "route_scope": first_view["route_scope"],
            },
            "read_operations": ["summary", "full_text"],
            "read_principals": ["gz1270"],
            "read_scopes": ["workspace:w"],
            "acl_version": 1,
            "scope_lifecycle_epoch": 1,
        },
    )
    command = local.get_command(publish.command_id)
    assert command is not None
    central = CentralArtifactRegistry(tmp_path / "central")
    actor = principal()
    central.submit_command(
        publish.command_id,
        publish.command_payload_hash,
        "publish_manifest",
        command["payload"],
        actor,
    )
    receipt = central.process_submitted_command(publish.command_id, actor)

    newer_view = local.upsert_route_view(
        handle,
        ArtifactRouteView(
            route_scope="project_context_assets",
            scope_ref="workspace:w",
            projection={
                "resource_id": handle.local_artifact_id,
                "title": "Rules v2",
                "source": {
                    "metadata": {
                        "identity_kind": "local_artifact",
                        "local_artifact_id": handle.local_artifact_id,
                    }
                },
                "access": {
                    "discover": ["user:gz1270"],
                    "read": ["workspace:w"],
                },
            },
        ),
    )
    assert newer_view["view_revision"] == first_view["view_revision"] + 1
    assert newer_view["source_record_revision"] == first_view[
        "source_record_revision"
    ]

    applied = local.apply_terminal_receipt(receipt)

    assert applied["local_projection_status"] == "skipped_superseded"
    assert applied["local_projection_reason"] == (
        "newer_local_artifact_view_revision_preserved"
    )
    assert local.get_route_view(first_view["artifact_view_id"])[
        "view_revision"
    ] == newer_view["view_revision"]


def test_private_artifact_search_partitions_follow_exact_active_scope_grants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    owner = principal(scopes=("workspace:w", "project:a"))
    reader = principal(
        "reader",
        "endpoint-reader",
        scopes=("project:a",),
    )
    created = submit_inline(
        registry,
        "publish-private-searchable",
        publish_payload(
            visibility="private",
            title="shared-private-search-needle",
        ),
        owner,
    )
    acknowledge_publish_grant(registry, owner)

    assert registry.search_resources(
        reader,
        query="shared-private-search-needle",
    )["resources"] == []


    operations = ["summary", "full_text"]
    grant_payload = {
        "operation": "grant_read_access",
        "canonical_resource_id": created["canonical_resource_id"],
        "canonical_view_id": created["canonical_view_id"],
        "expected_canonical_view_revision": created[
            "accepted_canonical_view_revision"
        ],
        "route_scope": created["route_scope"],
        "expected_canonical_record_revision": created[
            "accepted_canonical_record_revision"
        ],
        "expected_full_content_digest": created[
            "accepted_full_content_digest"
        ],
        "scope_ref": "project:a",
        "expected_acl_version": 1,
        "expected_scope_lifecycle_epoch": 1,
        "read_operations": operations,
        "expected_grant_id": "",
        "expected_grant_revision": 0,
        "initiating_source_binding_id": created["source_binding_id"],
        "initiating_endpoint_installation": prepared_installation_proof(
            created,
            owner,
            "project:a",
            operations,
        ),
    }
    registry.submit_command(
        "grant-private-searchable",
        command_payload_hash(grant_payload),
        "grant_read_access",
        grant_payload,
        owner,
    )
    append_change = registry._append_change

    def fail_after_partition_refresh(*_args, **_kwargs):
        raise RuntimeError("injected-after-grant-partition-refresh")

    monkeypatch.setattr(
        registry,
        "_append_change",
        fail_after_partition_refresh,
    )
    with pytest.raises(
        RuntimeError,
        match="injected-after-grant-partition-refresh",
    ):
        registry.process_submitted_command(
            "grant-private-searchable",
            owner,
        )
    assert registry.search_resources(
        reader,
        query="shared-private-search-needle",
    )["resources"] == []

    monkeypatch.setattr(registry, "_append_change", append_change)
    granted = registry.process_submitted_command(
        "grant-private-searchable",
        owner,
    )
    assert [
        item["title"]
        for item in registry.search_resources(
            reader,
            query="shared-private-search-needle",
        )["resources"]
    ] == ["shared-private-search-needle"]
    stale_acl_reader = AuthenticatedArtifactPrincipal(
        user_id=reader.user_id,
        endpoint_id=reader.endpoint_id,
        scope_grants=reader.scope_grants,
        maintainer_scopes=reader.maintainer_scopes,
        is_admin=False,
        scope_acl_versions={
            **reader.scope_acl_versions,
            "project:a": 2,
        },
        scope_lifecycle_epochs=reader.scope_lifecycle_epochs,
    )
    stale_lifecycle_reader = AuthenticatedArtifactPrincipal(
        user_id=reader.user_id,
        endpoint_id=reader.endpoint_id,
        scope_grants=reader.scope_grants,
        maintainer_scopes=reader.maintainer_scopes,
        is_admin=False,
        scope_acl_versions=reader.scope_acl_versions,
        scope_lifecycle_epochs={
            **reader.scope_lifecycle_epochs,
            "project:a": 2,
        },
    )
    for stale_reader in (stale_acl_reader, stale_lifecycle_reader):
        searched = registry.search_resources(
            stale_reader,
            query="shared-private-search-needle",
        )
        assert searched["resources"] == []
        assert searched["candidate_scanned"] == 0
        assert registry.get_visible_resource(
            created["canonical_view_id"], stale_reader
        ) is None

    withdrawn = submit_inline(
        registry,
        "withdraw-private-searchable",
        {
            "operation": "withdraw_read_access",
            "canonical_resource_id": created["canonical_resource_id"],
            "canonical_view_id": created["canonical_view_id"],
            "expected_canonical_view_revision": created[
                "accepted_canonical_view_revision"
            ],
            "route_scope": created["route_scope"],
            "scope_ref": "project:a",
            "expected_grant_id": granted["grant_id"],
            "expected_grant_revision": granted["grant_revision"],
        },
        owner,
    )
    assert withdrawn["terminal_status"] == "completed"
    assert registry.search_resources(
        reader,
        query="shared-private-search-needle",
    )["resources"] == []
