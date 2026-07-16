from __future__ import annotations

import ctypes
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse, urlunparse

from .contracts.auth import AuthManager
from .contracts.broker_runtime import (
    broker_build_contract_payload,
    broker_contract_mismatches,
)
from .contracts.config import DEFAULT_CONFIG, load_local_config
from .contracts.http_client import get_json
from .contracts.paths import ContextPaths
from .contracts.sidecar_runtime import (
    sidecar_build_contract_payload,
    sidecar_contract_mismatches,
)
from .contracts.storage import JsonStore
from .contracts.utils import now_iso

SERVICE_MODES = {"broker", "sidecar"}
DEFAULT_BROKER_PORT = 8766
DEFAULT_SIDECAR_PORT = 8765
SIDECAR_FALLBACK_START = 18765
SIDECAR_FALLBACK_END = 18865
SERVICE_HEALTH_TIMEOUT_SECONDS = 1.0


def service_dir(paths: ContextPaths) -> Path:
    path = paths.runtime / "services"
    path.mkdir(parents=True, exist_ok=True)
    return path


def service_record_path(paths: ContextPaths, mode: str) -> Path:
    return service_dir(paths) / f"{mode}.json"


def service_log_path(paths: ContextPaths, mode: str) -> Path:
    log_dir = paths.logs / "services"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / f"{mode}.log"


def expected_service_contract(mode: str) -> dict[str, Any]:
    mode = normalize_mode(mode)
    if mode == "broker":
        return broker_build_contract_payload()
    return sidecar_build_contract_payload()


def service_contract_mismatches(
    mode: str,
    payload: Mapping[str, Any],
) -> list[str]:
    mode = normalize_mode(mode)
    if mode == "broker":
        return broker_contract_mismatches(payload)
    return sidecar_contract_mismatches(payload)


def service_auth_paths(paths: ContextPaths, mode: str) -> ContextPaths:
    mode = normalize_mode(mode)
    if mode == "broker":
        # Keep this identical to make_broker_server's authority root.  The
        # bearer token is read only for the local /health contract probe and
        # is never copied into a service record or CLI result.
        return ContextPaths(paths.team_root.parent, paths.team_root)
    return paths


def service_probe_token(paths: ContextPaths, mode: str) -> str:
    return AuthManager(service_auth_paths(paths, mode)).get_or_create_token()


def service_health_url(host: str, port: int) -> str:
    connect_host = connect_probe_host(host)
    rendered_host = (
        f"[{connect_host}]"
        if ":" in connect_host and not connect_host.startswith("[")
        else connect_host
    )
    return f"http://{rendered_host}:{int(port)}/health"


def runtime_contract_snapshot(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "health_status": str(payload.get("status", "")),
        "service": payload.get("service"),
        "service_contract": payload.get("service_contract"),
        "build_contract": payload.get("build_contract"),
        "package_version": payload.get("package_version"),
        "schema_versions": dict(payload.get("schema_versions", {}))
        if isinstance(payload.get("schema_versions"), Mapping)
        else payload.get("schema_versions"),
    }


def probe_service_contract(
    mode: str,
    host: str,
    port: int,
    paths: ContextPaths,
    *,
    token: str = "",
    timeout: float = SERVICE_HEALTH_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    mode = normalize_mode(mode)
    try:
        payload = get_json(
            service_health_url(host, port),
            token=token or service_probe_token(paths, mode),
            timeout=timeout,
        )
    except Exception as exc:
        return {
            "status": "unreachable",
            "reason": "health_request_failed",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    if not isinstance(payload, Mapping):
        return {
            "status": "mismatch",
            "reason": "health_payload_not_object",
        }
    mismatches = service_contract_mismatches(mode, payload)
    snapshot = runtime_contract_snapshot(payload)
    if mismatches:
        return {
            "status": "mismatch",
            "reason": "health_contract_mismatch",
            "mismatches": mismatches,
            "reported": snapshot,
        }
    return {
        "status": "ok",
        "reported": snapshot,
    }


def service_status(
    mode: str,
    home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, Any]:
    mode = normalize_mode(mode)
    paths = ContextPaths(home, team_home)
    path = service_record_path(paths, mode)
    record = JsonStore(paths).read_json(path, {})
    pid = int(record.get("pid", 0) or 0)
    alive = process_alive(pid) if pid else False
    result: dict[str, Any] = {
        "status": "stopped",
        "mode": mode,
        "pid": pid or None,
        "record": redacted_service_record(record),
        "record_path": str(path),
    }
    if not alive:
        return result

    launch_contract = record.get("launch_contract")
    launch_mismatches = (
        service_contract_mismatches(mode, launch_contract)
        if isinstance(launch_contract, Mapping)
        else ["launch_contract"]
    )
    host = str(record.get("host", "")).strip()
    try:
        port = int(record.get("port", 0) or 0)
    except (TypeError, ValueError):
        port = 0
    if not host or port <= 0:
        runtime_contract = {
            "status": "unverified",
            "reason": "service_record_endpoint_missing",
        }
    else:
        runtime_contract = probe_service_contract(
            mode,
            host,
            port,
            paths,
            timeout=SERVICE_HEALTH_TIMEOUT_SECONDS,
        )
    if launch_mismatches or runtime_contract.get("status") != "ok":
        result.update(
            {
                "status": "restart_required",
                "reason": "service_build_contract_unverified",
                "launch_contract_mismatches": launch_mismatches,
                "runtime_contract": runtime_contract,
            }
        )
        return result
    result.update(
        {
            "status": "running",
            "runtime_contract": runtime_contract,
        }
    )
    return result


def port_available(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host and not host.startswith(":") else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        # Do not set SO_REUSEADDR: on Windows it can make an occupied port look free.
        sock.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def choose_sidecar_port(
    host: str,
    preferred: int = DEFAULT_SIDECAR_PORT,
    fallback_start: int = SIDECAR_FALLBACK_START,
    fallback_end: int = SIDECAR_FALLBACK_END,
) -> int:
    preferred = int(preferred or DEFAULT_SIDECAR_PORT)
    if port_available(host, preferred):
        return preferred
    for port in range(int(fallback_start), int(fallback_end) + 1):
        if port == preferred:
            continue
        if port_available(host, port):
            return port
    raise RuntimeError(
        f"sidecar_port_range_exhausted: preferred={preferred} fallback={fallback_start}-{fallback_end} host={host}"
    )


def preferred_sidecar_port(paths: ContextPaths) -> int:
    config = load_local_config(paths)
    owner = config.get("owner_endpoint", {})
    return int(owner.get("port", DEFAULT_SIDECAR_PORT) or DEFAULT_SIDECAR_PORT)


def persist_sidecar_port(paths: ContextPaths, port: int) -> dict[str, Any]:
    store = JsonStore(paths)
    config = load_local_config(paths)
    owner = dict(config.get("owner_endpoint", DEFAULT_CONFIG["owner_endpoint"]))
    owner["port"] = int(port)
    explicit_url = str(owner.get("url", "")).strip()
    if explicit_url:
        parsed = urlparse(explicit_url)
        if parsed.hostname:
            replaced = parsed._replace(netloc=f"{parsed.hostname}:{int(port)}")
            owner["url"] = urlunparse(replaced).rstrip("/")
    config["owner_endpoint"] = owner
    with store.lock():
        store.write_json(paths.config, config)
    return config


def start_service(
    mode: str,
    host: str = "127.0.0.1",
    port: int | None = None,
    token: str = "",
    home: Path | None = None,
    team_home: Path | None = None,
    auto_port: bool = True,
) -> dict[str, Any]:
    mode = normalize_mode(mode)
    paths = ContextPaths(home, team_home)
    current = service_status(mode, paths.root, paths.team_root)
    if current["status"] == "running":
        return {**current, "status": "already_running"}
    if current["status"] == "restart_required":
        return current

    preferred_port = int(port or (DEFAULT_BROKER_PORT if mode == "broker" else preferred_sidecar_port(paths)))
    if mode == "sidecar" and auto_port:
        config_preferred = preferred_sidecar_port(paths)
        if port is None:
            preferred_port = config_preferred
        elif int(port) == DEFAULT_SIDECAR_PORT and config_preferred != DEFAULT_SIDECAR_PORT:
            # Stock default from scripts should not override a previously persisted free port.
            preferred_port = config_preferred
        else:
            preferred_port = int(port)
    selected_port = preferred_port
    port_changed = False
    if mode == "sidecar" and auto_port:
        try:
            selected_port = choose_sidecar_port(host, preferred=preferred_port)
        except RuntimeError as exc:
            return {
                "status": "failed",
                "mode": mode,
                "reason": str(exc),
                "preferred_port": preferred_port,
                "hint": f"Check {service_log_path(paths, mode)}",
            }
        port_changed = selected_port != preferred_port
        persist_sidecar_port(paths, selected_port)
    elif not port_available(host, preferred_port):
        return {
            "status": "failed",
            "mode": mode,
            "reason": f"port_unavailable:{preferred_port}",
            "preferred_port": preferred_port,
            "hint": f"Check {service_log_path(paths, mode)}",
        }

    log_path = service_log_path(paths, mode)
    command = [
        sys.executable,
        "-m",
        "shared_context.cli",
        "--home",
        str(paths.root),
        "--team-home",
        str(paths.team_root),
        "serve",
        mode,
        "--host",
        host,
        "--port",
        str(selected_port),
    ]
    env = os.environ.copy()
    if token:
        env["SHARED_CONTEXT_SERVICE_TOKEN"] = token
    probe_token = token or service_probe_token(paths, mode)
    creationflags = service_creation_flags()
    startupinfo = service_startupinfo()
    with log_path.open("ab") as log:
        process = subprocess.Popen(
            command,
            cwd=str(Path.cwd()),
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=creationflags,
            startupinfo=startupinfo,
        )
    record = {
        "mode": mode,
        "pid": process.pid,
        "host": host,
        "port": selected_port,
        "preferred_port": preferred_port,
        "port_changed": port_changed,
        "token_configured": bool(token),
        "home": str(paths.root),
        "team_home": str(paths.team_root),
        "command": redact_command_secrets(command),
        "log_path": str(log_path),
        "started_at": now_iso(),
        "launch_contract": expected_service_contract(mode),
        "background": True,
        "detached": os.name == "nt",
    }
    JsonStore(paths).write_json(service_record_path(paths, mode), record)
    if not wait_for_service_ready(
        mode,
        host,
        selected_port,
        process.pid,
        paths,
        token=probe_token,
        timeout=2.0,
    ):
        if process_alive(process.pid):
            kill_process(process.pid)
        record_path = service_record_path(paths, mode)
        if record_path.exists():
            record_path.unlink()
        return {
            "status": "failed",
            "mode": mode,
            "pid": process.pid,
            "port": selected_port,
            "preferred_port": preferred_port,
            "port_changed": port_changed,
            "url": f"http://{host}:{selected_port}",
            "reason": "process_exited_or_health_contract_not_ready",
            "log_path": str(log_path),
            "hint": f"Check {log_path}",
        }
    return {
        "status": "started",
        "mode": mode,
        "pid": process.pid,
        "port": selected_port,
        "preferred_port": preferred_port,
        "port_changed": port_changed,
        "url": f"http://{host}:{selected_port}",
        "log_path": str(log_path),
        "record_path": str(service_record_path(paths, mode)),
        "launch_contract": expected_service_contract(mode),
        "background": True,
        "detached": os.name == "nt",
    }


def redact_command_secrets(command: list[Any]) -> list[str]:
    """Keep diagnostics useful without persisting or printing CLI secrets."""

    redacted: list[str] = []
    hide_next = False
    for raw in command:
        value = str(raw)
        if hide_next:
            redacted.append("<redacted>")
            hide_next = False
            continue
        if value.startswith("--token="):
            redacted.append("--token=<redacted>")
            continue
        if value.startswith("--endpoint-secret="):
            redacted.append("--endpoint-secret=<redacted>")
            continue
        redacted.append(value)
        if value in {"--token", "--endpoint-secret"}:
            hide_next = True
    return redacted


def redacted_service_record(record: dict[str, Any]) -> dict[str, Any]:
    if not record:
        return {}
    result = dict(record)
    command = result.get("command")
    if isinstance(command, list):
        result["command"] = redact_command_secrets(command)
    result.pop("token", None)
    result.pop("endpoint_secret", None)
    return result


def service_creation_flags() -> int:
    if os.name != "nt":
        return 0
    return (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    )


def service_startupinfo() -> Any | None:
    if os.name != "nt":
        return None
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0
    return startupinfo


def wait_for_service_ready(
    mode: str,
    host: str,
    port: int,
    pid: int,
    paths: ContextPaths,
    *,
    token: str = "",
    timeout: float = 2.0,
) -> bool:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if not process_alive(pid):
            return False
        if port_is_listening(host, port):
            probe = probe_service_contract(
                mode,
                host,
                port,
                paths,
                token=token,
                timeout=min(SERVICE_HEALTH_TIMEOUT_SECONDS, 0.5),
            )
            if probe.get("status") == "ok":
                return True
            if probe.get("status") == "mismatch":
                return False
        time.sleep(0.1)
    if not process_alive(pid) or not port_is_listening(host, port):
        return False
    return (
        probe_service_contract(
            mode,
            host,
            port,
            paths,
            token=token,
            timeout=min(SERVICE_HEALTH_TIMEOUT_SECONDS, 0.5),
        ).get("status")
        == "ok"
    )


def port_is_listening(host: str, port: int) -> bool:
    connect_host = connect_probe_host(host)
    family = socket.AF_INET6 if ":" in connect_host and not connect_host.startswith(":") else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(0.2)
    try:
        sock.connect((connect_host, int(port)))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def connect_probe_host(host: str) -> str:
    normalized = str(host or "").strip()
    if normalized in {"", "0.0.0.0", "*"}:
        return "127.0.0.1"
    if normalized in {"::", "[::]"}:
        return "::1"
    return normalized


def stop_service(mode: str, home: Path | None = None, team_home: Path | None = None, timeout: float = 5.0) -> dict[str, Any]:
    mode = normalize_mode(mode)
    paths = ContextPaths(home, team_home)
    path = service_record_path(paths, mode)
    store = JsonStore(paths)
    record = store.read_json(path, {})
    pid = int(record.get("pid", 0) or 0)
    if not pid or not process_alive(pid):
        if path.exists():
            path.unlink()
        return {"status": "stopped", "mode": mode, "reason": "not_running"}
    terminate_process(pid)
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if not process_alive(pid):
            break
        time.sleep(0.1)
    if process_alive(pid):
        kill_process(pid)
    if path.exists():
        path.unlink()
    return {"status": "stopped", "mode": mode, "pid": pid}


def start_all(
    host: str = "127.0.0.1",
    broker_port: int = DEFAULT_BROKER_PORT,
    sidecar_port: int = DEFAULT_SIDECAR_PORT,
    token: str = "",
    home: Path | None = None,
    team_home: Path | None = None,
    auto_sidecar_port: bool = True,
) -> dict[str, Any]:
    broker = start_service(
        "broker",
        host=host,
        port=broker_port,
        token=token,
        home=home,
        team_home=team_home,
        auto_port=False,
    )
    if broker.get("status") not in {
        "started",
        "already_running",
        "running",
        "ok",
    }:
        # Sidecar immediately starts background sync.  Never launch a current
        # Sidecar against an old, unverified, or failed Broker during a clean
        # cutover.
        sidecar = {
            "status": "skipped",
            "mode": "sidecar",
            "reason": "broker_not_ready",
            "broker_status": str(broker.get("status", "failed")),
        }
        return {
            "status": (
                "restart_required"
                if broker.get("status") == "restart_required"
                else "failed"
            ),
            "services": [broker, sidecar],
        }
    sidecar = start_service(
        "sidecar",
        host=host,
        port=sidecar_port,
        token=token,
        home=home,
        team_home=team_home,
        auto_port=auto_sidecar_port,
    )
    statuses = {broker.get("status"), sidecar.get("status")}
    overall = "ok"
    if "failed" in statuses:
        overall = "failed"
    elif "restart_required" in statuses:
        overall = "restart_required"
    elif statuses <= {"started", "already_running", "ok"}:
        overall = "ok"
    return {"status": overall, "services": [broker, sidecar]}


def stop_all(home: Path | None = None, team_home: Path | None = None) -> dict[str, Any]:
    sidecar = stop_service("sidecar", home=home, team_home=team_home)
    broker = stop_service("broker", home=home, team_home=team_home)
    return {"status": "ok", "services": [sidecar, broker]}


def all_status(home: Path | None = None, team_home: Path | None = None) -> dict[str, Any]:
    services = [
        service_status("broker", home=home, team_home=team_home),
        service_status("sidecar", home=home, team_home=team_home),
    ]
    return {
        "status": (
            "restart_required"
            if any(item.get("status") == "restart_required" for item in services)
            else "ok"
        ),
        "services": services,
    }


def normalize_mode(mode: str) -> str:
    normalized = mode.strip().lower()
    if normalized == "central":
        normalized = "broker"
    if normalized not in SERVICE_MODES:
        raise ValueError(f"unknown_service_mode:{mode}")
    return normalized


def process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        return windows_process_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def windows_process_alive(pid: int) -> bool:
    process_query_limited_information = 0x1000
    handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong()
        if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == 259
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def terminate_process(pid: int) -> None:
    try:
        if os.name == "nt":
            os.kill(pid, signal.CTRL_BREAK_EVENT)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        return


def kill_process(pid: int) -> None:
    try:
        if os.name == "nt":
            os.kill(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        return
