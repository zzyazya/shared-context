from __future__ import annotations

import json
from pathlib import Path
import socket
import sys

import pytest

from shared_context import broker_host, service_manager
from shared_context.runtime_launch import distribution_root


def host_state(tmp_path, url="http://127.0.0.1:8766"):
    home = tmp_path / "existing-state"
    team = home / "team-broker"
    team.mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({
        "central": {"enabled": True, "url": url, "token": "test-broker-token"},
    }), encoding="utf-8")
    root = tmp_path / "manager"
    return home, team, root


def registration(root):
    return json.loads((root / "broker-host.json").read_text(encoding="utf-8"))


def test_host_registration_reuses_existing_state_and_contains_no_credentials(tmp_path):
    home, team, root = host_state(tmp_path)
    first = broker_host.register_host(home, team, root)
    data = registration(root)
    assert first["changed"]
    assert data["home"] == str(home)
    assert data["team_home"] == str(team)
    assert data["python"] == str(Path(sys.executable).resolve())
    assert data["source_root"] == str(distribution_root())
    assert data["bind_host"] == "0.0.0.0"
    assert "test-broker-token" not in json.dumps(data)
    timestamp = (root / "broker-host.json").stat().st_mtime_ns
    assert not broker_host.register_host(home, team, root)["changed"]
    assert (root / "broker-host.json").stat().st_mtime_ns == timestamp
    assert not (root / "broker-host-preference.json").exists()


def test_registration_rejects_different_data_directory_without_overwrite(tmp_path):
    home, team, root = host_state(tmp_path)
    broker_host.register_host(home, team, root)
    original = (root / "broker-host.json").read_bytes()
    other_home, other_team, _ = host_state(tmp_path / "other")
    with pytest.raises(ValueError, match="registration_conflict"):
        broker_host.register_host(other_home, other_team, root)
    assert (root / "broker-host.json").read_bytes() == original


@pytest.mark.parametrize("url", [
    "http://remote.example.test:8766", "http://0.0.0.0:8766",
    "https://127.0.0.1:8766", "http://127.0.0.1:8766/path",
])
def test_remote_or_ambiguous_central_address_cannot_register_host(tmp_path, monkeypatch, url):
    home, team, root = host_state(tmp_path, url)
    monkeypatch.setattr(broker_host, "local_hostnames", lambda: {"127.0.0.1"})
    with pytest.raises(ValueError, match="central_url_not_local"):
        broker_host.register_host(home, team, root)
    assert not root.exists()


def test_host_start_stop_only_operates_broker_and_keeps_existing_credentials(tmp_path, monkeypatch):
    home, team, root = host_state(tmp_path)
    broker_host.register_host(home, team, root)
    calls = []
    monkeypatch.setattr(
        "shared_context.central.public_project_work.assert_public_project_work_control_schema",
        lambda paths: calls.append(("schema", paths.root, paths.team_root)),
    )

    def start(mode, **arguments):
        calls.append(("start", mode, arguments))
        return {"status": "already_running", "pid": 123}

    def stop(mode, **arguments):
        calls.append(("stop", mode, arguments))
        return {"status": "stopped"}

    monkeypatch.setattr(service_manager, "start_service", start)
    monkeypatch.setattr(service_manager, "stop_service", stop)
    config_before = (home / "config.json").read_bytes()
    result = broker_host.control_host("start", registration(root))
    assert result["status"] == "already_running" and result["pid"] == 123
    assert calls[1] == ("start", "broker", {
        "home": home, "team_home": team, "host": "0.0.0.0", "port": 8766,
        "token": "test-broker-token",
    })
    assert "test-broker-token" not in json.dumps(result)
    assert broker_host.control_host("stop", registration(root))["status"] == "stopped"
    assert calls[-1] == ("stop", "broker", {"home": home, "team_home": team})
    assert (home / "config.json").read_bytes() == config_before
    assert not (home / "identity.json").exists()


def test_host_does_not_stop_or_start_on_schema_incompatibility(tmp_path, monkeypatch):
    home, team, root = host_state(tmp_path)
    broker_host.register_host(home, team, root)

    def incompatible(_paths):
        raise RuntimeError("public_project_work_control_schema_reset_required")

    monkeypatch.setattr(
        "shared_context.central.public_project_work.assert_public_project_work_control_schema", incompatible,
    )
    monkeypatch.setattr(service_manager, "start_service", lambda *_args, **_kwargs: pytest.fail("must not start"))
    monkeypatch.setattr(service_manager, "stop_service", lambda *_args, **_kwargs: pytest.fail("must not stop"))
    with pytest.raises(RuntimeError, match="schema_reset_required"):
        broker_host.control_host("start", registration(root))


@pytest.mark.parametrize("stop_status", ["stopped", "unverified"])
def test_restart_requires_compatible_schema_and_verified_stop(tmp_path, monkeypatch, stop_status):
    home, team, root = host_state(tmp_path)
    broker_host.register_host(home, team, root)
    events = []
    monkeypatch.setattr(
        "shared_context.central.public_project_work.assert_public_project_work_control_schema",
        lambda _paths: events.append("schema"),
    )

    def start(*_args, **_kwargs):
        repeated = "start" in events
        events.append("start")
        return {"status": "started" if repeated else "restart_required"}

    def stop(*_args, **_kwargs):
        events.append("stop")
        return {"status": stop_status}

    monkeypatch.setattr(service_manager, "start_service", start)
    monkeypatch.setattr(service_manager, "stop_service", stop)
    result = broker_host.control_host("start", registration(root))
    assert events == ["schema", "start", "stop"] + (["start"] if stop_status == "stopped" else [])
    assert result["status"] == ("started" if stop_status == "stopped" else "unverified")


def test_real_host_repeated_start_uses_one_broker_and_stops_without_sidecar(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    home, team, root = host_state(tmp_path, f"http://127.0.0.1:{port}")
    broker_host.register_host(home, team, root, bind_host="127.0.0.1")
    data = registration(root)
    try:
        first = broker_host.control_host("start", data)
        assert first["status"] == "started", first
        second = broker_host.control_host("start", data)
        assert second["status"] == "already_running", second
        assert second["pid"] == first["pid"]
        assert broker_host.control_host("status", data)["status"] == "running"
        assert not (home / "runtime/services/sidecar.json").exists()
    finally:
        result = broker_host.control_host("stop", data)
        assert result["status"] == "stopped", result
    assert (home / "config.json").is_file()
    assert team.is_dir()


def test_host_cleanup_is_separate_from_local_reset_and_requires_exact_confirmation(tmp_path):
    home, team, root = host_state(tmp_path)
    broker_host.register_host(home, team, root)
    (team / "shared-resource.txt").write_text("test-resource")
    (home / "member.env").write_text("test-private-key")
    data = registration(root)
    preview = broker_host.control_host("cleanup-preview", data)
    assert preview["scope"] == "central"
    assert {str(team), str(home / "workspaces.json")} <= set(preview["targets"])
    assert str(home / "member.env") not in preview["targets"]
    unconfirmed = broker_host.control_host("cleanup", data, {})
    assert unconfirmed["status"] == "blocked"
    assert (team / "shared-resource.txt").exists()
    result = broker_host.control_host("cleanup", data, {
        "confirmed": True, "plan_digest": preview["plan_digest"],
    })
    assert result["status"] == "ok", result
    assert not list(team.iterdir())
    assert (home / "member.env").read_text() == "test-private-key"
    assert json.loads((home / "config.json").read_text())["central"]["token"] == "test-broker-token"
