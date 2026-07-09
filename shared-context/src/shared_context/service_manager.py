from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .contracts.paths import ContextPaths
from .contracts.storage import JsonStore
from .contracts.utils import now_iso

SERVICE_MODES = {"broker", "sidecar"}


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


def start_service(
    mode: str,
    host: str = "127.0.0.1",
    port: int | None = None,
    token: str = "",
    home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, Any]:
    mode = normalize_mode(mode)
    paths = ContextPaths(home, team_home)
    current = service_status(mode, paths.root, paths.team_root)
    if current["status"] == "running":
        return {"status": "already_running", **current}
    port = int(port or (8766 if mode == "broker" else 8765))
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
        str(port),
    ]
    if token:
        command.extend(["--token", token])
    env = os.environ.copy()
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    with log_path.open("ab") as log:
        process = subprocess.Popen(
            command,
            cwd=str(Path.cwd()),
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=creationflags,
        )
    record = {
        "mode": mode,
        "pid": process.pid,
        "host": host,
        "port": port,
        "token_configured": bool(token),
        "home": str(paths.root),
        "team_home": str(paths.team_root),
        "command": command,
        "log_path": str(log_path),
        "started_at": now_iso(),
    }
    JsonStore(paths).write_json(service_record_path(paths, mode), record)
    time.sleep(0.2)
    status = service_status(mode, paths.root, paths.team_root)
    return {
        "status": "started" if status["status"] == "running" else "start_requested",
        "mode": mode,
        "pid": process.pid,
        "url": f"http://{host}:{port}",
        "log_path": str(log_path),
        "record_path": str(service_record_path(paths, mode)),
    }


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
    broker_port: int = 8766,
    sidecar_port: int = 8765,
    token: str = "",
    home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, Any]:
    broker = start_service("broker", host=host, port=broker_port, token=token, home=home, team_home=team_home)
    sidecar = start_service("sidecar", host=host, port=sidecar_port, token=token, home=home, team_home=team_home)
    return {"status": "ok", "services": [broker, sidecar]}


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
