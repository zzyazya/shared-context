from __future__ import annotations

import json
import os
import sqlite3
import tomllib
from contextlib import closing
from pathlib import Path

import pytest

from shared_context import installer
from shared_context.cli import cli_runtime_error_result, main as cli_main
from shared_context.central.public_project_work import PublicProjectWorkStore
from shared_context.contracts.paths import ContextPaths
from shared_context.plugin.public_project_work_progress.storage import (
    PublicProjectWorkProgressStore,
)
from shared_context.installer import (
    CODEX_ADDITIONAL_CONTEXT_LIMIT,
    CODEX_HOOK_DESCRIPTION,
    CODEX_HOOK_EVENTS,
    CURSOR_HOOK_EVENTS,
    SHARED_CONTEXT_HOOK_MODULE,
    SHARED_CONTEXT_HOOK_TIMEOUT_SECONDS,
    SHARED_CONTEXT_MCP_MODULE,
    install_all_agent_mcp,
    install_codex_hooks,
    install_cursor_hooks,
    install_codex_mcp_config,
    install_cursor_mcp,
    install_shared_context_config,
    mcp_python_command,
    shared_context_env_file,
    shared_context_team_env_file,
    uninstall_all_agent_mcp,
    uninstall_codex_mcp_config,
)
from shared_context.mcp.surface import (
    CONSUMER_MCP_TOOL_NAMES,
    MCP_SURFACE_CONSUMER,
    MCP_SURFACE_ENV,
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
    assert data["mcpServers"]["shared-context"]["env"][MCP_SURFACE_ENV] == MCP_SURFACE_CONSUMER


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
    parsed = tomllib.loads(content)
    shared_server = parsed["mcp_servers"]["shared-context"]
    assert "enabled_tools" not in shared_server
    assert shared_server["env"][MCP_SURFACE_ENV] == MCP_SURFACE_CONSUMER


@pytest.mark.parametrize(
    ("install_function", "relative_path"),
    [
        (installer.install_cursor_mcp, ".cursor/mcp.json"),
        (installer.install_codex_mcp_config, ".codex/config.toml"),
        (installer.install_claude_code_mcp, "workspace/.mcp.json"),
        (installer.install_antigravity_mcp, ".gemini/config/mcp_config.json"),
        (installer.install_codemaker_mcp, ".config/codemaker/codemaker.jsonc"),
        (installer.install_cursor_hooks, ".cursor/hooks.json"),
        (installer.install_codex_hooks, ".codex/hooks.json"),
        (installer.install_claude_code_hooks, ".claude/settings.json"),
    ],
)
def test_agent_registration_preserves_unchanged_files_and_backups(
    tmp_path: Path, install_function, relative_path: str
) -> None:
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True)
    original = (
        'model = "user-selected"\n'
        if path.suffix == ".toml"
        else '{"third_party": {"enabled": true}}\n'
    )
    path.write_text(original, encoding="utf-8")
    target = path.parent if path.name == ".mcp.json" else path
    first = install_function(target, shared_home=tmp_path / "state")
    assert first["changed"] is True
    assert Path(first["backup_path"]).read_text(encoding="utf-8") == original
    if path.suffix in {".json", ".jsonc"}:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["third_party"] == {"enabled": True}
        path.write_text(
            json.dumps(data, sort_keys=True, indent=4), encoding="utf-8-sig"
        )
    timestamp = 1_700_000_000_000_000_000
    os.utime(path, ns=(timestamp, timestamp))
    content = path.read_bytes()
    files = set(path.parent.iterdir())

    second = install_function(target, shared_home=tmp_path / "state")

    assert second["changed"] is False
    assert second["backup_path"] is None
    assert path.read_bytes() == content
    assert path.stat().st_mtime_ns == timestamp
    assert set(path.parent.iterdir()) == files

    third = install_function(target, shared_home=tmp_path / "other-state")
    assert third["changed"] is True
    assert Path(third["backup_path"]).read_bytes() == content
    assert path.read_bytes() != content


@pytest.mark.parametrize("use_override", [False, True])
def test_cli_upgrades_and_uninstalls_antigravity_hooks(
    tmp_path: Path, monkeypatch, capsys, use_override: bool
) -> None:
    agent_home = tmp_path / "agent-home"
    shared_home = tmp_path / "state with spaces"
    team_home = tmp_path / "team"
    monkeypatch.setattr(Path, "home", lambda: agent_home)
    default = agent_home / ".gemini" / "config" / "mcp_config.json"
    mcp_path = tmp_path / "custom" / "mcp.json" if use_override else default
    hooks_path = mcp_path.with_name("hooks.json")
    mcp_path.parent.mkdir(parents=True)
    existing_mcp = {
        "mcpServers": {"remote": {"serverUrl": "https://example.test/mcp"}},
        "settings": {"name": "第三方"},
    }
    existing_hooks = {
        "other-hook": {
            "enabled": False,
            "Stop": [{"type": "command", "command": "keep-stop"}],
            "SessionStart": [{"type": "command", "command": "keep-start"}],
        }
    }
    owned_hooks = {
        event: [{
            "type": "command",
            "command": installer.shared_context_hook_command("antigravity", event, shared_home),
            "timeout": SHARED_CONTEXT_HOOK_TIMEOUT_SECONDS,
        }]
        for event in ("PreInvocation", "Stop")
    }
    previous_hooks = {**existing_hooks, "shared-context": {"Stop": owned_hooks["Stop"]}}
    for path, initial in ((mcp_path, existing_mcp), (hooks_path, previous_hooks)):
        path.write_text(json.dumps(initial), encoding="utf-8-sig")
    original = {path: path.read_bytes() for path in (mcp_path, hooks_path)}
    selection = ["--target", "antigravity"]
    if use_override:
        selection += ["--path", str(mcp_path)]
    cli_flags = ["--home", str(shared_home), "--team-home", str(team_home)]

    assert cli_main([*cli_flags, "mcp", "install", *selection]) == 0
    result = json.loads(capsys.readouterr().out)
    mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert mcp["mcpServers"].pop("shared-context") == {
        "command": mcp_python_command(),
        "args": ["-m", SHARED_CONTEXT_MCP_MODULE],
        "env": installer.shared_context_mcp_env(shared_home, team_home),
    }
    assert mcp == existing_mcp
    assert hooks.pop("shared-context") == owned_hooks
    assert hooks == existing_hooks
    assert result["hooks"]["registered_events"] == ["PreInvocation", "Stop"]
    assert Path(result["backup_path"]).read_bytes() == original[mcp_path]
    assert Path(result["hooks"]["backup_path"]).read_bytes() == original[hooks_path]
    if use_override:
        assert not default.parent.exists()
    installed = {path: path.read_bytes() for path in (mcp_path, hooks_path)}

    assert cli_main([*cli_flags, "mcp", "install", *selection]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["changed"] is result["hooks"]["changed"] is False
    assert result["backup_path"] is result["hooks"]["backup_path"] is None
    assert {path: path.read_bytes() for path in installed} == installed

    assert cli_main([*cli_flags, "mcp", "uninstall", *selection]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["removed"] is result["hooks"]["removed"] is True
    assert Path(result["backup_path"]).read_bytes() == installed[mcp_path]
    assert Path(result["hooks"]["backup_path"]).read_bytes() == installed[hooks_path]
    assert json.loads(mcp_path.read_text(encoding="utf-8")) == existing_mcp
    assert json.loads(hooks_path.read_text(encoding="utf-8")) == existing_hooks

    assert cli_main([*cli_flags, "mcp", "uninstall", *selection]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["removed"] is result["hooks"]["removed"] is False
    assert result["backup_path"] is result["hooks"]["backup_path"] is None


@pytest.mark.parametrize("use_override", [False, True])
def test_cli_installs_and_uninstalls_codemaker_mcp(
    tmp_path: Path, monkeypatch, capsys, use_override: bool
) -> None:
    agent_home = tmp_path / "agent-home"
    shared_home = tmp_path / "state"
    team_home = tmp_path / "team"
    monkeypatch.setattr(Path, "home", lambda: agent_home)
    default = agent_home / ".config" / "codemaker" / "codemaker.jsonc"
    path = tmp_path / "custom" / "config.jsonc" if use_override else default
    path.parent.mkdir(parents=True)
    existing = {
        "$schema": "https://api-code-maker.nie.netease.com/main/config/config.json",
        "model": "custom/model",
        "mcp": {"other": {"type": "local", "command": ["node", "other.js"]}},
        "plugin": ["unrelated-plugin"],
    }
    path.write_text(json.dumps(existing), encoding="utf-8")
    selection = ["--target", "codemaker"]
    if use_override:
        selection += ["--path", str(path)]
    cli_flags = ["--home", str(shared_home), "--team-home", str(team_home)]

    assert cli_main([*cli_flags, "mcp", "install", *selection]) == 0
    result = json.loads(capsys.readouterr().out)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcp"].pop("shared-context") == {
        "type": "local",
        "command": [mcp_python_command(), "-m", SHARED_CONTEXT_MCP_MODULE],
        "environment": installer.shared_context_mcp_env(shared_home, team_home),
    }
    hook_path = Path(result["hooks"]["plugin_path"])
    assert data["plugin"].pop() == hook_path.as_uri()
    assert result["hooks"]["registered_events"] == ["chat.message", "session.idle"]
    original_hook = hook_path.read_bytes()
    assert b"sharedContextCodemaker" in original_hook
    assert data == existing
    assert json.loads(Path(result["backup_path"]).read_text(encoding="utf-8")) == existing
    assert set(path.parent.glob("*.json*")) == {path, Path(result["backup_path"])}
    if use_override:
        assert not default.parent.exists()
    installed = path.read_bytes()

    assert cli_main([*cli_flags, "mcp", "install", *selection]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["changed"] is result["hooks"]["changed"] is False
    assert hook_path.read_bytes() == original_hook

    assert cli_main([*cli_flags, "mcp", "uninstall", *selection]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["removed"] is True
    assert result["hooks"]["removed"] is True
    assert not hook_path.exists()
    assert Path(result["backup_path"]).read_bytes() == installed
    assert json.loads(path.read_text(encoding="utf-8")) == existing


@pytest.mark.parametrize(
    "original",
    [
        b'{// Keep this comment\n"mcp":{}}',
        b'{"mcp":{},}',
        b'{"mcp":{},"preferences":{"duplicate":true,"duplicate":false}}',
        b'{"mcp":{},"preferences":{"ratio":0.1234567890123456789}}',
        b'{"mcp":{},"preferences":{"ratio":NaN}}',
        b'{"mcp":[]}',
        b'[]',
    ],
)
def test_codemaker_refuses_unsafe_rewrites(
    tmp_path: Path, monkeypatch, capsys, original: bytes
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = installer.codemaker_mcp_config_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(original)

    for command in ("install", "uninstall"):
        assert cli_main(["--home", str(tmp_path / "state"), "mcp", command, "--target", "codemaker"]) == 1
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "config_not_editable"
        assert result["backup_path"] is None
        assert path.read_bytes() == original
        assert set(path.parent.iterdir()) == {path}


@pytest.mark.parametrize("target", ["antigravity", "antigravity-hooks", "codemaker"])
def test_new_targets_preserve_unowned_registrations_with_same_name(
    tmp_path: Path, target: str
) -> None:
    antigravity = installer.antigravity_mcp_config_path(tmp_path)
    if target == "antigravity":
        path = antigravity
        data = {"mcpServers": {"shared-context": {"command": "third-party", "args": []}}}
    elif target == "antigravity-hooks":
        path = antigravity.with_name("hooks.json")
        data = {"shared-context": {"Stop": [{"type": "command", "command": "third-party"}]}}
    else:
        path = installer.codemaker_mcp_config_path(tmp_path)
        data = {"mcp": {"shared-context": {"type": "remote", "url": "https://example.test"}}}
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    original = path.read_bytes()
    install_target = (
        installer.install_codemaker_mcp if target == "codemaker" else installer.install_antigravity_mcp
    )

    result = install_target(agent_home=tmp_path, shared_home=tmp_path / "state")
    assert result["status"] == "entry_not_owned"
    cleanup = uninstall_all_agent_mcp(tmp_path / "workspace", agent_home=tmp_path)
    entry = next(item for item in cleanup["results"] if item["target"] == target)
    assert entry["removed"] is False
    assert entry["unowned_entry_preserved"] is True
    assert entry["backup_path"] is None
    assert path.read_bytes() == original
    assert set(path.parent.iterdir()) == {path}


def test_agent_backups_retain_latest_five_and_ignore_unowned_paths(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hooks.json"
    path.write_text("previous", encoding="utf-8")
    legacy_backups = []
    for index in range(8):
        backup = tmp_path / f"hooks.json.bak.20261201_{index:06d}"
        backup.write_text(str(index), encoding="utf-8")
        os.utime(backup, ns=(index + 1, index + 1))
        legacy_backups.append(backup)
    unowned = [
        tmp_path / "hooks.json.bak.manual",
        tmp_path / "hooks.json.bak.20261201_000000.notes",
        tmp_path / "config.toml.bak.20261201_000000",
    ]
    for candidate in unowned:
        candidate.write_text("keep", encoding="utf-8")
    directory = tmp_path / "hooks.json.bak.20261201_999999"
    directory.mkdir()

    changed, backup = installer.write_agent_config(path, "updated")

    assert changed
    assert Path(backup).read_text(encoding="utf-8") == "previous"
    retained = [candidate for candidate in legacy_backups if candidate.exists()]
    assert retained == legacy_backups[-(installer.AGENT_CONFIG_BACKUP_LIMIT - 1):]
    assert all(candidate.read_text(encoding="utf-8") == "keep" for candidate in unowned)
    assert directory.is_dir()
    assert not list(tmp_path.glob("*.tmp"))


def test_failed_agent_config_write_preserves_config_and_old_backups(
    tmp_path: Path, monkeypatch
) -> None:
    path = tmp_path / "hooks.json"
    path.write_text("previous", encoding="utf-8")
    legacy_backups = []
    for index in range(8):
        backup = tmp_path / f"hooks.json.bak.20261201_{index:06d}"
        backup.write_text(str(index), encoding="utf-8")
        legacy_backups.append(backup)

    def reject_replace(*_args) -> None:
        raise OSError("configuration is locked")

    monkeypatch.setattr(installer.os, "replace", reject_replace)
    with pytest.raises(OSError, match="configuration is locked"):
        installer.write_agent_config(path, "updated")

    assert path.read_text(encoding="utf-8") == "previous"
    assert all(backup.exists() for backup in legacy_backups)
    assert not list(tmp_path.glob("*.tmp"))


def test_unchanged_registration_prunes_existing_backups_without_rewriting(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hooks.json"
    install_codex_hooks(path, shared_home=tmp_path / "state")
    content = path.read_bytes()
    timestamp = path.stat().st_mtime_ns
    for index in range(8):
        backup = tmp_path / f"hooks.json.bak.20261201_{index:06d}"
        backup.write_text(str(index), encoding="utf-8")
        os.utime(backup, ns=(index + 1, index + 1))

    result = install_codex_hooks(path, shared_home=tmp_path / "state")

    assert result["changed"] is False
    assert result["backup_path"] is None
    assert path.read_bytes() == content
    assert path.stat().st_mtime_ns == timestamp
    assert len(list(tmp_path.glob("hooks.json.bak.*"))) == installer.AGENT_CONFIG_BACKUP_LIMIT


def test_consumer_mcp_surface_covers_product_flows_not_operator_diagnostics() -> None:
    enabled = set(CONSUMER_MCP_TOOL_NAMES)

    assert len(CONSUMER_MCP_TOOL_NAMES) == len(enabled) == 26
    assert {
        "route_shared_context_command_tool",
        "assist_checkpoint_tool",
        "assist_control_task_attention_tool",
        "recommend_context_resources_tool",
        "read_context_resource_tool",
        "resolve_design_artifact_member_tool",
        "manage_user_knowledge_tool",
        "assist_collect_work_catalog_sources_tool",
        "assist_compose_work_catalog_tool",
        "get_public_project_work_context_tool",
        "read_public_project_work_item_tool",
        "apply_public_project_work_catalog_tool",
        "submit_public_project_work_contribution_tool",
        "submit_public_project_work_verification_tool",
        "set_public_project_work_participation_tool",
    } <= enabled
    assert {
        "search_user_handbook_tool",
        "consume_user_handbook_tool",
        "run_context_trigger_tool",
        "confirm_background_recovery_tool",
        "set_project_maintainers_tool",
        "set_project_members_tool",
        "set_project_access_tool",
    }.isdisjoint(enabled)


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


def test_install_codex_mcp_config_preserves_host_model_and_other_mcp_values(
    tmp_path: Path,
) -> None:
    path = tmp_path / ".codex" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(
        'model_provider = "crs"\n'
        'model = "gpt-5.6-sol"\n'
        'model_reasoning_effort = "xhigh"\n'
        '\n[mcp_servers.unityMCP]\n'
        'command = "unity"\n'
        'args = ["serve", "--stdio"]\n'
        'enabled_tools = ["inspect_scene"]\n'
        '\n[mcp_servers.unityMCP.env]\n'
        'UNITY_MODE = "editor"\n',
        encoding="utf-8",
    )

    install_codex_mcp_config(path)

    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert parsed["model_provider"] == "crs"
    assert parsed["model"] == "gpt-5.6-sol"
    assert parsed["model_reasoning_effort"] == "xhigh"
    assert parsed["mcp_servers"]["unityMCP"] == {
        "command": "unity",
        "args": ["serve", "--stdio"],
        "enabled_tools": ["inspect_scene"],
        "env": {"UNITY_MODE": "editor"},
    }
    shared_server = parsed["mcp_servers"]["shared-context"]
    assert "enabled_tools" not in shared_server
    assert shared_server["env"][MCP_SURFACE_ENV] == MCP_SURFACE_CONSUMER


def test_install_all_agent_mcp_registers_cursor_codex_and_claude_code(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(home / ".shared-context"))
    monkeypatch.setenv(
        "SHARED_CONTEXT_TEAM_HOME",
        str(home / ".shared-context" / "team-broker"),
    )

    result = install_all_agent_mcp(workspace)

    assert result["target"] == "all"
    cursor_config = json.loads((home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    claude_config = json.loads((workspace / ".mcp.json").read_text(encoding="utf-8"))
    codex_config = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    codex_parsed = tomllib.loads(codex_config)
    assert cursor_config["mcpServers"]["shared-context"]["command"] == mcp_python_command()
    assert cursor_config["mcpServers"]["shared-context"]["args"] == ["-m", SHARED_CONTEXT_MCP_MODULE]
    assert cursor_config["mcpServers"]["shared-context"]["env"]["SHARED_CONTEXT_HOME"] == str(home / ".shared-context")
    assert cursor_config["mcpServers"]["shared-context"]["env"]["SHARED_CONTEXT_TEAM_HOME"] == str(home / ".shared-context" / "team-broker")
    assert cursor_config["mcpServers"]["shared-context"]["env"]["SHARED_CONTEXT_TEAM_ENV_FILE"] == str(shared_context_team_env_file())
    assert cursor_config["mcpServers"]["shared-context"]["env"]["SHARED_CONTEXT_ENV_FILE"] == str(shared_context_env_file())
    assert cursor_config["mcpServers"]["shared-context"]["env"][MCP_SURFACE_ENV] == MCP_SURFACE_CONSUMER
    assert claude_config["mcpServers"]["shared-context"]["command"] == mcp_python_command()
    assert claude_config["mcpServers"]["shared-context"]["args"] == ["-m", SHARED_CONTEXT_MCP_MODULE]
    assert claude_config["mcpServers"]["shared-context"]["env"]["SHARED_CONTEXT_ENV_FILE"] == str(shared_context_env_file())
    assert claude_config["mcpServers"]["shared-context"]["env"][MCP_SURFACE_ENV] == MCP_SURFACE_CONSUMER
    assert "[mcp_servers.shared-context]" in codex_config
    assert SHARED_CONTEXT_MCP_MODULE in codex_config
    assert codex_parsed["mcp_servers"]["shared-context"]["env"][MCP_SURFACE_ENV] == MCP_SURFACE_CONSUMER
    assert "enabled_tools" not in codex_parsed["mcp_servers"]["shared-context"]
    assert (home / ".shared-context" / "config.json").exists()
    cursor_hooks = json.loads((home / ".cursor" / "hooks.json").read_text(encoding="utf-8"))
    codex_hooks = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
    assert SHARED_CONTEXT_HOOK_MODULE in cursor_hooks["hooks"]["beforeSubmitPrompt"][0]["command"]
    assert str(home / ".shared-context") in cursor_hooks["hooks"]["beforeSubmitPrompt"][0]["command"]
    assert cursor_hooks["hooks"]["beforeSubmitPrompt"][0]["timeout"] == SHARED_CONTEXT_HOOK_TIMEOUT_SECONDS
    assert SHARED_CONTEXT_HOOK_MODULE in cursor_hooks["hooks"]["afterAgentResponse"][0]["command"]
    assert str(workspace) not in cursor_hooks["hooks"]["beforeSubmitPrompt"][0]["command"]
    assert SHARED_CONTEXT_HOOK_MODULE in cursor_hooks["hooks"]["afterFileEdit"][0]["command"]
    assert sorted(cursor_hooks["hooks"]) == sorted(CURSOR_HOOK_EVENTS)
    assert "preToolUse" not in cursor_hooks["hooks"]
    assert "postToolUse" not in cursor_hooks["hooks"]
    assert "beforeMCPExecution" not in cursor_hooks["hooks"]
    assert "afterMCPExecution" not in cursor_hooks["hooks"]
    assert codex_hooks["description"] == CODEX_HOOK_DESCRIPTION
    assert "version" not in codex_hooks
    assert SHARED_CONTEXT_HOOK_MODULE in codex_hooks["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert str(home / ".shared-context") in codex_hooks["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert codex_hooks["hooks"]["UserPromptSubmit"][0]["hooks"][0]["timeout"] == SHARED_CONTEXT_HOOK_TIMEOUT_SECONDS
    assert str(workspace) not in codex_hooks["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert sorted(codex_hooks["hooks"]) == sorted(CODEX_HOOK_EVENTS)
    assert (
        codex_hooks["hooks"]["UserPromptSubmit"][-1]["hooks"][0]["additionalContextLimit"]
        == CODEX_ADDITIONAL_CONTEXT_LIMIT
    )
    assert "PermissionRequest" not in codex_hooks["hooks"]
    codex_install = next(
        item for item in result["results"] if item["target"] == "codex-hooks"
    )
    assert codex_install["trust_review_required"] is True
    assert codex_install["trust_review_entry"] == "/hooks"
    assert not (home / ".claude" / "settings.json").exists()
    assert not (home / ".gemini").exists()
    assert not (home / ".config" / "codemaker").exists()


def test_install_all_keeps_agent_config_home_separate_from_state_roots(
    tmp_path: Path,
) -> None:
    agent_home = tmp_path / "agent-home"
    shared_home = tmp_path / "state" / "owner"
    team_home = tmp_path / "state" / "central"
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    install_all_agent_mcp(
        workspace,
        agent_home=agent_home,
        shared_home=shared_home,
        team_home=team_home,
    )

    cursor_config = json.loads(
        (agent_home / ".cursor" / "mcp.json").read_text(encoding="utf-8")
    )
    claude_config = json.loads(
        (workspace / ".mcp.json").read_text(encoding="utf-8")
    )
    codex_config = (agent_home / ".codex" / "config.toml").read_text(
        encoding="utf-8"
    )
    cursor_hooks = json.loads(
        (agent_home / ".cursor" / "hooks.json").read_text(encoding="utf-8")
    )
    codex_hooks = json.loads(
        (agent_home / ".codex" / "hooks.json").read_text(encoding="utf-8")
    )

    for config in (cursor_config, claude_config):
        env = config["mcpServers"]["shared-context"]["env"]
        assert env["SHARED_CONTEXT_HOME"] == str(shared_home.resolve())
        assert env["SHARED_CONTEXT_TEAM_HOME"] == str(team_home.resolve())
    assert (
        f"SHARED_CONTEXT_HOME = {json.dumps(str(shared_home.resolve()))}"
        in codex_config
    )
    assert (
        f"SHARED_CONTEXT_TEAM_HOME = {json.dumps(str(team_home.resolve()))}"
        in codex_config
    )
    cursor_commands = [
        item["command"]
        for handlers in cursor_hooks["hooks"].values()
        for item in handlers
    ]
    codex_commands = [
        nested["command"]
        for groups in codex_hooks["hooks"].values()
        for group in groups
        for nested in group["hooks"]
    ]
    for command in cursor_commands + codex_commands:
        assert str(shared_home.resolve()) in command
        assert str(agent_home / ".shared-context") not in command
    assert (shared_home / "config.json").exists()


def test_cli_mcp_install_propagates_explicit_state_roots(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    agent_home = tmp_path / "agent-home"
    shared_home = tmp_path / "state" / "owner"
    team_home = tmp_path / "state" / "central"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(Path, "home", lambda: agent_home)

    code = cli_main(
        [
            "--home",
            str(shared_home),
            "--team-home",
            str(team_home),
            "mcp",
            "install",
            "--target",
            "all",
            "--workspace-path",
            str(workspace),
        ]
    )
    capsys.readouterr()

    assert code == 0
    cursor_config = json.loads(
        (agent_home / ".cursor" / "mcp.json").read_text(encoding="utf-8")
    )
    env = cursor_config["mcpServers"]["shared-context"]["env"]
    assert env["SHARED_CONTEXT_HOME"] == str(shared_home.resolve())
    assert env["SHARED_CONTEXT_TEAM_HOME"] == str(team_home.resolve())
    cursor_hooks = json.loads(
        (agent_home / ".cursor" / "hooks.json").read_text(encoding="utf-8")
    )
    codex_hooks = json.loads(
        (agent_home / ".codex" / "hooks.json").read_text(encoding="utf-8")
    )
    assert str(shared_home.resolve()) in (
        cursor_hooks["hooks"]["beforeSubmitPrompt"][0]["command"]
    )
    assert str(shared_home.resolve()) in (
        codex_hooks["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    )
    assert (shared_home / "config.json").exists()


def test_install_all_agent_hooks_are_idempotent(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)

    install_all_agent_mcp(workspace)
    install_all_agent_mcp(workspace)

    cursor_hooks = json.loads((home / ".cursor" / "hooks.json").read_text(encoding="utf-8"))
    codex_hooks = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
    assert sum(SHARED_CONTEXT_HOOK_MODULE in item["command"] for item in cursor_hooks["hooks"]["beforeSubmitPrompt"]) == 1
    assert sum(SHARED_CONTEXT_HOOK_MODULE in item["command"] for item in cursor_hooks["hooks"]["afterAgentResponse"]) == 1
    assert sum(SHARED_CONTEXT_HOOK_MODULE in item["hooks"][0]["command"] for item in codex_hooks["hooks"]["UserPromptSubmit"]) == 1


def test_install_cursor_hooks_prunes_old_noisy_shared_context_events(tmp_path: Path) -> None:
    path = tmp_path / ".cursor" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "hooks": {
                    "beforeSubmitPrompt": [
                        {"command": f"python -m {SHARED_CONTEXT_HOOK_MODULE} --agent cursor --event beforeSubmitPrompt"},
                    ],
                    "preToolUse": [
                        {"command": f"python -m {SHARED_CONTEXT_HOOK_MODULE} --agent cursor --event preToolUse"},
                    ],
                    "postToolUse": [
                        {"command": f"python -m {SHARED_CONTEXT_HOOK_MODULE} --agent cursor --event postToolUse"},
                        {"command": "python keep-me.py"},
                    ],
                    "beforeMCPExecution": [
                        {"command": f"python -m {SHARED_CONTEXT_HOOK_MODULE} --agent cursor --event beforeMCPExecution"},
                    ],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    install_cursor_hooks(path)
    hooks = json.loads(path.read_text(encoding="utf-8"))["hooks"]

    for event in CURSOR_HOOK_EVENTS:
        assert len([item for item in hooks[event] if SHARED_CONTEXT_HOOK_MODULE in item["command"]]) == 1
    assert "preToolUse" not in hooks
    assert "beforeMCPExecution" not in hooks
    assert hooks["postToolUse"] == [{"command": "python keep-me.py"}]


def test_install_codex_hooks_upserts_final_tool_events_and_preserves_others(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = home / ".codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "hooks": {
                    "UserPromptSubmit": [
                        {"hooks": [{"type": "command", "command": f"python -m {SHARED_CONTEXT_HOOK_MODULE} --agent codex --event UserPromptSubmit"}]},
                    ],
                    "PostToolUse": [
                        {"hooks": [{"type": "command", "command": f"python -m {SHARED_CONTEXT_HOOK_MODULE} --agent codex --event PostToolUse"}]},
                        {"hooks": [{"type": "command", "command": "python keep-me.py"}]},
                    ],
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": f"python -m {SHARED_CONTEXT_HOOK_MODULE} --agent codex --event PreToolUse"}]},
                    ],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", lambda: home)

    install_all_agent_mcp(workspace)
    hooks = json.loads(path.read_text(encoding="utf-8"))["hooks"]
    data = json.loads(path.read_text(encoding="utf-8"))

    assert data["description"] == CODEX_HOOK_DESCRIPTION
    assert "version" not in data
    assert "PreToolUse" not in hooks
    assert {"hooks": [{"type": "command", "command": "python keep-me.py"}]} in hooks["PostToolUse"]
    assert SHARED_CONTEXT_HOOK_MODULE in hooks["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert "Stop" not in hooks


def test_install_codex_hooks_preserves_third_party_siblings_in_same_group(
    tmp_path: Path,
) -> None:
    path = tmp_path / ".codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    shared = {
        "type": "command",
        "command": f"python -m {SHARED_CONTEXT_HOOK_MODULE} --agent codex",
    }
    third_party = {"type": "command", "command": "python third-party.py"}
    path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": ".*", "hooks": [shared, third_party]}
                    ],
                    "Stop": [
                        {"hooks": [shared, third_party]}
                    ],
                    "LegacyEvent": [
                        {"hooks": [shared, third_party]}
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    install_codex_hooks(path, agent_home=tmp_path / "home")
    hooks = json.loads(path.read_text(encoding="utf-8"))["hooks"]

    assert any(third_party in group["hooks"] for group in hooks["PreToolUse"])
    assert sum(
        SHARED_CONTEXT_HOOK_MODULE in nested.get("command", "")
        for group in hooks["PreToolUse"]
        for nested in group["hooks"]
    ) == 0
    assert hooks["Stop"] == [{"hooks": [third_party]}]
    assert hooks["LegacyEvent"] == [{"hooks": [third_party]}]


def test_install_codex_hooks_preserves_third_party_description(
    tmp_path: Path,
) -> None:
    path = tmp_path / ".codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "description": "company-wide hook policy",
                "hooks": {},
            }
        ),
        encoding="utf-8",
    )

    install_codex_hooks(path, agent_home=tmp_path / "home")

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["description"] == "company-wide hook policy"


def test_install_codex_hooks_replaces_known_owned_description(
    tmp_path: Path,
) -> None:
    path = tmp_path / ".codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "description": "shared-context lifecycle hooks",
                "hooks": {},
            }
        ),
        encoding="utf-8",
    )

    install_codex_hooks(path, agent_home=tmp_path / "home")

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["description"] == CODEX_HOOK_DESCRIPTION


def test_install_all_agent_cleans_old_default_claude_user_hooks(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    claude_hooks_path = home / ".claude" / "settings.json"
    claude_hooks_path.parent.mkdir(parents=True)
    claude_hooks_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "UserPromptSubmit": [
                        {"hooks": [{"type": "command", "command": f"python -m {SHARED_CONTEXT_HOOK_MODULE} --agent claude-code --event UserPromptSubmit"}]},
                        {"hooks": [{"type": "command", "command": "python keep-me.py"}]},
                    ]
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    result = install_all_agent_mcp(workspace)

    claude_hooks = json.loads(claude_hooks_path.read_text(encoding="utf-8"))
    assert result["status"] == "ok"
    assert claude_hooks["hooks"]["UserPromptSubmit"] == [{"hooks": [{"type": "command", "command": "python keep-me.py"}]}]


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
    cursor_hooks_path = home / ".cursor" / "hooks.json"
    cursor_hooks = json.loads(cursor_hooks_path.read_text(encoding="utf-8"))
    cursor_hooks["hooks"]["beforeSubmitPrompt"].append({"command": "python keep-me.py"})
    cursor_hooks_path.write_text(json.dumps(cursor_hooks), encoding="utf-8")
    codex_hooks_path = home / ".codex" / "hooks.json"
    codex_hooks = json.loads(codex_hooks_path.read_text(encoding="utf-8"))
    codex_hooks["hooks"]["UserPromptSubmit"][0]["hooks"].append(
        {"type": "command", "command": "python keep-grouped.py"}
    )
    codex_hooks["hooks"]["UserPromptSubmit"].append({"hooks": [{"type": "command", "command": "python keep-me.py"}]})
    codex_hooks_path.write_text(json.dumps(codex_hooks), encoding="utf-8")

    result = uninstall_all_agent_mcp(workspace)

    cursor_after = json.loads(cursor_path.read_text(encoding="utf-8"))
    claude_after = json.loads(claude_path.read_text(encoding="utf-8"))
    codex_after = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    cursor_hooks_after = json.loads(cursor_hooks_path.read_text(encoding="utf-8"))
    codex_hooks_after = json.loads(codex_hooks_path.read_text(encoding="utf-8"))
    assert result["status"] == "ok"
    assert "shared-context" not in cursor_after["mcpServers"]
    assert "shared-context" not in claude_after["mcpServers"]
    assert cursor_after["mcpServers"]["other"]["command"] == "other-server"
    assert claude_after["mcpServers"]["other"]["command"] == "other-server"
    assert "BEGIN shared-context MCP" not in codex_after
    assert "[mcp_servers.shared-context]" not in codex_after
    assert "[mcp_servers.unityMCP]" in codex_after
    assert 'command = "unity"' in codex_after
    assert cursor_hooks_after["hooks"]["beforeSubmitPrompt"] == [{"command": "python keep-me.py"}]
    assert codex_hooks_after["hooks"]["UserPromptSubmit"] == [
        {"hooks": [{"type": "command", "command": "python keep-grouped.py"}]},
        {"hooks": [{"type": "command", "command": "python keep-me.py"}]},
    ]


def test_uninstall_codex_removes_quoted_shared_context_block(tmp_path: Path) -> None:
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


def test_dev_reset_all_removes_only_local_derived_state_plus_explicit_central_and_mcp(tmp_path: Path, monkeypatch) -> None:
    os_home = tmp_path / "os-home"
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(Path, "home", lambda: os_home)
    install_all_agent_mcp(workspace)
    ctx_home.mkdir()
    team_home.mkdir()
    preserved = {
        "identity.json": {"user_id": "owner", "local_device_id": "endpoint"},
        "device.json": {
            "local_device_id": "endpoint",
            "owner_user_id": "owner",
            "endpoint_id": "endpoint",
        },
        "workspaces.json": {
            "workspaces": [
                {
                    "workspace_id": "project",
                    "root_path": str(workspace),
                    "display_name": "project",
                }
            ]
        },
        "policies.local.json": {"distill_enabled": True},
        "config.json": {"central": {"enabled": True}},
        "auth.json": {"token": "keep-me"},
        "owner-note.txt": "not-plugin-derived",
    }
    for name, value in preserved.items():
        path = ctx_home / name
        if isinstance(value, str):
            path.write_text(value, encoding="utf-8")
        else:
            path.write_text(json.dumps(value), encoding="utf-8")
    (ctx_home / "cache").mkdir()
    (ctx_home / "cache" / "marker.txt").write_text("cached", encoding="utf-8")
    (ctx_home / "runtime").mkdir()
    (ctx_home / "runtime" / "marker.txt").write_text("runtime", encoding="utf-8")
    (ctx_home / "queue").mkdir()
    (ctx_home / "queue" / "marker.txt").write_text("queued", encoding="utf-8")
    (ctx_home / "resources").mkdir()
    (ctx_home / "resources" / "marker.txt").write_text("generated", encoding="utf-8")
    (ctx_home / "registry").mkdir()
    (ctx_home / "registry" / "marker.txt").write_text("artifact", encoding="utf-8")
    (ctx_home / "resources.local.json").write_text('{"resources":[{"resource_id":"derived"}]}', encoding="utf-8")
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
    assert ctx_home.exists()
    for name, value in preserved.items():
        path = ctx_home / name
        if name == "workspaces.json":
            assert not path.exists()
            continue
        assert path.exists()
        if isinstance(value, str):
            assert path.read_text(encoding="utf-8") == value
    for name in ["cache", "runtime", "queue", "resources", "registry", "resources.local.json"]:
        assert not (ctx_home / name).exists()
    assert not team_home.exists()
    assert "shared-context" not in cursor_after["mcpServers"]
    assert "shared-context" not in claude_after["mcpServers"]
    assert "BEGIN shared-context MCP" not in codex_after


def test_dev_reset_remove_mcp_cleans_every_registered_workspace_and_globals_once(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    os_home = tmp_path / "os-home"
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    explicit_workspace = tmp_path / "workspace-a"
    registered_workspace = tmp_path / "workspace-b"
    explicit_workspace.mkdir()
    registered_workspace.mkdir()
    ctx_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: os_home)
    install_all_agent_mcp(explicit_workspace)
    install_all_agent_mcp(registered_workspace)
    installer.install_antigravity_mcp(agent_home=os_home, shared_home=ctx_home)
    installer.install_codemaker_mcp(agent_home=os_home, shared_home=ctx_home)
    opt_in_paths = {
        "antigravity": installer.antigravity_mcp_config_path(os_home),
        "antigravity-hooks": installer.antigravity_mcp_config_path(os_home).with_name("hooks.json"),
        "codemaker": installer.codemaker_mcp_config_path(os_home),
    }
    installed = {target: path.read_bytes() for target, path in opt_in_paths.items()}
    for workspace in (explicit_workspace, registered_workspace):
        config_path = workspace / ".mcp.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["mcpServers"]["other"] = {"command": f"other-{workspace.name}"}
        config_path.write_text(json.dumps(config), encoding="utf-8")
    (ctx_home / "workspaces.json").write_text(
        json.dumps(
            {
                "workspaces": [
                    {"workspace_id": "a", "root_path": str(explicit_workspace)},
                    {"workspace_id": "b", "root_path": str(registered_workspace)},
                    {"workspace_id": "a-again", "root_path": str(explicit_workspace)},
                ]
            }
        ),
        encoding="utf-8",
    )

    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "reset",
            "--yes",
            "--remove-mcp",
            "--workspace-path",
            str(explicit_workspace),
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["mcp"]["workspace_discovery"]["status"] == "registered_workspaces_loaded"
    assert payload["mcp"]["workspace_paths"] == [
        str(explicit_workspace.resolve()),
        str(registered_workspace.resolve()),
    ]
    targets = [item["target"] for item in payload["mcp"]["results"]]
    for global_target in (
        "cursor",
        "codex",
        "cursor-hooks",
        "codex-hooks",
        "claude-code-hooks",
    ):
        assert targets.count(global_target) == 1
    assert targets.count("claude-code") == 2
    for target, path in opt_in_paths.items():
        entry = next(item for item in payload["mcp"]["results"] if item["target"] == target)
        assert targets.count(target) == 1
        assert entry["removed"] is True
        assert Path(entry["backup_path"]).read_bytes() == installed[target]
        assert "shared-context" not in path.read_text(encoding="utf-8")
    for workspace in (explicit_workspace, registered_workspace):
        config = json.loads((workspace / ".mcp.json").read_text(encoding="utf-8"))
        assert "shared-context" not in config["mcpServers"]
        assert config["mcpServers"]["other"]["command"] == f"other-{workspace.name}"


def test_dev_reset_malformed_workspace_registry_cleans_only_explicit_workspace(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    os_home = tmp_path / "os-home"
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    explicit_workspace = tmp_path / "workspace-a"
    untrusted_workspace = tmp_path / "workspace-b"
    explicit_workspace.mkdir()
    untrusted_workspace.mkdir()
    ctx_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: os_home)
    install_all_agent_mcp(explicit_workspace)
    install_all_agent_mcp(untrusted_workspace)
    (ctx_home / "workspaces.json").write_text('{"workspaces":[', encoding="utf-8")

    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "reset",
            "--yes",
            "--remove-mcp",
            "--workspace-path",
            str(explicit_workspace),
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    explicit_config = json.loads((explicit_workspace / ".mcp.json").read_text(encoding="utf-8"))
    untrusted_config = json.loads((untrusted_workspace / ".mcp.json").read_text(encoding="utf-8"))
    assert code == 0
    assert payload["mcp"]["workspace_discovery"]["status"] == "fallback_explicit_only"
    assert payload["mcp"]["workspace_discovery"]["fallback_to_explicit_only"] is True
    assert payload["mcp"]["workspace_paths"] == [str(explicit_workspace.resolve())]
    assert "shared-context" not in explicit_config["mcpServers"]
    assert "shared-context" in untrusted_config["mcpServers"]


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


def test_dev_reset_local_preserves_identity_policies_workspaces_unknown_files_and_central(tmp_path: Path, monkeypatch) -> None:
    os_home = tmp_path / "os-home"
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    monkeypatch.setattr(Path, "home", lambda: os_home)
    ctx_home.mkdir()
    team_home.mkdir()
    (ctx_home / "marker.txt").write_text("local-user-owned", encoding="utf-8")
    (ctx_home / "identity.json").write_text(
        '{"user_id":"owner","local_device_id":"endpoint"}',
        encoding="utf-8",
    )
    (ctx_home / "policies.local.json").write_text('{"distill_enabled":true}', encoding="utf-8")
    (ctx_home / "workspaces.json").write_text('{"workspaces":[]}', encoding="utf-8")
    (ctx_home / "runtime").mkdir()
    (ctx_home / "runtime" / "derived.txt").write_text("derived", encoding="utf-8")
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
    assert ctx_home.exists()
    assert (ctx_home / "marker.txt").read_text(encoding="utf-8") == "local-user-owned"
    assert (ctx_home / "identity.json").exists()
    assert (ctx_home / "policies.local.json").exists()
    assert (ctx_home / "workspaces.json").exists()
    assert not (ctx_home / "runtime").exists()
    assert (team_home / "marker.txt").exists()


def test_dev_check_central_schema_reports_mismatch_without_deleting_it(
    tmp_path: Path,
    capsys,
) -> None:
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    paths = ContextPaths(ctx_home, team_home)
    ctx_home.mkdir()
    (ctx_home / "local-marker.txt").write_text("keep-local", encoding="utf-8")
    current = PublicProjectWorkStore(paths)
    central_marker = team_home / "central-marker.txt"
    central_marker.write_text("keep", encoding="utf-8")
    with closing(sqlite3.connect(current.db_path)) as db:
        db.execute("DROP INDEX contributions_package_current")
        db.execute(
            "ALTER TABLE contributions DROP COLUMN source_occurred_at_epoch"
        )
        db.commit()
    local_before = {
        str(path.relative_to(ctx_home)): path.read_bytes()
        for path in ctx_home.rglob("*")
        if path.is_file()
    }
    central_before = {
        str(path.relative_to(team_home)): path.read_bytes()
        for path in team_home.rglob("*")
        if path.is_file()
    }

    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "check-central-schema",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["status"] == "reset_required"
    assert payload["reason"] == "central_schema_requires_operator_action"
    assert payload["schema_reset_reasons"] == [
        "public_project_work_control_schema_reset_required"
    ]
    assert payload["central_data_preserved"] is True
    assert {
        str(path.relative_to(ctx_home)): path.read_bytes()
        for path in ctx_home.rglob("*")
        if path.is_file()
    } == local_before
    assert {
        str(path.relative_to(team_home)): path.read_bytes()
        for path in team_home.rglob("*")
        if path.is_file()
    } == central_before


def test_central_schema_snapshot_reads_active_wal_without_touching_authority(
    tmp_path: Path,
    capsys,
) -> None:
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    paths = ContextPaths(ctx_home, team_home)
    current = PublicProjectWorkStore(paths)

    with closing(sqlite3.connect(current.db_path)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("DROP INDEX contributions_package_current")
        writer.execute(
            "ALTER TABLE contributions DROP COLUMN source_occurred_at_epoch"
        )
        writer.commit()
        source_before = {
            str(path.relative_to(team_home)): path.read_bytes()
            for path in team_home.rglob("*")
            if path.is_file()
        }

        code = cli_main(
            [
                "--home",
                str(ctx_home),
                "--team-home",
                str(team_home),
                "dev",
                "check-central-schema",
            ]
        )

        payload = json.loads(capsys.readouterr().out)
        assert code == 1
        assert payload["reason"] == "central_schema_requires_operator_action"
        assert {
            str(path.relative_to(team_home)): path.read_bytes()
            for path in team_home.rglob("*")
            if path.is_file()
        } == source_before
        with pytest.raises(
            RuntimeError,
            match="^public_project_work_control_schema_reset_required$",
        ):
            PublicProjectWorkStore(paths)


def test_central_schema_snapshot_copy_failure_is_retryable_and_non_mutating(
    tmp_path: Path,
    capsys,
    monkeypatch,
) -> None:
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    paths = ContextPaths(ctx_home, team_home)
    PublicProjectWorkStore(paths)
    source_before = {
        str(path.relative_to(team_home)): path.read_bytes()
        for path in team_home.rglob("*")
        if path.is_file()
    }

    def fail_copy(_source: Path, _target: Path) -> None:
        raise PermissionError("source temporarily locked")

    monkeypatch.setattr(
        "shared_context.central.public_project_work.shutil.copyfile",
        fail_copy,
    )
    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "check-central-schema",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["status"] == "retryable"
    assert (
        payload["reason"]
        == "public_project_work_control_schema_check_retry_required"
    )
    assert payload["central_data_preserved"] is True
    assert {
        str(path.relative_to(team_home)): path.read_bytes()
        for path in team_home.rglob("*")
        if path.is_file()
    } == source_before


def test_dev_check_central_schema_does_not_create_missing_store(
    tmp_path: Path,
    capsys,
) -> None:
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"

    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "check-central-schema",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["checked_central"] is True
    assert not team_home.exists()


def test_dev_check_central_schema_current_store_is_non_mutating(
    tmp_path: Path,
    capsys,
) -> None:
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    paths = ContextPaths(ctx_home, team_home)
    PublicProjectWorkStore(paths)
    (team_home / "central-marker.txt").write_text("keep", encoding="utf-8")
    central_before = {
        str(path.relative_to(team_home)): path.read_bytes()
        for path in team_home.rglob("*")
        if path.is_file()
    }

    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "check-central-schema",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["status"] == "ok"
    assert payload["checked_central"] is True
    assert payload["central_data_preserved"] is True
    assert {
        str(path.relative_to(team_home)): path.read_bytes()
        for path in team_home.rglob("*")
        if path.is_file()
    } == central_before


def test_dev_clean_cutover_rebuilds_only_stale_local_progress_state(
    tmp_path: Path,
    capsys,
) -> None:
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    paths = ContextPaths(ctx_home, team_home)
    PublicProjectWorkStore(paths)
    local = PublicProjectWorkProgressStore(paths)
    preserved = {
        "identity.json": '{"user_id":"owner"}',
        "workspaces.json": '{"workspaces":[{"workspace_id":"demo"}]}',
        "config.json": '{"central":{"url":"http://127.0.0.1:8766"}}',
    }
    for name, content in preserved.items():
        (ctx_home / name).write_text(content, encoding="utf-8")
    (team_home / "central-marker.txt").write_text("keep", encoding="utf-8")
    with closing(sqlite3.connect(local.db_path)) as db:
        db.execute("CREATE TABLE obsolete_progress_state(value TEXT)")
        db.commit()
    central_before = {
        str(path.relative_to(team_home)): path.read_bytes()
        for path in team_home.rglob("*")
        if path.is_file()
    }

    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "clean-cutover",
            "--yes",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["clean_cutover_performed"] is True
    assert payload["schema_reset_reasons"] == [
        "public_project_work_progress_schema_reset_required"
    ]
    assert payload["reset"]["removed_central"] is False
    for name, content in preserved.items():
        assert (ctx_home / name).read_text(encoding="utf-8") == content
    assert {
        str(path.relative_to(team_home)): path.read_bytes()
        for path in team_home.rglob("*")
        if path.is_file()
    } == central_before
    rebuilt = PublicProjectWorkProgressStore(paths)
    with closing(sqlite3.connect(rebuilt.db_path)) as db:
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            ("obsolete_progress_state",),
        ).fetchone() is None


def test_dev_clean_cutover_stops_broker_and_sidecar_before_runtime_reset(
    tmp_path: Path,
    capsys,
    monkeypatch,
) -> None:
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    paths = ContextPaths(ctx_home, team_home)
    local = PublicProjectWorkProgressStore(paths)
    with closing(sqlite3.connect(local.db_path)) as db:
        db.execute("CREATE TABLE obsolete_progress_state(value TEXT)")
        db.commit()
    broker_record = paths.runtime / "services" / "broker.json"
    broker_record.parent.mkdir(parents=True, exist_ok=True)
    broker_record.write_text('{"mode":"broker"}', encoding="utf-8")
    stop_calls: list[tuple[Path, Path]] = []

    def stop_all_services(*, home: Path, team_home: Path) -> dict[str, object]:
        assert broker_record.exists()
        stop_calls.append((Path(home), Path(team_home)))
        return {
            "status": "ok",
            "services": [
                {"status": "stopped", "mode": "sidecar"},
                {"status": "stopped", "mode": "broker"},
            ],
        }

    monkeypatch.setattr("shared_context.cli.stop_all", stop_all_services)
    monkeypatch.setattr(
        "shared_context.cli.stop_service",
        lambda *_args, **_kwargs: pytest.fail(
            "clean-cutover must not stop only the Sidecar"
        ),
    )

    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "clean-cutover",
            "--yes",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["clean_cutover_performed"] is True
    assert stop_calls == [(ctx_home, team_home)]
    assert not broker_record.exists()


def test_dev_clean_cutover_is_a_noop_for_current_local_schema(
    tmp_path: Path,
    capsys,
) -> None:
    ctx_home = tmp_path / "ctx-home"
    team_home = tmp_path / "team-home"
    paths = ContextPaths(ctx_home, team_home)
    PublicProjectWorkStore(paths)
    PublicProjectWorkProgressStore(paths)
    ctx_home.mkdir(parents=True, exist_ok=True)
    local_marker = ctx_home / "owner-note.txt"
    central_marker = team_home / "current-central-marker.txt"
    local_marker.write_text("keep", encoding="utf-8")
    central_marker.write_text("keep", encoding="utf-8")

    code = cli_main(
        [
            "--home",
            str(ctx_home),
            "--team-home",
            str(team_home),
            "dev",
            "clean-cutover",
            "--yes",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["clean_cutover_performed"] is False
    assert local_marker.read_text(encoding="utf-8") == "keep"
    assert central_marker.read_text(encoding="utf-8") == "keep"


def test_central_progress_schema_error_requires_preserving_operator_review() -> None:
    result = cli_runtime_error_result(
        RuntimeError("public_project_work_control_schema_reset_required")
    )

    assert result["status"] == "reset_required"
    assert result["action"] == "preserve_central_and_request_operator_review"
    assert "Automatic install/update preserves central data" in result["next_step"]


def test_dev_reset_refuses_user_home_before_creating_state(tmp_path: Path, monkeypatch) -> None:
    os_home = tmp_path / "os-home"
    monkeypatch.setattr(Path, "home", lambda: os_home)

    code = cli_main(["--home", str(os_home), "dev", "reset", "--yes"])

    assert code == 1
    assert not (os_home / "workspaces.json").exists()
    assert not (os_home / "runtime").exists()


def test_dev_reset_runs_before_sidecar_schema_initialization(
    tmp_path: Path,
    monkeypatch,
) -> None:
    os_home = tmp_path / "os-home"
    ctx_home = tmp_path / "ctx-home"
    runtime = ctx_home / "runtime"
    runtime.mkdir(parents=True)
    db = sqlite3.connect(runtime / "event_admission.db")
    try:
        db.execute(
            "CREATE TABLE admission_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO admission_meta(key, value) VALUES('schema_version', 'event_admission.v0')"
        )
        db.commit()
    finally:
        db.close()
    monkeypatch.setattr(Path, "home", lambda: os_home)

    code = cli_main(["--home", str(ctx_home), "dev", "reset", "--yes"])

    assert code == 0
    assert not runtime.exists()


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
