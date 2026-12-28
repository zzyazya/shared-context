from __future__ import annotations

import ctypes
from datetime import datetime
import os
import secrets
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
from .contracts.http_client import get_json, post_json
from .contracts.paths import ContextPaths
from .contracts.sidecar_runtime import (
    sidecar_build_contract_payload,
    sidecar_contract_mismatches,
)
from .contracts.service_identity import (
    SERVICE_INSTANCE_ID_ENV,
    new_service_instance_id,
    normalize_service_instance_id,
)
from .contracts.service_control import (
    CONTROL_SHUTDOWN_PATH,
    shutdown_request_payload,
    validate_shutdown_response,
)
from .contracts.storage import JsonStore, process_file_lock
from .contracts.utils import now_iso

SERVICE_MODES = {"broker", "sidecar"}
DEFAULT_BROKER_PORT = 8766
DEFAULT_SIDECAR_PORT = 8765
SIDECAR_FALLBACK_START = 18765
SIDECAR_FALLBACK_END = 18865
SERVICE_HEALTH_TIMEOUT_SECONDS = 1.0
SERVICE_STARTUP_TIMEOUT_SECONDS = 15.0
SERVICE_LAUNCH_LOCK_TIMEOUT_SECONDS = 15.0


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


def service_launch_lock_path(paths: ContextPaths, mode: str) -> Path:
    return service_dir(paths) / f"{normalize_mode(mode)}.launch.lock"


def service_owner_lock_path(paths: ContextPaths, mode: str) -> Path:
    return service_dir(paths) / f"{normalize_mode(mode)}.owner.lock"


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
        # bearer token is read only for local health/control requests and is
        # never copied into a service record or CLI result.
        return ContextPaths(paths.team_root.parent, paths.team_root)
    return ContextPaths(paths.runtime / "services" / "sidecar-auth", paths.team_root)


def service_probe_token(paths: ContextPaths, mode: str) -> str:
    if normalize_mode(mode) == "sidecar":
        record = JsonStore(paths).read_json(service_record_path(paths, mode), {})
        legacy = AuthManager(paths)
        if record and record.get("auth_scope") != "sidecar" and legacy.auth_file.exists():
            return legacy.get_or_create_token()
    return AuthManager(service_auth_paths(paths, mode)).get_or_create_token()


def configure_service_token(
    paths: ContextPaths,
    mode: str,
    explicit_token: str = "",
) -> str:
    manager = AuthManager(service_auth_paths(paths, mode))
    if normalize_mode(mode) == "sidecar":
        store = JsonStore(paths)
        with store.lock():
            config = load_local_config(paths)
            configured = str(config["owner_endpoint"].get("token", "")).strip()
            selected = str(explicit_token).strip() or configured
            if not selected:
                legacy = AuthManager(paths)
                selected = (
                    manager.get_or_create_token()
                    if manager.auth_file.exists() or not legacy.auth_file.exists()
                    else str(store.read_json(legacy.auth_file, {}).get("token", "")).strip()
                )
            selected = selected or manager.get_or_create_token()
            manager.configure_token(selected)
            if configured != selected:
                config["owner_endpoint"]["token"] = selected
                store.write_json(paths.config, config)
        return selected
    if str(explicit_token).strip():
        return manager.configure_token(explicit_token)
    return manager.get_or_create_token()


def service_health_url(host: str, port: int) -> str:
    return service_http_url(host, port, "/health")


def service_shutdown_url(host: str, port: int) -> str:
    return service_http_url(host, port, CONTROL_SHUTDOWN_PATH)


def service_http_url(host: str, port: int, path: str) -> str:
    connect_host = connect_probe_host(host)
    rendered_host = (
        f"[{connect_host}]"
        if ":" in connect_host and not connect_host.startswith("[")
        else connect_host
    )
    return f"http://{rendered_host}:{int(port)}{path}"


def runtime_contract_snapshot(payload: Mapping[str, Any]) -> dict[str, Any]:
    try:
        service_pid = int(payload.get("service_pid", 0) or 0)
    except (TypeError, ValueError):
        service_pid = 0
    return {
        "health_status": str(payload.get("status", "")),
        "service": payload.get("service"),
        "service_contract": payload.get("service_contract"),
        "build_contract": payload.get("build_contract"),
        "package_version": payload.get("package_version"),
        **({"member_release_id": payload["member_release_id"]} if payload.get("member_release_id") else {}),
        "schema_versions": dict(payload.get("schema_versions", {}))
        if isinstance(payload.get("schema_versions"), Mapping)
        else payload.get("schema_versions"),
        "service_instance_id": normalize_service_instance_id(
            payload.get("service_instance_id", "")
        ),
        "service_pid": service_pid or None,
    }


def probe_service_contract(
    mode: str,
    host: str,
    port: int,
    paths: ContextPaths,
    *,
    token: str = "",
    expected_service_instance_id: str = "",
    expected_pid: int | None = None,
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
    raw_expected_instance_id = str(expected_service_instance_id or "").strip()
    expected_instance_id = normalize_service_instance_id(
        raw_expected_instance_id
    )
    reported_instance_id = normalize_service_instance_id(
        payload.get("service_instance_id", "")
    )
    if raw_expected_instance_id and not expected_instance_id:
        mismatches.append("service_instance_id")
    elif expected_instance_id and (
        not reported_instance_id
        or not secrets.compare_digest(
            expected_instance_id,
            reported_instance_id,
        )
    ):
        mismatches.append("service_instance_id")
    if expected_pid is not None:
        try:
            reported_pid = int(payload.get("service_pid", 0) or 0)
        except (TypeError, ValueError):
            reported_pid = 0
        if reported_pid != int(expected_pid):
            mismatches.append("service_pid")
    mismatches = list(dict.fromkeys(mismatches))
    snapshot = runtime_contract_snapshot(payload)
    if mismatches:
        return {
            "status": "mismatch",
            "reason": "health_identity_or_contract_mismatch",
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
    raw_pid = record.get("pid", 0)
    try:
        pid = int(raw_pid or 0)
    except (TypeError, ValueError):
        pid = 0
    pid_invalid = bool(record) and (pid <= 0 or isinstance(raw_pid, bool))
    alive = recorded_process_alive(pid, record) if pid else False
    result: dict[str, Any] = {
        "status": "stopped",
        "mode": mode,
        "pid": pid or None,
        "record": redacted_service_record(record),
        "record_path": str(path),
    }
    if pid_invalid:
        result.update(
            {
                "status": "restart_required",
                "reason": "service_record_pid_invalid",
                "record_retained": True,
            }
        )
        return result
    if not alive:
        return result

    launch_contract = record.get("launch_contract")
    launch_mismatches = (
        service_contract_mismatches(mode, launch_contract)
        if isinstance(launch_contract, Mapping)
        else ["launch_contract"]
    )
    host = str(record.get("host", "")).strip()
    service_instance_id = normalize_service_instance_id(
        record.get("service_instance_id", "")
    )
    try:
        port = int(record.get("port", 0) or 0)
    except (TypeError, ValueError):
        port = 0
    if not service_instance_id:
        runtime_contract = {
            "status": "unverified",
            "reason": "service_record_instance_id_missing_or_invalid",
        }
    elif not host or port <= 0:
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
            expected_service_instance_id=service_instance_id,
            expected_pid=pid,
            timeout=SERVICE_HEALTH_TIMEOUT_SECONDS,
        )
    if launch_mismatches or runtime_contract.get("status") != "ok":
        raw_runtime_mismatches = runtime_contract.get("mismatches", [])
        runtime_mismatches = (
            list(raw_runtime_mismatches)
            if isinstance(raw_runtime_mismatches, (list, tuple))
            else []
        )
        runtime_status = str(runtime_contract.get("status", ""))
        identity_unverified = (
            not service_instance_id
            or runtime_status in {"unreachable", "unverified"}
            or (runtime_status == "mismatch" and not runtime_mismatches)
            or any(
                mismatch in {"service_instance_id", "service_pid"}
                for mismatch in runtime_mismatches
            )
        )
        result.update(
            {
                "status": "restart_required",
                "reason": (
                    "service_identity_unverified"
                    if identity_unverified
                    else "service_build_contract_unverified"
                ),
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
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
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


def preferred_sidecar_host(paths: ContextPaths) -> str:
    config = load_local_config(paths)
    owner = config.get("owner_endpoint", {})
    configured = str(owner.get("host", "") or "").strip()
    if configured and (
        paths.config.exists()
        or bool(config.get("central", {}).get("enabled", False))
    ):
        return configured
    return "127.0.0.1"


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
    host: str | None = None,
    port: int | None = None,
    token: str = "",
    home: Path | None = None,
    team_home: Path | None = None,
    auto_port: bool = True,
) -> dict[str, Any]:
    mode = normalize_mode(mode)
    paths = ContextPaths(home, team_home)
    resolved_host = str(host or "").strip() or (
        preferred_sidecar_host(paths) if mode == "sidecar" else "127.0.0.1"
    )
    try:
        with process_file_lock(
            service_launch_lock_path(paths, mode),
            timeout=SERVICE_LAUNCH_LOCK_TIMEOUT_SECONDS,
        ):
            return _start_service_owned(
                mode,
                host=resolved_host,
                port=port,
                token=token,
                paths=paths,
                auto_port=auto_port,
            )
    except TimeoutError:
        return {
            "status": "failed",
            "mode": mode,
            "reason": f"{mode}_launch_owner_busy",
            "hint": f"Check {service_log_path(paths, mode)}",
        }


def _start_service_owned(
    mode: str,
    *,
    host: str,
    port: int | None,
    token: str,
    paths: ContextPaths,
    auto_port: bool,
) -> dict[str, Any]:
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

    service_token = configure_service_token(paths, mode, token)
    service_instance_id = new_service_instance_id()
    log_path = service_log_path(paths, mode)
    from .runtime_launch import module_command

    launch = module_command("shared_context.cli")
    python_executable = sys.executable
    env = os.environ.copy()
    if not getattr(sys, "frozen", False) and os.name == "nt" and sys.prefix != sys.base_prefix:
        python_executable = sys._base_executable
        env["__PYVENV_LAUNCHER__"] = sys.executable
        launch[0] = python_executable
    command = [
        *launch,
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
    env["SHARED_CONTEXT_SERVICE_TOKEN"] = service_token
    env[SERVICE_INSTANCE_ID_ENV] = service_instance_id
    env["SHARED_CONTEXT_AUTOLOAD_ENV_FILES"] = "0"
    if not env.get("SHARED_CONTEXT_CODEX_CLI_BIN", "").strip():
        from .contracts.llm_transport import codex_executable

        resolved = Path(codex_executable(env))
        if resolved.is_absolute() and resolved.is_file():
            env["SHARED_CONTEXT_CODEX_CLI_HINT"] = str(resolved)
    if mode == "sidecar":
        env["SHARED_CONTEXT_MANAGED_ENV_FILE"] = str(paths.root / "member.env")
        env["SHARED_CONTEXT_ENV_FILE"] = str(paths.root / "member.env")
    else:
        env["SHARED_CONTEXT_TEAM_ENV_FILE"] = str(paths.root.parent / "shared-context.team.env")
    if getattr(sys, "frozen", False):
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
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
    process_identity = windows_process_identity(process.pid) if os.name == "nt" else None
    record = {
        "mode": mode,
        "pid": process.pid,
        **(
            {
                "pid_create_time_100ns": process_identity["create_time_100ns"],
                "pid_image_name": process_identity["image_name"],
            }
            if process_identity
            else {}
        ),
        "service_instance_id": service_instance_id,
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
        **({"auth_scope": "sidecar"} if mode == "sidecar" else {}),
    }
    JsonStore(paths).write_json(service_record_path(paths, mode), record)
    if not wait_for_service_ready(
        mode,
        host,
        selected_port,
        process.pid,
        paths,
        token=service_token,
        expected_service_instance_id=service_instance_id,
        timeout=SERVICE_STARTUP_TIMEOUT_SECONDS,
    ):
        stop_spawned_process(process)
        record_removed = remove_service_record_if_owned(
            paths,
            mode,
            expected_pid=process.pid,
            expected_service_instance_id=service_instance_id,
        )
        return {
            "status": "failed",
            "mode": mode,
            "pid": process.pid,
            "port": selected_port,
            "preferred_port": preferred_port,
            "port_changed": port_changed,
            "url": f"http://{host}:{selected_port}",
            "reason": "process_exited_or_health_contract_not_ready",
            "record_removed": record_removed,
            "record_retained": service_record_path(paths, mode).exists(),
            "log_path": str(log_path),
            "hint": f"Check {log_path}",
        }
    return {
        "status": "started",
        "mode": mode,
        "pid": process.pid,
        "host": host,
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


def remove_service_record_if_owned(
    paths: ContextPaths,
    mode: str,
    *,
    expected_pid: int,
    expected_service_instance_id: str,
) -> bool:
    """Delete only the exact launch record created by the failing process."""

    mode = normalize_mode(mode)
    expected_instance = normalize_service_instance_id(
        expected_service_instance_id
    )
    if expected_pid <= 0 or not expected_instance:
        return False
    path = service_record_path(paths, mode)
    store = JsonStore(paths)
    with store.lock():
        record = store.read_json(path, {})
        try:
            record_pid = int(record.get("pid", 0) or 0)
        except (TypeError, ValueError):
            return False
        record_instance = normalize_service_instance_id(
            record.get("service_instance_id", "")
        )
        if (
            record_pid != int(expected_pid)
            or not record_instance
            or not secrets.compare_digest(record_instance, expected_instance)
        ):
            return False
        try:
            path.unlink()
        except FileNotFoundError:
            return False
    return True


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
    expected_service_instance_id: str = "",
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
                expected_service_instance_id=(
                    expected_service_instance_id
                ),
                expected_pid=pid,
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
            expected_service_instance_id=expected_service_instance_id,
            expected_pid=pid,
            timeout=min(SERVICE_HEALTH_TIMEOUT_SECONDS, 0.5),
        ).get("status")
        == "ok"
    )


def stop_spawned_process(
    process: subprocess.Popen[Any],
    *,
    timeout: float = 1.0,
) -> None:
    """Stop only the process represented by the launcher's live handle."""

    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=max(0.0, float(timeout)))
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=max(0.0, float(timeout)))
        except (OSError, subprocess.TimeoutExpired):
            return
    except OSError:
        return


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


def stop_service(
    mode: str,
    home: Path | None = None,
    team_home: Path | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    mode = normalize_mode(mode)
    paths = ContextPaths(home, team_home)
    try:
        with process_file_lock(
            service_launch_lock_path(paths, mode),
            timeout=SERVICE_LAUNCH_LOCK_TIMEOUT_SECONDS,
        ):
            return _stop_service_owned(mode, paths, timeout)
    except TimeoutError as exc:
        path = service_record_path(paths, mode)
        return {
            "status": "unverified",
            "mode": mode,
            "pid": None,
            "reason": "service_stop_lock_timeout",
            "error_type": type(exc).__name__,
            "error": str(exc),
            "record_path": str(path),
            "record_retained": path.exists(),
        }


def _stop_service_owned(
    mode: str,
    paths: ContextPaths,
    timeout: float,
) -> dict[str, Any]:
    path = service_record_path(paths, mode)
    store = JsonStore(paths)
    record = store.read_json(path, {})
    raw_pid = record.get("pid", 0)
    try:
        pid = int(raw_pid or 0)
    except (TypeError, ValueError):
        pid = 0
    if record and (pid <= 0 or isinstance(raw_pid, bool)):
        return {
            "status": "unverified",
            "mode": mode,
            "pid": None,
            "reason": "service_record_pid_invalid",
            "record_path": str(path),
            "record_retained": True,
        }
    if not pid or not recorded_process_alive(pid, record):
        if path.exists():
            path.unlink()
        return {"status": "stopped", "mode": mode, "reason": "not_running"}

    service_instance_id = normalize_service_instance_id(
        record.get("service_instance_id", "")
    )
    launch_contract = record.get("launch_contract")
    launch_mismatches = (
        service_contract_mismatches(mode, launch_contract)
        if isinstance(launch_contract, Mapping)
        else ["launch_contract"]
    )
    # A process that needs a build/schema upgrade must still be stoppable.
    # Stop authority comes from the stable service identity recorded at
    # launch, the authenticated control token, and the shutdown endpoint's
    # exact instance-id/PID response.  Requiring the old process to advertise
    # the *new* package/build/schema contract makes every clean cutover
    # impossible and tempts callers to fall back to an unsafe PID kill.
    stop_identity_mismatches = [
        mismatch
        for mismatch in launch_mismatches
        if mismatch in {"launch_contract", "service", "service_contract"}
    ]
    if str(record.get("mode", "")) != mode:
        stop_identity_mismatches.append("mode")
    host = str(record.get("host", "")).strip()
    try:
        port = int(record.get("port", 0) or 0)
    except (TypeError, ValueError):
        port = 0
    if (
        not service_instance_id
        or stop_identity_mismatches
        or not host
        or port <= 0
    ):
        return {
            "status": "unverified",
            "mode": mode,
            "pid": pid,
            "reason": "service_identity_or_launch_contract_unverified",
            "launch_contract_mismatches": stop_identity_mismatches,
            "record_path": str(path),
            "record_retained": True,
        }

    expected_service = str(expected_service_contract(mode)["service"])
    stop_timeout = max(0.0, float(timeout))
    shutdown_request = shutdown_request_payload(
        service=expected_service,
        service_instance_id=service_instance_id,
        service_pid=pid,
    )
    try:
        shutdown_response = post_json(
            service_shutdown_url(host, port),
            shutdown_request,
            token=service_probe_token(paths, mode),
            timeout=max(SERVICE_HEALTH_TIMEOUT_SECONDS, stop_timeout),
        )
    except Exception as exc:
        return {
            "status": "unverified",
            "mode": mode,
            "pid": pid,
            "reason": "service_shutdown_request_failed",
            "error_type": type(exc).__name__,
            "error": str(exc),
            "record_path": str(path),
            "record_retained": True,
        }
    try:
        validate_shutdown_response(
            shutdown_response,
            expected_service=expected_service,
            expected_service_instance_id=service_instance_id,
            expected_service_pid=pid,
        )
    except (TypeError, ValueError) as exc:
        return {
            "status": "unverified",
            "mode": mode,
            "pid": pid,
            "reason": "service_shutdown_response_invalid",
            "error_type": type(exc).__name__,
            "error": str(exc),
            "record_path": str(path),
            "record_retained": True,
        }

    started = time.monotonic()
    while time.monotonic() - started < stop_timeout:
        if not process_alive(pid):
            break
        time.sleep(0.1)
    if process_alive(pid):
        return {
            "status": "failed",
            "mode": mode,
            "pid": pid,
            "reason": "service_shutdown_timeout",
            "record_path": str(path),
            "record_retained": True,
        }
    if path.exists():
        path.unlink()
    return {"status": "stopped", "mode": mode, "pid": pid}


def start_all(
    host: str | None = None,
    broker_port: int = DEFAULT_BROKER_PORT,
    sidecar_port: int = DEFAULT_SIDECAR_PORT,
    token: str = "",
    home: Path | None = None,
    team_home: Path | None = None,
    auto_sidecar_port: bool = True,
) -> dict[str, Any]:
    broker = start_service(
        "broker",
        host=host or "127.0.0.1",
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
    services = [sidecar, broker]
    unfinished = [
        item for item in services if item.get("status") != "stopped"
    ]
    if unfinished:
        return {
            "status": (
                "blocked"
                if any(item.get("status") == "unverified" for item in unfinished)
                else "failed"
            ),
            "reason": "one_or_more_services_not_confirmed_stopped",
            "services": services,
        }
    return {"status": "ok", "services": services}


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


def _windows_kernel32() -> Any:
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def windows_process_alive(pid: int) -> bool:
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    kernel32 = _windows_kernel32()
    handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return int(exit_code.value) == 259
    finally:
        kernel32.CloseHandle(handle)


def windows_process_identity(pid: int) -> dict[str, Any] | None:
    """Return Windows creation time (100ns ticks) and executable basename for a live PID."""

    if os.name != "nt" or int(pid or 0) <= 0:
        return None
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    kernel32 = _windows_kernel32()
    handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
    if not handle:
        return None
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or int(exit_code.value) != 259:
            return None
        creation = wintypes.FILETIME()
        exit_ft = wintypes.FILETIME()
        kernel_ft = wintypes.FILETIME()
        user_ft = wintypes.FILETIME()
        create_ticks = 0
        if kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_ft),
            ctypes.byref(kernel_ft),
            ctypes.byref(user_ft),
        ):
            create_ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        image_path = ""
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            image_path = buf.value
        return {
            "create_time_100ns": create_ticks,
            "image_path": image_path,
            "image_name": Path(image_path).name.lower() if image_path else "",
        }
    finally:
        kernel32.CloseHandle(handle)


def _normalize_exe_stem(name: str) -> str:
    base = Path(str(name or "").strip()).name.lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def recorded_process_alive(pid: int, record: Mapping[str, Any] | None) -> bool:
    """Verify PID is alive and not an unrelated Windows process that reused a dead PID."""

    if not process_alive(pid):
        return False
    if os.name != "nt" or not isinstance(record, Mapping):
        return True
    identity = windows_process_identity(pid)
    if identity is None:
        # Inconclusive (e.g. unit test monkeypatching process_alive or insufficient access):
        # fall back conservatively to process_alive.
        return True

    recorded_ticks = record.get("pid_create_time_100ns")
    live_ticks = int(identity.get("create_time_100ns") or 0)
    if recorded_ticks and live_ticks:
        try:
            if int(recorded_ticks) != live_ticks:
                return False
        except (TypeError, ValueError):
            pass

    live_stem = _normalize_exe_stem(str(identity.get("image_name") or ""))
    expected_name = str(record.get("pid_image_name") or "").strip()
    if not expected_name:
        command = record.get("command")
        if isinstance(command, (list, tuple)) and command:
            expected_name = str(command[0] or "").strip()
    expected_stem = _normalize_exe_stem(expected_name)
    if live_stem and expected_stem and live_stem != expected_stem:
        return False

    started_at = str(record.get("started_at") or "").strip()
    if started_at and live_ticks and not recorded_ticks:
        try:
            started_unix = datetime.fromisoformat(started_at).timestamp()
            live_unix = (live_ticks - 116444736000000000) / 10_000_000.0
            if abs(live_unix - started_unix) > 120.0:
                return False
        except ValueError:
            pass
    return True
