from __future__ import annotations

import json
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from shared_context.installer import install_shared_context_config
from helpers import make_project, resource_ids, start_broker, stop_server, write_runtime_config
from shared_context.central.http_server import make_broker_server
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.contracts.http_client import get_json
from shared_context.plugin.sidecar import LocalSidecar


def test_user_id_is_normalized_and_validated(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    identity = sidecar.state.register_identity("GZ1270")

    assert identity.user_id == "gz1270"
    with pytest.raises(ValueError):
        sidecar.state.register_identity("gz12ab")


def test_http_sidecar_requires_token(tmp_path: Path) -> None:
    server = make_sidecar_server("127.0.0.1", 0, tmp_path / "home", tmp_path / "team", token="secret")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/health"
    try:
        with pytest.raises(HTTPError) as exc:
            urlopen(Request(url, method="GET"), timeout=5)
        assert exc.value.code == 401
        ok = get_json(url, token="secret")
        assert ok["status"] == "ok"
    finally:
        server.shutdown()
        server.server_close()


def test_http_owner_read_through_uses_resource_id(tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = start_broker(team)
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    server = make_sidecar_server("127.0.0.1", 0, owner_home, team, token="owner-token")
    write_runtime_config(owner_home, broker_url)
    write_runtime_config(requester_home, broker_url)
    owner = LocalSidecar(owner_home, team)
    requester = LocalSidecar(requester_home, team)
    owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
    requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
    owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
    published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        owner.team.register_owner_endpoint(
            owner.state.require_identity().local_device_id,
            "gz1001",
            tmp_path / "owner_home",
            status="online",
            url=f"http://127.0.0.1:{server.server_port}",
            token="owner-token",
        )
        packed = requester.get_context_pack([published["resource_id"]], task="HTTP read-through", workspace_path=str(requester_project))
    finally:
        server.shutdown()
        server.server_close()
        stop_server(broker)

    assert packed["loaded_resources"][0]["resource_id"] == published["resource_id"]
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" in packed["pack"]


def test_service_reconcile_refreshes_owner_endpoint_without_new_publish(tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = start_broker(team)
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    owner_home = tmp_path / "owner_home"
    write_runtime_config(owner_home, broker_url)
    try:
        owner = LocalSidecar(owner_home, team)
        identity = owner.state.register_identity("gz1001", team_id="weiguang")

        result = owner.run_context_triggers(trigger_name="service_reconcile", all_workspaces=True)

        endpoints = json.loads((team / "users" / "owner-endpoints.json").read_text(encoding="utf-8"))["endpoints"]
    finally:
        stop_server(broker)

    assert result["reason"] == "no_enabled_workspaces"
    assert endpoints[identity.local_device_id]["url"] == "http://127.0.0.1:8765"


def test_sidecar_uses_http_broker_for_publish_list_and_pack(tmp_path: Path, monkeypatch) -> None:
    team = tmp_path / "team"
    broker = make_broker_server("127.0.0.1", 0, team, token="broker-token")
    broker_thread = threading.Thread(target=broker.serve_forever, daemon=True)
    broker_thread.start()
    owner_home = tmp_path / "owner_home"
    owner_server = make_sidecar_server("127.0.0.1", 0, owner_home, team, token="owner-token")
    owner_thread = threading.Thread(target=owner_server.serve_forever, daemon=True)
    owner_thread.start()
    try:
        monkeypatch.setenv("SHARED_CONTEXT_BROKER_URL", f"http://127.0.0.1:{broker.server_port}")
        monkeypatch.setenv("SHARED_CONTEXT_BROKER_TOKEN", "broker-token")
        monkeypatch.setenv("SHARED_CONTEXT_OWNER_URL", f"http://127.0.0.1:{owner_server.server_port}")
        monkeypatch.setenv("SHARED_CONTEXT_OWNER_TOKEN", "owner-token")
        owner_project = make_project(tmp_path, "owner_project")
        requester_project = make_project(tmp_path, "requester_project")
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(tmp_path / "requester_home", team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]

        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        listed = requester.recommend_context_resources(query="Chinese", workspace_path=str(requester_project))
        packed = requester.get_context_pack([published["resource_id"]], task="HTTP broker main path", workspace_path=str(requester_project))
    finally:
        owner_server.shutdown()
        owner_server.server_close()
        broker.shutdown()
        broker.server_close()

    assert published["status"] == "ok"
    assert published["resource_id"] in resource_ids(listed)
    assert packed["loaded_resources"][0]["resource_id"] == published["resource_id"]
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" in packed["pack"]


def test_sidecar_uses_local_config_for_http_broker(tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = make_broker_server("127.0.0.1", 0, team, token="broker-token")
    thread = threading.Thread(target=broker.serve_forever, daemon=True)
    thread.start()
    try:
        project_root = tmp_path / "config_repo"
        project_root.mkdir()
        (project_root / "shared-context.config.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "central": {
                        "enabled": True,
                        "url": f"http://127.0.0.1:{broker.server_port}",
                        "token": "broker-token",
                    },
                    "owner_endpoint": {"auto_register": False},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        owner_home = tmp_path / "owner_home"
        requester_home = tmp_path / "requester_home"
        install_shared_context_config(owner_home, project_root=project_root)
        install_shared_context_config(requester_home, project_root=project_root)
        owner_project = make_project(tmp_path, "owner_project")
        requester_project = make_project(tmp_path, "requester_project")
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]

        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        listed = requester.recommend_context_resources(query="Chinese", workspace_path=str(requester_project))
    finally:
        broker.shutdown()
        broker.server_close()

    assert published["status"] == "ok"
    assert published["resource_id"] in resource_ids(listed)


def test_owner_offline_uses_authorized_summary_snapshot(tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = start_broker(team)
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    write_runtime_config(owner_home, broker_url)
    write_runtime_config(requester_home, broker_url)
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    try:
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        owner.team.set_owner_endpoint_status(owner.state.require_identity().local_device_id, "offline")

        packed = requester.get_context_pack([published["resource_id"]], task="fallback", workspace_path=str(requester_project))
    finally:
        stop_server(broker)

    assert packed["loaded_resources"][0]["loaded_mode"] == "summary_snapshot"
    assert "snapshot_fallback" in packed["pack"]

