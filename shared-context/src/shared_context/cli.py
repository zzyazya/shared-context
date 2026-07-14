from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from .contracts.config import ensure_local_config, load_local_config, public_config
from .contracts.paths import ContextPaths
from .installer import (
    install_all_agent_mcp,
    install_claude_code_mcp,
    install_claude_code_hooks,
    install_codex_hooks,
    install_codex_mcp_config,
    install_codex_mcp_snippet,
    install_cursor_hooks,
    install_cursor_mcp,
    install_shared_context_config,
    uninstall_all_agent_mcp,
)
from .plugin.prompt import prompt_user_id
from .plugin.sidecar import LocalSidecar
from .service_manager import all_status, service_status, start_all, start_service, stop_all, stop_service
from .contracts.utils import to_plain


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    safety_error = reset_preflight_safety_error(args)
    if safety_error:
        print(json.dumps(to_plain(safety_error), ensure_ascii=False, indent=2))
        return 1
    sidecar = LocalSidecar(Path(args.home) if args.home else None, Path(args.team_home) if args.team_home else None)
    try:
        result = dispatch(args, sidecar)
    except RuntimeError as exc:
        result = {"status": str(exc)}
    print(json.dumps(to_plain(result), ensure_ascii=False, indent=2))
    return 0 if is_success_status(str(result.get("status", "ok"))) else 1


def is_success_status(status: str) -> bool:
    return status in {
        "ok",
        "ready",
        "warning",
        "running",
        "stopped",
        "started",
        "start_requested",
        "already_running",
        "readable_now",
    }


def reset_preflight_safety_error(args: argparse.Namespace) -> dict[str, Any] | None:
    if getattr(args, "command", "") != "dev" or getattr(args, "dev_command", "") != "reset":
        return None
    paths = ContextPaths(Path(args.home) if args.home else None, Path(args.team_home) if args.team_home else None)
    targets = [paths.root]
    if getattr(args, "all", False):
        if not getattr(args, "allow_central_reset", False):
            return {
                "status": "safety_error",
                "reason": "central_reset_requires_explicit_allow",
                "target": str(paths.team_root),
                "hint": "Use the Windows reset_all script on the central server machine, or pass --allow-central-reset only for an intentional central reset.",
            }
        targets.append(paths.team_root)
    for target in targets:
        reason = unsafe_reset_target_reason(target)
        if reason:
            return {
                "status": "safety_error",
                "reason": reason,
                "target": str(target),
                "hint": "Reset only a dedicated shared-context state directory, such as ~/.shared-context or a test temp directory.",
            }
    return None


def unsafe_reset_target_reason(target: Path) -> str:
    resolved = target.expanduser().resolve()
    user_home = Path.home().expanduser().resolve()
    cwd = Path.cwd().resolve()
    if resolved == user_home:
        return "refuse_to_remove_user_home"
    if user_home.is_relative_to(resolved):
        return "refuse_to_remove_parent_of_user_home"
    if resolved == cwd or cwd.is_relative_to(resolved):
        return "refuse_to_remove_current_project_or_parent"
    if str(resolved) == resolved.anchor:
        return "refuse_to_remove_drive_root"
    protected_home_children = {
        ".codex",
        ".cursor",
        ".ssh",
        "AppData",
        "Desktop",
        "Documents",
        "Downloads",
        "Music",
        "Pictures",
        "Videos",
    }
    if resolved.parent == user_home and resolved.name in protected_home_children:
        return "refuse_to_remove_protected_user_directory"
    return ""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ctx", description="shared-context local CLI")
    parser.add_argument("--home", default="", help="Override SHARED_CONTEXT_HOME")
    parser.add_argument("--team-home", default="", help="Override SHARED_CONTEXT_TEAM_HOME")
    sub = parser.add_subparsers(dest="command", required=True)

    register = sub.add_parser("register")
    register.add_argument("user_id")
    register.add_argument("--display-name", default="")
    register.add_argument("--team-id", default="default-team")

    ready = sub.add_parser("ready")
    ready.add_argument("--workspace-path", default=".")
    ready.add_argument("--user-id-hint", default="")

    setup = sub.add_parser("setup")
    setup.add_argument("--workspace-path", default=".")
    setup.add_argument("--user-id", default="")
    setup.add_argument("--display-name", default="")
    setup.add_argument("--team-id", default="default-team")
    setup.add_argument("--workspace-id", default="")
    setup.add_argument("--opened-by-agent", default="cli")
    setup.add_argument("--confirmed-by-user", action="store_true")
    setup.add_argument("--prompt-user-id", action="store_true")
    setup.add_argument("--no-index", action="store_true")
    setup.add_argument("--force", action="store_true")

    enable = sub.add_parser("enable")
    enable.add_argument("--workspace-path", default=".")
    enable.add_argument("--user-id", default="")
    enable.add_argument("--confirmed-by-user", action="store_true")
    enable.add_argument("--prompt-user-id", action="store_true")

    index = sub.add_parser("index")
    index.add_argument("--workspace-path", default=".")

    trigger = sub.add_parser("trigger")
    trigger_sub = trigger.add_subparsers(dest="trigger_command", required=True)
    trigger_run = trigger_sub.add_parser("run")
    trigger_run.add_argument("--event", default="explicit_refresh", choices=["explicit_refresh", "service_reconcile"])
    trigger_run.add_argument("--workspace-path", default=".")
    trigger_run.add_argument("--all-workspaces", action="store_true")
    trigger_run.add_argument("--min-interval-seconds", type=int, default=-1)
    trigger_run.add_argument("--force", action="store_true")

    artifact = sub.add_parser("artifact")
    artifact.add_argument("path")
    artifact.add_argument("--workspace-path", default=".")
    artifact.add_argument("--title", default="")

    personal = sub.add_parser("discover-personal")
    personal.add_argument("roots", nargs="*")

    route = sub.add_parser("shared-context")
    route.add_argument("text", nargs="*", default=[])
    route.add_argument("--workspace-path", default=".")
    route.add_argument("--user-id-hint", default="")
    route.add_argument("--limit", type=int, default=10)

    recommend = sub.add_parser("recommend")
    recommend.add_argument("--query", default="")
    recommend.add_argument("--scope", default="all")
    recommend.add_argument("--workspace-path", default=".")
    recommend.add_argument("--limit", type=int, default=10)

    inspect = sub.add_parser("inspect")
    inspect.add_argument("resource_id")
    inspect.add_argument("--workspace-path", default=".")

    check = sub.add_parser("check-access")
    check.add_argument("resource_id")
    check.add_argument("--workspace-path", default=".")

    read = sub.add_parser("read-resource")
    read.add_argument("resource_id")
    read.add_argument("--operation", default="summary", choices=["summary", "search", "line_range", "full_text", "grep", "lines", "full"])
    read.add_argument("--query", default="")
    read.add_argument("--start-line", type=int, default=1)
    read.add_argument("--line-count", type=int, default=80)
    read.add_argument("--max-results", type=int, default=20)
    read.add_argument("--workspace-path", default=".")

    pack = sub.add_parser("pack")
    pack.add_argument("resource_ids", nargs="+")
    pack.add_argument("--task", default="当前任务")
    pack.add_argument("--load-mode", default="full_text")
    pack.add_argument("--scope", default="workspace")
    pack.add_argument("--workspace-path", default=".")
    pack.add_argument("--max-tokens", type=int, default=6000)

    request = sub.add_parser("request-access")
    request.add_argument("resource_id")
    request.add_argument("--reason", default="")
    request.add_argument("--requested-by", default="")

    publish = sub.add_parser("publish")
    publish.add_argument("resource_id")
    publish.add_argument("--visibility", default="team")
    publish.add_argument("--read", action="append", default=[])

    project = sub.add_parser("project")
    project_sub = project.add_subparsers(dest="project_command", required=True)
    promote = project_sub.add_parser("promote")
    promote.add_argument("--workspace-path", default=".")
    promote.add_argument("--project-id", default="")
    promote.add_argument("--display-name", default="")
    promote.add_argument("--confirmed-by-user", action="store_true")
    maintainers = project_sub.add_parser("maintainers")
    maintainers.add_argument("--project-id", required=True)
    maintainers.add_argument("--set", action="append", default=[], dest="maintainer_user_ids")
    maintainers.add_argument("--display-name", default="")
    maintainers.add_argument("--create-if-missing", action="store_true")

    maintenance = sub.add_parser("maintenance")
    maintenance_sub = maintenance.add_subparsers(dest="maintenance_command", required=True)
    maintenance_run = maintenance_sub.add_parser("run")
    maintenance_run.add_argument("--limit", type=int, default=20)

    revoke = sub.add_parser("revoke")
    revoke.add_argument("resource_id")

    doctor = sub.add_parser("doctor")
    doctor.add_argument("--workspace-path", default=".")
    doctor.add_argument("--check-llm", action="store_true", help="Call Central Steward LLM once to verify endpoint connectivity")
    sub.add_parser("health")

    config = sub.add_parser("config")
    config_sub = config.add_subparsers(dest="config_command", required=True)
    config_init = config_sub.add_parser("init")
    config_init.add_argument("--project-root", default="")
    config_init.add_argument("--overwrite", action="store_true")
    config_sub.add_parser("show")

    serve = sub.add_parser("serve")
    serve.add_argument("mode", choices=["sidecar", "broker"])
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--token", default="")

    service = sub.add_parser("service")
    service_sub = service.add_subparsers(dest="service_command", required=True)
    service_start = service_sub.add_parser("start")
    service_start.add_argument("mode", choices=["all", "central", "broker", "sidecar"])
    service_start.add_argument("--host", default="127.0.0.1")
    service_start.add_argument("--broker-port", type=int, default=8766)
    service_start.add_argument("--sidecar-port", type=int, default=8765, help="Preferred sidecar port; auto-falls back if occupied")
    service_start.add_argument("--port", type=int, default=0, help="Preferred port for single-mode start")
    service_start.add_argument("--token", default="")
    service_start.add_argument("--no-auto-port", action="store_true", help="Do not auto-select a free sidecar port when preferred is busy")
    service_stop = service_sub.add_parser("stop")
    service_stop.add_argument("mode", choices=["all", "central", "broker", "sidecar"])
    service_status_parser = service_sub.add_parser("status")
    service_status_parser.add_argument("mode", nargs="?", default="all", choices=["all", "central", "broker", "sidecar"])

    mcp = sub.add_parser("mcp")
    mcp_sub = mcp.add_subparsers(dest="mcp_command", required=True)
    mcp_install = mcp_sub.add_parser("install")
    mcp_install.add_argument("--target", choices=["cursor", "codex", "codex-snippet", "claude-code", "all"], default="all")
    mcp_install.add_argument("--path", default="")
    mcp_install.add_argument("--workspace-path", default=".")
    mcp_uninstall = mcp_sub.add_parser("uninstall")
    mcp_uninstall.add_argument("--workspace-path", default=".")
    mcp_sub.add_parser("status")

    dev = sub.add_parser("dev")
    dev_sub = dev.add_subparsers(dest="dev_command", required=True)
    reset = dev_sub.add_parser("reset")
    reset.add_argument("--yes", action="store_true")
    reset.add_argument("--all", action="store_true", help="Also remove central/team broker state")
    reset.add_argument("--allow-central-reset", action="store_true", help="Required with --all to explicitly permit deleting central/team broker state")
    reset.add_argument("--remove-mcp", action="store_true", help="Remove shared-context MCP entries from supported agent configs")
    reset.add_argument("--workspace-path", default=".", help="Workspace whose .mcp.json should be cleaned when --remove-mcp is used")
    return parser


def dispatch(args: argparse.Namespace, sidecar: LocalSidecar) -> dict[str, Any]:
    command = args.command
    if command == "register":
        return {"status": "ok", "identity": sidecar.state.register_identity(args.user_id, args.display_name, args.team_id)}
    if command == "ready":
        return sidecar.ensure_workspace_ready(args.workspace_path, args.user_id_hint)
    if command in {"setup", "enable"}:
        user_id = args.user_id
        if not user_id and getattr(args, "prompt_user_id", False):
            user_id = prompt_user_id()
        return sidecar.setup_workspace(
            workspace_path=args.workspace_path,
            user_id=user_id,
            display_name=getattr(args, "display_name", ""),
            team_id=getattr(args, "team_id", "default-team"),
            workspace_id=getattr(args, "workspace_id", ""),
            opened_by_agent=getattr(args, "opened_by_agent", "cli"),
            confirmed_by_user=args.confirmed_by_user,
            index_project_context=not getattr(args, "no_index", False),
            force=getattr(args, "force", False),
        )
    if command == "index":
        return sidecar.emit_context_event(args.workspace_path, event_name="index_workspace", source="cli")
    if command == "trigger":
        if args.trigger_command == "run":
            min_interval = args.min_interval_seconds if args.min_interval_seconds >= 0 else None
            return sidecar.run_context_triggers(
                workspace_path=args.workspace_path,
                trigger_name=args.event,
                min_interval_seconds=min_interval,
                force=args.force,
                all_workspaces=args.all_workspaces,
            )
    if command == "artifact":
        return sidecar.index_artifact(args.path, args.workspace_path, args.title)
    if command == "discover-personal":
        return sidecar.discover_personal_assets(args.roots)
    if command == "shared-context":
        return sidecar.route_shared_context_command("@shared-context " + " ".join(args.text), args.workspace_path, args.user_id_hint, args.limit)
    if command == "recommend":
        return sidecar.recommend_context_resources(args.query, args.scope, args.workspace_path, args.limit)
    if command == "inspect":
        return sidecar.inspect_context_resource(args.resource_id, args.workspace_path)
    if command == "check-access":
        return sidecar.check_context_access(args.resource_id, args.workspace_path)
    if command == "read-resource":
        return sidecar.read_context_resource(
            args.resource_id,
            operation=args.operation,
            query=args.query,
            start_line=args.start_line,
            line_count=args.line_count,
            max_results=args.max_results,
            workspace_path=args.workspace_path,
        )
    if command == "pack":
        return sidecar.get_context_pack(args.resource_ids, args.task, args.load_mode, args.scope, args.workspace_path, max_tokens=args.max_tokens)
    if command == "request-access":
        return sidecar.request_context_access(args.resource_id, args.reason, args.requested_by)
    if command == "publish":
        return sidecar.submit_context_resource(args.resource_id, args.visibility, args.read or None, confirmed_by_user=True)
    if command == "project":
        if args.project_command == "promote":
            return sidecar.create_public_project_view(args.workspace_path, args.project_id, args.display_name, args.confirmed_by_user)
        if args.project_command == "maintainers":
            return sidecar.set_project_maintainers(
                args.project_id,
                args.maintainer_user_ids,
                args.display_name,
                args.create_if_missing,
            )
    if command == "maintenance":
        if args.maintenance_command == "run":
            return sidecar.run_central_maintenance(limit=args.limit)
    if command == "revoke":
        return sidecar.revoke_context_resource(args.resource_id)
    if command == "doctor":
        return sidecar.doctor_context(args.workspace_path, check_llm=args.check_llm)
    if command == "health":
        return sidecar.health()
    if command == "config":
        if args.config_command == "init":
            project_root = Path(args.project_root) if args.project_root else None
            config = ensure_local_config(sidecar.paths, project_root=project_root, overwrite=args.overwrite)
            return {"status": "ok", "config_path": str(sidecar.paths.config), "config": public_config(config)}
        if args.config_command == "show":
            return {"status": "ok", "config_path": str(sidecar.paths.config), "config": public_config(load_local_config(sidecar.paths))}
    if command == "serve":
        from .central.http_server import make_broker_server
        from .plugin.http_server import make_sidecar_server

        if args.mode == "sidecar":
            server = make_sidecar_server(args.host, args.port, Path(args.home) if args.home else None, Path(args.team_home) if args.team_home else None, args.token)
        else:
            server = make_broker_server(args.host, args.port, Path(args.team_home) if args.team_home else None, args.token)
        print(json.dumps({"status": "serving", "mode": args.mode, "host": args.host, "port": args.port}, ensure_ascii=False), flush=True)
        server.serve_forever()
        return {"status": "stopped"}
    if command == "service":
        home = Path(args.home) if args.home else None
        team_home = Path(args.team_home) if args.team_home else None
        if args.service_command == "start":
            auto_port = not bool(getattr(args, "no_auto_port", False))
            if args.mode == "all":
                return start_all(
                    host=args.host,
                    broker_port=args.broker_port,
                    sidecar_port=args.sidecar_port,
                    token=args.token,
                    home=home,
                    team_home=team_home,
                    auto_sidecar_port=auto_port,
                )
            port = args.port or (args.sidecar_port if args.mode == "sidecar" else args.broker_port)
            return start_service(
                args.mode,
                host=args.host,
                port=port,
                token=args.token,
                home=home,
                team_home=team_home,
                auto_port=auto_port if args.mode == "sidecar" else False,
            )
        if args.service_command == "stop":
            if args.mode == "all":
                return stop_all(home=home, team_home=team_home)
            return stop_service(args.mode, home=home, team_home=team_home)
        if args.service_command == "status":
            if args.mode == "all":
                return all_status(home=home, team_home=team_home)
            return service_status(args.mode, home=home, team_home=team_home)
    if command == "mcp":
        if args.mcp_command == "install":
            config_result = install_shared_context_config(Path(args.home) if args.home else None)
            if args.target == "cursor":
                result = install_cursor_mcp(Path(args.path) if args.path else None)
                result["hooks"] = install_cursor_hooks()
                result["config"] = config_result
                return result
            if args.target == "codex":
                result = install_codex_mcp_config(Path(args.path) if args.path else None)
                result["hooks"] = install_codex_hooks()
                result["config"] = config_result
                return result
            if args.target == "codex-snippet":
                result = install_codex_mcp_snippet(Path(args.path or "shared-context-codex-mcp.toml"))
                result["config"] = config_result
                return result
            if args.target == "claude-code":
                result = install_claude_code_mcp(Path(args.workspace_path))
                result["hooks"] = install_claude_code_hooks()
                result["config"] = config_result
                return result
            if args.target == "all":
                return install_all_agent_mcp(Path(args.workspace_path))
        if args.mcp_command == "uninstall":
            return uninstall_all_agent_mcp(Path(args.workspace_path))
        return {"status": "ok", "server": "shared-context", "command": "shared-context-mcp"}
    if command == "dev" and args.dev_command == "reset":
        if not args.yes:
            return {"status": "confirmation_required", "reason": "pass --yes to reset shared-context local state"}
        return reset_dev_state(sidecar, remove_central=args.all, remove_mcp=args.remove_mcp, workspace_path=Path(args.workspace_path))
    return {"status": "unknown_command", "command": command}


def reset_dev_state(sidecar: LocalSidecar, remove_central: bool, remove_mcp: bool, workspace_path: Path) -> dict[str, Any]:
    for target in [sidecar.paths.root, sidecar.paths.team_root] if remove_central else [sidecar.paths.root]:
        reason = unsafe_reset_target_reason(target)
        if reason:
            return {"status": "safety_error", "reason": reason, "target": str(target)}
    if remove_central:
        stop_result = stop_all(home=sidecar.paths.root, team_home=sidecar.paths.team_root)
    else:
        stop_result = {
            "status": "ok",
            "services": [stop_service("sidecar", home=sidecar.paths.root, team_home=sidecar.paths.team_root)],
        }
    removed_paths: list[str] = []
    seen: set[Path] = set()
    targets = [sidecar.paths.root]
    if remove_central:
        targets.append(sidecar.paths.team_root)
    for target in targets:
        resolved = target.expanduser().resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.exists():
            shutil.rmtree(resolved)
            removed_paths.append(str(resolved))
    result: dict[str, Any] = {
        "status": "ok",
        "stopped_services": stop_result,
        "removed_paths": removed_paths,
        "removed_central": remove_central,
    }
    if remove_mcp:
        result["mcp"] = uninstall_all_agent_mcp(workspace_path)
    return result


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
