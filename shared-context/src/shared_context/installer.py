from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from .contracts.config import ensure_local_config, public_config
from .contracts.paths import ContextPaths

SHARED_CONTEXT_MCP_NAME = "shared-context"
SHARED_CONTEXT_MCP_BEGIN = "# BEGIN shared-context MCP"
SHARED_CONTEXT_MCP_END = "# END shared-context MCP"
SHARED_CONTEXT_MCP_MODULE = "shared_context.mcp.server"


def cursor_mcp_config_path(home: Path | None = None) -> Path:
    root = home or Path.home()
    return root / ".cursor" / "mcp.json"


def codex_mcp_config_path(home: Path | None = None) -> Path:
    root = home or Path.home()
    return root / ".codex" / "config.toml"


def mcp_python_command() -> str:
    # Cursor/Codex often launch MCP with a minimal PATH that does not include
    # Python Scripts/, so prefer an absolute interpreter + module entrypoint.
    return str(Path(sys.executable).resolve())


def package_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def shared_context_env_file() -> Path:
    return package_project_root() / ".env"


def shared_context_team_env_file() -> Path:
    return package_project_root() / "shared-context.team.env"


def shared_context_mcp_env(agent_home: Path | None = None) -> dict[str, str]:
    shared_home = (agent_home or Path.home()) / ".shared-context"
    return {
        "SHARED_CONTEXT_HOME": str(shared_home),
        "SHARED_CONTEXT_TEAM_ENV_FILE": str(shared_context_team_env_file()),
        "SHARED_CONTEXT_ENV_FILE": str(shared_context_env_file()),
    }


def shared_context_mcp_server(agent_home: Path | None = None) -> dict[str, Any]:
    return {
        "type": "stdio",
        "command": mcp_python_command(),
        "args": ["-m", SHARED_CONTEXT_MCP_MODULE],
        "env": shared_context_mcp_env(agent_home),
    }


def toml_string(value: str) -> str:
    return json.dumps(value)


def backup_agent_config(path: Path) -> str | None:
    if not path.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = path.with_name(f"{path.name}.bak.{stamp}")
    backup.write_bytes(path.read_bytes())
    return str(backup)


def install_cursor_mcp(config_path: Path | None = None, agent_home: Path | None = None) -> dict[str, Any]:
    path = config_path or cursor_mcp_config_path(agent_home)
    data = read_json(path, {"mcpServers": {}})
    if not isinstance(data, dict):
        data = {"mcpServers": {}}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers[SHARED_CONTEXT_MCP_NAME] = shared_context_mcp_server(agent_home)
    backup = backup_agent_config(path)
    write_json(path, data)
    return {
        "status": "ok",
        "target": "cursor",
        "config_path": str(path),
        "backup_path": backup,
        "upserted": SHARED_CONTEXT_MCP_NAME,
        "preserved_servers": sorted(name for name in servers if name != SHARED_CONTEXT_MCP_NAME),
    }


def codex_config_block(agent_home: Path | None = None) -> str:
    shared_home = (agent_home or Path.home()) / ".shared-context"
    home_value = toml_string(str(shared_home))
    team_env_file_value = toml_string(str(shared_context_team_env_file()))
    env_file_value = toml_string(str(shared_context_env_file()))
    command = toml_string(mcp_python_command())
    module = toml_string(SHARED_CONTEXT_MCP_MODULE)
    return f"""{SHARED_CONTEXT_MCP_BEGIN}
[mcp_servers.{SHARED_CONTEXT_MCP_NAME}]
command = {command}
args = ["-m", {module}]

[mcp_servers.{SHARED_CONTEXT_MCP_NAME}.env]
SHARED_CONTEXT_HOME = {home_value}
SHARED_CONTEXT_TEAM_ENV_FILE = {team_env_file_value}
SHARED_CONTEXT_ENV_FILE = {env_file_value}
{SHARED_CONTEXT_MCP_END}
"""


def install_codex_mcp_snippet(output_path: Path, agent_home: Path | None = None) -> dict[str, Any]:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(codex_config_block(agent_home), encoding="utf-8")
    return {"status": "ok", "target": "codex", "snippet_path": str(output_path)}


def install_codex_mcp_config(config_path: Path | None = None, agent_home: Path | None = None) -> dict[str, Any]:
    path = config_path or codex_mcp_config_path(agent_home)
    block = codex_config_block(agent_home)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    updated, changed = upsert_codex_shared_context_block(existing, block)
    backup = None
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        backup = backup_agent_config(path)
        path.write_text(updated, encoding="utf-8")
    return {
        "status": "ok",
        "target": "codex",
        "config_path": str(path),
        "backup_path": backup,
        "changed": changed,
    }


def install_claude_code_mcp(workspace_path: Path) -> dict[str, Any]:
    path = workspace_path.resolve() / ".mcp.json"
    data = read_json(path, {"mcpServers": {}})
    if not isinstance(data, dict):
        data = {"mcpServers": {}}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers[SHARED_CONTEXT_MCP_NAME] = shared_context_mcp_server()
    backup = backup_agent_config(path)
    write_json(path, data)
    return {
        "status": "ok",
        "target": "claude-code",
        "config_path": str(path),
        "backup_path": backup,
        "upserted": SHARED_CONTEXT_MCP_NAME,
        "preserved_servers": sorted(name for name in servers if name != SHARED_CONTEXT_MCP_NAME),
    }


def install_all_agent_mcp(workspace_path: Path | None = None, agent_home: Path | None = None) -> dict[str, Any]:
    workspace = workspace_path or Path.cwd()
    runtime_config = install_shared_context_config(home=(agent_home / ".shared-context") if agent_home else None)
    results = [
        install_cursor_mcp(agent_home=agent_home),
        install_codex_mcp_config(agent_home=agent_home),
        install_claude_code_mcp(workspace),
    ]
    return {"status": "ok", "target": "all", "config": runtime_config, "results": results}


def uninstall_cursor_mcp(config_path: Path | None = None, agent_home: Path | None = None) -> dict[str, Any]:
    path = config_path or cursor_mcp_config_path(agent_home)
    if not path.exists():
        return {"status": "ok", "target": "cursor", "config_path": str(path), "removed": False, "backup_path": None}
    data = read_json(path, {"mcpServers": {}})
    if not isinstance(data, dict):
        return {"status": "ok", "target": "cursor", "config_path": str(path), "removed": False, "backup_path": None}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        return {"status": "ok", "target": "cursor", "config_path": str(path), "removed": False, "backup_path": None}
    removed = servers.pop(SHARED_CONTEXT_MCP_NAME, None) is not None
    backup = None
    if removed:
        backup = backup_agent_config(path)
        write_json(path, data)
    return {
        "status": "ok",
        "target": "cursor",
        "config_path": str(path),
        "removed": removed,
        "backup_path": backup,
        "preserved_servers": sorted(servers),
    }


def uninstall_codex_mcp_config(config_path: Path | None = None, agent_home: Path | None = None) -> dict[str, Any]:
    path = config_path or codex_mcp_config_path(agent_home)
    if not path.exists():
        return {"status": "ok", "target": "codex", "config_path": str(path), "removed": False, "backup_path": None}
    existing = path.read_text(encoding="utf-8")
    updated, removed = remove_codex_shared_context_blocks(existing)
    backup = None
    if removed:
        backup = backup_agent_config(path)
        path.write_text(updated, encoding="utf-8")
    return {
        "status": "ok",
        "target": "codex",
        "config_path": str(path),
        "removed": removed,
        "backup_path": backup,
    }


def uninstall_claude_code_mcp(workspace_path: Path) -> dict[str, Any]:
    path = workspace_path.resolve() / ".mcp.json"
    if not path.exists():
        return {"status": "ok", "target": "claude-code", "config_path": str(path), "removed": False, "backup_path": None}
    data = read_json(path, {"mcpServers": {}})
    if not isinstance(data, dict):
        return {"status": "ok", "target": "claude-code", "config_path": str(path), "removed": False, "backup_path": None}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        return {"status": "ok", "target": "claude-code", "config_path": str(path), "removed": False, "backup_path": None}
    removed = servers.pop(SHARED_CONTEXT_MCP_NAME, None) is not None
    backup = None
    if removed:
        backup = backup_agent_config(path)
        write_json(path, data)
    return {
        "status": "ok",
        "target": "claude-code",
        "config_path": str(path),
        "removed": removed,
        "backup_path": backup,
        "preserved_servers": sorted(servers),
    }


def uninstall_all_agent_mcp(workspace_path: Path | None = None, agent_home: Path | None = None) -> dict[str, Any]:
    workspace = workspace_path or Path.cwd()
    results = [
        uninstall_cursor_mcp(agent_home=agent_home),
        uninstall_codex_mcp_config(agent_home=agent_home),
        uninstall_claude_code_mcp(workspace),
    ]
    return {"status": "ok", "target": "all", "results": results}


def install_shared_context_config(
    home: Path | None = None,
    project_root: Path | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    paths = ContextPaths(home)
    config = ensure_local_config(paths, project_root=project_root, overwrite=overwrite)
    return {
        "status": "ok",
        "target": "shared-context-config",
        "config_path": str(paths.config),
        "config": public_config(config),
    }


def upsert_codex_shared_context_block(existing: str, block: str) -> tuple[str, bool]:
    cleaned, _removed = remove_codex_shared_context_blocks(existing)
    updated = cleaned.rstrip()
    if updated:
        updated += "\n\n"
    updated += block.strip() + "\n"
    normalized_existing = existing if (not existing or existing.endswith("\n")) else existing + "\n"
    return updated, updated != normalized_existing


def remove_codex_shared_context_blocks(existing: str) -> tuple[str, bool]:
    text = existing
    removed = False

    while True:
        start = text.find(SHARED_CONTEXT_MCP_BEGIN)
        end = text.find(SHARED_CONTEXT_MCP_END, start) if start != -1 else -1
        if start == -1 or end == -1:
            break
        end += len(SHARED_CONTEXT_MCP_END)
        text = (text[:start].rstrip() + "\n\n" + text[end:].lstrip()).strip() + "\n"
        removed = True

    pattern = re.compile(
        rf"(?ms)^\[mcp_servers\.(?:{re.escape(SHARED_CONTEXT_MCP_NAME)}|\"{re.escape(SHARED_CONTEXT_MCP_NAME)}\")(?:\.[^\]]+)?\][^\n]*(?:\n(?!\[)[^\n]*)*",
    )
    new_text, count = pattern.subn("", text)
    if count:
        removed = True
        text = new_text

    if not removed:
        return existing if existing.endswith("\n") or not existing else existing + "\n", False

    text = re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"
    return text, True


def read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
