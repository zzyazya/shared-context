from __future__ import annotations

import threading
from pathlib import Path

from shared_context.central.artifact_registry import command_payload_hash
from shared_context.central.broker import TeamBroker
from shared_context.central.http_server import make_broker_server
from shared_context.contracts.governance import AuthenticatedPrincipal
from shared_context.contracts.http_client import post_json
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    ResourceManifest,
    ResourceSource,
)
from shared_context.contracts.selectors import exact_resource_selector
from shared_context.contracts.utils import sha256_text, to_plain
from shared_context.plugin.artifact_registry import artifact_route_view_id


ARTIFACT_REASON = "artifact_registry_command_required"
DIGEST = "sha256:" + "a" * 64


def manifest(
    resource_id: str,
    owner: Identity,
    *,
    identity_kind: str = "",
    title: str = "Generic team workflow",
    source_type: str = "generic_catalog_resource",
) -> ResourceManifest:
    metadata = {"identity_kind": identity_kind} if identity_kind else {}
    return ResourceManifest(
        resource_id=resource_id,
        resource_type="workflow",
        title=title,
        owner_user_id=owner.user_id,
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type=source_type,
            relative_path=f"resources/{resource_id}.md",
            owner_endpoint_id=owner.local_device_id,
            last_known_hash=sha256_text(resource_id),
            metadata=metadata,
        ),
        content_strategy=ContentStrategy(
            mode="reference_only",
            snapshot_policy="summary_only",
        ),
        access=AccessPolicy(
            discover=[f"team:{owner.team_id}"],
            read=[f"team:{owner.team_id}"],
            publish_state="shared",
        ),
        content_index=ContentIndex(summary="Generic summary", tags=["workflow"]),
        status="shared",
    )


def test_generic_broker_rejects_artifact_identity_and_namespace_without_breaking_resources(
    tmp_path: Path,
    monkeypatch,
) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "endpoint-owner", team_id="weiguang")

    for kind in ("local_artifact", "canonical_artifact"):
        resource_id = f"res_{kind}"
        rejected = broker.publish_resource(
            manifest(resource_id, owner, identity_kind=kind),
            owner,
        )
        assert rejected == {
            "status": "rejected",
            "resource_id": resource_id,
            "reason": ARTIFACT_REASON,
        }
        assert broker.find_resource(resource_id) is None

    for source_type in ("local_file", "owner_local_file"):
        resource_id = f"res_{source_type}"
        rejected = broker.publish_resource(
            manifest(resource_id, owner, source_type=source_type),
            owner,
        )
        assert rejected == {
            "status": "rejected",
            "resource_id": resource_id,
            "reason": ARTIFACT_REASON,
        }
        assert broker.find_resource(resource_id) is None

    for resource_id in (
        "lart_reserved",
        "aview_reserved",
        "cart_reserved",
        "cview_reserved",
    ):
        reserved = broker.publish_resource(manifest(resource_id, owner), owner)
        assert reserved["status"] == "rejected"
        assert reserved["reason"] == ARTIFACT_REASON
        assert broker.find_resource(resource_id) is None

    bypassed = manifest(
        "res_bypassed_artifact",
        owner,
        identity_kind="local_artifact",
    )
    broker.registry.upsert_resource(bypassed, owner)
    assert broker.get_resource_result(bypassed.resource_id, owner)["reason"] == ARTIFACT_REASON
    assert broker.read_through(bypassed.resource_id, owner).reason == ARTIFACT_REASON
    assert broker.read_through_slice(bypassed.resource_id, owner)["reason"] == ARTIFACT_REASON
    assert broker.revoke_resource(bypassed.resource_id, owner)["reason"] == ARTIFACT_REASON
    assert broker.find_resource(bypassed.resource_id).status != "revoked"

    generic = manifest("res_generic", owner)
    published = broker.publish_resource(generic, owner)
    assert published["status"] == "ok"
    generic_id = published["resource_id"]
    stored_generic = broker.find_resource(generic_id)
    assert stored_generic is not None
    selector = exact_resource_selector(stored_generic)
    assert broker.get_resource_result(
        generic_id,
        owner,
        exact_selector=selector,
    )["status"] == "ok"
    assert broker.read_through(
        generic_id,
        owner,
        "summary",
        exact_selector=selector,
    ).status == "summary_only"
    assert broker.read_through_slice(
        generic_id,
        owner,
        "summary",
        exact_selector=selector,
    )["status"] == "summary_only"
    assert broker.revoke_resource(generic_id, owner)["status"] == "ok"


def test_http_artifact_namespace_never_falls_back_to_generic_shadow(tmp_path: Path, monkeypatch) -> None:
    team = tmp_path / "team"
    server = make_broker_server("127.0.0.1", 0, team, token="broker-token")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    def register(user_id: str, endpoint_id: str, secret: str) -> None:
        result = post_json(
            base_url + "/owner-endpoints/register",
            {
                "endpoint_id": endpoint_id,
                "owner_user_id": user_id,
                "team_id": "weiguang",
                "token": secret,
                "status": "online",
            },
            token="broker-token",
        )
        assert result["status"] == "ok"

    def call(path: str, payload: dict, endpoint_id: str, secret: str) -> dict:
        return post_json(
            base_url + path,
            payload,
            token="broker-token",
            extra_headers={
                "X-Shared-Context-Endpoint": endpoint_id,
                "X-Shared-Context-Endpoint-Token": secret,
            },
        )

    try:
        register("gz1001", "endpoint-owner", "owner-secret")
        register("gz1002", "endpoint-outsider", "outsider-secret")
        control = server.governance_control_plane  # type: ignore[attr-defined]
        owner_auth = AuthenticatedPrincipal(
            "gz1001",
            "endpoint-owner",
            "weiguang",
        )
        owner_principal = control.artifact_principal(owner_auth)
        owner_scope_record = control.scope_directory.resolve_owner_private_scope(owner_auth)
        owner_scope = owner_scope_record.scope_ref
        artifact_view_id = artifact_route_view_id(
            "lart-owner",
            "user_distillation",
            owner_scope,
        )
        payload = {
            "operation": "publish_manifest",
            "local_artifact_id": "lart-owner",
            "local_binding_id": "bind-owner",
            "local_record_revision": 1,
            "full_content_digest": DIGEST,
            "bytes_hashed": 10,
            "file_size": 10,
            "canonical_resource_id": "",
            "base_canonical_record_revision": 0,
            "base_canonical_content_digest": "",
            "principal_user_id": "gz1001",
            "principal_endpoint_id": "endpoint-owner",
            "visibility": "private",
            "scope_ref": "",
            "canonical_key": "artifact_base_key_private-artifact",
            "artifact_view_id": artifact_view_id,
            "artifact_view_revision": 1,
            "route_scope": "user_distillation",
            "view_scope_ref": owner_scope,
            "manifest": {
                "schema_version": "artifact_manifest.v1",
                    "route_scope": "user_distillation",
                    "title": "Private canonical Artifact",
                    "resource_type": "workflow",
                    "description": "Private Artifact summary",
                    "content_strategy": "owner_read_through",
                    "does_not_include_raw_text": True,
                },
            "read_operations": ["summary", "full_text"],
            "read_principals": ["gz1001"],
            "read_scopes": [owner_scope],
            "acl_version": owner_principal.scope_acl_versions[owner_scope],
            "scope_lifecycle_epoch": owner_principal.scope_lifecycle_epochs[owner_scope],
        }
        registry = control.artifact_registry
        registry.submit_command(
            "cmd-private-artifact",
            command_payload_hash(payload),
            "publish_manifest",
            payload,
            owner_principal,
        )
        receipt = registry.process_submitted_command(
            "cmd-private-artifact",
            owner_principal,
        )
        canonical_id = receipt["canonical_resource_id"]
        canonical_view_id = receipt["canonical_view_id"]
        assert canonical_id.startswith("cart_")
        assert canonical_view_id.startswith("cview_")

        owner = Identity("gz1001", "endpoint-owner", team_id="weiguang")
        shadow = manifest(canonical_id, owner, title="GENERIC SHADOW MUST NOT WIN")
        view_shadow = manifest(
            canonical_view_id,
            owner,
            title="GENERIC VIEW SHADOW MUST NOT WIN",
        )
        generic_registry = TeamBroker(team).registry
        generic_registry.upsert_resource(shadow, owner)
        generic_registry.upsert_resource(view_shadow, owner)

        rejected_shadow = call(
            "/resources/publish",
            {"resource": to_plain(shadow), "actor": to_plain(owner)},
            "endpoint-owner",
            "owner-secret",
        )
        assert rejected_shadow["status"] == "rejected"
        assert rejected_shadow["reason"] == ARTIFACT_REASON

        outsider = Identity("gz1002", "endpoint-outsider", team_id="weiguang")
        request_identity = to_plain(outsider)
        denied_get = call(
            "/resources/get",
            {"resource_id": canonical_id, "identity": request_identity},
            "endpoint-outsider",
            "outsider-secret",
        )
        denied_read = call(
            "/read-through",
            {
                "resource_id": canonical_id,
                "requester": request_identity,
                "load_mode": "summary",
            },
            "endpoint-outsider",
            "outsider-secret",
        )
        denied_slice = call(
            "/read-through-slice",
            {
                "resource_id": canonical_id,
                "requester": request_identity,
                "operation": "summary",
            },
            "endpoint-outsider",
            "outsider-secret",
        )
        for denied in (denied_get, denied_read, denied_slice):
            assert denied["status"] == "needs_permission"
            assert denied["reason"] == "artifact_exact_canonical_view_required"
            assert "GENERIC SHADOW MUST NOT WIN" not in str(denied)
            assert "Generic summary" not in str(denied)

        denied_view_get = call(
            "/resources/get",
            {"resource_id": canonical_view_id, "identity": request_identity},
            "endpoint-outsider",
            "outsider-secret",
        )
        exact_view_request = {
            "resource_id": canonical_view_id,
            "requester": request_identity,
            "expected_full_content_digest": receipt[
                "accepted_full_content_digest"
            ],
            "expected_canonical_record_revision": receipt[
                "accepted_canonical_record_revision"
            ],
            "expected_canonical_view_revision": receipt[
                "accepted_canonical_view_revision"
            ],
        }
        denied_view_read = call(
            "/read-through",
            {**exact_view_request, "load_mode": "summary"},
            "endpoint-outsider",
            "outsider-secret",
        )
        denied_view_slice = call(
            "/read-through-slice",
            {**exact_view_request, "operation": "summary"},
            "endpoint-outsider",
            "outsider-secret",
        )
        assert denied_view_get["reason"] == "artifact_discovery_not_granted"
        for denied in (denied_view_get, denied_view_read, denied_view_slice):
            assert denied["status"] == "needs_permission"
            assert "GENERIC VIEW SHADOW MUST NOT WIN" not in str(denied)
            assert "Generic summary" not in str(denied)

        missing_id = "cart_missing"
        for path, body in (
            ("/resources/get", {"resource_id": missing_id, "identity": request_identity}),
            (
                "/read-through",
                {
                    "resource_id": missing_id,
                    "requester": request_identity,
                    "load_mode": "summary",
                },
            ),
            (
                "/read-through-slice",
                {
                    "resource_id": missing_id,
                    "requester": request_identity,
                    "operation": "summary",
                },
            ),
        ):
            missing = call(path, body, "endpoint-outsider", "outsider-secret")
            assert missing["status"] == "needs_permission"
            assert missing["reason"] == "artifact_exact_canonical_view_required"

        generic = manifest("res_http_generic", owner)
        published = call(
            "/resources/publish",
            {"resource": to_plain(generic), "actor": to_plain(owner)},
            "endpoint-owner",
            "owner-secret",
        )
        assert published["status"] == "ok"
        assert control.broker is not None
        stored_generic = control.broker.find_resource(generic.resource_id)
        assert stored_generic is not None
        selector = exact_resource_selector(stored_generic)
        generic_get = call(
            "/resources/get",
            {
                "resource_id": generic.resource_id,
                "identity": request_identity,
                "exact_selector": selector,
            },
            "endpoint-outsider",
            "outsider-secret",
        )
        generic_read = call(
            "/read-through",
            {
                "resource_id": generic.resource_id,
                "requester": request_identity,
                "load_mode": "summary",
                "exact_selector": selector,
            },
            "endpoint-outsider",
            "outsider-secret",
        )
        assert generic_get["status"] == "ok"
        assert generic_get["resource"]["title"] == "Generic team workflow"
        assert generic_read["status"] == "summary_only"
        assert generic_read["content"] == "Generic summary"
    finally:
        server.shutdown()
        server.server_close()
