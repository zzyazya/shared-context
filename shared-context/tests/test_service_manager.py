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
    persist_sidecar_port,
    port_available,
    port_is_listening,
    preferred_sidecar_port,
    service_creation_flags,
    service_startupinfo,
    start_service,
    stop_service,
)


def _occupy_port(host: str, port: int = 0) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # Keep exclusive bind semantics so Windows occupancy checks match production.
    sock.bind((host, port))
    sock.listen(1)
    return sock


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
    from shared_context.contracts.paths import ContextPaths

    paths = ContextPaths(tmp_path / "home")
    ensure_local_config(paths)
    persist_sidecar_port(paths, 18770)
    config = load_local_config(paths)
    assert config["owner_endpoint"]["port"] == 18770
    assert preferred_sidecar_port(paths) == 18770


def test_start_sidecar_auto_selects_free_port_when_preferred_busy(tmp_path: Path) -> None:
    from shared_context.contracts.paths import ContextPaths

    home = tmp_path / "home"
    paths = ContextPaths(home)
    ensure_local_config(paths)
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
    from shared_context.contracts.paths import ContextPaths

    home = tmp_path / "home"
    paths = ContextPaths(home)
    ensure_local_config(paths)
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
