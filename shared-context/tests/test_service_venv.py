from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys

import pytest

from shared_context.contracts.paths import ContextPaths
from shared_context.service_manager import service_status, start_service, stop_service


@pytest.mark.skipif(
    os.name != "nt" or sys.prefix == sys.base_prefix,
    reason="Windows virtual environment process identity",
)
def test_windows_venv_service_pid_matches_authenticated_runtime(tmp_path: Path) -> None:
    home = tmp_path / "home"
    paths = ContextPaths(home, home / "team-broker")
    home.mkdir()
    paths.config.write_text(
        json.dumps({"central": {"enabled": False, "url": "", "token": ""}}),
        encoding="utf-8",
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    try:
        started = start_service(
            "broker",
            host="127.0.0.1",
            port=port,
            home=paths.root,
            team_home=paths.team_root,
            auto_port=False,
        )
        assert started["status"] == "started", started
        status = service_status("broker", paths.root, paths.team_root)
        assert status["status"] == "running", status
        assert status["runtime_contract"]["reported"]["service_pid"] == started["pid"]
    finally:
        stopped = stop_service("broker", paths.root, paths.team_root)
        assert stopped["status"] == "stopped", stopped
