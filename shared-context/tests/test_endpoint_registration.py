from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
from pathlib import Path
from urllib.error import HTTPError

import pytest

from shared_context.central.http_server import make_broker_server
from shared_context.central.broker import TeamBroker
from shared_context.contracts.governance import (
    EndpointCredentialError,
    EndpointCredentialRegistry,
)
from shared_context.contracts.http_client import post_json
from shared_context.contracts.paths import ContextPaths
from shared_context.plugin.central_client import HttpTeamBrokerClient
from shared_context.plugin.sidecar import LocalSidecar


def registry(tmp_path: Path) -> EndpointCredentialRegistry:
    return EndpointCredentialRegistry(
        ContextPaths(tmp_path / "central-local", tmp_path / "team")
    )


def test_first_registration_is_exact_and_idempotent(tmp_path: Path) -> None:
    credentials = registry(tmp_path)
    first = credentials.register(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="endpoint-secret-a",
    )
    repeated = credentials.register(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="endpoint-secret-a",
    )

    assert (repeated.user_id, repeated.team_id, repeated.endpoint_id) == (
        first.user_id,
        first.team_id,
        first.endpoint_id,
    )
    authenticated = credentials.authenticate("device-a", "endpoint-secret-a")
    assert (authenticated.user_id, authenticated.team_id, authenticated.endpoint_id) == (
        first.user_id,
        first.team_id,
        first.endpoint_id,
    )
    persisted = json.loads(credentials.path.read_text(encoding="utf-8"))
    assert persisted["schema"] == "authenticated_endpoints.v3"
    assert persisted["revision"] == 1
    assert persisted["endpoints"]["device-a"]["user_id"] == "gz1001"
    assert "endpoint-secret-a" not in credentials.path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("user_id", "team_id", "secret"),
    [
        ("gz1002", "team-a", "endpoint-secret-a"),
        ("gz1001", "team-b", "endpoint-secret-a"),
        ("gz1001", "team-a", "endpoint-secret-b"),
    ],
)
def test_existing_endpoint_cannot_be_rebound_or_rotated_implicitly(
    tmp_path: Path,
    user_id: str,
    team_id: str,
    secret: str,
) -> None:
    credentials = registry(tmp_path)
    credentials.register(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="endpoint-secret-a",
    )

    with pytest.raises(
        EndpointCredentialError,
        match="endpoint_registration_conflict",
    ):
        credentials.register(
            endpoint_id="device-a",
            user_id=user_id,
            team_id=team_id,
            endpoint_secret=secret,
        )


def test_old_endpoint_registry_state_is_not_accepted(tmp_path: Path) -> None:
    team = tmp_path / "team"
    team.mkdir()
    (team / "authenticated-endpoints.json").write_text(
        json.dumps(
            {
                "schema": "authenticated_endpoints.v2",
                "revision": 1,
                "endpoints": {},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(
        EndpointCredentialError,
        match="schema_mismatch_reset_required",
    ):
        EndpointCredentialRegistry(ContextPaths(tmp_path / "local", team))


def test_concurrent_exact_registration_is_atomic_and_idempotent(
    tmp_path: Path,
) -> None:
    credentials = registry(tmp_path)

    def register_once() -> str:
        return credentials.register(
            endpoint_id="device-a",
            user_id="gz1001",
            team_id="team-a",
            endpoint_secret="endpoint-secret-a",
        ).endpoint_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: register_once(), range(2))) == [
            "device-a",
            "device-a",
        ]
    persisted = json.loads(credentials.path.read_text(encoding="utf-8"))
    assert persisted["revision"] == 1


def test_concurrent_owner_endpoint_status_updates_preserve_every_pc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = TeamBroker(tmp_path / "team")
    original_read = broker.store.read_json

    def slow_owner_endpoint_read(path: Path, default):
        result = original_read(path, default)
        if Path(path) == broker.paths.owner_endpoints:
            time.sleep(0.05)
        return result

    monkeypatch.setattr(broker.store, "read_json", slow_owner_endpoint_read)

    def register(index: int) -> None:
        broker.register_owner_endpoint(
            f"device-{index}",
            f"gz{1000 + index:04d}",
            token=f"endpoint-secret-{index}",
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(register, range(1, 5)))

    persisted = original_read(
        broker.paths.owner_endpoints,
        {"endpoints": {}},
    )
    assert set(persisted["endpoints"]) == {
        "device-1",
        "device-2",
        "device-3",
        "device-4",
    }


def test_http_first_use_registration_requires_only_deployment_bearer(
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
        with pytest.raises(HTTPError) as unauthorized:
            post_json(
                base_url + "/owner-endpoints/register",
                {
                    "endpoint_id": "device-a",
                    "owner_user_id": "gz1001",
                    "team_id": "team-a",
                    "token": "endpoint-secret-a",
                },
            )
        assert unauthorized.value.code == 401

        with pytest.raises(HTTPError) as unknown_field:
            post_json(
                base_url + "/owner-endpoints/register",
                {
                    "endpoint_id": "device-a",
                    "owner_user_id": "gz1001",
                    "team_id": "team-a",
                    "token": "endpoint-secret-a",
                    "legacy_extra": "rejected",
                },
                token="deployment-bearer",
            )
        assert unknown_field.value.code == 400

        registered = client.register_owner_endpoint(
            "device-a",
            "gz1001",
            "team-a",
            status="online",
            url="http://owner.test",
            token="endpoint-secret-a",
        )
        assert registered["status"] == "ok"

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

        conflict = HttpTeamBrokerClient(
            base_url, "deployment-bearer"
        ).register_owner_endpoint(
            "device-a",
            "gz1002",
            "team-a",
            token="different-secret",
        )
        assert conflict == {
            "status": "endpoint_registration_failed",
            "reason": "endpoint_credential_invalid",
            "endpoint_id": "device-a",
        }
    finally:
        server.shutdown()
        server.server_close()


def test_http_status_is_closed_and_preserves_read_through_credentials(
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
    owner_endpoints_path = team / "users" / "owner-endpoints.json"

    def endpoint_record() -> dict[str, str]:
        return dict(
            json.loads(owner_endpoints_path.read_text(encoding="utf-8"))[
                "endpoints"
            ]["device-a"]
        )

    try:
        assert client.register_owner_endpoint(
            "device-a",
            "gz1001",
            "team-a",
            url="http://owner-original.test",
            token="endpoint-secret-a",
        )["status"] == "ok"

        client.set_owner_endpoint_status("device-a", "offline")
        offline = endpoint_record()
        assert offline["status"] == "offline"
        assert offline["url"] == "http://owner-original.test"
        assert offline["token"] == "endpoint-secret-a"

        client.set_owner_endpoint_status("device-a", "online")
        online = endpoint_record()
        assert online["status"] == "online"
        assert online["url"] == "http://owner-original.test"
        assert online["token"] == "endpoint-secret-a"

        endpoint_headers = {
            "X-Shared-Context-Endpoint": "device-a",
            "X-Shared-Context-Endpoint-Token": "endpoint-secret-a",
        }
        with pytest.raises(HTTPError) as unknown_field:
            post_json(
                base_url + "/owner-endpoints/status",
                {"status": "offline", "endpoint_id": "forged-device"},
                token="deployment-bearer",
                extra_headers=endpoint_headers,
            )
        assert unknown_field.value.code == 400
        assert endpoint_record() == online

        post_json(
            base_url + "/owner-endpoints/status",
            {
                "status": "online",
                "url": "http://owner-intermediate.test",
                "token": "intermediate-read-token",
            },
            token="deployment-bearer",
            extra_headers=endpoint_headers,
        )
        intermediate = endpoint_record()
        assert intermediate["url"] == "http://owner-intermediate.test"
        assert intermediate["token"] == "intermediate-read-token"

        refreshed = client.register_owner_endpoint(
            "device-a",
            "gz1001",
            "team-a",
            url="http://owner-refreshed.test",
            token="endpoint-secret-a",
        )
        final = endpoint_record()
    finally:
        server.shutdown()
        server.server_close()

    assert refreshed["status"] == "ok"
    assert final["status"] == "online"
    assert final["url"] == "http://owner-refreshed.test"
    assert final["token"] == "endpoint-secret-a"


@pytest.mark.parametrize(
    ("owner_user_id", "team_id"),
    [
        ("gz1002", "team-a"),
        ("gz1001", "team-b"),
    ],
)
def test_http_status_fast_path_rejects_rebinding_with_the_existing_secret(
    tmp_path: Path,
    owner_user_id: str,
    team_id: str,
) -> None:
    team = tmp_path / "team"
    server = make_broker_server(
        "127.0.0.1", 0, team, token="deployment-bearer"
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = HttpTeamBrokerClient(
        f"http://127.0.0.1:{server.server_port}",
        "deployment-bearer",
    )
    try:
        first = client.register_owner_endpoint(
            "device-a",
            "gz1001",
            "team-a",
            token="endpoint-secret-a",
        )
        conflict = HttpTeamBrokerClient(
            f"http://127.0.0.1:{server.server_port}",
            "deployment-bearer",
        ).register_owner_endpoint(
            "device-a",
            owner_user_id,
            team_id,
            token="endpoint-secret-a",
        )
        principal = (
            server.governance_control_plane.endpoint_credentials.authenticate(
                "device-a",
                "endpoint-secret-a",
            )
        )
    finally:
        server.shutdown()
        server.server_close()

    assert first["status"] == "ok"
    assert conflict == {
        "status": "endpoint_registration_failed",
        "reason": "endpoint_registration_conflict",
        "endpoint_id": "device-a",
    }
    assert (principal.user_id, principal.team_id) == ("gz1001", "team-a")


def test_setup_automatically_registers_current_identity(tmp_path: Path) -> None:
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
    assert setup["capability_mode"] == "team"
    assert setup["central_registration"]["status"] == "ok"
    assert setup["scope_sync"]["status"] in {"updated", "unchanged"}
    assert setup["central_convergence_status"] == "converged"
    assert setup["retry_required"] is False
    assert list(state["endpoints"].values())[0]["user_id"] == "gz1001"


def test_workspace_setup_automatically_projects_team_access_project_scope(
    tmp_path: Path,
) -> None:
    team = tmp_path / "team"
    home = tmp_path / "home"
    workspace_root = tmp_path / "private-project"
    workspace_root.mkdir()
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
                    "host": "127.0.0.1",
                    "port": 8765,
                    "advertise_host": "127.0.0.1",
                },
            }
        ),
        encoding="utf-8",
    )
    sidecar = LocalSidecar(home, tmp_path / "local-team")
    try:
        setup = sidecar.setup_workspace(
            str(workspace_root),
            user_id="gz1001",
            team_id="team-a",
        )
        delivery = sidecar.drain_context_event_outbox_once(
            respect_background_admission=False,
        )
        identity = sidecar.state.require_identity()
        workspace = sidecar.state.find_workspace(
            workspace_path=workspace_root,
            exact=True,
        )
        assert workspace is not None
        central = server.governance_control_plane
        principal = (
            central.endpoint_credentials.principal_for_registered_endpoint(
                identity.local_device_id
            )
        )
        central_scope = central.scope_directory.resolve_workspace_project_scope(
            principal,
            workspace.workspace_id,
        )
        local_scope = sidecar.scope_directory.resolve_workspace_project_scope(
            principal,
            workspace.workspace_id,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert setup["status"] == "ready"
    delivered = delivery["results"][0]
    project_scope_result = delivered["project_scopes"][0]["result"]
    assert setup["central_convergence_status"] == "pending_background"
    assert project_scope_result["status"] == "ok"
    assert project_scope_result["project"]["governance_state"] == "private"
    assert project_scope_result["project"]["access_principals"] == [
        "team:team-a"
    ]
    assert delivered["scope_sync"]["status"] in {"updated", "unchanged"}
    assert setup["retry_required"] is False
    assert central_scope.scope_ref == local_scope.scope_ref
    assert central_scope.subject_id == workspace.workspace_id
    assert central_scope.owner_user_ids == ["gz1001"]
    assert central_scope.access_principals == ["team:team-a"]
