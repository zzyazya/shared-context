from __future__ import annotations

import json
import asyncio
import hashlib
import os
from pathlib import Path
import sqlite3
import socket
import subprocess
import sys
import zipfile

import pytest

from shared_context import installer
from shared_context.member_install import check_state, database_signature, prepare
from shared_context.runtime_launch import agent_command, distribution_root, module_command


def test_offline_build_requires_intact_distribution_and_identical_settings(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    from build_member import verify_previous_distribution

    archive = tmp_path / "runtime-and-services-win-x64.zip"
    configuration = {"central": {"url": "https://broker.test", "token": "team-test-token"}}
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("shared-context-client/shared-context.config.json", json.dumps(configuration))
    manifest = {"sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    (tmp_path / "release-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    verify_previous_distribution(tmp_path, configuration)
    with pytest.raises(ValueError, match="offline_member_configuration_changed"):
        verify_previous_distribution(tmp_path, {"central": {**configuration["central"], "token": "changed"}})
    archive.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="digest_mismatch"):
        verify_previous_distribution(tmp_path, configuration)


def test_frozen_launch_uses_native_modes_without_python_module_arguments(tmp_path, monkeypatch):
    executable = tmp_path / "shared-context-client.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(executable))
    assert module_command("shared_context.cli") == [str(executable), "cli"]
    assert module_command("shared_context.mcp.server") == [str(executable), "mcp"]
    assert distribution_root() == tmp_path


def test_managed_agent_registration_and_hook_ownership(tmp_path, monkeypatch):
    python = tmp_path / "python.exe"
    launcher = tmp_path / "shared-context-launcher.py"
    python.touch()
    launcher.touch()
    monkeypatch.setenv("SHARED_CONTEXT_MANAGED_PYTHON", str(python))
    monkeypatch.setenv("SHARED_CONTEXT_MANAGED_LAUNCHER", str(launcher))
    home = tmp_path / "context"
    server = installer.shared_context_mcp_server(home)
    assert server["command"] == str(python)
    assert server["args"] == [str(launcher), "mcp"]
    command = installer.shared_context_hook_command("codex", "UserPromptSubmit", home)
    assert installer.is_shared_context_hook_command(command)
    assert "shared_context.hook_adapter" not in command
    assert "mcp" in installer.codex_config_block(home)
    assert installer.is_shared_context_hook_command("python -m shared_context.hook_adapter --agent codex")
    assert not installer.is_shared_context_hook_command("python unrelated.py hook")


def test_partial_managed_launcher_configuration_is_rejected(monkeypatch):
    monkeypatch.setenv("SHARED_CONTEXT_MANAGED_PYTHON", "invalid.exe")
    monkeypatch.delenv("SHARED_CONTEXT_MANAGED_LAUNCHER", raising=False)
    with pytest.raises(ValueError, match="pair_required"):
        agent_command("shared_context.mcp.server")


def test_schema_preflight_is_read_only_and_preserves_incompatible_state(tmp_path):
    database_path = tmp_path / "runtime" / "data.db"
    database_path.parent.mkdir()
    with sqlite3.connect(database_path) as database:
        database.executescript(
            "CREATE TABLE schema_meta(key TEXT, value TEXT);"
            "INSERT INTO schema_meta VALUES('schema_version','old.v1');"
        )
    before = database_path.read_bytes()
    signature = database_signature(database_path)
    expected = json.loads(json.dumps(signature))
    expected["versions"]["schema_meta"] = [["current.v2"]]
    assert check_state(tmp_path, {"runtime/data.db": expected}) == ["runtime/data.db"]
    assert database_path.read_bytes() == before
    assert check_state(tmp_path, {"runtime/data.db": signature}) == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows wildcard bind semantics")
def test_member_port_probe_does_not_overlap_existing_loopback_service():
    from shared_context.service_manager import port_available

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert not port_available("0.0.0.0", port)
        assert not port_available("127.0.0.1", port)


def test_incompatible_prepare_does_not_stop_service_or_register_agent(tmp_path, monkeypatch):
    from shared_context import service_manager

    home = tmp_path / "home"
    home.mkdir()
    database_path = home / "old.db"
    with sqlite3.connect(database_path) as database:
        database.execute("CREATE TABLE schema_meta(version INTEGER)")
        database.execute("INSERT INTO schema_meta VALUES(1)")
    signature = database_signature(database_path)
    signature["versions"]["schema_meta"] = [[2]]
    release = tmp_path / "release"
    release.mkdir()
    (release / "client-release.json").write_text(json.dumps({"database_signatures": {"old.db": signature}}))
    before = database_path.read_bytes()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("incompatible updates must not touch services")

    monkeypatch.setattr(service_manager, "service_status", forbidden)
    monkeypatch.setattr(service_manager, "stop_service", forbidden)
    result = prepare(
        home=home, team_home=tmp_path / "team", codex_home=tmp_path / "codex",
        launcher_python=Path(sys.executable), launcher=tmp_path / "launcher.py",
        release_root=release,
    )
    assert result["status"] == "update_blocked"
    assert database_path.read_bytes() == before
    assert not (tmp_path / "codex").exists()
    assert not (home / "member-install.lock").exists()


@pytest.mark.skipif(
    not (Path(__file__).parents[1] / "dist/shared-context-client/shared-context-client.exe").is_file(),
    reason="build the member distribution first",
)
def test_real_member_executable_mcp_hook_and_service_lifecycle(tmp_path, monkeypatch):
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters
    from shared_context.mcp.surface import CONSUMER_MCP_TOOL_NAMES

    release = Path(__file__).parents[1] / "dist/shared-context-client"
    executable = release / "shared-context-client.exe"
    home, team, codex = tmp_path / "成员状态", tmp_path / "team", tmp_path / "codex"
    launcher = tmp_path / "shared-context-launcher.py"
    launcher.touch()
    environment = {**os.environ, "SHARED_CONTEXT_HOME": str(home),
                   "SHARED_CONTEXT_TEAM_HOME": str(team), "SHARED_CONTEXT_AUTOLOAD_ENV_FILES": "0"}
    for name in list(environment):
        if name.startswith("SHARED_CONTEXT_PLUGIN_LLM_"):
            environment.pop(name)

    def run(*arguments, input=None):
        completed = subprocess.run(
            [str(executable), *map(str, arguments)], input=input,
            capture_output=True, text=True, encoding="utf-8", env=environment, timeout=45,
        )
        assert completed.returncode == 0, completed.stderr + completed.stdout
        return json.loads(completed.stdout)

    info = run("info")
    assert info["schema"] == "shared_context_member_release.v1"
    empty_settings = run("settings", "show", "--home", home)
    assert empty_settings["endpoint"] == empty_settings["model"] == ""
    assert not empty_settings["api_key_present"]
    hook = run("hook", "--agent", "codex", "--event", "UserPromptSubmit",
               "--home", home, input='{"prompt":"local work","session_id":"native-test"}')
    assert hook["continue"] is True

    async def connect():
        async with Client(
            StdioServerParameters(command=str(executable), args=["mcp"], env=environment),
            read_timeout_seconds=15,
        ) as client:
            listing = await client.list_tools()
            assert {tool.name for tool in listing.tools} == set(CONSUMER_MCP_TOOL_NAMES)
            readiness = await client.call_tool("shared_context_setup", {"action": "status", "workspace_path": str(tmp_path)})
            assert readiness.structured_content["status"] == "identity_required"

    asyncio.run(asyncio.wait_for(connect(), timeout=45))
    try:
        result = run(
            "prepare", "--home", home, "--team-home", team, "--codex-home", codex,
            "--launcher-python", sys.executable, "--launcher", launcher,
        )
        assert result["status"] == "ok", result
        assert not (home / "identity.json").exists()
        assert not json.loads((home / "workspaces.json").read_text(encoding="utf-8"))["workspaces"]
        status = run("cli", "--home", home, "--team-home", team, "service", "status", "sidecar")
        assert status["status"] == "running"
        assert status["runtime_contract"]["reported"]["member_release_id"] == info["release_id"]
        assert status["record"]["command"][:2] == [str(executable), "cli"]
        assert "shared-context-launcher.py" in (codex / "hooks.json").read_text(encoding="utf-8")
        configurations = [codex / "config.toml", codex / "hooks.json"]
        snapshots = {
            path: (path.read_bytes(), path.stat().st_mtime_ns) for path in configurations
        }
        files = set(codex.iterdir())
        repeated = run(
            "prepare", "--home", home, "--team-home", team, "--codex-home", codex,
            "--launcher-python", sys.executable, "--launcher", launcher,
        )
        assert repeated["status"] == "ok", repeated
        assert all(not item["changed"] for item in repeated["registrations"])
        assert all(item["backup_path"] is None for item in repeated["registrations"])
        assert set(codex.iterdir()) == files
        assert {
            path: (path.read_bytes(), path.stat().st_mtime_ns) for path in configurations
        } == snapshots
        configured = run("settings", "set", "--home", home, input=json.dumps({
            "api_key": "native-local-test-key", "model": "native-test-model",
            "api_protocol": "responses",
        }))
        assert configured["api_key_present"]
        assert "native-local-test-key" not in json.dumps(configured)
        settings = run("settings", "show", "--home", home)
        assert settings["model"] == "native-test-model"
        assert settings["api_protocol"] == "responses"
        assert settings["api_key_present"]
        cleared = run("settings", "set", "--home", home, input='{"clear_api_key":true}')
        assert not cleared["api_key_present"]
    finally:
        run("cli", "--home", home, "--team-home", team, "service", "stop", "sidecar")
