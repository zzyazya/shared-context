from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sqlite3
import threading
import time

import pytest

from shared_context.contracts.artifact_access import (
    artifact_read_grant_directive_digest,
    artifact_read_grant_id,
)
from shared_context.central.broker import TeamBroker
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    ResourceManifest,
    ResourceSource,
)
from shared_context.contracts.http_client import post_json
from shared_context.plugin.artifact_registry import (
    ArtifactObservation,
    ArtifactPrincipal,
    ArtifactRouteClaim,
    LocalArtifactRegistry,
    stable_full_file_version,
)
from shared_context.plugin.owner_endpoint import (
    OwnerLocalSidecar,
    owner_read_payload_hash,
    sign_owner_read_capability,
)
from shared_context.plugin.source_reader import LocalSourceReader
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.central_client import HttpTeamBrokerClient
from shared_context.plugin.state import LocalState


def owner_artifact(
    tmp_path: Path,
    *,
    content: str = "# Rules\nexact owner content",
):
    home = tmp_path / "owner-home"
    team = tmp_path / "team"
    project = tmp_path / "project"
    project.mkdir()
    source = project / "AGENTS.md"
    source.write_text(content, encoding="utf-8")
    state = LocalState(home, team)
    owner = state.register_identity("gz1001", team_id="weiguang")
    workspace = state.enable_workspace(project)
    policies = state.get_policies()
    policies.route_enabled = False
    state.save_policies(policies)
    registry = LocalArtifactRegistry(home)
    version = stable_full_file_version(source)
    handle = registry.resolve_or_register(
        ArtifactObservation(
            ArtifactPrincipal(owner.user_id, owner.local_device_id),
            "workspace_file",
            "repo:test",
            str(source),
            "AGENTS.md",
        ),
        version,
        ArtifactRouteClaim("project_context_assets", "project_rule", {}),
    )
    scope_ref = f"workspace:{workspace.workspace_id}"
    acl_version = 1
    scope_lifecycle_epoch = 1
    canonical_resource_id = "cart_owner_test"
    canonical_view_id = "cview_owner_test"
    canonical_view_revision = 1
    route_scope = "project_context_assets"
    grant_id = artifact_read_grant_id(
        owner.user_id,
        canonical_resource_id,
        canonical_view_id,
        scope_ref,
    )
    resource = ResourceManifest(
        resource_id=handle.local_artifact_id,
        resource_type="project_rule",
        title="Rules",
        description="Project rules",
        owner_user_id=owner.user_id,
        space="workspace",
        workspace_id=workspace.workspace_id,
        visibility="workspace",
        source=ResourceSource(
            source_type="local_artifact",
            locator="",
            path_display="AGENTS.md",
            relative_path="AGENTS.md",
            owner_endpoint_id=owner.local_device_id,
            last_known_hash=version.full_content_digest,
            metadata={
                "identity_kind": "local_artifact",
                "local_artifact_id": handle.local_artifact_id,
                "artifact_record_revision": handle.record_revision,
                "binding_id": handle.binding_id,
                "full_version_digest": version.full_content_digest,
                "canonical_resource_id": canonical_resource_id,
                "canonical_view_id": canonical_view_id,
                "canonical_view_revision": canonical_view_revision,
                "grant_scope_ref": scope_ref,
                "grant_acl_version": acl_version,
                "grant_scope_lifecycle_epoch": scope_lifecycle_epoch,
                "artifact_grant_id": grant_id,
                "artifact_grant_revision": 1,
            },
        ),
        content_strategy=ContentStrategy(
            mode="source_read",
            max_bytes=32768,
            allowed_load_modes=["summary", "search", "line_range", "full_text"],
        ),
        access=AccessPolicy(
            discover=[f"workspace:{workspace.workspace_id}"],
            read=[f"workspace:{workspace.workspace_id}"],
            publish_state="shared",
        ),
        content_index=ContentIndex(summary="Project rules"),
        status="shared",
    )
    stored_view = state.upsert_artifact_view(
        handle,
        route_scope=route_scope,
        scope_ref=scope_ref,
        resource=resource,
    )
    artifact_view_id = str(stored_view["artifact_view_id"])
    artifact_view_revision = int(stored_view["view_revision"])
    command = registry.enqueue_command(
        handle,
        "publish_manifest",
        ArtifactPrincipal(owner.user_id, owner.local_device_id),
        {
            "manifest": {"route_scope": route_scope},
            "route_scope": route_scope,
            "view_scope_ref": scope_ref,
            "artifact_view_id": artifact_view_id,
            "read_scopes": [scope_ref],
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
            "artifact_view_id": artifact_view_id,
            "accepted_artifact_view_revision": artifact_view_revision,
            "route_scope": route_scope,
            "view_scope_ref": scope_ref,
            "accepted_canonical_record_revision": 1,
            "accepted_full_content_digest": version.full_content_digest,
            "local_artifact_id": handle.local_artifact_id,
            "local_binding_id": handle.binding_id,
            "accepted_local_record_revision": handle.record_revision,
            "source_binding_id": "source-binding-owner-test",
            "binding_revision": 1,
            "read_grant_id": grant_id,
            "read_grant_revision": 1,
            "read_grant_scope_ref": scope_ref,
            "binding_action": "created",
            "change_cursor": 1,
            "completed_at": "2026-01-01T00:00:00Z",
        }
    )
    directive_digest = artifact_read_grant_directive_digest(
        grant_id=grant_id,
        grant_revision=1,
        canonical_resource_id=canonical_resource_id,
        canonical_view_id=canonical_view_id,
        canonical_view_revision=canonical_view_revision,
        artifact_view_id=artifact_view_id,
        expected_artifact_view_revision=artifact_view_revision,
        route_scope=route_scope,
        governed_scope_ref=scope_ref,
        source_binding_id="source-binding-owner-test",
        owner_endpoint_id=owner.local_device_id,
        scope_ref=scope_ref,
        acl_version=acl_version,
        scope_lifecycle_epoch=scope_lifecycle_epoch,
        operations=["summary", "search", "line_range", "full_text"],
        expected_source_binding_revision=1,
        expected_local_record_revision=handle.record_revision,
        expected_full_content_digest=version.full_content_digest,
    )
    exact_view = {
        "canonical_resource_id": canonical_resource_id,
        "canonical_view_id": canonical_view_id,
        "canonical_view_revision": canonical_view_revision,
        "artifact_view_id": artifact_view_id,
        "artifact_view_revision": artifact_view_revision,
        "route_scope": route_scope,
        "governed_scope_ref": scope_ref,
    }
    registry.install_scope_read_grant(
        handle,
        grant_id=grant_id,
        grant_revision=1,
        **exact_view,
        source_binding_id="source-binding-owner-test",
        source_binding_revision=1,
        scope_ref=scope_ref,
        acl_version=acl_version,
        scope_lifecycle_epoch=scope_lifecycle_epoch,
        operations=["summary", "search", "line_range", "full_text"],
        directive_digest=directive_digest,
        command_id="install-owner-test-grant",
        command_payload_hash=directive_digest,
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
    state.store.write_json(home / "auth.json", {"token": "owner-token"})
    central_resource = deepcopy(state.find_resource(artifact_view_id))
    assert central_resource is not None
    central_resource.resource_id = canonical_view_id
    endpoint = {
        "endpoint_id": owner.local_device_id,
        "owner_user_id": owner.user_id,
        "token": "owner-token",
        "url": "http://owner.invalid",
    }
    requester = Identity("gz1002", "requester-endpoint", team_id="weiguang")
    broker = TeamBroker(team)
    return (
        home,
        team,
        registry,
        handle,
        version,
        central_resource,
        endpoint,
        requester,
        broker,
    )


def make_capability(fixture, request: dict, operation: str, nonce: str) -> dict:
    _, _, _, _, _, resource, endpoint, requester, broker = fixture
    return broker._artifact_owner_read_capability(
        endpoint,
        resource,
        requester,
        operation,
        request,
        nonce,
    )


def test_authorized_read_uses_only_preinstalled_exact_scope_grant(tmp_path: Path) -> None:
    fixture = owner_artifact(tmp_path)
    home, team, registry, handle, version, _, _, requester, _ = fixture
    with sqlite3.connect(registry.db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM artifact_scope_grants").fetchone()[0] == 1
    request = {"load_mode": "full_text"}
    capability = make_capability(fixture, request, "full_text", "nonce-first-read")
    assert capability["schema_version"] == "owner_read_capability.v3"
    assert capability["canonical_resource_id"] == "cart_owner_test"
    assert capability["canonical_view_id"] == "cview_owner_test"
    assert capability["canonical_view_revision"] == 1
    assert capability["artifact_view_id"].startswith("aview_")
    assert capability["artifact_view_revision"] == 1
    assert capability["route_scope"] == "project_context_assets"
    assert "artifact_route_scope" not in capability

    result = OwnerLocalSidecar(home, team).read_resource_content(capability, request)

    assert result.status == "readable_now"
    assert result.resource_id == "cview_owner_test"
    assert result.content_hash == version.full_content_digest
    assert "exact owner content" in result.content
    with sqlite3.connect(registry.db_path) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM artifact_scope_grants").fetchall()
    assert len(rows) == 1
    assert rows[0]["local_artifact_id"] == handle.local_artifact_id
    assert rows[0]["scope_ref"].startswith("workspace:")
    assert rows[0]["state"] == "active"
    assert "full_text" in rows[0]["operations_json"]
    assert rows[0]["full_content_digest"] == version.full_content_digest

    replay = OwnerLocalSidecar(home, team).read_resource_content(capability, request)
    assert replay.status == "forbidden"
    assert replay.reason == "owner_read_capability_replayed"


def test_owner_slice_pages_and_searches_the_entire_authorized_file(
    tmp_path: Path,
) -> None:
    lines = [
        f"owner-line-{index:04d} design history"
        + (" REMOTE_LATE_TARGET" if index == 1700 else "")
        for index in range(1, 2301)
    ]
    fixture = owner_artifact(tmp_path, content="\n".join(lines))
    home, team, *_ = fixture
    owner = OwnerLocalSidecar(home, team)

    first_request = {
        "operation": "full_text",
        "query": "",
        "start_line": 1,
        "line_count": 500,
        "max_results": 20,
    }
    first = owner.read_resource_slice(
        make_capability(
            fixture,
            first_request,
            "full_text",
            "long-first-page",
        ),
        first_request,
    )
    assert first["status"] == "readable_now"
    assert first["content_complete"] is False
    assert first["next_start_line"] == first["end_line"] + 1
    assert first["source_total_bytes"] > 32768

    late_request = {
        "operation": "line_range",
        "query": "",
        "start_line": 1699,
        "line_count": 3,
        "max_results": 20,
    }
    late = owner.read_resource_slice(
        make_capability(
            fixture,
            late_request,
            "line_range",
            "long-late-range",
        ),
        late_request,
    )
    assert late["lines"][1] == {
        "line_number": 1700,
        "text": lines[1699],
    }

    search_request = {
        "operation": "search",
        "query": "REMOTE_LATE_TARGET",
        "start_line": 1,
        "line_count": 80,
        "max_results": 20,
    }
    searched = owner.read_resource_slice(
        make_capability(
            fixture,
            search_request,
            "search",
            "long-whole-source-search",
        ),
        search_request,
    )
    assert searched["search_complete"] is True
    assert searched["matches"] == [
        {"line_number": 1700, "text": lines[1699]}
    ]


def test_central_binding_read_emits_only_v3_exact_view_capability(
    tmp_path: Path,
    monkeypatch,
) -> None:
    fixture = owner_artifact(tmp_path)
    _, _, _, _, _, _, endpoint, requester, broker = fixture
    request = {"load_mode": "full_text"}
    reference = make_capability(
        fixture,
        request,
        "full_text",
        "reference-capability",
    )
    broker.register_owner_endpoint(
        endpoint["endpoint_id"],
        endpoint["owner_user_id"],
        url=endpoint["url"],
        token=endpoint["token"],
    )
    captured: dict = {}

    def fake_post(_url, payload, **_kwargs):
        captured.update(payload["capability"])
        return {
            "status": "readable_now",
            "resource_id": reference["canonical_view_id"],
            "content_hash": reference["full_content_digest"],
            "content": "exact owner content",
        }

    monkeypatch.setattr("shared_context.central.broker.post_json", fake_post)
    binding = {
        "allowed": True,
        "owner_user_id": endpoint["owner_user_id"],
        "owner_endpoint_id": endpoint["endpoint_id"],
        "canonical_resource_id": reference["canonical_resource_id"],
        "canonical_view_id": reference["canonical_view_id"],
        "canonical_view_revision": reference["canonical_view_revision"],
        "artifact_view_id": reference["artifact_view_id"],
        "artifact_view_revision": reference["artifact_view_revision"],
        "route_scope": reference["route_scope"],
        "local_artifact_id": reference["local_artifact_id"],
        "local_record_revision": reference["artifact_record_revision"],
        "local_binding_id": reference["binding_id"],
        "full_content_digest": reference["full_content_digest"],
        "governed_scope_ref": reference["governed_scope_ref"],
        "grant_scope_ref": reference["grant_scope_ref"],
        "acl_version": reference["acl_version"],
        "scope_lifecycle_epoch": reference["scope_lifecycle_epoch"],
        "grant_id": reference["artifact_grant_id"],
        "grant_revision": reference["artifact_grant_revision"],
    }

    result = broker.read_authorized_artifact_binding(
        binding,
        requester,
        operation="full_text",
        nonce="central-binding-capability",
    )

    assert result["status"] == "readable_now"
    assert captured["schema_version"] == "owner_read_capability.v3"
    for field in (
        "canonical_resource_id",
        "canonical_view_id",
        "canonical_view_revision",
        "artifact_view_id",
        "artifact_view_revision",
        "route_scope",
    ):
        assert captured[field] == reference[field]
    assert "artifact_route_scope" not in captured


def test_owner_binding_mismatch_is_reported_as_retryable_sync_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    fixture = owner_artifact(tmp_path)
    _, _, _, _, _, _, endpoint, requester, broker = fixture
    reference = make_capability(
        fixture,
        {"load_mode": "full_text"},
        "full_text",
        "reference-capability",
    )
    broker.register_owner_endpoint(
        endpoint["endpoint_id"],
        endpoint["owner_user_id"],
        url=endpoint["url"],
        token=endpoint["token"],
    )

    monkeypatch.setattr(
        "shared_context.central.broker.post_json",
        lambda *_args, **_kwargs: {
            "status": "forbidden",
            "resource_id": reference["canonical_view_id"],
            "reason": (
                "owner_read_capability_artifact_binding_mismatch"
            ),
        },
    )
    binding = {
        "allowed": True,
        "owner_user_id": endpoint["owner_user_id"],
        "owner_endpoint_id": endpoint["endpoint_id"],
        "canonical_resource_id": reference["canonical_resource_id"],
        "canonical_view_id": reference["canonical_view_id"],
        "canonical_view_revision": reference["canonical_view_revision"],
        "artifact_view_id": reference["artifact_view_id"],
        "artifact_view_revision": reference["artifact_view_revision"],
        "route_scope": reference["route_scope"],
        "local_artifact_id": reference["local_artifact_id"],
        "local_record_revision": reference["artifact_record_revision"],
        "local_binding_id": reference["binding_id"],
        "full_content_digest": reference["full_content_digest"],
        "governed_scope_ref": reference["governed_scope_ref"],
        "grant_scope_ref": reference["grant_scope_ref"],
        "acl_version": reference["acl_version"],
        "scope_lifecycle_epoch": reference["scope_lifecycle_epoch"],
        "grant_id": reference["artifact_grant_id"],
        "grant_revision": reference["artifact_grant_revision"],
    }

    result = broker.read_authorized_artifact_binding(
        binding,
        requester,
        operation="full_text",
        nonce="central-binding-sync-state",
    )

    assert result == {
        "status": "stale",
        "resource_id": reference["canonical_view_id"],
        "operation": "full_text",
        "reason": "artifact_source_version_synchronizing",
        "retryable": True,
        "retry_after_seconds": 5,
        "indexed_summary_available": True,
        "next_action": "refresh_resource_search",
    }
    assert "binding_mismatch" not in str(result)


def test_http_client_preserves_closed_sync_state_for_context_pack(
    monkeypatch,
) -> None:
    client = HttpTeamBrokerClient(
        "http://127.0.0.1:1",
        token="broker-token",
    )
    resource_id = "cview_syncing"
    monkeypatch.setattr(
        client,
        "_authenticated_post",
        lambda *_args, **_kwargs: {
            "status": "stale",
            "resource_id": resource_id,
            "operation": "full_text",
            "reason": "artifact_source_version_synchronizing",
            "retryable": True,
            "retry_after_seconds": 5,
            "indexed_summary_available": True,
            "next_action": "refresh_resource_search",
        },
    )

    result = client.read_through(
        resource_id,
        Identity("gz1002", "endpoint-reader", "team"),
        load_mode="full_text",
        expected_canonical_record_revision=1,
        expected_full_content_digest="sha256:" + "a" * 64,
        expected_canonical_view_revision=1,
    )

    assert result.status == "stale"
    assert result.resource_id == resource_id
    assert result.reason == "artifact_source_version_synchronizing"
    assert result.source_boundary == (
        "indexed_summary_while_source_syncs"
    )


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("binding_id", "bind_forged"),
        ("canonical_resource_id", "cart_forged"),
        ("canonical_view_id", "cview_forged"),
        ("canonical_view_revision", 999),
        ("artifact_view_id", "aview_forged"),
        ("artifact_view_revision", 999),
        ("route_scope", "design_thinking"),
        ("artifact_record_revision", 999),
        ("full_content_digest", "sha256:" + "f" * 64),
        ("acl_version", "acl:forged"),
        ("governed_scope_ref", "workspace:forged"),
        ("requester_team_id", "other-team"),
        ("audience_endpoint_id", "other-owner-endpoint"),
        ("issuer_endpoint_id", "other-owner-endpoint"),
    ],
)
def test_signed_exact_binding_or_scope_tampering_is_rejected(
    tmp_path: Path,
    field: str,
    replacement: object,
) -> None:
    fixture = owner_artifact(tmp_path)
    home, team, _, _, _, _, _, _, _ = fixture
    request = {"load_mode": "full_text"}
    capability = make_capability(fixture, request, "full_text", f"nonce-{field}")
    capability[field] = replacement
    capability["signature"] = sign_owner_read_capability(capability, "owner-token")

    result = OwnerLocalSidecar(home, team).read_resource_content(capability, request)

    assert result.status == "forbidden"


@pytest.mark.parametrize(
    "field",
    [
        "canonical_view_id",
        "canonical_view_revision",
        "artifact_view_id",
        "artifact_view_revision",
        "route_scope",
    ],
)
def test_exact_view_capability_fields_are_mandatory(
    tmp_path: Path,
    field: str,
) -> None:
    fixture = owner_artifact(tmp_path)
    home, team, _, _, _, _, _, _, _ = fixture
    request = {"load_mode": "full_text"}
    capability = make_capability(fixture, request, "full_text", f"missing-{field}")
    capability.pop(field)
    capability["signature"] = sign_owner_read_capability(
        capability,
        "owner-token",
    )

    result = OwnerLocalSidecar(home, team).read_resource_content(
        capability,
        request,
    )

    assert result.status == "forbidden"
    assert field in result.reason


def test_signature_request_hash_expiry_and_direct_request_fail_closed(tmp_path: Path) -> None:
    fixture = owner_artifact(tmp_path)
    home, team, _, _, _, _, _, _, _ = fixture
    request = {
        "operation": "search",
        "query": "owner",
        "start_line": 1,
        "line_count": 80,
        "max_results": 20,
    }
    capability = make_capability(fixture, request, "search", "nonce-security")

    bad_signature = deepcopy(capability)
    bad_signature["signature"] = "hmac-sha256:" + "0" * 64
    assert OwnerLocalSidecar(home, team).read_resource_slice(bad_signature, request)["status"] == "forbidden"

    tampered_request = {**request, "query": "forged"}
    mismatch = OwnerLocalSidecar(home, team).read_resource_slice(capability, tampered_request)
    assert mismatch["reason"] == "owner_read_capability_request_mismatch"

    expired = deepcopy(capability)
    expired["nonce"] = "nonce-expired"
    expired["issued_at_epoch"] = int(time.time()) - 31
    expired["expires_at_epoch"] = int(time.time()) - 1
    expired["request_hash"] = owner_read_payload_hash(request)
    expired["signature"] = sign_owner_read_capability(expired, "owner-token")
    assert OwnerLocalSidecar(home, team).read_resource_slice(expired, request)["reason"] == "owner_read_capability_expired"

    legacy = deepcopy(capability)
    legacy["schema_version"] = "owner_read_capability.v2"
    legacy["nonce"] = "nonce-legacy-schema"
    legacy["signature"] = sign_owner_read_capability(legacy, "owner-token")
    assert (
        OwnerLocalSidecar(home, team)
        .read_resource_slice(legacy, request)["reason"]
        == "owner_read_capability_schema_invalid"
    )

    direct = OwnerLocalSidecar(home, team).read_resource_slice({}, request)
    assert direct["status"] == "forbidden"
    assert direct["reason"] == "owner_read_capability_signature_required"


def test_owner_policy_and_post_discovery_source_version_are_enforced(tmp_path: Path) -> None:
    fixture = owner_artifact(tmp_path)
    home, team, registry, handle, _, _, _, _, _ = fixture
    state = LocalState(home, team)
    request = {"load_mode": "full_text"}
    capability = make_capability(fixture, request, "full_text", "nonce-policy")
    policies = state.get_policies()
    policies.owner_read_through_enabled = False
    state.save_policies(policies)

    denied = OwnerLocalSidecar(home, team).read_resource_content(capability, request)

    assert denied.status == "forbidden"
    assert denied.reason == "artifact_read_through_policy_disabled"

    policies.owner_read_through_enabled = True
    state.save_policies(policies)
    changed_capability = make_capability(fixture, request, "full_text", "nonce-source-changed")
    Path(registry.resolve_locator(handle.local_artifact_id, handle.binding_id)).write_text(
        "# Rules\nchanged after discovery",
        encoding="utf-8",
    )

    changed = OwnerLocalSidecar(home, team).read_resource_content(changed_capability, request)

    assert changed.status == "forbidden"
    assert changed.reason == "owner_read_source_version_changed"


def test_owner_rechecks_exact_view_binding_after_read(
    tmp_path: Path,
    monkeypatch,
) -> None:
    fixture = owner_artifact(tmp_path)
    home, team, registry, _, _, _, _, _, _ = fixture
    request = {"load_mode": "full_text"}
    capability = make_capability(
        fixture,
        request,
        "full_text",
        "nonce-post-read-view-change",
    )
    original = LocalSourceReader.read_source_resource

    def read_then_change_view(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        with sqlite3.connect(registry.db_path) as db:
            db.execute(
                """UPDATE artifact_canonical_views
                   SET canonical_view_revision=canonical_view_revision+1"""
            )
        return result

    monkeypatch.setattr(
        LocalSourceReader,
        "read_source_resource",
        read_then_change_view,
    )

    result = OwnerLocalSidecar(home, team).read_resource_content(
        capability,
        request,
    )

    assert result.status == "forbidden"
    assert result.reason == "owner_read_artifact_view_changed"


def test_http_body_requester_is_ignored_and_capability_is_mandatory(tmp_path: Path) -> None:
    fixture = owner_artifact(tmp_path)
    home, team, registry, _, _, _, _, requester, _ = fixture
    request = {"load_mode": "summary"}
    capability = make_capability(fixture, request, "summary", "nonce-http-principal")
    server = make_sidecar_server("127.0.0.1", 0, home, team, token="owner-token")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        result = post_json(
            base_url + "/owner/read",
            {
                "capability": capability,
                "request": request,
                "requester_user_id": "gz9999",
                "requester_endpoint_id": "forged-endpoint",
            },
            token="owner-token",
        )
        direct = post_json(
            base_url + "/owner/read",
            {
                "resource_id": capability["local_artifact_id"],
                "requester_user_id": requester.user_id,
                "load_mode": "summary",
            },
            token="owner-token",
        )
    finally:
        server.shutdown()
        server.server_close()

    assert result["status"] == "readable_now"
    assert direct["status"] == "forbidden"
    with sqlite3.connect(registry.db_path) as db:
        rows = db.execute(
            "SELECT state, operations_json FROM artifact_scope_grants"
        ).fetchall()
    assert rows == [("active", '["full_text","line_range","search","summary"]')]
