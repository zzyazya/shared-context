from __future__ import annotations

from io import BytesIO
import json
import threading
from pathlib import Path
from urllib.error import HTTPError

import pytest

from shared_context.central.http_server import make_broker_server
from shared_context.contracts.governance import GovernedScopeRecord
from shared_context.contracts.http_client import post_json
from shared_context.plugin.central_client import (
    HttpTeamBrokerClient,
    http_error_reason,
)
from shared_context.plugin.sidecar import LocalSidecar

from test_central_artifact_registry_v2 import (
    DIGEST_B,
    command_payload_hash,
    publish_payload,
)


def _register_client(
    base_url: str,
    *,
    endpoint_id: str = "endpoint-artifact-owner",
    user_id: str = "gz1270",
    endpoint_secret: str = "artifact-endpoint-secret",
) -> HttpTeamBrokerClient:
    registered = post_json(
        base_url + "/owner-endpoints/register",
        {
            "endpoint_id": endpoint_id,
            "owner_user_id": user_id,
            "team_id": "team-a",
            "token": endpoint_secret,
            "status": "online",
        },
        token="broker-token",
    )
    assert registered["status"] == "ok"
    client = HttpTeamBrokerClient(base_url, "broker-token")
    client.bind_endpoint_principal(
        endpoint_id,
        endpoint_secret,
        user_id,
        "team-a",
    )
    return client


def _command(command_id: str, payload: dict) -> dict:
    return {
        "command_id": command_id,
        "command_payload_hash": command_payload_hash(payload),
        "operation": str(payload["operation"]),
        "payload": payload,
    }


def test_artifact_review_http_control_is_authenticated_cas_and_payload_free(
    tmp_path: Path,
) -> None:
    server = make_broker_server(
        "127.0.0.1",
        0,
        tmp_path / "team",
        token="broker-token",
    )
    server.maintenance_stop_event.set()  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        client = _register_client(base_url)
        governance = server.governance_control_plane  # type: ignore[attr-defined]
        governance.scope_directory._upsert_projected_scope(
            GovernedScopeRecord(
                scope_ref="workspace:w",
                scope_type="project",
                subject_id="w",
                owner_user_ids=["gz1270"],
                access_principals=["user:gz1270"],
                identity_fact_refs=["workspace:w"],
                binding_source="artifact_http_control_test",
                allowed_operations=[
                    "discover",
                    "read",
                    "search",
                    "propose",
                    "share",
                    "delete",
                    "revoke",
                    "unshare",
                ],
            ),
            expected_acl_version=0,
        )
        transport = (
            governance.endpoint_credentials.principal_for_registered_endpoint(
                "endpoint-artifact-owner"
            )
        )
        artifact_principal = governance.artifact_command_principal(
            transport,
            "publish_manifest",
        )

        base_payload = publish_payload(endpoint="endpoint-artifact-owner")
        submitted = client.submit_artifact_command(
            _command("http-artifact-base", base_payload)
        )
        assert submitted["status"] == "queued"
        created = governance.artifact_registry.process_submitted_command(
            "http-artifact-base",
            artifact_principal,
        )

        review_payload = publish_payload(
            local_id="http-review-update",
            local_binding_id="http-review-update-binding",
            digest=DIGEST_B,
            canonical_id=created["canonical_resource_id"],
            title="HTTP review update",
            endpoint="endpoint-artifact-owner",
        )
        client.submit_artifact_command(
            _command("http-artifact-review", review_payload)
        )
        review = governance.artifact_registry.process_submitted_command(
            "http-artifact-review",
            artifact_principal,
        )
        assert review["status"] == "review_required"

        pending = client.list_pending_artifact_commands(limit=20)
        pending_item = next(
            item
            for item in pending["items"]
            if item["command_id"] == "http-artifact-review"
        )
        assert "payload" not in pending_item
        assert pending_item["review_id"] == review["review_id"]
        listed = client.list_artifact_reviews(limit=20)
        assert [item["command_id"] for item in listed["items"]] == [
            "http-artifact-review"
        ]
        assert "payload" not in listed["items"][0]
        assert client.artifact_command_receipt("http-artifact-review") == {
            "status": "not_ready"
        }

        with pytest.raises(HTTPError) as stale_error:
            client.resolve_artifact_review(
                "http-artifact-review",
                "reject",
                review["status_cursor"] - 1,
            )
        assert http_error_reason(stale_error.value) == (
            "artifact_command_status_cursor_conflict"
        )
        assert client.artifact_command_status("http-artifact-review")[
            "status_cursor"
        ] == review["status_cursor"]

        rejected = client.resolve_artifact_review(
            "http-artifact-review",
            "reject",
            review["status_cursor"],
        )
        assert rejected["terminal_status"] == "rejected"
        assert rejected["reason"] == "review_rejected"
        assert client.artifact_command_receipt("http-artifact-review") == rejected

        withdraw_payload = publish_payload(
            local_id="http-withdraw",
            local_binding_id="http-withdraw-binding",
            key="http-withdraw-key",
            endpoint="endpoint-artifact-owner",
        )
        withdraw_status = client.submit_artifact_command(
            _command("http-artifact-withdraw", withdraw_payload)
        )
        withdrawn = client.withdraw_artifact_command(
            "http-artifact-withdraw",
            withdraw_status["status_cursor"],
        )
        assert withdrawn["terminal_status"] == "cancelled"
        assert withdrawn["reason"] == "withdrawn_by_submitter"

        cancel_payload = publish_payload(
            local_id="http-cancel",
            local_binding_id="http-cancel-binding",
            key="http-cancel-key",
            endpoint="endpoint-artifact-owner",
        )
        cancel_status = client.submit_artifact_command(
            _command("http-artifact-cancel", cancel_payload)
        )
        cancelled = client.cancel_artifact_command(
            "http-artifact-cancel",
            cancel_status["status_cursor"],
        )
        assert cancelled["terminal_status"] == "cancelled"
        assert cancelled["reason"] == "cancelled_by_maintainer"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    ("path", "payload", "reason"),
    [
        (
            "/artifacts/commands/status",
            {"command_id": "closed-http-review", "legacy": True},
            "artifact_status_unknown_fields:legacy",
        ),
        (
            "/artifacts/commands/withdraw",
            {"command_id": "closed-http-review"},
            "artifact_withdraw_required_fields_missing:expected_status_cursor",
        ),
        (
            "/artifacts/reviews/resolve",
            {
                "command_id": "closed-http-review",
                "decision": "approve",
                "expected_status_cursor": 3,
            },
            "artifact_review_decision_invalid",
        ),
        (
            "/artifacts/reviews/resolve",
            {
                "command_id": "closed-http-review",
                "decision": "reject",
                "expected_status_cursor": 0,
            },
            "artifact_status_cursor_positive_required",
        ),
    ],
)
def test_artifact_http_control_rejects_unclosed_input_before_state_change(
    tmp_path: Path,
    path: str,
    payload: dict,
    reason: str,
) -> None:
    server = make_broker_server(
        "127.0.0.1",
        0,
        tmp_path / "team",
        token="broker-token",
    )
    server.maintenance_stop_event.set()  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        client = _register_client(base_url)
        command_payload = publish_payload(
            local_id="closed-http-review",
            local_binding_id="closed-http-review-binding",
            key="closed-http-review-key",
            endpoint="endpoint-artifact-owner",
        )
        initial = client.submit_artifact_command(
            _command("closed-http-review", command_payload)
        )
        with pytest.raises(HTTPError) as invalid:
            post_json(
                base_url + path,
                payload,
                token="broker-token",
                extra_headers={
                    "X-Shared-Context-Endpoint": "endpoint-artifact-owner",
                    "X-Shared-Context-Endpoint-Token": (
                        "artifact-endpoint-secret"
                    ),
                },
            )
        assert http_error_reason(invalid.value) == reason
        current = client.artifact_command_status("closed-http-review")
        assert current["status"] == "queued"
        assert current["status_cursor"] == initial["status_cursor"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_sidecar_artifact_control_preserves_actionable_cas_reason(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270", team_id="team-a")

    def stale_cursor() -> dict:
        body = json.dumps(
            {
                "status": "invalid_request",
                "error_type": "CentralArtifactConflict",
                "error": "artifact_command_status_cursor_conflict",
            }
        ).encode("utf-8")
        raise HTTPError(
            "http://broker/artifacts/reviews/resolve",
            400,
            "Bad Request",
            {},
            BytesIO(body),
        )

    result = sidecar._artifact_control_call("review_reject", stale_cursor)

    assert result == {
        "status": "conflict",
        "reason": "artifact_command_status_cursor_conflict",
    }
