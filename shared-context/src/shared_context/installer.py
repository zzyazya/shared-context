from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .contracts.config import ensure_local_config, public_config
from .contracts.paths import ContextPaths


def cursor_mcp_config_path(home: Path | None = None) -> Path:
    root = home or Path.home()
    return root / ".cursor" / "mcp.json"


def install_cursor_mcp(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or cursor_mcp_config_path()
    data = read_json(path, {"mcpServers": {}})
    servers = data.setdefault("mcpServers", {})
    servers["shared-context"] = {
        "type": "stdio",
        "command": "shared-context-mcp",
        "args": [],
    }
    write_json(path, data)
    return {"status": "ok", "target": "cursor", "config_path": str(path)}


def codex_config_block() -> str:
    return """# BEGIN shared-context MCP
[mcp_servers.shared-context]
command = "shared-context-mcp"
args = []

[mcp_servers.shared-context.env]
SHARED_CONTEXT_HOME = "C:\\\\Users\\\\<user>\\\\.shared-context"
# END shared-context MCP
"""


def install_codex_mcp_snippet(output_path: Path) -> dict[str, Any]:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(codex_config_block(), encoding="utf-8")
    return {"status": "ok", "target": "codex", "snippet_path": str(output_path)}


def install_codex_mcp_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or (Path.home() / ".codex" / "config.toml")
    block = codex_config_block()
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if "BEGIN shared-context MCP" not in existing:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(existing.rstrip() + "\n\n" + block + "\n", encoding="utf-8")
    return {"status": "ok", "target": "codex", "config_path": str(path)}


def install_claude_code_mcp(workspace_path: Path) -> dict[str, Any]:
    path = workspace_path.resolve() / ".mcp.json"
    data = read_json(path, {"mcpServers": {}})
    servers = data.setdefault("mcpServers", {})
    servers["shared-context"] = {
        "type": "stdio",
        "command": "shared-context-mcp",
        "args": [],
    }
    write_json(path, data)
    return {"status": "ok", "target": "claude-code", "config_path": str(path)}


def install_all_agent_mcp(workspace_path: Path | None = None) -> dict[str, Any]:
    workspace = workspace_path or Path.cwd()
    runtime_config = install_shared_context_config()
    results = [
        install_cursor_mcp(),
        install_codex_mcp_config(),
        install_claude_code_mcp(workspace),
    ]
    return {"status": "ok", "target": "all", "config": runtime_config, "results": results}


def uninstall_cursor_mcp(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or cursor_mcp_config_path()
    data = read_json(path, {"mcpServers": {}})
    servers = data.setdefault("mcpServers", {})
    removed = servers.pop("shared-context", None) is not None
    if path.exists() or removed:
        write_json(path, data)
    return {"status": "ok", "target": "cursor", "config_path": str(path), "removed": removed}


def uninstall_codex_mcp_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or (Path.home() / ".codex" / "config.toml")
    if not path.exists():
        return {"status": "ok", "target": "codex", "config_path": str(path), "removed": False}
    existing = path.read_text(encoding="utf-8")
    start = existing.find("# BEGIN shared-context MCP")
    end_marker = "# END shared-context MCP"
    end = existing.find(end_marker, start)
    if start == -1 or end == -1:
        return {"status": "ok", "target": "codex", "config_path": str(path), "removed": False}
    end += len(end_marker)
    updated = (existing[:start].rstrip() + "\n\n" + existing[end:].lstrip()).strip() + "\n"
    path.write_text(updated, encoding="utf-8")
    return {"status": "ok", "target": "codex", "config_path": str(path), "removed": True}


def uninstall_claude_code_mcp(workspace_path: Path) -> dict[str, Any]:
    path = workspace_path.resolve() / ".mcp.json"
    data = read_json(path, {"mcpServers": {}})
    servers = data.setdefault("mcpServers", {})
    removed = servers.pop("shared-context", None) is not None
    if path.exists() or removed:
        write_json(path, data)
    return {"status": "ok", "target": "claude-code", "config_path": str(path), "removed": removed}


def uninstall_all_agent_mcp(workspace_path: Path | None = None) -> dict[str, Any]:
    workspace = workspace_path or Path.cwd()
    results = [
        uninstall_cursor_mcp(),
        uninstall_codex_mcp_config(),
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


def read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
