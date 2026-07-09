from __future__ import annotations

import ctypes
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from .contracts.config import DEFAULT_CONFIG, load_local_config
from .contracts.paths import ContextPaths
from .contracts.storage import JsonStore
from .contracts.utils import now_iso

SERVICE_MODES = {"broker", "sidecar"}
DEFAULT_BROKER_PORT = 8766
DEFAULT_SIDECAR_PORT = 8765
SIDECAR_FALLBACK_START = 18765
SIDECAR_FALLBACK_END = 18865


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


def service_status(mode: str, home: Path | None = None, team_home: Path | None = None) -> dict[str, Any]:
    paths = ContextPaths(home, team_home)
    path = service_record_path(paths, normalize_mode(mode))
    record = JsonStore(paths).read_json(path, {})
    pid = int(record.get("pid", 0) or 0)
    alive = process_alive(pid) if pid else False
    return {
        "status": "running" if alive else "stopped",
        "mode": mode,
        "pid": pid or None,
        "record": record if record else {},
        "record_path": str(path),
    }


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
        return {"status": "already_running", **current}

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
    if token:
        command.extend(["--token", token])
    env = os.environ.copy()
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
        "command": command,
        "log_path": str(log_path),
        "started_at": now_iso(),
        "background": True,
        "detached": os.name == "nt",
    }
    JsonStore(paths).write_json(service_record_path(paths, mode), record)
    if not wait_for_service_ready(host, selected_port, process.pid, timeout=2.0):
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
            "reason": "process_exited_or_port_not_listening",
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
        "background": True,
        "detached": os.name == "nt",
    }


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


def wait_for_service_ready(host: str, port: int, pid: int, timeout: float = 2.0) -> bool:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if not process_alive(pid):
            return False
        if port_is_listening(host, port):
            return True
        time.sleep(0.1)
    return process_alive(pid) and port_is_listening(host, port)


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
    elif statuses <= {"started", "already_running", "ok"}:
        overall = "ok"
    return {"status": overall, "services": [broker, sidecar]}


def stop_all(home: Path | None = None, team_home: Path | None = None) -> dict[str, Any]:
    sidecar = stop_service("sidecar", home=home, team_home=team_home)
    broker = stop_service("broker", home=home, team_home=team_home)
    return {"status": "ok", "services": [sidecar, broker]}


def all_status(home: Path | None = None, team_home: Path | None = None) -> dict[str, Any]:
    return {
        "status": "ok",
        "services": [
            service_status("broker", home=home, team_home=team_home),
            service_status("sidecar", home=home, team_home=team_home),
        ],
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
