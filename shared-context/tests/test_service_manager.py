from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from shared_context.contracts.auth import AuthManager
from shared_context.contracts.config import ensure_local_config, load_local_config
from shared_context.service_manager import (
    DEFAULT_SIDECAR_PORT,
    SIDECAR_FALLBACK_START,
    choose_sidecar_port,
    configure_service_token,
    expected_service_contract,
    persist_sidecar_port,
    port_available,
    port_is_listening,
    preferred_sidecar_port,
    probe_service_contract,
    service_contract_mismatches,
    service_auth_paths,
    service_creation_flags,
    service_launch_lock_path,
    service_owner_lock_path,
    service_probe_token,
    service_record_path,
    service_status,
    start_all,
    service_startupinfo,
    start_service,
    stop_all,
    stop_service,
    wait_for_service_ready,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.service_identity import (
    SERVICE_INSTANCE_ID_ENV,
    normalize_service_instance_id,
)
from shared_context.contracts.service_control import (
    CONTROL_SHUTDOWN_PATH,
    SERVICE_SHUTDOWN_REQUEST_SCHEMA,
    shutdown_response_payload,
)
from shared_context.contracts.storage import JsonStore, ProcessFileLock


TEST_SERVICE_INSTANCE_ID = "A" * 43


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
            "service_instance_id": TEST_SERVICE_INSTANCE_ID,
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


@pytest.mark.parametrize(
    ("mode", "schema_key"),
    [
        ("sidecar", "assist_runtime"),
        ("sidecar", "hook_governance_ingress"),
        ("sidecar", "public_project_work_progress"),
        ("sidecar", "assist_public_project_work_delta_request"),
        ("sidecar", "assist_public_project_work_delta_response"),
        ("sidecar", "work_view_token"),
        ("sidecar", "public_work_continuation"),
        ("sidecar", "service_shutdown_request"),
        ("sidecar", "service_shutdown_response"),
        ("broker", "public_project_work_control"),
        ("broker", "assist_public_project_work_delta_response"),
        ("broker", "service_shutdown_request"),
        ("broker", "service_shutdown_response"),
    ],
)
def test_runtime_contract_rejects_missing_final_demo_schema(
    mode: str,
    schema_key: str,
) -> None:
    incomplete = expected_service_contract(mode)
    incomplete["schema_versions"].pop(schema_key)

    assert service_contract_mismatches(mode, incomplete) == [
        f"schema_versions.{schema_key}"
    ]


@pytest.mark.parametrize(
    ("mode", "build_contract"),
    [
        ("broker", "shared_context_v4_md_first.v1"),
        ("sidecar", "shared_context_v4_md_first.v1"),
    ],
)
def test_runtime_contract_requires_exact_schema_map_and_service_build(
    mode: str,
    build_contract: str,
) -> None:
    current = expected_service_contract(mode)
    assert current["build_contract"] == build_contract

    old_build = dict(current)
    old_build["build_contract"] = "shared_context_clean_cutover.v2"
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
            "service_instance_id": TEST_SERVICE_INSTANCE_ID,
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
            "service_instance_id": TEST_SERVICE_INSTANCE_ID,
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


def test_concurrent_sidecar_start_has_one_launch_owner_and_one_spawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import service_manager

    home = tmp_path / "home"
    paths = ContextPaths(home, tmp_path / "team")
    _ensure_isolated_local_config(paths, tmp_path)
    spawn_lock = threading.Lock()
    spawned_pids: list[int] = []

    class Process:
        def __init__(self, pid: int) -> None:
            self.pid = pid

    def popen(*_args, **_kwargs):
        with spawn_lock:
            pid = 5100 + len(spawned_pids)
            spawned_pids.append(pid)
        # Keep the record absent long enough for an unlocked peer to enter
        # the check/select/spawn window.
        time.sleep(0.15)
        return Process(pid)

    monkeypatch.setattr(service_manager.subprocess, "Popen", popen)
    monkeypatch.setattr(service_manager, "port_available", lambda *_args: True)
    monkeypatch.setattr(
        service_manager,
        "wait_for_service_ready",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        service_manager,
        "process_alive",
        lambda pid: int(pid) in spawned_pids,
    )
    monkeypatch.setattr(
        service_manager,
        "probe_service_contract",
        lambda *_args, **_kwargs: {"status": "ok"},
    )

    def start(_: int) -> dict[str, object]:
        return start_service(
            "sidecar",
            host="127.0.0.1",
            port=18791,
            home=paths.root,
            team_home=paths.team_root,
            auto_port=False,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, range(2)))

    assert len(spawned_pids) == 1
    assert {str(item["status"]) for item in results} == {
        "started",
        "already_running",
    }
    launch_path = service_launch_lock_path(paths, "sidecar")
    assert launch_path.exists()
    replacement = ProcessFileLock(launch_path)
    replacement.acquire(timeout=0.0)
    replacement.release()


def test_concurrent_broker_start_has_one_launch_owner_and_one_spawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    spawned_pids: list[int] = []
    spawn_lock = threading.Lock()

    class Process:
        def __init__(self, pid: int) -> None:
            self.pid = pid

    def popen(*_args, **_kwargs):
        with spawn_lock:
            pid = 6100 + len(spawned_pids)
            spawned_pids.append(pid)
        time.sleep(0.15)
        return Process(pid)

    monkeypatch.setattr(service_manager.subprocess, "Popen", popen)
    monkeypatch.setattr(service_manager, "port_available", lambda *_args: True)
    monkeypatch.setattr(
        service_manager,
        "wait_for_service_ready",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        service_manager,
        "process_alive",
        lambda pid: int(pid) in spawned_pids,
    )
    monkeypatch.setattr(
        service_manager,
        "probe_service_contract",
        lambda *_args, **_kwargs: {"status": "ok"},
    )

    def start(_: int) -> dict[str, object]:
        return start_service(
            "broker",
            host="127.0.0.1",
            port=18792,
            home=paths.root,
            team_home=paths.team_root,
            auto_port=False,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, range(2)))

    assert len(spawned_pids) == 1
    assert {str(item["status"]) for item in results} == {
        "started",
        "already_running",
    }
    launch_path = service_launch_lock_path(paths, "broker")
    assert launch_path.exists()
    replacement = ProcessFileLock(launch_path)
    replacement.acquire(timeout=0.0)
    replacement.release()


def test_sidecar_process_owner_and_explicit_token_are_single_authorities(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context.plugin.http_server import make_sidecar_server

    home = tmp_path / "home"
    team = tmp_path / "team"
    paths = ContextPaths(home, team)
    AuthManager(paths).configure_token("central-service-token")
    monkeypatch.setenv("SHARED_CONTEXT_HTTP_TOKEN", "conflicting-env-token")

    server = make_sidecar_server(
        "127.0.0.1",
        0,
        home,
        team,
        token="explicit-service-token",
    )
    try:
        assert server.auth_manager.get_or_create_token() == (
            "explicit-service-token"
        )
        assert AuthManager(service_auth_paths(paths, "sidecar")).get_or_create_token() == (
            "explicit-service-token"
        )
        assert AuthManager(paths).get_or_create_token() == "central-service-token"
        with pytest.raises(RuntimeError, match="sidecar_process_owner_active"):
            make_sidecar_server(
                "127.0.0.1",
                0,
                home,
                team,
                token="different-token",
            )
        assert AuthManager(service_auth_paths(paths, "sidecar")).get_or_create_token() == (
            "explicit-service-token"
        )
    finally:
        server.server_close()

    replacement = make_sidecar_server(
        "127.0.0.1",
        0,
        home,
        team,
        token="replacement-service-token",
    )
    try:
        assert replacement.auth_manager.get_or_create_token() == (
            "replacement-service-token"
        )
    finally:
        replacement.server_close()


def test_owner_endpoint_credentials_do_not_replace_central_credentials(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "home")
    AuthManager(paths).configure_token("central-service-token")
    store = JsonStore(paths)
    config = ensure_local_config(paths, project_root=tmp_path)
    config["owner_endpoint"]["token"] = "private-owner-token"
    store.write_json(paths.config, config)

    assert configure_service_token(paths, "sidecar") == "private-owner-token"
    assert service_probe_token(paths, "sidecar") == "private-owner-token"
    assert service_probe_token(paths, "broker") == "central-service-token"
    assert load_local_config(paths)["owner_endpoint"]["token"] == "private-owner-token"


def test_service_launch_passes_member_env_to_sidecar(tmp_path, monkeypatch):
    paths = ContextPaths(tmp_path / "home")
    paths.root.mkdir(parents=True, exist_ok=True)
    (paths.root / "member.env").write_text(
        "SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL=codex_cli\n", encoding="utf8"
    )
    monkeypatch.setattr(
        "shared_context.runtime_launch.module_command",
        lambda _: ["python", "-m", "fake"],
    )
    monkeypatch.setattr("shared_context.service_manager.wait_for_service_ready", lambda *_args, **_kwargs: {"status": "running"})
    captured = {}

    class FakeProcess:
        pid = 1

        def poll(self):
            return None

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs["env"]
        return FakeProcess()

    monkeypatch.setattr("shared_context.service_manager.subprocess.Popen", fake_popen)
    result = start_service("sidecar", home=paths.root, team_home=paths.team_root, host="127.0.0.1")
    assert result["status"] in {"started", "running"}
    assert captured["env"]["SHARED_CONTEXT_AUTOLOAD_ENV_FILES"] == "0"
    assert captured["env"]["SHARED_CONTEXT_ENV_FILE"] == str(paths.root / "member.env")
    assert captured["env"]["SHARED_CONTEXT_MANAGED_ENV_FILE"] == str(paths.root / "member.env")


@pytest.mark.parametrize("mode", ["sidecar", "broker"])
def test_service_launch_passes_resolved_codex_path_to_service(
    tmp_path,
    monkeypatch,
    mode,
):
    paths = ContextPaths(tmp_path / "home")
    paths.root.mkdir(parents=True, exist_ok=True)
    codex_path = tmp_path / "codex.exe"
    codex_path.write_bytes(b"codex")
    monkeypatch.setattr(
        "shared_context.contracts.llm_transport.codex_executable",
        lambda _env=None: str(codex_path),
    )
    monkeypatch.setattr(
        "shared_context.runtime_launch.module_command",
        lambda _: ["python", "-m", "fake"],
    )
    monkeypatch.setattr(
        "shared_context.service_manager.wait_for_service_ready",
        lambda *_args, **_kwargs: {"status": "running"},
    )
    captured = {}

    class FakeProcess:
        pid = 1

        def poll(self):
            return None

    def fake_popen(_command, **kwargs):
        captured["env"] = kwargs["env"]
        return FakeProcess()

    monkeypatch.setattr(
        "shared_context.service_manager.subprocess.Popen",
        fake_popen,
    )
    result = start_service(
        mode,
        home=paths.root,
        team_home=paths.team_root,
        host="127.0.0.1",
    )

    assert result["status"] in {"started", "running"}
    assert "SHARED_CONTEXT_CODEX_CLI_BIN" not in captured["env"]
    assert captured["env"]["SHARED_CONTEXT_CODEX_CLI_HINT"] == str(
        codex_path.resolve()
    )


def test_legacy_sidecar_record_uses_legacy_probe_until_replaced(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "home")
    AuthManager(paths).configure_token("legacy-transport-token")
    configure_service_token(paths, "sidecar", "private-owner-token")
    store = JsonStore(paths)
    store.write_json(service_record_path(paths, "sidecar"), {"pid": 1234})
    assert service_probe_token(paths, "sidecar") == "legacy-transport-token"
    store.write_json(
        service_record_path(paths, "sidecar"),
        {"pid": 1234, "auth_scope": "sidecar"},
    )
    assert service_probe_token(paths, "sidecar") == "private-owner-token"


def test_sidecar_owner_is_held_until_all_owned_workers_stop(
    tmp_path: Path,
) -> None:
    from shared_context.plugin.http_server import SidecarHTTPServer

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    owner_path = service_owner_lock_path(paths, "sidecar")
    owner_lock = ProcessFileLock(owner_path)
    owner_lock.acquire(timeout=0.0)
    ingress_stopped = threading.Event()
    background_stopped = threading.Event()

    class BlockingIngress:
        def close(self, timeout_seconds: float = 1.0) -> bool:
            del timeout_seconds
            return False

        def wait_closed(self) -> None:
            assert ingress_stopped.wait(timeout=3.0)

    def background_worker() -> None:
        assert background_stopped.wait(timeout=3.0)

    server = SidecarHTTPServer(("127.0.0.1", 0), object)
    server.hook_ingress = BlockingIngress()  # type: ignore[assignment]
    server.process_owner_lock = owner_lock
    worker = threading.Thread(target=background_worker, daemon=True)
    server.owned_worker_threads.append(worker)
    worker.start()

    server.server_close()

    contender = ProcessFileLock(owner_path)
    with pytest.raises(TimeoutError, match="lock timeout"):
        contender.acquire(timeout=0.0)
    ingress_stopped.set()
    time.sleep(0.05)
    with pytest.raises(TimeoutError, match="lock timeout"):
        contender.acquire(timeout=0.0)
    background_stopped.set()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            contender.acquire(timeout=0.0)
        except TimeoutError:
            time.sleep(0.01)
        else:
            break
    else:
        pytest.fail("owner lock was not released after workers stopped")
    contender.release()
    assert owner_path.exists()


def test_sidecar_bind_failure_holds_owner_until_ingress_worker_stops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context.plugin import http_server

    home = tmp_path / "home"
    team = tmp_path / "team"
    paths = ContextPaths(home, team)
    owner_path = service_owner_lock_path(paths, "sidecar")
    ingress_stopped = threading.Event()
    close_called = threading.Event()

    class BlockingIngress:
        def __init__(self, _sidecar: object) -> None:
            pass

        def close(self, timeout_seconds: float = 1.0) -> bool:
            del timeout_seconds
            close_called.set()
            return False

        def wait_closed(self) -> None:
            assert ingress_stopped.wait(timeout=3.0)

    def fail_bind(*_args: object, **_kwargs: object) -> object:
        raise OSError("deterministic_bind_failure")

    monkeypatch.setattr(http_server, "PersistentHookIngress", BlockingIngress)
    monkeypatch.setattr(http_server, "SidecarHTTPServer", fail_bind)

    with pytest.raises(OSError, match="deterministic_bind_failure"):
        http_server.make_sidecar_server(
            "127.0.0.1",
            0,
            home,
            team,
            token="bind-failure-token",
        )

    assert close_called.is_set()
    contender = ProcessFileLock(owner_path)
    with pytest.raises(TimeoutError, match="lock timeout"):
        contender.acquire(timeout=0.0)

    ingress_stopped.set()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            contender.acquire(timeout=0.0)
        except TimeoutError:
            time.sleep(0.01)
        else:
            break
    else:
        pytest.fail("owner lock was not released after ingress stopped")
    contender.release()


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


def test_http_probe_binds_contract_to_expected_instance_and_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    payload = {
        **expected_service_contract("sidecar"),
        "status": "ok",
        "service_instance_id": TEST_SERVICE_INSTANCE_ID,
        "service_pid": 4242,
    }
    monkeypatch.setattr(
        service_manager,
        "get_json",
        lambda *_args, **_kwargs: payload,
    )

    accepted = probe_service_contract(
        "sidecar",
        "127.0.0.1",
        8765,
        paths,
        token="valid-bearer",
        expected_service_instance_id=TEST_SERVICE_INSTANCE_ID,
        expected_pid=4242,
    )
    wrong_instance = probe_service_contract(
        "sidecar",
        "127.0.0.1",
        8765,
        paths,
        token="valid-bearer",
        expected_service_instance_id="B" * 43,
        expected_pid=4242,
    )
    wrong_pid = probe_service_contract(
        "sidecar",
        "127.0.0.1",
        8765,
        paths,
        token="valid-bearer",
        expected_service_instance_id=TEST_SERVICE_INSTANCE_ID,
        expected_pid=4343,
    )

    assert accepted["status"] == "ok"
    assert wrong_instance["mismatches"] == ["service_instance_id"]
    assert wrong_pid["mismatches"] == ["service_pid"]


def test_stop_keeps_record_when_authenticated_shutdown_request_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    record_path = service_record_path(paths, "sidecar")
    JsonStore(paths).write_json(
        record_path,
        {
            "mode": "sidecar",
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 8765,
            "service_instance_id": TEST_SERVICE_INSTANCE_ID,
            "launch_contract": expected_service_contract("sidecar"),
        },
    )
    monkeypatch.setattr(service_manager, "process_alive", lambda _pid: True)
    monkeypatch.setattr(
        service_manager,
        "post_json",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            TimeoutError("shutdown_response_timeout")
        ),
    )

    result = stop_service(
        "sidecar",
        home=paths.root,
        team_home=paths.team_root,
    )

    assert result["status"] == "unverified"
    assert result["reason"] == "service_shutdown_request_failed"
    assert result["record_retained"] is True
    assert record_path.is_file()


def test_stop_serializes_with_start_and_retains_record_on_lock_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    record_path = service_record_path(paths, "sidecar")
    JsonStore(paths).write_json(
        record_path,
        {
            "mode": "sidecar",
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 8765,
            "service_instance_id": TEST_SERVICE_INSTANCE_ID,
            "launch_contract": expected_service_contract("sidecar"),
        },
    )
    launch_lock = ProcessFileLock(
        service_launch_lock_path(paths, "sidecar")
    )
    launch_lock.acquire(timeout=0.0)
    monkeypatch.setattr(
        service_manager,
        "SERVICE_LAUNCH_LOCK_TIMEOUT_SECONDS",
        0.0,
    )
    monkeypatch.setattr(
        service_manager,
        "post_json",
        lambda *_args, **_kwargs: pytest.fail(
            "shutdown_must_not_race_active_start"
        ),
    )
    try:
        result = stop_service(
            "sidecar",
            home=paths.root,
            team_home=paths.team_root,
        )
    finally:
        launch_lock.release()

    assert result["status"] == "unverified"
    assert result["reason"] == "service_stop_lock_timeout"
    assert result["record_retained"] is True
    assert record_path.is_file()


def test_stop_posts_exact_control_request_and_waits_for_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    record_path = service_record_path(paths, "broker")
    JsonStore(paths).write_json(
        record_path,
        {
            "mode": "broker",
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 8766,
            "service_instance_id": TEST_SERVICE_INSTANCE_ID,
            "launch_contract": expected_service_contract("broker"),
        },
    )
    alive = {"value": True}
    requests: list[dict[str, object]] = []
    monkeypatch.setattr(
        service_manager,
        "process_alive",
        lambda _pid: alive["value"],
    )

    def post(url: str, payload: dict, **kwargs):
        requests.append({"url": url, "payload": payload, **kwargs})
        alive["value"] = False
        return shutdown_response_payload(
            service="shared-context-broker",
            service_instance_id=TEST_SERVICE_INSTANCE_ID,
            service_pid=4242,
        )

    monkeypatch.setattr(service_manager, "post_json", post)
    monkeypatch.setattr(
        service_manager,
        "service_probe_token",
        lambda *_args, **_kwargs: "valid-bearer",
    )

    result = stop_service(
        "broker",
        home=paths.root,
        team_home=paths.team_root,
    )

    assert result == {"status": "stopped", "mode": "broker", "pid": 4242}
    assert requests == [
        {
            "url": f"http://127.0.0.1:8766{CONTROL_SHUTDOWN_PATH}",
            "payload": {
                "schema": SERVICE_SHUTDOWN_REQUEST_SCHEMA,
                "service": "shared-context-broker",
                "service_instance_id": TEST_SERVICE_INSTANCE_ID,
                "service_pid": 4242,
            },
            "token": "valid-bearer",
                "timeout": 5.0,
        }
    ]
    assert not record_path.exists()


def test_stop_allows_authenticated_shutdown_of_upgrade_required_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    record_path = service_record_path(paths, "broker")
    old_contract = expected_service_contract("broker")
    old_contract["build_contract"] = "shared_context_clean_cutover.v3"
    old_contract["package_version"] = "0.9.0"
    old_contract["schema_versions"] = {
        **old_contract["schema_versions"],
        "assist_public_project_work_delta_request": (
            "assist_public_project_work_delta_request.v3"
        ),
        "assist_public_project_work_delta_response": (
            "assist_public_project_work_delta_response.v3"
        ),
    }
    JsonStore(paths).write_json(
        record_path,
        {
            "mode": "broker",
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 8766,
            "service_instance_id": TEST_SERVICE_INSTANCE_ID,
            "launch_contract": old_contract,
        },
    )
    alive = {"value": True}
    monkeypatch.setattr(
        service_manager,
        "process_alive",
        lambda _pid: alive["value"],
    )

    def post(*_args, **_kwargs):
        alive["value"] = False
        return shutdown_response_payload(
            service="shared-context-broker",
            service_instance_id=TEST_SERVICE_INSTANCE_ID,
            service_pid=4242,
        )

    monkeypatch.setattr(service_manager, "post_json", post)
    monkeypatch.setattr(
        service_manager,
        "service_probe_token",
        lambda *_args, **_kwargs: "valid-bearer",
    )

    result = stop_service(
        "broker",
        home=paths.root,
        team_home=paths.team_root,
    )

    assert result == {"status": "stopped", "mode": "broker", "pid": 4242}
    assert not record_path.exists()


def test_stop_timeout_never_kills_pid_and_retains_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    record_path = service_record_path(paths, "sidecar")
    JsonStore(paths).write_json(
        record_path,
        {
            "mode": "sidecar",
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 8765,
            "service_instance_id": TEST_SERVICE_INSTANCE_ID,
            "launch_contract": expected_service_contract("sidecar"),
        },
    )
    monkeypatch.setattr(service_manager, "process_alive", lambda _pid: True)
    monkeypatch.setattr(
        service_manager,
        "post_json",
        lambda *_args, **_kwargs: shutdown_response_payload(
            service="shared-context-sidecar",
            service_instance_id=TEST_SERVICE_INSTANCE_ID,
            service_pid=4242,
        ),
    )

    result = stop_service(
        "sidecar",
        home=paths.root,
        team_home=paths.team_root,
        timeout=0,
    )

    assert result["status"] == "failed"
    assert result["reason"] == "service_shutdown_timeout"
    assert result["record_retained"] is True
    assert record_path.is_file()


def test_stop_rejects_non_exact_shutdown_response_and_retains_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    record_path = service_record_path(paths, "sidecar")
    JsonStore(paths).write_json(
        record_path,
        {
            "mode": "sidecar",
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 8765,
            "service_instance_id": TEST_SERVICE_INSTANCE_ID,
            "launch_contract": expected_service_contract("sidecar"),
        },
    )
    monkeypatch.setattr(service_manager, "process_alive", lambda _pid: True)
    monkeypatch.setattr(
        service_manager,
        "post_json",
        lambda *_args, **_kwargs: {
            **shutdown_response_payload(
                service="shared-context-sidecar",
                service_instance_id=TEST_SERVICE_INSTANCE_ID,
                service_pid=4242,
            ),
            "legacy_fallback": True,
        },
    )

    result = stop_service(
        "sidecar",
        home=paths.root,
        team_home=paths.team_root,
    )

    assert result["status"] == "unverified"
    assert result["reason"] == "service_shutdown_response_invalid"
    assert result["record_retained"] is True
    assert record_path.is_file()


def test_corrupt_pid_record_is_retained_as_unverified(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    record_path = service_record_path(paths, "broker")
    JsonStore(paths).write_json(
        record_path,
        {
            "mode": "broker",
            "pid": "not-a-pid",
            "service_instance_id": TEST_SERVICE_INSTANCE_ID,
        },
    )

    status = service_status("broker", paths.root, paths.team_root)
    stopped = stop_service("broker", paths.root, paths.team_root)

    assert status["status"] == "restart_required"
    assert status["reason"] == "service_record_pid_invalid"
    assert stopped["status"] == "unverified"
    assert record_path.is_file()


def test_stop_all_propagates_an_unverified_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import service_manager

    results = iter(
        (
            {
                "status": "unverified",
                "mode": "sidecar",
                "record_retained": True,
            },
            {"status": "stopped", "mode": "broker"},
        )
    )
    monkeypatch.setattr(
        service_manager,
        "stop_service",
        lambda *_args, **_kwargs: next(results),
    )

    result = stop_all()

    assert result["status"] == "blocked"
    assert result["reason"] == "one_or_more_services_not_confirmed_stopped"


def test_failed_start_uses_popen_handle_and_removes_its_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    _ensure_isolated_local_config(paths, tmp_path)
    captured_env: dict[str, str] = {}

    class Process:
        pid = 5151

        def __init__(self) -> None:
            self.running = True
            self.terminated = False
            self.killed = False

        def poll(self):
            return None if self.running else 0

        def terminate(self) -> None:
            self.terminated = True
            self.running = False

        def kill(self) -> None:
            self.killed = True
            self.running = False

        def wait(self, timeout: float):
            del timeout
            return 0

    process = Process()

    def popen(*_args, **kwargs):
        captured_env.update(kwargs["env"])
        return process

    monkeypatch.setattr(service_manager.subprocess, "Popen", popen)
    monkeypatch.setattr(service_manager, "port_available", lambda *_args: True)
    monkeypatch.setattr(
        service_manager,
        "wait_for_service_ready",
        lambda *_args, **_kwargs: False,
    )
    result = start_service(
        "sidecar",
        host="127.0.0.1",
        port=18799,
        home=paths.root,
        team_home=paths.team_root,
        auto_port=False,
    )

    assert result["status"] == "failed"
    assert process.terminated is True
    assert process.killed is False
    assert normalize_service_instance_id(
        captured_env[SERVICE_INSTANCE_ID_ENV]
    )
    assert not service_record_path(paths, "sidecar").exists()


def test_failed_start_record_cleanup_is_pid_and_instance_cas(
    tmp_path: Path,
) -> None:
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    record_path = service_record_path(paths, "broker")
    JsonStore(paths).write_json(
        record_path,
        {
            "mode": "broker",
            "pid": 7002,
            "service_instance_id": "B" * 43,
        },
    )

    removed = service_manager.remove_service_record_if_owned(
        paths,
        "broker",
        expected_pid=7001,
        expected_service_instance_id="A" * 43,
    )

    assert removed is False
    assert JsonStore(paths).read_json(record_path, {})["pid"] == 7002


def test_stale_reused_pid_is_treated_as_stopped_and_cleaned_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name != "nt":
        pytest.skip("Windows PID reuse detection test")
    from shared_context import service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    record_path = service_record_path(paths, "broker")
    JsonStore(paths).write_json(
        record_path,
        {
            "mode": "broker",
            "pid": 53768,
            "pid_create_time_100ns": 133000000000000000,
            "pid_image_name": "python.exe",
            "host": "0.0.0.0",
            "port": 8766,
            "service_instance_id": TEST_SERVICE_INSTANCE_ID,
            "launch_contract": expected_service_contract("broker"),
        },
    )
    monkeypatch.setattr(service_manager, "process_alive", lambda _pid: True)
    monkeypatch.setattr(
        service_manager,
        "windows_process_identity",
        lambda _pid: {
            "create_time_100ns": 134000000000000000,
            "image_path": r"C:\Windows\System32\conhost.exe",
            "image_name": "conhost.exe",
        },
    )

    status = service_status("broker", paths.root, paths.team_root)
    assert status["status"] == "stopped"

    stopped = stop_service("broker", paths.root, paths.team_root)
    assert stopped["status"] == "stopped"
    assert stopped["reason"] == "not_running"
    assert not record_path.exists()


def test_sidecar_start_honors_configured_owner_endpoint_host_and_cli_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context import cli, service_manager

    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    # Without config.json, isolated default remains loopback.
    assert service_manager.preferred_sidecar_host(paths) == "127.0.0.1"

    # With team config.json specifying owner_endpoint.host = 0.0.0.0,
    # default start_service and `cli service start sidecar` must bind 0.0.0.0
    # so Broker owner-read callbacks reach the LAN endpoint.
    JsonStore(paths).write_json(
        paths.config,
        {
            "version": 1,
            "central": {"enabled": True, "url": "http://127.0.0.1:8766", "token": "t"},
            "owner_endpoint": {
                "auto_register": True,
                "url": "http://10.0.0.2:18765",
                "token": "ot",
                "host": "0.0.0.0",
                "port": 18765,
                "advertise_host": "10.0.0.2",
            },
        },
    )
    assert service_manager.preferred_sidecar_host(paths) == "0.0.0.0"

    launched: list[list[str]] = []

    class DummyProc:
        pid = 61234

    def fake_popen(cmd, **_kwargs):
        launched.append(list(cmd))
        return DummyProc()

    monkeypatch.setattr(service_manager.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(service_manager, "port_available", lambda *_args: True)
    monkeypatch.setattr(
        service_manager,
        "wait_for_service_ready",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(service_manager, "process_alive", lambda _pid: False)

    parser = cli.build_parser()
    args = parser.parse_args(
        ["--home", str(paths.root), "--team-home", str(paths.team_root), "service", "start", "sidecar"]
    )
    res = cli.dispatch_sidecar_independent(args, paths=paths)
    assert res["status"] == "started"
    assert res["host"] == "0.0.0.0"
    assert launched and launched[-1][launched[-1].index("--host") + 1] == "0.0.0.0"
    record = JsonStore(paths).read_json(service_record_path(paths, "sidecar"), {})
    assert record["host"] == "0.0.0.0"

    # Explicit --host 127.0.0.1 must still override config.json.
    service_record_path(paths, "sidecar").unlink()
    args_explicit = parser.parse_args(
        [
            "--home",
            str(paths.root),
            "--team-home",
            str(paths.team_root),
            "service",
            "start",
            "sidecar",
            "--host",
            "127.0.0.1",
        ]
    )
    res2 = cli.dispatch_sidecar_independent(args_explicit, paths=paths)
    assert res2["status"] == "started"
    assert res2["host"] == "127.0.0.1"
    assert launched[-1][launched[-1].index("--host") + 1] == "127.0.0.1"

