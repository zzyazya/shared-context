from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import threading
from pathlib import Path
from urllib.error import HTTPError

import pytest

from shared_context.central.http_server import make_broker_server
from shared_context.cli import main as cli_main
from shared_context.contracts.governance import (
    EndpointCredentialError,
    EndpointCredentialRegistry,
    enrollment_credential_digest,
)
from shared_context.contracts.http_client import post_json
from shared_context.contracts.paths import ContextPaths
from shared_context.plugin.central_client import HttpTeamBrokerClient
from shared_context.plugin.sidecar import LocalSidecar


def registry(tmp_path: Path) -> EndpointCredentialRegistry:
    return EndpointCredentialRegistry(
        ContextPaths(tmp_path / "central-local", tmp_path / "team")
    )


def test_enrollment_credential_is_exact_short_lived_and_one_time(
    tmp_path: Path,
) -> None:
    credentials = registry(tmp_path)
    issued = credentials.issue_enrollment_credential(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        ttl_seconds=60,
    )
    token = issued["enrollment_credential"]

    with pytest.raises(
        EndpointCredentialError,
        match="endpoint_enrollment_binding_mismatch",
    ):
        credentials.enroll(
            endpoint_id="device-b",
            user_id="gz1001",
            team_id="team-a",
            endpoint_secret="endpoint-secret-a",
            enrollment_credential=token,
        )

    principal = credentials.enroll(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="endpoint-secret-a",
        enrollment_credential=token,
    )
    assert (principal.user_id, principal.team_id, principal.endpoint_id) == (
        "gz1001",
        "team-a",
        "device-a",
    )
    with pytest.raises(
        EndpointCredentialError,
        match="endpoint_enrollment_credential_replayed",
    ):
        credentials.enroll(
            endpoint_id="device-a",
            user_id="gz1001",
            team_id="team-a",
            endpoint_secret="endpoint-secret-a",
            enrollment_credential=token,
        )

    persisted = json.loads(credentials.path.read_text(encoding="utf-8"))
    assert token not in credentials.path.read_text(encoding="utf-8")
    record = persisted["enrollment_credentials"][
        enrollment_credential_digest(token)
    ]
    assert record["status"] == "consumed"
    assert record["consumed_at"]


def test_expired_enrollment_credential_is_rejected(tmp_path: Path) -> None:
    credentials = registry(tmp_path)
    issued = credentials.issue_enrollment_credential(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        ttl_seconds=1,
    )
    data = json.loads(credentials.path.read_text(encoding="utf-8"))
    digest = enrollment_credential_digest(issued["enrollment_credential"])
    data["enrollment_credentials"][digest]["expires_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    ).isoformat(timespec="seconds")
    credentials.store.write_json(credentials.path, data)

    with pytest.raises(
        EndpointCredentialError,
        match="endpoint_enrollment_credential_expired",
    ):
        credentials.enroll(
            endpoint_id="device-a",
            user_id="gz1001",
            team_id="team-a",
            endpoint_secret="endpoint-secret-a",
            enrollment_credential=issued["enrollment_credential"],
        )


def test_old_endpoint_registry_state_is_not_accepted(tmp_path: Path) -> None:
    team = tmp_path / "team"
    team.mkdir()
    (team / "authenticated-endpoints.json").write_text(
        json.dumps(
            {
                "revision": 1,
                "endpoints": {
                    "device-a": {
                        "endpoint_id": "device-a",
                        "user_id": "gz1001",
                        "team_id": "team-a",
                        "secret_digest": "old-state",
                        "status": "active",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(
        EndpointCredentialError,
        match="schema_mismatch_reset_required",
    ):
        EndpointCredentialRegistry(ContextPaths(tmp_path / "local", team))


def test_enrollment_consume_is_atomic_under_concurrency(tmp_path: Path) -> None:
    team = tmp_path / "team"
    issuer = EndpointCredentialRegistry(
        ContextPaths(tmp_path / "cli-local-home", team)
    )
    credentials = EndpointCredentialRegistry(
        ContextPaths(tmp_path / "broker-local-home", team)
    )
    assert issuer.paths.lock_path == credentials.paths.lock_path
    issued = issuer.issue_enrollment_credential(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
    )

    def enroll_once() -> str:
        try:
            credentials.enroll(
                endpoint_id="device-a",
                user_id="gz1001",
                team_id="team-a",
                endpoint_secret="endpoint-secret-a",
                enrollment_credential=issued["enrollment_credential"],
            )
        except EndpointCredentialError as exc:
            return str(exc)
        return "ok"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(lambda _: enroll_once(), range(2)))
    assert results == ["endpoint_enrollment_credential_replayed", "ok"]


def test_http_registration_requires_bearer_and_admin_issued_credential(
    tmp_path: Path,
) -> None:
    team = tmp_path / "team"
    server = make_broker_server(
        "127.0.0.1", 0, team, token="deployment-bearer"
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    client = HttpTeamBrokerClient(base_url, "deployment-bearer")
    try:
        missing = client.register_owner_endpoint(
            "device-a",
            "gz1001",
            "team-a",
            token="endpoint-secret-a",
        )
        assert missing == {
            "status": "endpoint_registration_failed",
            "reason": "endpoint_enrollment_credential_required",
            "endpoint_id": "device-a",
        }

        with pytest.raises(HTTPError) as unauthorized:
            post_json(
                base_url + "/owner-endpoints/register",
                {
                    "endpoint_id": "device-a",
                    "owner_user_id": "gz1001",
                    "team_id": "team-a",
                    "token": "endpoint-secret-a",
                    "enrollment_credential": "not-issued",
                },
            )
        assert unauthorized.value.code == 401

        with pytest.raises(HTTPError) as unissued:
            post_json(
                base_url + "/owner-endpoints/register",
                {
                    "endpoint_id": "device-a",
                    "owner_user_id": "gz1001",
                    "team_id": "team-a",
                    "token": "endpoint-secret-a",
                    "enrollment_credential": "not-issued",
                },
                token="deployment-bearer",
            )
        assert unissued.value.code == 401

        central_credentials = (
            server.governance_control_plane.endpoint_credentials
        )  # type: ignore[attr-defined]
        issued = central_credentials.issue_enrollment_credential(
            endpoint_id="device-a",
            user_id="gz1001",
            team_id="team-a",
        )
        registered = client.register_owner_endpoint(
            "device-a",
            "gz1001",
            "team-a",
            status="online",
            url="http://owner.test",
            token="endpoint-secret-a",
            enrollment_credential=issued["enrollment_credential"],
        )
        assert registered["status"] == "ok"

        # A normal refresh uses only endpoint authentication and does not need
        # another enrollment credential.
        refreshed = client.register_owner_endpoint(
            "device-a",
            "gz1001",
            "team-a",
            status="online",
            url="http://owner-new.test",
            token="endpoint-secret-a",
        )
        assert refreshed["status"] == "ok"
        endpoint = json.loads(
            (team / "users" / "owner-endpoints.json").read_text(
                encoding="utf-8"
            )
        )["endpoints"]["device-a"]
        assert endpoint["url"] == "http://owner-new.test"

        # Deployment bearer alone is not an online credential-minting API.
        with pytest.raises(HTTPError) as no_issue_api:
            post_json(
                base_url + "/owner-endpoints/enrollment/issue",
                {
                    "endpoint_id": "device-b",
                    "owner_user_id": "gz1002",
                    "team_id": "team-a",
                },
                token="deployment-bearer",
            )
        assert no_issue_api.value.code == 401
    finally:
        server.shutdown()
        server.server_close()


def test_central_local_cli_issues_exact_enrollment_credential(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = cli_main(
        [
            "--home",
            str(tmp_path / "central-local"),
            "--team-home",
            str(tmp_path / "team"),
            "enrollment",
            "issue",
            "--user-id",
            "gz1001",
            "--team-id",
            "team-a",
            "--endpoint-id",
            "device-a",
            "--ttl-seconds",
            "120",
        ]
    )
    output = json.loads(capsys.readouterr().out)
    assert result == 0
    assert output["status"] == "ok"
    assert output["endpoint_id"] == "device-a"
    assert output["user_id"] == "gz1001"
    assert output["team_id"] == "team-a"
    assert output["one_time"] is True


def test_setup_without_enrollment_credential_explicitly_degrades_to_local_only(
    tmp_path: Path,
) -> None:
    team = tmp_path / "team"
    home = tmp_path / "home"
    server = make_broker_server(
        "127.0.0.1", 0, team, token="deployment-bearer"
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    home.mkdir()
    (home / "config.json").write_text(
        json.dumps(
            {
                "version": 1,
                "central": {
                    "enabled": True,
                    "url": f"http://127.0.0.1:{server.server_port}",
                    "token": "deployment-bearer",
                },
                "owner_endpoint": {
                    "auto_register": True,
                    "url": "",
                    "token": "endpoint-secret-a",
                    "enrollment_credential": "",
                    "host": "127.0.0.1",
                    "port": 8765,
                    "advertise_host": "127.0.0.1",
                },
            }
        ),
        encoding="utf-8",
    )
    try:
        setup = LocalSidecar(home, tmp_path / "local-team").setup_identity(
            "gz1001", team_id="team-a"
        )
        state = json.loads(
            (team / "authenticated-endpoints.json").read_text(encoding="utf-8")
        )
    finally:
        server.shutdown()
        server.server_close()

    assert setup["status"] == "ready"
    assert setup["capability_mode"] == "local_only"
    assert setup["central_registration"]["status"] == (
        "endpoint_registration_failed"
    )
    assert setup["central_registration"]["reason"] == (
        "endpoint_enrollment_credential_required"
    )
    assert state["endpoints"] == {}
