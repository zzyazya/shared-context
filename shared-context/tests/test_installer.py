from __future__ import annotations

import json
from pathlib import Path

from shared_context.cli import main as cli_main
from shared_context.installer import (
    SHARED_CONTEXT_MCP_MODULE,
    install_all_agent_mcp,
    install_codex_mcp_config,
    install_cursor_mcp,
    install_shared_context_config,
    mcp_python_command,
    shared_context_env_file,
    shared_context_team_env_file,
    uninstall_all_agent_mcp,
    uninstall_codex_mcp_config,
)


def test_install_cursor_mcp_writes_shared_context_server(tmp_path: Path) -> None:
    path = tmp_path / "cursor" / "mcp.json"

    result = install_cursor_mcp(path)
    data = json.loads(path.read_text(encoding="utf-8"))

    assert result["status"] == "ok"
    assert data["mcpServers"]["shared-context"]["command"] == mcp_python_command()
    assert data["mcpServers"]["shared-context"]["args"] == ["-m", SHARED_CONTEXT_MCP_MODULE]
    assert data["mcpServers"]["shared-context"]["env"]["SHARED_CONTEXT_TEAM_ENV_FILE"] == str(shared_context_team_env_file())
    assert data["mcpServers"]["shared-context"]["env"]["SHARED_CONTEXT_ENV_FILE"] == str(shared_context_env_file())


def test_install_cursor_mcp_preserves_existing_servers(tmp_path: Path) -> None:
    path = tmp_path / "cursor" / "mcp.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "unityMCP": {"command": "unity"},
                    "magic": {"command": "magic"},
                }
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    result = install_cursor_mcp(path)
    data = json.loads(path.read_text(encoding="utf-8"))

    assert result["status"] == "ok"
    assert data["mcpServers"]["unityMCP"]["command"] == "unity"
    assert data["mcpServers"]["magic"]["command"] == "magic"
    assert data["mcpServers"]["shared-context"]["command"] == mcp_python_command()
    assert data["mcpServers"]["shared-context"]["args"] == ["-m", SHARED_CONTEXT_MCP_MODULE]
    assert "SHARED_CONTEXT_HOME" in data["mcpServers"]["shared-context"]["env"]
    assert result["preserved_servers"] == ["magic", "unityMCP"]
    assert result["backup_path"]


def test_install_codex_mcp_config_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / ".codex" / "config.toml"

    install_codex_mcp_config(path)
    install_codex_mcp_config(path)
    content = path.read_text(encoding="utf-8")

    assert content.count("BEGIN shared-context MCP") == 1
    assert f'command = {json.dumps(mcp_python_command())}' in content
    assert '"-m"' in content
    assert SHARED_CONTEXT_MCP_MODULE in content
    assert "SHARED_CONTEXT_TEAM_ENV_FILE" in content
    assert "SHARED_CONTEXT_ENV_FILE" in content


def test_install_codex_mcp_config_preserves_other_sections(tmp_path: Path) -> None:
    path = tmp_path / ".codex" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(
        'model_provider = "crs"\n\n[mcp_servers.unityMCP]\ncommand = "unity"\n',
        encoding="utf-8",
    )

    result = install_codex_mcp_config(path)
    content = path.read_text(encoding="utf-8")

    assert result["changed"] is True
    assert 'model_provider = "crs"' in content
    assert "[mcp_servers.unityMCP]" in content
    assert 'command = "unity"' in content
    assert "[mcp_servers.shared-context]" in content
    assert result["backup_path"]


def test_install_all_agent_mcp_registers_cursor_codex_and_claude_code(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)

    result = install_all_agent_mcp(workspace)

    assert result["target"] == "all"
    cursor_config = json.loads((home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    claude_config = json.loads((workspace / ".mcp.json").read_text(encoding="utf-8"))
    codex_config = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert cursor_config["mcpServers"]["shared-context"]["command"] == mcp_python_command()
    assert cursor_config["mcpServers"]["shared-context"]["args"] == ["-m", SHARED_CONTEXT_MCP_MODULE]
    assert cursor_config["mcpServers"]["shared-context"]["env"]["SHARED_CONTEXT_HOME"] == str(home / ".shared-context")
    assert cursor_config["mcpServers"]["shared-context"]["env"]["SHARED_CONTEXT_TEAM_ENV_FILE"] == str(shared_context_team_env_file())
    assert cursor_config["mcpServers"]["shared-context"]["env"]["SHARED_CONTEXT_ENV_FILE"] == str(shared_context_env_file())
    assert claude_config["mcpServers"]["shared-context"]["command"] == mcp_python_command()
    assert claude_config["mcpServers"]["shared-context"]["args"] == ["-m", SHARED_CONTEXT_MCP_MODULE]
    assert claude_config["mcpServers"]["shared-context"]["env"]["SHARED_CONTEXT_ENV_FILE"] == str(shared_context_env_file())
    assert "[mcp_servers.shared-context]" in codex_config
    assert SHARED_CONTEXT_MCP_MODULE in codex_config
    assert (home / ".shared-context" / "config.json").exists()


def test_uninstall_all_agent_mcp_removes_only_shared_context_entries(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    install_all_agent_mcp(workspace)

    cursor_path = home / ".cursor" / "mcp.json"
    cursor_data = json.loads(cursor_path.read_text(encoding="utf-8"))
    cursor_data["mcpServers"]["other"] = {"command": "other-server"}
    cursor_path.write_text(json.dumps(cursor_data), encoding="utf-8")
    claude_path = workspace / ".mcp.json"
    claude_data = json.loads(claude_path.read_text(encoding="utf-8"))
    claude_data["mcpServers"]["other"] = {"command": "other-server"}
    claude_path.write_text(json.dumps(claude_data), encoding="utf-8")
    codex_path = home / ".codex" / "config.toml"
    codex_path.write_text(
        codex_path.read_text(encoding="utf-8") + '\n[mcp_servers.unityMCP]\ncommand = "unity"\n',
        encoding="utf-8",
    )

    result = uninstall_all_agent_mcp(workspace)

    cursor_after = json.loads(cursor_path.read_text(encoding="utf-8"))
    claude_after = json.loads(claude_path.read_text(encoding="utf-8"))
    codex_after = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert result["status"] == "ok"
    assert "shared-context" not in cursor_after["mcpServers"]
    assert "shared-context" not in claude_after["mcpServers"]
    assert cursor_after["mcpServers"]["other"]["command"] == "other-server"
    assert claude_after["mcpServers"]["other"]["command"] == "other-server"
    assert "BEGIN shared-context MCP" not in codex_after
    assert "[mcp_servers.shared-context]" not in codex_after
    assert "[mcp_servers.unityMCP]" in codex_after
    assert 'command = "unity"' in codex_after


def test_uninstall_codex_removes_legacy_quoted_shared_context_block(tmp_path: Path) -> None:
    path = tmp_path / ".codex" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(
        'model_provider = "crs"\n\n'
        '[mcp_servers."shared-context"]\n'
        'command = "old-python"\n'
        'args = [ "old.py" ]\n\n'
        "[mcp_servers.unityMCP]\n"
        'command = "unity"\n',
        encoding="utf-8",
    )

    result = uninstall_codex_mcp_config(path)
    content = path.read_text(encoding="utf-8")

    assert result["removed"] is True
    assert "shared-context" not in content
    assert 'model_provider = "crs"' in content
    assert "[mcp_servers.unityMCP]" in content


def test_uninstall_cursor_mcp_accepts_utf8_bom_json(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    cursor_path = home / ".cursor" / "mcp.json"
    cursor_path.parent.mkdir(parents=True)
    cursor_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "shared-context": {"command": "shared-context-mcp"},
                    "other": {"command": "other-server"},
                }
            }
        ),
        encoding="utf-8-sig",
    )
    monkeypatch.setattr(Path, "home", lambda: home)

    result = uninstall_all_agent_mcp(tmp_path / "workspace")

    cursor_after = json.loads(cursor_path.read_text(encoding="utf-8-sig"))
    assert result["status"] == "ok"
    assert "shared-context" not in cursor_after["mcpServers"]
    assert cursor_after["mcpServers"]["other"]["command"] == "other-server"


def test_dev_reset_all_removes_local_central_and_mcp_state(tmp_path: Path, monkeypatch) -> None:
    os_home = tmp_path / "os-home"
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(Path, "home", lambda: os_home)
    install_all_agent_mcp(workspace)
    ctx_home.mkdir()
    team_home.mkdir()
    (ctx_home / "cache").mkdir()
    (ctx_home / "cache" / "marker.txt").write_text("cached", encoding="utf-8")
    (team_home / "resources").mkdir()
    (team_home / "resources" / "marker.txt").write_text("central", encoding="utf-8")

    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "reset",
            "--yes",
            "--all",
            "--allow-central-reset",
            "--remove-mcp",
            "--workspace-path",
            str(workspace),
        ]
    )

    cursor_after = json.loads((os_home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    claude_after = json.loads((workspace / ".mcp.json").read_text(encoding="utf-8"))
    codex_after = (os_home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert code == 0
    assert not ctx_home.exists()
    assert not team_home.exists()
    assert "shared-context" not in cursor_after["mcpServers"]
    assert "shared-context" not in claude_after["mcpServers"]
    assert "BEGIN shared-context MCP" not in codex_after


def test_dev_reset_all_requires_explicit_central_reset_permission(tmp_path: Path, monkeypatch) -> None:
    os_home = tmp_path / "os-home"
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    monkeypatch.setattr(Path, "home", lambda: os_home)
    ctx_home.mkdir()
    team_home.mkdir()
    (ctx_home / "marker.txt").write_text("local", encoding="utf-8")
    (team_home / "marker.txt").write_text("central", encoding="utf-8")

    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "reset",
            "--yes",
            "--all",
        ]
    )

    assert code == 1
    assert (ctx_home / "marker.txt").exists()
    assert (team_home / "marker.txt").exists()


def test_dev_reset_local_preserves_central_state(tmp_path: Path, monkeypatch) -> None:
    os_home = tmp_path / "os-home"
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    monkeypatch.setattr(Path, "home", lambda: os_home)
    ctx_home.mkdir()
    team_home.mkdir()
    (ctx_home / "marker.txt").write_text("local", encoding="utf-8")
    (team_home / "marker.txt").write_text("central", encoding="utf-8")

    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "reset",
            "--yes",
        ]
    )

    assert code == 0
    assert not ctx_home.exists()
    assert (team_home / "marker.txt").exists()


def test_dev_reset_refuses_user_home_before_creating_state(tmp_path: Path, monkeypatch) -> None:
    os_home = tmp_path / "os-home"
    monkeypatch.setattr(Path, "home", lambda: os_home)

    code = cli_main(["--home", str(os_home), "dev", "reset", "--yes"])

    assert code == 1
    assert not (os_home / "workspaces.json").exists()
    assert not (os_home / "runtime").exists()


def test_install_shared_context_config_copies_team_defaults(tmp_path: Path) -> None:
    home = tmp_path / "home"
    project_root = tmp_path / "repo"
    project_root.mkdir()
    (project_root / "shared-context.config.json").write_text(
        json.dumps(
            {
                "version": 1,
                "central": {"enabled": True, "url": "http://central.example:8766", "token": "trial-token"},
                "owner_endpoint": {"auto_register": True, "port": 8765},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    result = install_shared_context_config(home, project_root=project_root)
    config = json.loads((home / "config.json").read_text(encoding="utf-8"))

    assert result["status"] == "ok"
    assert result["config"]["central"]["token"] == "***"
    assert config["central"]["url"] == "http://central.example:8766"
