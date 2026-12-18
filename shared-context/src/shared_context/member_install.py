from __future__ import annotations

import argparse
from contextlib import closing
import json
import hashlib
import os
from pathlib import Path
import sqlite3
import re
import sys
from urllib.parse import urlsplit
from typing import Any

from .contracts.paths import ContextPaths
from .runtime_launch import distribution_root


def database_signatures(root: Path) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix not in {".db", ".sqlite", ".sqlite3"}:
            continue
        if path.is_relative_to(root / "team-broker"):
            continue
        result[path.relative_to(root).as_posix()] = database_signature(path)
    return result


def database_signature(path: Path) -> dict[str, Any]:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as database:
        tables = sorted(
            str(row[0]) for row in database.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        )
        columns = {
            table: [list(row[1:]) for row in database.execute(
                'PRAGMA table_info("' + table.replace('"', '""') + '")'
            )]
            for table in tables
        }
        versions = {}
        for table in ("schema_meta", "runtime_meta", "registry_meta"):
            if table not in columns:
                continue
            names = {column[0] for column in columns[table]}
            if {"key", "value"} <= names:
                versions[table] = database.execute(
                    f"SELECT value FROM {table} WHERE key='schema_version'"
                ).fetchall()
            elif "schema_version" in names:
                versions[table] = database.execute(f"SELECT schema_version FROM {table}").fetchall()
            elif "version" in names:
                versions[table] = database.execute(f"SELECT version FROM {table}").fetchall()
        return json.loads(json.dumps({"columns": columns, "versions": versions}))


def check_state(root: Path, expected: dict[str, Any]) -> list[str]:
    incompatible = []
    for relative, signature in expected.items():
        path = root / relative
        if not path.is_file():
            continue
        try:
            if database_signature(path) != signature:
                incompatible.append(relative)
        except sqlite3.Error:
            incompatible.append(relative)
    return incompatible


def apply_member_connection_defaults(
    paths: ContextPaths, release_root: Path, release: dict,
) -> tuple[dict, dict]:
    from .contracts.config import ensure_local_config, load_project_config
    from .contracts.storage import JsonStore

    config = ensure_local_config(paths, project_root=release_root)
    managed = release.get("managed_connection", {})
    if not managed:
        return config, {"status": "unchanged"}
    defaults = load_project_config(release_root)["central"]
    target_url = str(defaults["url"]).strip().rstrip("/")
    retired = managed.get("retired_urls", [])
    retired_digests = managed.get("retired_token_digests", [])
    if (
        managed.get("schema") != "shared_context_managed_connection.v1"
        or str(managed.get("central_url", "")).rstrip("/") != target_url
        or not isinstance(retired, list) or len(retired) > 32
        or any(not isinstance(value, str) or not value.strip() for value in retired)
        or not isinstance(retired_digests, list) or len(retired_digests) > 32
        or any(
            not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None
            for value in retired_digests
        )
    ):
        raise ValueError("member_managed_connection_invalid")
    parsed = urlsplit(target_url)
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname
        or parsed.username or parsed.password or parsed.query or parsed.fragment
    ):
        raise ValueError("member_managed_central_url_invalid")
    marker = paths.runtime / "member-connection.json"
    store = JsonStore(paths)
    with store.lock():
        config = store.read_json(paths.config, config)
        previous = store.read_json(marker, {})
        central = config["central"]
        current_url = str(central["url"]).strip().rstrip("/")
        current_digest = hashlib.sha256(str(central["token"]).encode("utf-8")).hexdigest()
        prior_managed = (
            previous.get("schema") == "shared_context_member_connection_state.v1"
            and current_url == previous.get("distribution_url")
            and current_digest == previous.get("distribution_token_digest")
        )
        legacy_default = (
            current_url in {target_url, *(value.strip().rstrip("/") for value in retired)}
            and (
                central["token"] == defaults["token"]
                or current_digest in retired_digests
            )
        )
        local_host = (urlsplit(current_url).hostname or "").casefold()
        loopback = local_host in {"localhost", "127.0.0.1", "::1"} or local_host.startswith("127.")
        changed = False
        if (
            defaults["enabled"] and central["enabled"] and not loopback
            and (prior_managed or legacy_default)
        ):
            changed = (
                current_url != target_url or central["token"] != defaults["token"]
            )
            central["url"] = target_url
            central["token"] = defaults["token"]
            if changed:
                store.write_json(paths.config, config)
        store.write_json(marker, {
            "schema": "shared_context_member_connection_state.v1",
            "distribution_url": target_url,
            "distribution_token_digest": hashlib.sha256(
                str(defaults["token"]).encode("utf-8")
            ).hexdigest(),
        })
    return config, {
        "status": "migrated" if changed else "preserved",
        "central_url": config["central"]["url"],
    }


def prepare(
    *,
    home: Path,
    team_home: Path,
    codex_home: Path,
    launcher_python: Path,
    launcher: Path,
    release_root: Path,
    check_only: bool = False,
    agent_home: Path | None = None,
) -> dict[str, Any]:
    from .contracts.storage import process_file_lock
    from .installer import install_antigravity_mcp, install_codemaker_mcp, install_codex_hooks, install_codex_mcp_config
    from .service_manager import service_status, start_service, stop_service

    release = json.loads((release_root / "client-release.json").read_text(encoding="utf-8"))
    hooks_path = codex_home / "hooks.json"
    if hooks_path.is_file():
        hook_config = json.loads(hooks_path.read_text(encoding="utf-8-sig"))
        if not isinstance(hook_config, dict) or not isinstance(hook_config.get("hooks", {}), dict):
            raise ValueError("codex_hooks_configuration_invalid")
    incompatible = check_state(home, release["database_signatures"])
    if incompatible:
        return {
            "status": "update_blocked", "reason": "local_schema_incompatible",
            "incompatible_databases": incompatible, "state_preserved": True,
        }
    if check_only:
        return {"status": "ok", "state_preserved": True}
    paths = ContextPaths(home, team_home)
    with process_file_lock(paths.root / "member-install.lock", timeout=5):
        current = service_status("sidecar", home, team_home)
        record = current.get("record", {})
        command = record.get("command", [])
        running_executable = Path(command[0]).resolve() if command else None
        target_executable = Path(sys.executable).resolve()
        if current["status"] == "restart_required" or (
            current["status"] == "running" and running_executable != target_executable
        ):
            stopped = stop_service("sidecar", home, team_home)
            if stopped["status"] != "stopped":
                return {"status": "update_blocked", "reason": "sidecar_stop_not_verified", "service": stopped}
        config, connection = apply_member_connection_defaults(paths, release_root, release)
        if (
            connection["status"] == "migrated"
            and current["status"] == "running"
            and running_executable == target_executable
        ):
            stopped = stop_service("sidecar", home, team_home)
            if stopped["status"] != "stopped":
                return {"status": "update_blocked", "reason": "sidecar_stop_not_verified", "service": stopped}
        os.environ["SHARED_CONTEXT_MANAGED_PYTHON"] = str(launcher_python)
        os.environ["SHARED_CONTEXT_MANAGED_LAUNCHER"] = str(launcher)
        os.environ["SHARED_CONTEXT_MANAGED_ENV_FILE"] = str(home / "member.env")
        os.environ["SHARED_CONTEXT_ENV_FILE"] = str(home / "member.env")
        os.environ["SHARED_CONTEXT_MCP_SURFACE"] = "consumer"
        service = start_service(
            "sidecar", home=home, team_home=team_home,
            host=config["owner_endpoint"]["host"],
        )
        if service["status"] not in {"started", "running", "already_running"}:
            return {"status": "update_blocked", "reason": "sidecar_not_ready", "service": service}
        registrations = [
            install_codex_mcp_config(
                config_path=codex_home / "config.toml", shared_home=home, team_home=team_home,
            ),
            install_codex_hooks(
                config_path=codex_home / "hooks.json", shared_home=home,
            ),
        ]
        agent_registrations = []
        if agent_home is not None:
            if any((agent_home / ".gemini" / name).is_dir() for name in (
                "antigravity", "antigravity-cli", "antigravity-ide",
            )):
                agent_registrations.append(install_antigravity_mcp(
                    agent_home=agent_home, shared_home=home, team_home=team_home,
                ))
            if (agent_home / ".codemaker" / "bin" / "codemaker.exe").is_file():
                agent_registrations.append(install_codemaker_mcp(
                    agent_home=agent_home, shared_home=home, team_home=team_home,
                ))
        return {
            "status": "ok",
            "service": service, "registrations": registrations,
            "agent_registrations": agent_registrations,
            "home": str(home), "team_home": str(team_home),
            "workspace_enabled_by_install": False,
            "identity_created_by_install": False,
            "connection": connection,
        }


def unregister_agents(agent_home: Path, launcher: Path, targets: list[str]) -> dict[str, Any]:
    from .installer import uninstall_antigravity_hooks, uninstall_antigravity_mcp, uninstall_codemaker_mcp

    registrations = []
    options = {"agent_home": agent_home, "managed_launcher": launcher}
    if "antigravity" in targets:
        registrations.extend((
            uninstall_antigravity_mcp(**options), uninstall_antigravity_hooks(**options),
        ))
    if "codemaker" in targets:
        registrations.append(uninstall_codemaker_mcp(**options))
    return {
        "status": "ok" if all(item["status"] == "ok" for item in registrations) else "agent_cleanup_incomplete",
        "registrations": registrations,
        "removed": any(item["removed"] or item.get("hooks", {}).get("removed") for item in registrations),
    }


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    for name in ("home", "team-home", "codex-home", "launcher-python", "launcher"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--release-root", type=Path, default=distribution_root())
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--agent-home", type=Path)
    parser.add_argument("--remove-agent-target", action="append", choices=["antigravity", "codemaker"])
    args = parser.parse_args(arguments)
    try:
        targets = vars(args).pop("remove_agent_target")
        if targets:
            if args.agent_home is None or args.check_only:
                raise ValueError("agent_cleanup_requires_agent_home")
            result = unregister_agents(args.agent_home, args.launcher, targets)
        else:
            result = prepare(**vars(args))
    except Exception as error:
        result = {"status": "update_blocked", "reason": type(error).__name__, "detail": str(error)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "ok" else 1
