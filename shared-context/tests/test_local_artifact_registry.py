from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path

import pytest

from shared_context.contracts.artifact_access import (
    artifact_read_grant_directive_digest,
    artifact_read_grant_id,
)
from shared_context.plugin.artifact_registry import (
    ArtifactHandle,
    ArtifactObservation,
    ArtifactPermissionDenied,
    ArtifactPrincipal,
    ArtifactRecordConflict,
    ArtifactRouteClaim,
    ArtifactRouteView,
    LocalArtifactRegistry,
    stable_full_file_snapshot,
    stable_full_file_version,
)


def observation(path: Path, *, display: str | None = None) -> ArtifactObservation:
    return ArtifactObservation(
        principal=ArtifactPrincipal("gz1270", "endpoint-a"),
        resolver_kind="workspace_file",
        source_namespace_id="repo:test",
        locator=str(path),
        binding_display=display or path.name,
    )


def exact_route_view(
    registry: LocalArtifactRegistry,
    handle: ArtifactHandle,
    *,
    route_scope: str,
    scope_ref: str,
    title: str,
) -> dict[str, object]:
    return registry.upsert_route_view(
        handle,
        ArtifactRouteView(
            route_scope=route_scope,
            scope_ref=scope_ref,
            projection={
                "resource_id": handle.local_artifact_id,
                "title": title,
                "source": {
                    "metadata": {
                        "identity_kind": "local_artifact",
                        "local_artifact_id": handle.local_artifact_id,
                    }
                },
                "access": {
                    "discover": ["user:gz1270"],
                    "read": ["user:gz1270"],
                },
            },
        ),
    )


def bind_exact_canonical_view(
    registry: LocalArtifactRegistry,
    handle: ArtifactHandle,
    view: dict[str, object],
    *,
    canonical_resource_id: str,
    canonical_view_id: str,
    canonical_record_revision: int = 1,
    canonical_view_revision: int = 1,
    source_binding_id: str = "source-binding-a",
    source_binding_revision: int = 1,
) -> None:
    principal = ArtifactPrincipal("gz1270", "endpoint-a")
    command = registry.enqueue_command(
        handle,
        "publish_manifest",
        principal,
        {
            "manifest": {
                "route_scope": view["route_scope"],
                "canonical_view_revision": canonical_view_revision,
                "canonical_record_revision": canonical_record_revision,
            },
            "read_scopes": [view["scope_ref"]],
            "artifact_view_id": view["artifact_view_id"],
            "artifact_view_revision": view["view_revision"],
            "route_scope": view["route_scope"],
            "view_scope_ref": view["scope_ref"],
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
            "route_scope": view["route_scope"],
            "view_scope_ref": view["scope_ref"],
            "accepted_canonical_record_revision": canonical_record_revision,
            "accepted_full_content_digest": handle.full_content_digest,
            "local_artifact_id": handle.local_artifact_id,
            "local_binding_id": handle.binding_id,
            "accepted_local_record_revision": handle.record_revision,
            "source_binding_id": source_binding_id,
            "binding_revision": source_binding_revision,
            "read_grant_id": "agrant-test",
            "read_grant_revision": 1,
            "read_grant_scope_ref": view["scope_ref"],
            "binding_action": "created",
            "change_cursor": canonical_record_revision,
            "completed_at": "2026-01-01T00:00:00Z",
        }
    )


def test_random_identity_is_stable_for_observation_but_copy_is_new(tmp_path: Path) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "A.md"
    source.write_text("# A\nhello", encoding="utf-8")
    claim = ArtifactRouteClaim("project_context_assets", "project_rule", {"role": "project_rule"})

    first = registry.resolve_or_register(observation(source), stable_full_file_version(source), claim)
    repeated = registry.resolve_or_register(observation(source), stable_full_file_version(source), claim)
    copied = tmp_path / "A-copy.md"
    copied.write_bytes(source.read_bytes())
    copy_handle = registry.copy_as_new(observation(copied), stable_full_file_version(copied), claim)

    assert first.local_artifact_id.startswith("lart_")
    assert len(first.local_artifact_id.removeprefix("lart_")) == 32
    assert repeated.local_artifact_id == first.local_artifact_id
    assert repeated.record_revision == first.record_revision
    assert copy_handle.local_artifact_id != first.local_artifact_id


def test_resolve_detects_confirmed_rename_but_not_live_hardlink_copy(
    tmp_path: Path,
) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "old.md"
    source.write_text("same bytes", encoding="utf-8")
    claim = ArtifactRouteClaim(
        "project_context_assets",
        "project_rule",
        {"role": "project_rule"},
    )
    first = registry.resolve_or_register(
        observation(source),
        stable_full_file_version(source),
        claim,
    )

    renamed = tmp_path / "renamed.md"
    source.rename(renamed)
    moved = registry.resolve_or_register(
        observation(renamed),
        stable_full_file_version(renamed),
        claim,
    )

    assert moved.local_artifact_id == first.local_artifact_id
    assert moved.binding_id == first.binding_id
    assert moved.record_revision == first.record_revision + 1
    assert moved.resolution_action == "move_binding"

    hardlink = tmp_path / "live-copy.md"
    os.link(renamed, hardlink)
    copied = registry.resolve_or_register(
        observation(hardlink),
        stable_full_file_version(hardlink),
        claim,
    )
    assert copied.local_artifact_id != first.local_artifact_id
    assert copied.resolution_action == "created"
    assert len(registry.list_records()["items"]) == 2
    assert registry.resolve_locator(
        moved.local_artifact_id,
        moved.binding_id,
    ) == str(renamed.resolve())


def test_resolve_preserves_identity_for_case_only_rename(
    tmp_path: Path,
) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "Rules.md"
    source.write_text("same file", encoding="utf-8")
    claim = ArtifactRouteClaim(
        "project_context_assets",
        "project_rule",
        {},
    )
    first = registry.resolve_or_register(
        observation(source),
        stable_full_file_version(source),
        claim,
    )
    intermediate = tmp_path / "case-rename.tmp"
    renamed = tmp_path / "rules.md"
    source.rename(intermediate)
    intermediate.rename(renamed)

    moved = registry.resolve_or_register(
        observation(renamed),
        stable_full_file_version(renamed),
        claim,
    )

    assert moved.local_artifact_id == first.local_artifact_id
    assert moved.binding_id == first.binding_id
    assert moved.resolution_action == "move_binding"
    assert len(registry.list_records()["items"]) == 1


def test_observe_same_digest_tracks_file_identity_replacement(
    tmp_path: Path,
) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "replace.md"
    source.write_text("unchanged bytes", encoding="utf-8")
    version = stable_full_file_version(source)
    handle = registry.resolve_or_register(
        observation(source),
        version,
        ArtifactRouteClaim(
            "project_context_assets",
            "project_rule",
            {},
        ),
    )
    replacement = replace(
        version,
        file_identity_key="sha256:" + "f" * 64,
    )

    observed = registry.observe_version(handle, replacement)
    record = registry.get_record(handle.local_artifact_id)

    assert observed.record_revision == handle.record_revision + 1
    assert record is not None
    assert record["source_version"]["file_identity_key"] == (
        "sha256:" + "f" * 64
    )


def test_full_digest_covers_tail_and_excerpt_stays_bounded(tmp_path: Path) -> None:
    source = tmp_path / "large.md"
    prefix = b"x" * (1024 * 1024 + 17)
    source.write_bytes(prefix + b"A")
    first, excerpt = stable_full_file_snapshot(source, excerpt_bytes=128)
    source.write_bytes(prefix + b"B")
    second = stable_full_file_version(source)

    assert first.bytes_hashed == first.file_size == len(prefix) + 1
    assert len(excerpt) == 128
    assert first.full_content_digest != second.full_content_digest


def test_full_digest_checks_cancellation_between_file_chunks(
    tmp_path: Path,
) -> None:
    source = tmp_path / "large.md"
    source.write_bytes(b"x" * (4 * 1024 * 1024))
    checks = 0

    def cancel_during_hash() -> None:
        nonlocal checks
        checks += 1
        if checks >= 5:
            raise RuntimeError("injected_hash_cancellation")

    with pytest.raises(RuntimeError, match="hash_cancellation"):
        stable_full_file_snapshot(
            source,
            excerpt_bytes=128,
            cancel_check=cancel_during_hash,
        )

    assert checks == 5


def test_move_preserves_identity_and_route_claims_merge_without_locator_leak(tmp_path: Path) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "old.md"
    source.write_text("hello", encoding="utf-8")
    first = registry.resolve_or_register(
        observation(source, display="old.md"),
        stable_full_file_version(source),
        ArtifactRouteClaim("project_context_assets", "project_workflow", {}),
    )
    renamed = tmp_path / "new.md"
    source.rename(renamed)
    moved = registry.move_binding(first, observation(renamed, display="new.md"), "move_event")
    merged = registry.attach_route_claim(
        moved,
        ArtifactRouteClaim("design_thinking", "artifact_member", {"document_role": "subsystem_spec"}),
    )
    record = registry.get_record(first.local_artifact_id)

    assert record is not None
    assert merged.local_artifact_id == first.local_artifact_id
    assert set(record["route_claims"]) == {"project_context_assets", "design_thinking"}
    serialized = json.dumps(record, ensure_ascii=False)
    assert str(renamed.resolve()) not in serialized
    assert "locator" not in serialized
    assert registry.resolve_locator(first.local_artifact_id, moved.binding_id) == str(renamed.resolve())


def test_route_view_revision_ignores_observation_times_but_tracks_semantics_and_selector(
    tmp_path: Path,
) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "view.md"
    source.write_text("v1", encoding="utf-8")
    handle = registry.resolve_or_register(
        observation(source),
        stable_full_file_version(source),
        ArtifactRouteClaim("project_context_assets", "project_rule", {}),
    )

    def projection(
        *,
        title: str = "Project rules",
        principals: list[str] | None = None,
        timestamp: str,
    ) -> dict:
        allowed = principals or ["user:gz1270"]
        return {
            "resource_id": handle.local_artifact_id,
            "title": title,
            "created_at": timestamp,
            "updated_at": timestamp,
            "source": {
                "last_seen_at": timestamp,
                "metadata": {
                    "identity_kind": "local_artifact",
                    "local_artifact_id": handle.local_artifact_id,
                },
            },
            "quality": {"last_verified_at": timestamp},
            "access": {"discover": allowed, "read": allowed},
            "content_index": {"summary": title},
        }

    first = registry.upsert_route_view(
        handle,
        ArtifactRouteView(
            "project_context_assets",
            "workspace:w",
            projection(timestamp="2026-01-01T00:00:00Z"),
        ),
    )
    time_only = registry.upsert_route_view(
        handle,
        ArtifactRouteView(
            "project_context_assets",
            "workspace:w",
            projection(timestamp="2026-01-02T00:00:00Z"),
        ),
    )
    acl_changed = registry.upsert_route_view(
        handle,
        ArtifactRouteView(
            "project_context_assets",
            "workspace:w",
            projection(
                principals=["user:gz1270", "workspace:w"],
                timestamp="2026-01-03T00:00:00Z",
            ),
        ),
    )
    content_changed = registry.upsert_route_view(
        handle,
        ArtifactRouteView(
            "project_context_assets",
            "workspace:w",
            projection(
                title="Project rules v2",
                principals=["user:gz1270", "workspace:w"],
                timestamp="2026-01-04T00:00:00Z",
            ),
        ),
    )
    sibling_scope = registry.upsert_route_view(
        handle,
        ArtifactRouteView(
            "project_context_assets",
            "workspace:other",
            projection(
                title="Project rules v2",
                principals=["user:gz1270", "workspace:w"],
                timestamp="2026-01-04T00:00:00Z",
            ),
        ),
    )
    route_handle = registry.attach_route_claim(
        handle,
        ArtifactRouteClaim("design_thinking", "design_artifact", {}),
    )
    sibling_route = registry.upsert_route_view(
        route_handle,
        ArtifactRouteView(
            "design_thinking",
            "workspace:w",
            projection(
                title="Project rules v2",
                principals=["user:gz1270", "workspace:w"],
                timestamp="2026-01-04T00:00:00Z",
            ),
        ),
    )

    assert time_only["artifact_view_id"] == first["artifact_view_id"]
    assert time_only["view_revision"] == first["view_revision"] == 1
    assert acl_changed["view_revision"] == 2
    assert content_changed["view_revision"] == 3
    assert sibling_scope["artifact_view_id"] != first["artifact_view_id"]
    assert sibling_scope["view_revision"] == 1
    assert sibling_route["artifact_view_id"] != first["artifact_view_id"]
    assert sibling_route["route_scope"] == "design_thinking"
    assert sibling_route["view_revision"] == 1


def test_read_through_grant_is_exact_version_and_fail_closed(tmp_path: Path) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "grant.md"
    source.write_text("v1", encoding="utf-8")
    handle = registry.resolve_or_register(
        observation(source),
        stable_full_file_version(source),
        ArtifactRouteClaim("project_context_assets", "project_rule", {}),
    )
    canonical_id = "cart_test"
    canonical_view_id = "cview_project"
    scope_ref = "workspace:w"
    view = exact_route_view(
        registry,
        handle,
        route_scope="project_context_assets",
        scope_ref=scope_ref,
        title="Project rules",
    )
    bind_exact_canonical_view(
        registry,
        handle,
        view,
        canonical_resource_id=canonical_id,
        canonical_view_id=canonical_view_id,
    )
    exact_view = {
        "canonical_resource_id": canonical_id,
        "canonical_view_id": canonical_view_id,
        "canonical_view_revision": 1,
        "artifact_view_id": str(view["artifact_view_id"]),
        "artifact_view_revision": int(view["view_revision"]),
        "route_scope": "project_context_assets",
        "governed_scope_ref": scope_ref,
    }
    grant_id = artifact_read_grant_id(
        "gz1270", canonical_id, canonical_view_id, scope_ref
    )
    directive_digest = artifact_read_grant_directive_digest(
        grant_id=grant_id,
        grant_revision=1,
        canonical_resource_id=canonical_id,
        canonical_view_id=canonical_view_id,
        canonical_view_revision=1,
        artifact_view_id=str(view["artifact_view_id"]),
        expected_artifact_view_revision=exact_view[
            "artifact_view_revision"
        ],
        route_scope="project_context_assets",
        governed_scope_ref=scope_ref,
        source_binding_id="source-binding-a",
        owner_endpoint_id="endpoint-a",
        scope_ref=scope_ref,
        acl_version=1,
        scope_lifecycle_epoch=1,
        operations=["summary", "full_text"],
        expected_source_binding_revision=1,
        expected_local_record_revision=handle.record_revision,
        expected_full_content_digest=handle.full_content_digest,
    )
    with pytest.raises(ArtifactPermissionDenied, match="policy_disabled"):
        registry.install_scope_read_grant(
            handle,
            grant_id=grant_id,
            grant_revision=1,
            **exact_view,
            source_binding_id="source-binding-a",
            source_binding_revision=1,
            scope_ref=scope_ref,
            acl_version=1,
            scope_lifecycle_epoch=1,
            operations=["summary", "full_text"],
            directive_digest=directive_digest,
            command_id="grant-command",
            command_payload_hash="sha256:" + "c" * 64,
            workspace_index_enabled=True,
            artifact_index_enabled=True,
            owner_read_through_enabled=False,
        )

    prepared = registry.install_scope_read_grant(
        handle,
        grant_id=grant_id,
        grant_revision=1,
        **exact_view,
        source_binding_id="source-binding-a",
        source_binding_revision=1,
        scope_ref=scope_ref,
        acl_version=1,
        scope_lifecycle_epoch=1,
        operations=["summary", "full_text"],
        directive_digest=directive_digest,
        command_id="grant-command",
        command_payload_hash="sha256:" + "c" * 64,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    not_yet_active = registry.authorize_read(
        handle.local_artifact_id,
        "full_text",
        scope_ref,
        1,
        1,
        grant_id,
        1,
        **exact_view,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    registry.activate_scope_read_grant(
        grant_id=grant_id,
        grant_revision=1,
        **exact_view,
        directive_digest=directive_digest,
    )
    allowed = registry.authorize_read(
        handle.local_artifact_id,
        "full_text",
        scope_ref,
        1,
        1,
        grant_id,
        1,
        **exact_view,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    advanced_view = exact_route_view(
        registry,
        handle,
        route_scope="project_context_assets",
        scope_ref=scope_ref,
        title="Project rules v2",
    )
    stale_view_grant = registry.authorize_read(
        handle.local_artifact_id,
        "full_text",
        scope_ref,
        1,
        1,
        grant_id,
        1,
        **exact_view,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    wrong_acl = registry.authorize_read(
        handle.local_artifact_id,
        "full_text",
        scope_ref,
        2,
        1,
        grant_id,
        1,
        **exact_view,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    bare_selector = registry.authorize_read(
        handle.local_artifact_id,
        "full_text",
        scope_ref,
        1,
        1,
        grant_id,
        1,
        canonical_resource_id="",
        canonical_view_id="",
        canonical_view_revision=0,
        artifact_view_id="",
        artifact_view_revision=0,
        route_scope="",
        governed_scope_ref="",
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    source.write_text("v2", encoding="utf-8")
    changed = registry.observe_version(handle, stable_full_file_version(source))
    stale = registry.authorize_read(
        changed.local_artifact_id,
        "full_text",
        scope_ref,
        1,
        1,
        grant_id,
        1,
        **exact_view,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )

    assert prepared["installation_state"] == "prepared"
    assert prepared["canonical_view_id"] == canonical_view_id
    assert prepared["artifact_view_id"] == view["artifact_view_id"]
    assert not_yet_active.allowed is False
    assert allowed.allowed is True
    assert allowed.canonical_view_id == canonical_view_id
    assert allowed.artifact_view_id == view["artifact_view_id"]
    assert advanced_view["view_revision"] == view["view_revision"] + 1
    assert stale_view_grant.allowed is False
    assert wrong_acl.allowed is False
    assert bare_selector.reason == "artifact_exact_view_required"
    assert stale.allowed is False


def test_sibling_canonical_view_grant_cannot_authorize_another_route_view(
    tmp_path: Path,
) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "sibling.md"
    source.write_text("shared base", encoding="utf-8")
    handle = registry.resolve_or_register(
        observation(source),
        stable_full_file_version(source),
        ArtifactRouteClaim("project_context_assets", "project_rule", {}),
    )
    handle = registry.attach_route_claim(
        handle,
        ArtifactRouteClaim("design_thinking", "artifact_member", {}),
    )
    scope_ref = "workspace:shared"
    canonical_id = "cart_shared"
    route1_view = exact_route_view(
        registry,
        handle,
        route_scope="project_context_assets",
        scope_ref=scope_ref,
        title="Route 1",
    )
    design_view = exact_route_view(
        registry,
        handle,
        route_scope="design_thinking",
        scope_ref=scope_ref,
        title="Design",
    )
    bind_exact_canonical_view(
        registry,
        handle,
        route1_view,
        canonical_resource_id=canonical_id,
        canonical_view_id="cview_route1",
    )
    bind_exact_canonical_view(
        registry,
        handle,
        design_view,
        canonical_resource_id=canonical_id,
        canonical_view_id="cview_design",
    )
    design_exact = {
        "canonical_resource_id": canonical_id,
        "canonical_view_id": "cview_design",
        "canonical_view_revision": 1,
        "artifact_view_id": str(design_view["artifact_view_id"]),
        "artifact_view_revision": int(design_view["view_revision"]),
        "route_scope": "design_thinking",
        "governed_scope_ref": scope_ref,
    }
    grant_id = artifact_read_grant_id(
        "gz1270", canonical_id, "cview_design", scope_ref
    )
    directive_digest = artifact_read_grant_directive_digest(
        grant_id=grant_id,
        grant_revision=1,
        canonical_resource_id=canonical_id,
        canonical_view_id="cview_design",
        canonical_view_revision=1,
        artifact_view_id=str(design_view["artifact_view_id"]),
        expected_artifact_view_revision=int(design_view["view_revision"]),
        route_scope="design_thinking",
        governed_scope_ref=scope_ref,
        source_binding_id="source-binding-a",
        owner_endpoint_id="endpoint-a",
        scope_ref=scope_ref,
        acl_version=1,
        scope_lifecycle_epoch=1,
        operations=["full_text"],
        expected_source_binding_revision=1,
        expected_local_record_revision=handle.record_revision,
        expected_full_content_digest=handle.full_content_digest,
    )
    registry.install_scope_read_grant(
        handle,
        grant_id=grant_id,
        grant_revision=1,
        **design_exact,
        source_binding_id="source-binding-a",
        source_binding_revision=1,
        scope_ref=scope_ref,
        acl_version=1,
        scope_lifecycle_epoch=1,
        operations=["full_text"],
        directive_digest=directive_digest,
        command_id="grant-design",
        command_payload_hash=directive_digest,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    registry.activate_scope_read_grant(
        grant_id=grant_id,
        grant_revision=1,
        **design_exact,
        directive_digest=directive_digest,
    )
    design_allowed = registry.authorize_read(
        handle.local_artifact_id,
        "full_text",
        scope_ref,
        1,
        1,
        grant_id,
        1,
        **design_exact,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    route1_denied = registry.authorize_read(
        handle.local_artifact_id,
        "full_text",
        scope_ref,
        1,
        1,
        grant_id,
        1,
        canonical_resource_id=canonical_id,
        canonical_view_id="cview_route1",
        canonical_view_revision=1,
        artifact_view_id=str(route1_view["artifact_view_id"]),
        artifact_view_revision=int(route1_view["view_revision"]),
        route_scope="project_context_assets",
        governed_scope_ref=scope_ref,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )

    bind_exact_canonical_view(
        registry,
        handle,
        design_view,
        canonical_resource_id=canonical_id,
        canonical_view_id="cview_design",
        canonical_record_revision=2,
        canonical_view_revision=2,
        source_binding_revision=2,
    )
    stale_cview = registry.authorize_read(
        handle.local_artifact_id,
        "full_text",
        scope_ref,
        1,
        1,
        grant_id,
        1,
        **design_exact,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )

    assert design_allowed.allowed is True
    assert route1_denied.allowed is False
    assert route1_denied.reason == "artifact_grant_missing"
    assert stale_cview.allowed is False


def test_command_receipt_is_idempotent_and_operation_checked(tmp_path: Path) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "command.md"
    source.write_text("command", encoding="utf-8")
    principal = ArtifactPrincipal("gz1270", "endpoint-a")
    handle = registry.resolve_or_register(
        observation(source),
        stable_full_file_version(source),
        ArtifactRouteClaim("project_context_assets", "project_rule", {}),
    )
    with pytest.raises(ArtifactRecordConflict, match="protected_field_conflict"):
        registry.enqueue_command(handle, "publish_manifest", principal, {"local_artifact_id": "spoofed"})
    view = exact_route_view(
        registry,
        handle,
        route_scope="project_context_assets",
        scope_ref="owner:gz1270",
        title="Command view",
    )
    command = registry.enqueue_command(
        handle,
        "publish_manifest",
        principal,
        {
            "operation": "publish_manifest",
            "bytes_hashed": 7,
            "file_size": 7,
            "manifest": {"route_scope": "project_context_assets"},
            "read_scopes": ["owner:gz1270"],
            "artifact_view_id": view["artifact_view_id"],
            "artifact_view_revision": view["view_revision"],
        },
    )
    command_payload = registry.get_command(command.command_id)["payload"]
    receipt = {
        "command_id": command.command_id,
        "command_payload_hash": command.command_payload_hash,
        "terminal_status": "completed",
        "action": "create",
        "canonical_resource_id": "cart_test",
        "canonical_view_id": "cview_test",
        "accepted_canonical_view_revision": 1,
        "artifact_view_id": command_payload["artifact_view_id"],
        "accepted_artifact_view_revision": command_payload[
            "artifact_view_revision"
        ],
        "route_scope": command_payload["route_scope"],
        "view_scope_ref": command_payload["view_scope_ref"],
        "accepted_canonical_record_revision": 1,
        "accepted_full_content_digest": handle.full_content_digest,
        "local_artifact_id": handle.local_artifact_id,
        "local_binding_id": handle.binding_id,
        "accepted_local_record_revision": handle.record_revision,
        "source_binding_id": "source-binding-a",
        "binding_revision": 1,
        "read_grant_id": "agrant-command",
        "read_grant_revision": 1,
        "read_grant_scope_ref": command_payload["view_scope_ref"],
        "binding_action": "created",
        "change_cursor": 1,
        "completed_at": "2026-01-01T00:00:00Z",
    }
    removed_alias = dict(receipt)
    removed_alias["status"] = removed_alias.pop("terminal_status")
    with pytest.raises(
        ArtifactRecordConflict,
        match="removed_status_alias",
    ):
        registry.apply_terminal_receipt(removed_alias)
    assert registry.get_receipt(command.command_id) is None

    first = registry.apply_terminal_receipt(receipt)
    replay = registry.apply_terminal_receipt(first)

    assert first == replay
    assert first["sync_cursor"] == 1
    assert registry.list_receipts()["items"] == [first]
    record = registry.get_record(handle.local_artifact_id)
    assert command_payload["artifact_view_revision"] == 1
    assert record["canonical_binding"]["status"] == "bound"
    assert record["canonical_views"][view["artifact_view_id"]][
        "artifact_view_revision"
    ] == 1
    assert record["record_revision"] == handle.record_revision


def test_reconcile_same_digest_stale_bound_views_recovers_cross_route_revision_drift(
    tmp_path: Path,
) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "sand-design.md"
    source.write_text("# Sand System\nstable content\n", encoding="utf-8")
    version = stable_full_file_version(source)
    principal = ArtifactPrincipal("gz1270", "endpoint-a")

    # Route A (design_thinking) registers, creates a route view, publishes, and binds.
    handle_v1 = registry.resolve_or_register(
        observation(source),
        version,
        ArtifactRouteClaim("design_thinking", "artifact_member", {"role": "current_spec"}),
    )
    view_v1 = exact_route_view(
        registry,
        handle_v1,
        route_scope="design_thinking",
        scope_ref="scope:project-1",
        title="Sand System",
    )
    cmd_v1 = registry.enqueue_command(
        handle_v1,
        "publish_manifest",
        principal,
        {
            "operation": "publish_manifest",
            "bytes_hashed": version.bytes_hashed,
            "file_size": version.file_size,
            "visibility": "project",
            "scope_ref": "scope:project-1",
            "canonical_key": "repo:test::sand-design.md",
            "manifest": {"route_scope": "design_thinking", "title": "Sand System"},
            "read_scopes": ["scope:project-1"],
            "artifact_view_id": view_v1["artifact_view_id"],
            "artifact_view_revision": view_v1["view_revision"],
        },
    )
    registry.apply_terminal_receipt(
        {
            "command_id": cmd_v1.command_id,
            "command_payload_hash": cmd_v1.command_payload_hash,
            "terminal_status": "completed",
            "action": "create",
            "canonical_resource_id": "cart_sand",
            "canonical_view_id": "cview_sand",
            "accepted_canonical_view_revision": 1,
            "artifact_view_id": view_v1["artifact_view_id"],
            "accepted_artifact_view_revision": 1,
            "route_scope": "design_thinking",
            "view_scope_ref": "scope:project-1",
            "accepted_canonical_record_revision": 1,
            "accepted_full_content_digest": handle_v1.full_content_digest,
            "local_artifact_id": handle_v1.local_artifact_id,
            "local_binding_id": handle_v1.binding_id,
            "accepted_local_record_revision": handle_v1.record_revision,
            "source_binding_id": "sbind_sand",
            "binding_revision": 1,
            "read_grant_id": "agrant_sand",
            "read_grant_revision": 1,
            "read_grant_scope_ref": "scope:project-1",
            "binding_action": "created",
            "change_cursor": 1,
            "completed_at": "2026-01-01T00:00:00Z",
        }
    )

    # Route B claims the exact same file without changing content digest,
    # bumping artifact_records.record_revision from 1 -> 2.
    handle_v2 = registry.resolve_or_register(
        observation(source),
        version,
        ArtifactRouteClaim("other_route", "reference", {"tag": "x"}),
    )
    assert handle_v2.record_revision == 2
    before = registry.get_record(handle_v1.local_artifact_id)
    assert before["route_views"][view_v1["artifact_view_id"]]["source_record_revision"] == 1

    # Self-healing reconciliation advances the view and queues a fresh publish_manifest.
    rec1 = registry.reconcile_same_digest_stale_bound_views(principal)
    assert rec1 == {"checked": 1, "reconciled": 1, "skipped": 0}

    after = registry.get_record(handle_v1.local_artifact_id)
    updated_view = after["route_views"][view_v1["artifact_view_id"]]
    assert updated_view["source_record_revision"] == 2
    assert updated_view["view_revision"] == 2

    pending = registry.list_commands(statuses=["queued"])
    assert len(pending) == 1
    assert pending[0]["operation"] == "publish_manifest"
    assert pending[0]["payload"]["local_record_revision"] == 2
    assert pending[0]["payload"]["artifact_view_revision"] == 2
    assert pending[0]["payload"]["artifact_view_id"] == view_v1["artifact_view_id"]

    # Running reconciliation again while the command is queued is an idempotent no-op.
    rec2 = registry.reconcile_same_digest_stale_bound_views(principal)
    assert rec2["reconciled"] == 0
    assert len(registry.list_commands(statuses=["queued"])) == 1

