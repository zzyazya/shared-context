from __future__ import annotations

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
    withdrawn = registry.withdraw_command("cmd-stale", actor)
    assert withdrawn["terminal_status"] == "cancelled"
    assert registry.get_terminal_receipt("cmd-stale", actor) == withdrawn

    second = publish_payload(
        local_id="lart-b",
        digest=DIGEST_B,
        canonical_id=created["canonical_resource_id"],
        title="stale update",
    )
    registry.submit_command("cmd-review", command_payload_hash(second), "publish_manifest", second, actor)
    assert registry.process_submitted_command("cmd-review", actor)["status"] == "review_required"
    resolved = registry.resolve_review("cmd-review", "accept", maintainer)
    assert resolved["terminal_status"] == "completed"
    assert resolved["accepted_canonical_record_revision"] == 2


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
    revoked = registry.resolve_review("cmd-revoke", "accept", actor)

    assert revoked["terminal_status"] == "completed"
    assert revoked["binding_action"] == "revoked"
    assert revoked["accepted_canonical_record_revision"] == 2
    assert registry.catalog_reconcile(actor)["items"][0]["lifecycle_status"] == "revoked"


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
    assert stale_binding_grant.reason == "artifact_read_through_grant_missing"
    assert selected.allowed is True
    assert selected.local_binding_id == "bind-a"
    assert selected.local_record_revision == 2
    assert selected.source_binding_revision == 2
    assert regression_receipt["terminal_status"] == "conflict"
    assert regression_receipt["reason"] == "local_artifact_revision_regressed"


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
    record = registry.catalog_reconcile(actor)["items"][0]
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
