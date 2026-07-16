from __future__ import annotations

import json
import os
import socket
import subprocess
from pathlib import Path

from shared_context.contracts.config import ensure_local_config, load_local_config
from shared_context.service_manager import (
    DEFAULT_SIDECAR_PORT,
    SIDECAR_FALLBACK_START,
    choose_sidecar_port,
    expected_service_contract,
    persist_sidecar_port,
    port_available,
    port_is_listening,
    preferred_sidecar_port,
    probe_service_contract,
    service_contract_mismatches,
    service_creation_flags,
    service_record_path,
    service_status,
    start_all,
    service_startupinfo,
    start_service,
    stop_service,
    wait_for_service_ready,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.storage import JsonStore


def _occupy_port(host: str, port: int = 0) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # Keep exclusive bind semantics so Windows occupancy checks match production.
    sock.bind((host, port))
    sock.listen(1)
    return sock


def _ensure_isolated_local_config(paths: ContextPaths, tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    config = ensure_local_config(paths, project_root=project_root)
    assert config["central"] == {
        "enabled": False,
        "url": "",
        "token": "",
    }


def test_port_available_detects_free_and_busy_ports() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    assert port_available("127.0.0.1", port) is True

    holder = _occupy_port("127.0.0.1", port)
    try:
        assert port_available("127.0.0.1", port) is False
    finally:
        holder.close()


def test_port_is_listening_probes_loopback_for_wildcard_host() -> None:
    holder = _occupy_port("0.0.0.0", 0)
    port = holder.getsockname()[1]
    try:
        assert port_is_listening("0.0.0.0", port) is True
    finally:
        holder.close()


def test_windows_service_processes_are_detached_from_launcher_console() -> None:
    flags = service_creation_flags()
    startupinfo = service_startupinfo()
    if os.name != "nt":
        assert flags == 0
        assert startupinfo is None
        return

    assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
    assert flags & subprocess.DETACHED_PROCESS
    assert flags & subprocess.CREATE_NO_WINDOW
    assert startupinfo is not None
    assert startupinfo.dwFlags & subprocess.STARTF_USESHOWWINDOW


def test_choose_sidecar_port_uses_preferred_when_free() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    preferred = sock.getsockname()[1]
    sock.close()
    assert choose_sidecar_port("127.0.0.1", preferred=preferred) == preferred


def test_choose_sidecar_port_falls_back_when_preferred_busy() -> None:
    preferred_holder = _occupy_port("127.0.0.1", 0)
    preferred = preferred_holder.getsockname()[1]
    try:
        selected = choose_sidecar_port(
            "127.0.0.1",
            preferred=preferred,
            fallback_start=SIDECAR_FALLBACK_START,
            fallback_end=SIDECAR_FALLBACK_START + 20,
        )
        assert selected != preferred
        assert SIDECAR_FALLBACK_START <= selected <= SIDECAR_FALLBACK_START + 20
        assert port_available("127.0.0.1", selected) is True
    finally:
        preferred_holder.close()


def test_persist_sidecar_port_updates_local_config(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "home")
    _ensure_isolated_local_config(paths, tmp_path)
    persist_sidecar_port(paths, 18770)
    config = load_local_config(paths)
    assert config["owner_endpoint"]["port"] == 18770
    assert preferred_sidecar_port(paths) == 18770


def test_start_sidecar_auto_selects_free_port_when_preferred_busy(tmp_path: Path) -> None:
    home = tmp_path / "home"
    paths = ContextPaths(home)
    _ensure_isolated_local_config(paths, tmp_path)
    preferred = DEFAULT_SIDECAR_PORT
    holder = None
    # Prefer an ephemeral occupied port via config to avoid fighting real 8765.
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    preferred = probe.getsockname()[1]
    probe.close()
    holder = _occupy_port("127.0.0.1", preferred)
    persist_sidecar_port(paths, preferred)
    try:
        result = start_service("sidecar", host="127.0.0.1", port=preferred, home=home, auto_port=True)
        assert result["status"] == "started"
        assert result["port"] != preferred
        assert result["port_changed"] is True
        assert result["preferred_port"] == preferred
        config = json.loads((home / "config.json").read_text(encoding="utf-8"))
        assert config["owner_endpoint"]["port"] == result["port"]
    finally:
        stop_service("sidecar", home=home)
        if holder is not None:
            holder.close()


def test_start_sidecar_fails_clearly_when_auto_port_disabled_and_busy(tmp_path: Path) -> None:
    home = tmp_path / "home"
    holder = _occupy_port("127.0.0.1", 0)
    port = holder.getsockname()[1]
    try:
        result = start_service("sidecar", host="127.0.0.1", port=port, home=home, auto_port=False)
        assert result["status"] == "failed"
        assert result["reason"] == f"port_unavailable:{port}"
    finally:
        holder.close()


def test_start_sidecar_prefers_persisted_config_port_over_stock_default(tmp_path: Path) -> None:
    home = tmp_path / "home"
    paths = ContextPaths(home)
    _ensure_isolated_local_config(paths, tmp_path)
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    persisted = probe.getsockname()[1]
    probe.close()
    persist_sidecar_port(paths, persisted)
    result = start_service(
        "sidecar",
        host="127.0.0.1",
        port=DEFAULT_SIDECAR_PORT,
        home=home,
        auto_port=True,
    )
    try:
        assert result["status"] == "started"
        assert result["port"] == persisted
        assert result["preferred_port"] == persisted
    finally:
        stop_service("sidecar", home=home)


def test_alive_service_without_launch_contract_requires_restart(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    JsonStore(paths).write_json(
        service_record_path(paths, "sidecar"),
        {
            "mode": "sidecar",
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 8765,
        },
    )
    monkeypatch.setattr(service_manager, "process_alive", lambda _pid: True)
    monkeypatch.setattr(
        service_manager,
        "probe_service_contract",
        lambda *_args, **_kwargs: {"status": "ok"},
    )

    result = service_status("sidecar", paths.root, paths.team_root)

    assert result["status"] == "restart_required"
    assert result["reason"] == "service_build_contract_unverified"
    assert result["launch_contract_mismatches"] == ["launch_contract"]


def test_runtime_contract_rejects_old_design_read_response_schemas() -> None:
    omitted = {
        "design_member_read",
        "canonical_generated_exact_read_response",
    }
    for mode in ("broker", "sidecar"):
        old_payload = expected_service_contract(mode)
        old_payload["schema_versions"] = {
            key: value
            for key, value in old_payload["schema_versions"].items()
            if key not in omitted
        }

        assert set(service_contract_mismatches(mode, old_payload)) == {
            f"schema_versions.{key}" for key in omitted
        }


def test_runtime_contract_requires_exact_schema_map_and_v2_build() -> None:
    for mode in ("broker", "sidecar"):
        current = expected_service_contract(mode)
        assert current["build_contract"] == "shared_context_clean_cutover.v2"

        old_build = dict(current)
        old_build["build_contract"] = "shared_context_clean_cutover.v1"
        assert service_contract_mismatches(mode, old_build) == [
            "build_contract"
        ]

        extra_schema = expected_service_contract(mode)
        extra_schema["schema_versions"]["legacy_schema_alias"] = (
            "legacy_schema_alias.v1"
        )
        assert service_contract_mismatches(mode, extra_schema) == [
            "schema_versions.legacy_schema_alias"
        ]


def test_alive_service_with_old_runtime_contract_is_not_already_running(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    JsonStore(paths).write_json(
        service_record_path(paths, "broker"),
        {
            "mode": "broker",
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 8766,
            "launch_contract": expected_service_contract("broker"),
        },
    )
    monkeypatch.setattr(service_manager, "process_alive", lambda _pid: True)
    monkeypatch.setattr(
        service_manager,
        "probe_service_contract",
        lambda *_args, **_kwargs: {
            "status": "mismatch",
            "reason": "health_contract_mismatch",
            "mismatches": ["build_contract"],
        },
    )

    status = service_status("broker", paths.root, paths.team_root)
    started = start_service("broker", home=paths.root, team_home=paths.team_root)

    assert status["status"] == "restart_required"
    assert started["status"] == "restart_required"
    assert started["runtime_contract"]["mismatches"] == ["build_contract"]


def test_current_alive_service_is_reported_as_already_running(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    JsonStore(paths).write_json(
        service_record_path(paths, "sidecar"),
        {
            "mode": "sidecar",
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 8765,
            "launch_contract": expected_service_contract("sidecar"),
        },
    )
    monkeypatch.setattr(service_manager, "process_alive", lambda _pid: True)
    monkeypatch.setattr(
        service_manager,
        "probe_service_contract",
        lambda *_args, **_kwargs: {"status": "ok"},
    )

    result = start_service("sidecar", home=paths.root, team_home=paths.team_root)

    assert result["status"] == "already_running"


def test_start_all_does_not_launch_sidecar_until_broker_contract_is_ready(
    monkeypatch,
) -> None:
    from shared_context import service_manager

    calls: list[str] = []

    def fake_start_service(mode: str, **_kwargs):
        calls.append(mode)
        if mode == "broker":
            return {
                "status": "restart_required",
                "mode": "broker",
                "reason": "service_build_contract_unverified",
            }
        raise AssertionError("sidecar_must_not_start_against_unverified_broker")

    monkeypatch.setattr(service_manager, "start_service", fake_start_service)

    result = start_all()

    assert calls == ["broker"]
    assert result["status"] == "restart_required"
    assert result["services"][1] == {
        "status": "skipped",
        "mode": "sidecar",
        "reason": "broker_not_ready",
        "broker_status": "restart_required",
    }


def test_readiness_rejects_a_listening_service_with_old_contract(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    monkeypatch.setattr(service_manager, "process_alive", lambda _pid: True)
    monkeypatch.setattr(service_manager, "port_is_listening", lambda *_args: True)
    monkeypatch.setattr(
        service_manager,
        "probe_service_contract",
        lambda *_args, **_kwargs: {
            "status": "mismatch",
            "mismatches": ["build_contract"],
        },
    )

    assert (
        wait_for_service_ready(
            "sidecar",
            "127.0.0.1",
            8765,
            4242,
            paths,
            timeout=0.1,
        )
        is False
    )


def test_http_probe_rejects_a_different_service_contract(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    monkeypatch.setattr(
        service_manager,
        "get_json",
        lambda *_args, **_kwargs: expected_service_contract("broker"),
    )

    accepted = probe_service_contract(
        "broker",
        "127.0.0.1",
        8766,
        paths,
        token="probe-token",
    )
    rejected = probe_service_contract(
        "sidecar",
        "127.0.0.1",
        8766,
        paths,
        token="probe-token",
    )

    assert accepted["status"] == "ok"
    assert rejected["status"] == "mismatch"
    assert "service" in rejected["mismatches"]
    assert "service_contract" in rejected["mismatches"]
