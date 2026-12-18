from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from .codemaker_plugin import codemaker_plugin_source
from .contracts.config import ensure_local_config, public_config
from .contracts.paths import ContextPaths
from .mcp.surface import MCP_SURFACE_CONSUMER, MCP_SURFACE_ENV
from .runtime_launch import agent_command, distribution_root

SHARED_CONTEXT_MCP_NAME = "shared-context"
SHARED_CONTEXT_MCP_BEGIN = "# BEGIN shared-context MCP"
SHARED_CONTEXT_MCP_END = "# END shared-context MCP"
SHARED_CONTEXT_MCP_MODULE = "shared_context.mcp.server"
SHARED_CONTEXT_HOOK_MODULE = "shared_context.hook_adapter"
SHARED_CONTEXT_HOOK_TIMEOUT_SECONDS = 2
ANTIGRAVITY_HOOK_EVENTS = ("PreInvocation", "Stop")
CODEMAKER_HOOK_FILENAME = "shared-context-hook.mjs"
CODEMAKER_HOOK_MARKER = "sharedContextCodemaker"
MANAGED_AGENT_LAUNCHER = "shared-context-launcher.py"
FROZEN_AGENT_NAMES = {"shared-context-client", "shared-context-client.exe"}
CODEX_ADDITIONAL_CONTEXT_LIMIT = 1600
AGENT_CONFIG_BACKUP_LIMIT = 5

CURSOR_HOOK_EVENTS = [
    "workspaceOpen",
    "sessionStart",
    "beforeSubmitPrompt",
    "afterAgentResponse",
    "afterFileEdit",
    "stop",
]
CODEX_HOOK_EVENTS = [
    "UserPromptSubmit",
]
CODEX_HOOK_DESCRIPTION = "shared-context locally admitted assist hooks"
CODEX_OWNED_HOOK_DESCRIPTIONS = frozenset(
    {
        "shared-context lifecycle hooks",
        "shared-context assist and governance hooks",
        CODEX_HOOK_DESCRIPTION,
    }
)
CLAUDE_CODE_HOOK_EVENTS = [
    "Setup",
    "SessionStart",
    "SessionEnd",
    "UserPromptSubmit",
    "UserPromptExpansion",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PostToolBatch",
    "PermissionRequest",
    "PermissionDenied",
    "Notification",
    "SubagentStart",
    "SubagentStop",
    "TaskCreated",
    "TaskCompleted",
    "Stop",
    "TeammateIdle",
    "ConfigChange",
    "PreCompact",
    "PostCompact",
    "InstructionsLoaded",
    "CwdChanged",
    "FileChanged",
    "WorktreeRemove",
    "Elicitation",
    "ElicitationResult",
]
CLAUDE_CODE_FILE_CHANGED_MATCHER = "AGENTS.md|CLAUDE.md|README.md|.env|.envrc|pyproject.toml|package.json"


def cursor_mcp_config_path(home: Path | None = None) -> Path:
    root = home or Path.home()
    return root / ".cursor" / "mcp.json"


def codex_mcp_config_path(home: Path | None = None) -> Path:
    root = home or Path.home()
    return root / ".codex" / "config.toml"


def antigravity_mcp_config_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".gemini" / "config" / "mcp_config.json"


def codemaker_mcp_config_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".config" / "codemaker" / "codemaker.jsonc"


def cursor_hooks_config_path(home: Path | None = None) -> Path:
    root = home or Path.home()
    return root / ".cursor" / "hooks.json"


def codex_hooks_config_path(home: Path | None = None) -> Path:
    root = home or Path.home()
    return root / ".codex" / "hooks.json"


def claude_code_hooks_config_path(home: Path | None = None) -> Path:
    root = home or Path.home()
    return root / ".claude" / "settings.json"


def mcp_python_command() -> str:
    # Cursor/Codex often launch MCP with a minimal PATH that does not include
    # Python Scripts/, so prefer an absolute interpreter + module entrypoint.
    return str(Path(sys.executable).resolve())


def package_project_root() -> Path:
    return distribution_root()


def shared_context_env_file() -> Path:
    managed = os.environ.get("SHARED_CONTEXT_MANAGED_ENV_FILE", "").strip()
    if managed:
        return Path(managed).expanduser().resolve()
    return package_project_root() / ".env"


def shared_context_team_env_file() -> Path:
    return package_project_root() / "shared-context.team.env"


def shared_context_mcp_env(
    shared_home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, str]:
    runtime_paths = ContextPaths(shared_home, team_home)
    return {
        "SHARED_CONTEXT_HOME": str(runtime_paths.root),
        "SHARED_CONTEXT_TEAM_HOME": str(runtime_paths.team_root),
        "SHARED_CONTEXT_TEAM_ENV_FILE": str(shared_context_team_env_file()),
        "SHARED_CONTEXT_ENV_FILE": str(shared_context_env_file()),
        MCP_SURFACE_ENV: MCP_SURFACE_CONSUMER,
    }


def shared_context_mcp_server(
    shared_home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, Any]:
    command = agent_command(SHARED_CONTEXT_MCP_MODULE)
    return {
        "type": "stdio",
        "command": command[0],
        "args": command[1:],
        "env": shared_context_mcp_env(shared_home, team_home),
    }


def shared_context_hook_command(
    agent_name: str,
    native_event: str,
    shared_home: Path | None = None,
) -> str:
    runtime_home = ContextPaths(shared_home).root
    return subprocess.list2cmdline(
        [
            *agent_command(SHARED_CONTEXT_HOOK_MODULE),
            "--agent",
            agent_name,
            "--event",
            native_event,
            "--home",
            str(runtime_home),
        ]
    )


def toml_string(value: str) -> str:
    return json.dumps(value)


def backup_agent_config(path: Path) -> str | None:
    if not path.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup = path.with_name(f"{path.name}.bak.{stamp}")
    with backup.open("xb") as stream:
        stream.write(path.read_bytes())
    return str(backup)


def prune_agent_config_backups(path: Path) -> None:
    pattern = re.compile(
        rf"{re.escape(path.name)}\.bak\.\d{{8}}_\d{{6}}(?:_\d{{6}})?"
    )
    try:
        backups = sorted(
            (
                candidate
                for candidate in path.parent.iterdir()
                if pattern.fullmatch(candidate.name)
                and not candidate.is_symlink()
                and candidate.is_file()
            ),
            key=lambda candidate: (candidate.stat().st_mtime_ns, candidate.name),
            reverse=True,
        )
    except OSError:
        return
    for backup in backups[AGENT_CONFIG_BACKUP_LIMIT:]:
        try:
            backup.unlink()
        except OSError:
            pass


def write_agent_config(path: Path, content: str) -> tuple[bool, str | None]:
    if path.exists() and path.read_text(encoding="utf-8") == content:
        prune_agent_config_backups(path)
        return False, None
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = backup_agent_config(path)
    handle, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    prune_agent_config_backups(path)
    return True, backup


def write_agent_json_config(
    path: Path, value: dict[str, Any]
) -> tuple[bool, str | None]:
    if path.exists() and read_json(path, {}) == value:
        prune_agent_config_backups(path)
        return False, None
    return write_agent_config(
        path, json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    )


def is_shared_context_hook_command(command: Any) -> bool:
    return isinstance(command, str) and (
        SHARED_CONTEXT_HOOK_MODULE in command
        or ("shared-context-launcher.py" in command and " hook " in command)
    )


def upsert_command_hook(existing: Any, hook: dict[str, Any]) -> list[dict[str, Any]]:
    items = existing if isinstance(existing, list) else []
    kept = [item for item in items if not (isinstance(item, dict) and is_shared_context_hook_command(item.get("command")))]
    kept.append(hook)
    return kept


def upsert_nested_command_hook(
    existing: Any,
    command: str,
    matcher: str = "",
    additional_context_limit: int | None = None,
) -> list[dict[str, Any]]:
    items = existing if isinstance(existing, list) else []
    kept: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        nested_hooks = item.get("hooks", [])
        if not isinstance(nested_hooks, list):
            kept.append(item)
            continue
        filtered_hooks = [
            nested
            for nested in nested_hooks
            if not (
                isinstance(nested, dict)
                and is_shared_context_hook_command(nested.get("command"))
            )
        ]
        if len(filtered_hooks) != len(nested_hooks):
            if filtered_hooks:
                preserved = dict(item)
                preserved["hooks"] = filtered_hooks
                kept.append(preserved)
            continue
        kept.append(item)
    handler: dict[str, Any] = {
        "type": "command",
        "command": command,
        "timeout": SHARED_CONTEXT_HOOK_TIMEOUT_SECONDS,
    }
    if additional_context_limit is not None:
        handler["additionalContextLimit"] = int(additional_context_limit)
    group = {
        "hooks": [handler],
    }
    if matcher:
        group["matcher"] = matcher
    kept.append(group)
    return kept


def prune_unlisted_shared_context_hooks(hooks: dict[str, Any], allowed_events: list[str], nested: bool) -> bool:
    allowed = set(allowed_events)
    removed = False
    for event, items in list(hooks.items()):
        if event in allowed or not isinstance(items, list):
            continue
        if nested:
            kept = []
            for item in items:
                nested_hooks = item.get("hooks", []) if isinstance(item, dict) else []
                if isinstance(nested_hooks, list):
                    filtered_hooks = [
                        nested_item
                        for nested_item in nested_hooks
                        if not (
                            isinstance(nested_item, dict)
                            and is_shared_context_hook_command(
                                nested_item.get("command")
                            )
                        )
                    ]
                else:
                    filtered_hooks = nested_hooks
                if isinstance(nested_hooks, list) and len(filtered_hooks) != len(nested_hooks):
                    removed = True
                    if filtered_hooks:
                        preserved = dict(item)
                        preserved["hooks"] = filtered_hooks
                        kept.append(preserved)
                    continue
                kept.append(item)
        else:
            kept = [item for item in items if not (isinstance(item, dict) and is_shared_context_hook_command(item.get("command")))]
            removed = removed or len(kept) != len(items)
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    return removed


def claude_hook_matcher(event: str) -> str:
    if event in {"PreCompact", "PostCompact"}:
        return ".*"
    if event == "FileChanged":
        return CLAUDE_CODE_FILE_CHANGED_MATCHER
    if event in {"SessionEnd"}:
        return ".*"
    if event in {"PreToolUse", "PostToolUse", "PostToolUseFailure", "PostToolBatch"}:
        return ".*"
    return ""


def codex_hook_matcher(event: str) -> str:
    del event
    return ""


def install_cursor_mcp(
    config_path: Path | None = None,
    agent_home: Path | None = None,
    shared_home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, Any]:
    path = config_path or cursor_mcp_config_path(agent_home)
    data = read_json(path, {"mcpServers": {}})
    if not isinstance(data, dict):
        data = {"mcpServers": {}}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers[SHARED_CONTEXT_MCP_NAME] = shared_context_mcp_server(
        shared_home,
        team_home,
    )
    changed, backup = write_agent_json_config(path, data)
    return {
        "status": "ok",
        "target": "cursor",
        "config_path": str(path),
        "backup_path": backup,
        "changed": changed,
        "upserted": SHARED_CONTEXT_MCP_NAME,
        "preserved_servers": sorted(name for name in servers if name != SHARED_CONTEXT_MCP_NAME),
    }


def codex_config_block(
    shared_home: Path | None = None,
    team_home: Path | None = None,
) -> str:
    runtime_env = shared_context_mcp_env(shared_home, team_home)
    home_value = toml_string(runtime_env["SHARED_CONTEXT_HOME"])
    team_home_value = toml_string(runtime_env["SHARED_CONTEXT_TEAM_HOME"])
    team_env_file_value = toml_string(str(shared_context_team_env_file()))
    env_file_value = toml_string(str(shared_context_env_file()))
    surface_value = toml_string(runtime_env[MCP_SURFACE_ENV])
    launch = agent_command(SHARED_CONTEXT_MCP_MODULE)
    command = toml_string(launch[0])
    arguments = json.dumps(launch[1:])
    return f"""{SHARED_CONTEXT_MCP_BEGIN}
[mcp_servers.{SHARED_CONTEXT_MCP_NAME}]
command = {command}
args = {arguments}

[mcp_servers.{SHARED_CONTEXT_MCP_NAME}.env]
SHARED_CONTEXT_HOME = {home_value}
SHARED_CONTEXT_TEAM_HOME = {team_home_value}
SHARED_CONTEXT_TEAM_ENV_FILE = {team_env_file_value}
SHARED_CONTEXT_ENV_FILE = {env_file_value}
{MCP_SURFACE_ENV} = {surface_value}
{SHARED_CONTEXT_MCP_END}
"""


def install_codex_mcp_snippet(
    output_path: Path,
    shared_home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, Any]:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        codex_config_block(shared_home, team_home),
        encoding="utf-8",
    )
    return {"status": "ok", "target": "codex", "snippet_path": str(output_path)}


def install_codex_mcp_config(
    config_path: Path | None = None,
    agent_home: Path | None = None,
    shared_home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, Any]:
    path = config_path or codex_mcp_config_path(agent_home)
    block = codex_config_block(shared_home, team_home)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    updated, changed = upsert_codex_shared_context_block(existing, block)
    backup = None
    if changed:
        changed, backup = write_agent_config(path, updated)
    else:
        prune_agent_config_backups(path)
    return {
        "status": "ok",
        "target": "codex",
        "config_path": str(path),
        "backup_path": backup,
        "changed": changed,
    }


def install_claude_code_mcp(
    workspace_path: Path,
    shared_home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, Any]:
    path = workspace_path.resolve() / ".mcp.json"
    data = read_json(path, {"mcpServers": {}})
    if not isinstance(data, dict):
        data = {"mcpServers": {}}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers[SHARED_CONTEXT_MCP_NAME] = shared_context_mcp_server(
        shared_home,
        team_home,
    )
    changed, backup = write_agent_json_config(path, data)
    return {
        "status": "ok",
        "target": "claude-code",
        "config_path": str(path),
        "backup_path": backup,
        "changed": changed,
        "upserted": SHARED_CONTEXT_MCP_NAME,
        "preserved_servers": sorted(name for name in servers if name != SHARED_CONTEXT_MCP_NAME),
    }


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def editable_json_number(token: str) -> float:
    number = float(token)
    if not math.isfinite(number) or Decimal(token) != Decimal(str(number)):
        raise ValueError("JSON number cannot be rewritten without loss")
    return number


def read_editable_agent_json(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    data = json.loads(
        text,
        object_pairs_hook=unique_json_object,
        parse_float=editable_json_number,
        parse_constant=editable_json_number,
    )
    if not isinstance(data, dict):
        raise ValueError("JSON root must be an object")
    return data


def plan_owned_json_entry(
    path: Path,
    target: str,
    section: str | None,
    replacement: dict[str, Any] | None,
    owns: Callable[[Any], bool],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    installing = replacement is not None
    result = {
        "status": "ok",
        "target": target,
        "config_path": str(path),
        "backup_path": None,
        ("changed" if installing else "removed"): False,
    }
    try:
        data = read_editable_agent_json(path)
        entries = data.get(section, {}) if section else data
        if not isinstance(entries, dict):
            raise ValueError(f"{section} must be an object")
    except (OSError, ValueError, InvalidOperation, RecursionError) as exc:
        result.update(
            status="config_not_editable",
            reason=f"Expected safely rewritable strict JSON: {exc}",
        )
        return result, None

    name = SHARED_CONTEXT_MCP_NAME
    if name in entries and not owns(entries[name]):
        if installing:
            result.update(status="entry_not_owned", reason=f"{name} is already registered")
        else:
            result["unowned_entry_preserved"] = True
        return result, None
    if section:
        result["preserved_servers"] = sorted(key for key in entries if key != name)
    if installing:
        result["upserted"] = name
        if entries.get(name) == replacement:
            return result, None
        entries[name] = replacement
        if section:
            data[section] = entries
    elif name in entries:
        del entries[name]
    else:
        return result, None
    return result, data


def apply_owned_json_edit(
    edit: tuple[dict[str, Any], dict[str, Any] | None],
) -> dict[str, Any]:
    result, data = edit
    if data is not None:
        path = Path(result["config_path"])
        try:
            content = json.dumps(data, ensure_ascii=True, indent=2) + "\n"
            changed, backup = write_agent_config(path, content)
        except (OSError, ValueError, RecursionError) as exc:
            return {**result, "status": "config_write_failed", "reason": str(exc)}
        result["changed" if "changed" in result else "removed"] = changed
        result["backup_path"] = backup
    elif result["status"] == "ok" and "upserted" in result:
        prune_agent_config_backups(Path(result["config_path"]))
    return result


def is_shared_context_mcp_launch(command: Any, environment: Any) -> bool:
    if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command):
        return False
    if command[1:] == ["-m", SHARED_CONTEXT_MCP_MODULE]:
        return True
    return (
        len(command) in {2, 3}
        and command[-1] == "mcp"
        and isinstance(environment, dict)
        and environment.get(MCP_SURFACE_ENV) == MCP_SURFACE_CONSUMER
        and all(
            isinstance(environment.get(key), str)
            for key in (
                "SHARED_CONTEXT_HOME",
                "SHARED_CONTEXT_TEAM_HOME",
                "SHARED_CONTEXT_ENV_FILE",
                "SHARED_CONTEXT_TEAM_ENV_FILE",
            )
        )
    )


def is_antigravity_mcp_entry(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("args"), list)
        and is_shared_context_mcp_launch(
            [entry.get("command"), *entry["args"]], entry.get("env")
        )
    )


def is_codemaker_mcp_entry(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("type") == "local"
        and is_shared_context_mcp_launch(entry.get("command"), entry.get("environment"))
    )


def is_antigravity_hook_entry(entry: Any) -> bool:
    if not isinstance(entry, dict) or "Stop" not in entry or set(entry) - set(ANTIGRAVITY_HOOK_EVENTS):
        return False
    return all(is_antigravity_hook_handler(event, handlers) for event, handlers in entry.items())


def is_antigravity_hook_handler(event: str, handlers: Any) -> bool:
    if not isinstance(handlers, list) or len(handlers) != 1:
        return False
    handler = handlers[0]
    if not isinstance(handler, dict) or set(handler) != {"type", "command", "timeout"}:
        return False
    command = handler["command"]
    if handler["type"] != "command" or not isinstance(command, str):
        return False
    argument = r'(?:"[^"]+"|[^\s"]+)'
    suffix = rf" --agent antigravity --event {re.escape(event)} --home {argument}"
    if re.fullmatch(rf"{argument} -m {re.escape(SHARED_CONTEXT_HOOK_MODULE)}{suffix}", command):
        return True
    binary = re.fullmatch(rf"({argument})(?: ({argument}))? hook{suffix}", command)
    if not binary:
        return False
    executable, launcher = binary.groups()
    if launcher:
        launcher_name = Path(launcher.strip('"')).name
        configured = os.environ.get("SHARED_CONTEXT_MANAGED_LAUNCHER", "").strip()
        return launcher_name == MANAGED_AGENT_LAUNCHER or launcher.strip('"') == configured
    return Path(executable.strip('"')).name in FROZEN_AGENT_NAMES


def install_antigravity_mcp(
    config_path: Path | None = None,
    agent_home: Path | None = None,
    shared_home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, Any]:
    path = config_path or antigravity_mcp_config_path(agent_home)
    hooks_path = path.with_name("hooks.json")
    if path.resolve() == hooks_path.resolve():
        return {
            "status": "config_not_editable",
            "target": "antigravity",
            "config_path": str(path),
            "reason": "MCP config and hooks.json must be separate files",
        }
    server = shared_context_mcp_server(shared_home, team_home)
    server.pop("type")
    mcp_edit = plan_owned_json_entry(
        path, "antigravity", "mcpServers", server, is_antigravity_mcp_entry
    )
    if mcp_edit[0]["status"] != "ok":
        return mcp_edit[0]
    hook = {
        event: [{
            "type": "command",
            "command": shared_context_hook_command("antigravity", event, shared_home),
            "timeout": SHARED_CONTEXT_HOOK_TIMEOUT_SECONDS,
        }]
        for event in ANTIGRAVITY_HOOK_EVENTS
    }
    hooks_edit = plan_owned_json_entry(
        hooks_path, "antigravity-hooks", None, hook, is_antigravity_hook_entry
    )
    if hooks_edit[0]["status"] != "ok":
        return {**mcp_edit[0], "status": hooks_edit[0]["status"], "hooks": hooks_edit[0]}

    result = apply_owned_json_edit(mcp_edit)
    if result["status"] == "ok":
        hooks = apply_owned_json_edit(hooks_edit)
        result["hooks"] = {
            **hooks,
            "scope": "user",
            "registered_events": list(ANTIGRAVITY_HOOK_EVENTS) if hooks["status"] == "ok" else [],
        }
        result["status"] = hooks["status"]
    return result


def install_codemaker_mcp(
    config_path: Path | None = None,
    agent_home: Path | None = None,
    shared_home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, Any]:
    path = config_path or codemaker_mcp_config_path(agent_home)
    server = {
        "type": "local",
        "command": agent_command(SHARED_CONTEXT_MCP_MODULE),
        "environment": shared_context_mcp_env(shared_home, team_home),
    }
    result, data = plan_owned_json_entry(path, "codemaker", "mcp", server, is_codemaker_mcp_entry)
    if result["status"] != "ok":
        return result
    asset_path = path.with_name(CODEMAKER_HOOK_FILENAME)
    try:
        if path.resolve() == asset_path.resolve():
            raise ValueError("CodeMaker config and plugin must be separate files")
        if asset_path.is_symlink() or (
            asset_path.exists()
            and CODEMAKER_HOOK_MARKER not in asset_path.read_text(encoding="utf-8")
        ):
            raise ValueError("CodeMaker plugin path is already occupied")
        current = read_editable_agent_json(path) if data is None else data
        plugins = current.get("plugin", [])
        if not isinstance(plugins, list):
            raise ValueError("CodeMaker plugin list must be an array")
        asset_uri = asset_path.resolve().as_uri()
        if asset_uri not in plugins:
            current["plugin"] = [*plugins, asset_uri]
            data = current
        plugin_changed, _ = write_agent_config(
            asset_path,
            codemaker_plugin_source(agent_command(SHARED_CONTEXT_HOOK_MODULE), ContextPaths(shared_home).root),
        )
    except (OSError, ValueError, RuntimeError) as exc:
        return {**result, "status": "hook_config_not_editable", "reason": str(exc)}
    result = apply_owned_json_edit((result, data))
    result["hooks"] = {
        "plugin_path": str(asset_path),
        "changed": plugin_changed,
        "registered_events": ["chat.message", "session.idle"] if result["status"] == "ok" else [],
    }
    return result


def install_cursor_hooks(
    config_path: Path | None = None,
    agent_home: Path | None = None,
    shared_home: Path | None = None,
) -> dict[str, Any]:
    path = config_path or cursor_hooks_config_path(agent_home)
    data = read_json(path, {"version": 1, "hooks": {}})
    if not isinstance(data, dict):
        data = {"version": 1, "hooks": {}}
    data["version"] = int(data.get("version", 1) or 1)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        hooks = {}
        data["hooks"] = hooks
    for event in CURSOR_HOOK_EVENTS:
        hooks[event] = upsert_command_hook(
            hooks.get(event, []),
            {
                "command": shared_context_hook_command("cursor", event, shared_home),
                "timeout": SHARED_CONTEXT_HOOK_TIMEOUT_SECONDS,
                "failClosed": False,
            },
        )
    prune_unlisted_shared_context_hooks(hooks, CURSOR_HOOK_EVENTS, nested=False)
    changed, backup = write_agent_json_config(path, data)
    return {
        "status": "ok",
        "target": "cursor-hooks",
        "scope": "user",
        "config_path": str(path),
        "backup_path": backup,
        "changed": changed,
        "registered_events": CURSOR_HOOK_EVENTS,
    }


def install_codex_hooks(
    config_path: Path | None = None,
    agent_home: Path | None = None,
    shared_home: Path | None = None,
) -> dict[str, Any]:
    path = config_path or codex_hooks_config_path(agent_home)
    data = read_json(path, {"description": CODEX_HOOK_DESCRIPTION, "hooks": {}})
    if not isinstance(data, dict):
        data = {"description": CODEX_HOOK_DESCRIPTION, "hooks": {}}
    data.pop("version", None)
    current_description = data.get("description")
    if (
        not isinstance(current_description, str)
        or not current_description.strip()
        or current_description in CODEX_OWNED_HOOK_DESCRIPTIONS
    ):
        data["description"] = CODEX_HOOK_DESCRIPTION
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        hooks = {}
        data["hooks"] = hooks
    for event in CODEX_HOOK_EVENTS:
        hooks[event] = upsert_nested_command_hook(
            hooks.get(event, []),
            command=shared_context_hook_command("codex", event, shared_home),
            matcher=codex_hook_matcher(event),
            additional_context_limit=(
                CODEX_ADDITIONAL_CONTEXT_LIMIT
                if event
                == "UserPromptSubmit"
                else None
            ),
        )
    prune_unlisted_shared_context_hooks(hooks, CODEX_HOOK_EVENTS, nested=True)
    changed, backup = write_agent_json_config(path, data)
    return {
        "status": "ok",
        "target": "codex-hooks",
        "scope": "user",
        "config_path": str(path),
        "backup_path": backup,
        "changed": changed,
        "registered_events": CODEX_HOOK_EVENTS,
        "trust_review_required": True,
        "trust_review_entry": "/hooks",
    }


def install_claude_code_hooks(
    config_path: Path | None = None,
    agent_home: Path | None = None,
    shared_home: Path | None = None,
) -> dict[str, Any]:
    path = config_path or claude_code_hooks_config_path(agent_home)
    data = read_json(path, {"hooks": {}})
    if not isinstance(data, dict):
        data = {"hooks": {}}
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        hooks = {}
        data["hooks"] = hooks
    for event in CLAUDE_CODE_HOOK_EVENTS:
        hooks[event] = upsert_nested_command_hook(
            hooks.get(event, []),
            command=shared_context_hook_command(
                "claude-code",
                event,
                shared_home,
            ),
            matcher=claude_hook_matcher(event),
        )
    prune_unlisted_shared_context_hooks(hooks, CLAUDE_CODE_HOOK_EVENTS, nested=True)
    changed, backup = write_agent_json_config(path, data)
    return {
        "status": "ok",
        "target": "claude-code-hooks",
        "scope": "user",
        "config_path": str(path),
        "backup_path": backup,
        "changed": changed,
        "registered_events": CLAUDE_CODE_HOOK_EVENTS,
    }


def cleanup_claude_code_hooks_for_default_install(agent_home: Path | None = None) -> dict[str, Any]:
    result = uninstall_claude_code_hooks(agent_home=agent_home)
    return {
        **result,
        "target": "claude-code-hooks",
        "scope": "user",
        "default_install": "not_installed",
        "reason": "cursor_imports_claude_user_hooks",
        "install_explicitly_with": "ctx mcp install --target claude-code",
    }


def install_all_agent_mcp(
    workspace_path: Path | None = None,
    agent_home: Path | None = None,
    shared_home: Path | None = None,
    team_home: Path | None = None,
) -> dict[str, Any]:
    workspace = workspace_path or Path.cwd()
    runtime_paths = ContextPaths(shared_home, team_home)
    runtime_config = install_shared_context_config(home=runtime_paths.root)
    results = [
        install_cursor_mcp(
            agent_home=agent_home,
            shared_home=runtime_paths.root,
            team_home=runtime_paths.team_root,
        ),
        install_codex_mcp_config(
            agent_home=agent_home,
            shared_home=runtime_paths.root,
            team_home=runtime_paths.team_root,
        ),
        install_claude_code_mcp(
            workspace,
            shared_home=runtime_paths.root,
            team_home=runtime_paths.team_root,
        ),
        install_cursor_hooks(
            agent_home=agent_home,
            shared_home=runtime_paths.root,
        ),
        install_codex_hooks(
            agent_home=agent_home,
            shared_home=runtime_paths.root,
        ),
        cleanup_claude_code_hooks_for_default_install(agent_home=agent_home),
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
        _, backup = write_agent_json_config(path, data)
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
        _, backup = write_agent_config(path, updated)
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
        _, backup = write_agent_json_config(path, data)
    return {
        "status": "ok",
        "target": "claude-code",
        "config_path": str(path),
        "removed": removed,
        "backup_path": backup,
        "preserved_servers": sorted(servers),
    }


def uninstall_cursor_hooks(config_path: Path | None = None, agent_home: Path | None = None) -> dict[str, Any]:
    path = config_path or cursor_hooks_config_path(agent_home)
    return uninstall_flat_hook_config(path, "cursor-hooks")


def uninstall_codex_hooks(config_path: Path | None = None, agent_home: Path | None = None) -> dict[str, Any]:
    path = config_path or codex_hooks_config_path(agent_home)
    return uninstall_nested_hook_config(path, "codex-hooks")


def uninstall_claude_code_hooks(config_path: Path | None = None, agent_home: Path | None = None) -> dict[str, Any]:
    path = config_path or claude_code_hooks_config_path(agent_home)
    return uninstall_nested_hook_config(path, "claude-code-hooks")


def uninstall_antigravity_mcp(
    config_path: Path | None = None, agent_home: Path | None = None,
    *, managed_launcher: Path | None = None,
) -> dict[str, Any]:
    path = config_path or antigravity_mcp_config_path(agent_home)

    def owned(entry: Any) -> bool:
        return is_antigravity_mcp_entry(entry) and (
            managed_launcher is None or entry["args"] == [str(managed_launcher), "mcp"]
        )

    return apply_owned_json_edit(
        plan_owned_json_entry(path, "antigravity", "mcpServers", None, owned)
    )


def uninstall_antigravity_hooks(
    config_path: Path | None = None, agent_home: Path | None = None,
    *, managed_launcher: Path | None = None,
) -> dict[str, Any]:
    path = (config_path or antigravity_mcp_config_path(agent_home)).with_name("hooks.json")

    def owned(entry: Any) -> bool:
        if not is_antigravity_hook_entry(entry):
            return False
        if managed_launcher is None:
            return True
        launch = subprocess.list2cmdline([str(managed_launcher), "hook", "--agent", "antigravity"])
        return all(f" {launch} " in handlers[0]["command"] for handlers in entry.values())

    return apply_owned_json_edit(
        plan_owned_json_entry(path, "antigravity-hooks", None, None, owned)
    )


def uninstall_codemaker_mcp(
    config_path: Path | None = None, agent_home: Path | None = None,
    *, managed_launcher: Path | None = None,
) -> dict[str, Any]:
    path = config_path or codemaker_mcp_config_path(agent_home)

    def owned(entry: Any) -> bool:
        return is_codemaker_mcp_entry(entry) and (
            managed_launcher is None or entry["command"][1:] == [str(managed_launcher), "mcp"]
        )

    result, data = plan_owned_json_entry(path, "codemaker", "mcp", None, owned)
    if result["status"] != "ok" or not path.exists():
        return result
    asset_path = path.with_name(CODEMAKER_HOOK_FILENAME)
    try:
        asset_owned = False
        if not asset_path.is_symlink() and asset_path.is_file():
            source = asset_path.read_text(encoding="utf-8")
            asset_owned = CODEMAKER_HOOK_MARKER in source
            if asset_owned and managed_launcher is not None:
                first_line = source.splitlines()[0]
                launch = json.loads(first_line.removeprefix("const launchCommand = ").removesuffix(";"))
                asset_owned = isinstance(launch, list) and launch[1:] == [str(managed_launcher), "hook"]
        if not asset_owned:
            return apply_owned_json_edit((result, data))
        current = read_editable_agent_json(path) if data is None else data
        plugins = current.get("plugin", [])
        asset_uri = asset_path.resolve().as_uri()
        if isinstance(plugins, list) and asset_uri in plugins:
            kept = [plugin for plugin in plugins if plugin != asset_uri]
            if kept:
                current["plugin"] = kept
            else:
                del current["plugin"]
            data = current
        result = apply_owned_json_edit((result, data))
        if result["status"] == "ok":
            asset_path.unlink()
            result["hooks"] = {"plugin_path": str(asset_path), "removed": True}
        return result
    except (OSError, ValueError, RuntimeError) as exc:
        return {**result, "status": "hook_config_not_editable", "reason": str(exc)}


def uninstall_nested_hook_config(path: Path, target: str) -> dict[str, Any]:
    if not path.exists():
        return {"status": "ok", "target": target, "config_path": str(path), "removed": False, "backup_path": None}
    data = read_json(path, {"hooks": {}})
    if not isinstance(data, dict):
        return {"status": "ok", "target": target, "config_path": str(path), "removed": False, "backup_path": None}
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        return {"status": "ok", "target": target, "config_path": str(path), "removed": False, "backup_path": None}
    removed = False
    for event, items in list(hooks.items()):
        if not isinstance(items, list):
            continue
        kept = []
        for item in items:
            nested = item.get("hooks", []) if isinstance(item, dict) else []
            if isinstance(nested, list):
                kept_nested = [
                    value
                    for value in nested
                    if not (
                        isinstance(value, dict)
                        and is_shared_context_hook_command(value.get("command"))
                    )
                ]
                if len(kept_nested) != len(nested):
                    removed = True
                    if kept_nested:
                        preserved_group = dict(item)
                        preserved_group["hooks"] = kept_nested
                        kept.append(preserved_group)
                    continue
            kept.append(item)
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    backup = None
    if removed:
        _, backup = write_agent_json_config(path, data)
    return {"status": "ok", "target": target, "config_path": str(path), "removed": removed, "backup_path": backup}


def uninstall_flat_hook_config(path: Path, target: str) -> dict[str, Any]:
    if not path.exists():
        return {"status": "ok", "target": target, "config_path": str(path), "removed": False, "backup_path": None}
    data = read_json(path, {"hooks": {}})
    if not isinstance(data, dict):
        return {"status": "ok", "target": target, "config_path": str(path), "removed": False, "backup_path": None}
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        return {"status": "ok", "target": target, "config_path": str(path), "removed": False, "backup_path": None}
    removed = False
    for event, items in list(hooks.items()):
        if not isinstance(items, list):
            continue
        kept = [item for item in items if not (isinstance(item, dict) and is_shared_context_hook_command(item.get("command")))]
        if len(kept) != len(items):
            removed = True
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    backup = None
    if removed:
        _, backup = write_agent_json_config(path, data)
    return {"status": "ok", "target": target, "config_path": str(path), "removed": removed, "backup_path": backup}


def uninstall_agent_mcp_for_workspaces(
    workspace_paths: list[Path],
    agent_home: Path | None = None,
) -> dict[str, Any]:
    workspaces = [workspace.expanduser().resolve() for workspace in workspace_paths]
    results = [
        uninstall_cursor_mcp(agent_home=agent_home),
        uninstall_codex_mcp_config(agent_home=agent_home),
        *(uninstall_claude_code_mcp(workspace) for workspace in workspaces),
        uninstall_cursor_hooks(agent_home=agent_home),
        uninstall_codex_hooks(agent_home=agent_home),
        uninstall_claude_code_hooks(agent_home=agent_home),
        uninstall_antigravity_mcp(agent_home=agent_home),
        uninstall_antigravity_hooks(agent_home=agent_home),
        uninstall_codemaker_mcp(agent_home=agent_home),
    ]
    return {
        "status": "ok" if all(item["status"] == "ok" for item in results) else "mcp_cleanup_incomplete",
        "target": "all",
        "workspace_paths": [str(workspace) for workspace in workspaces],
        "results": results,
    }


def uninstall_all_agent_mcp(workspace_path: Path | None = None, agent_home: Path | None = None) -> dict[str, Any]:
    workspace = workspace_path or Path.cwd()
    return uninstall_agent_mcp_for_workspaces([workspace], agent_home=agent_home)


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
