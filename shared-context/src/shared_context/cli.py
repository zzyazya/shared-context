from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from .contracts.config import (
    ensure_local_config,
    load_local_config,
    public_config,
    update_local_llm_budget_config,
)
from .contracts.paths import ContextPaths
from .installer import (
    install_all_agent_mcp,
    install_antigravity_mcp,
    install_claude_code_mcp,
    install_claude_code_hooks,
    install_codex_hooks,
    install_codex_mcp_config,
    install_codex_mcp_snippet,
    install_codemaker_mcp,
    install_cursor_hooks,
    install_cursor_mcp,
    install_shared_context_config,
    uninstall_agent_mcp_for_workspaces,
    uninstall_all_agent_mcp,
    uninstall_antigravity_hooks,
    uninstall_antigravity_mcp,
    uninstall_codemaker_mcp,
)
from .plugin.prompt import prompt_user_id
from .service_manager import all_status, service_status, start_all, start_service, stop_all, stop_service
from .contracts.utils import to_plain


# Infrastructure-only commands must remain importable before optional/runtime
# dependencies are installed.  Business commands resolve the heavy Sidecar
# graph only when they actually need it.  Tests may replace this factory.
LocalSidecar: Any = None


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    safety_error = reset_preflight_safety_error(args)
    if safety_error:
        print(json.dumps(to_plain(safety_error), ensure_ascii=False, indent=2))
        return 1
    if is_dev_reset_command(args):
        result = run_dev_reset(args)
        print(json.dumps(to_plain(result), ensure_ascii=False, indent=2))
        return 0 if is_success_status(str(result.get("status", "ok"))) else 1
    if is_dev_check_central_schema_command(args):
        result = run_dev_check_central_schema(args)
        print(json.dumps(to_plain(result), ensure_ascii=False, indent=2))
        return 0 if is_success_status(str(result.get("status", "ok"))) else 1
    if is_dev_clean_cutover_command(args):
        result = run_dev_clean_cutover(args)
        print(json.dumps(to_plain(result), ensure_ascii=False, indent=2))
        return 0 if is_success_status(str(result.get("status", "ok"))) else 1
    try:
        if is_sidecar_independent_command(args):
            sidecar = None
        else:
            sidecar_factory = LocalSidecar
            if sidecar_factory is None:
                from .plugin.sidecar import LocalSidecar as sidecar_factory
            sidecar = sidecar_factory(
                Path(args.home) if args.home else None,
                Path(args.team_home) if args.team_home else None,
            )
        result = dispatch(args, sidecar)
    except (RuntimeError, ValueError) as exc:
        result = cli_runtime_error_result(exc)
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


def cli_runtime_error_result(error: Exception) -> dict[str, Any]:
    reason = str(error)
    if "schema_mismatch" in reason or "schema_reset_required" in reason:
        central_progress_reset = (
            reason == "public_project_work_control_schema_reset_required"
        )
        return {
            "status": "reset_required",
            "reason": reason,
            "action": (
                "preserve_central_and_request_operator_review"
                if central_progress_reset
                else "ctx dev reset --yes"
            ),
            "preserves": [
                "identity",
                "device",
                "enabled_workspaces",
                "local_policies",
                "runtime_config",
                "credentials",
                "business_workspace_files",
            ],
            "next_step": (
                "Automatic install/update preserves central data and will "
                "stop on this mismatch. Back up and review the central state, "
                "then choose an explicit migration or intentional reset."
                if central_progress_reset
                else (
                    "Reset disposable derived local state, restart the "
                    "Sidecar, then enable the workspace once to rebuild "
                    "Route data."
                )
            ),
        }
    return {"status": reason}


def is_dev_reset_command(args: argparse.Namespace) -> bool:
    return (
        getattr(args, "command", "") == "dev"
        and getattr(args, "dev_command", "") == "reset"
    )


def is_dev_clean_cutover_command(args: argparse.Namespace) -> bool:
    return (
        getattr(args, "command", "") == "dev"
        and getattr(args, "dev_command", "") == "clean-cutover"
    )


def is_dev_check_central_schema_command(args: argparse.Namespace) -> bool:
    return (
        getattr(args, "command", "") == "dev"
        and getattr(args, "dev_command", "") == "check-central-schema"
    )


def is_sidecar_independent_command(args: argparse.Namespace) -> bool:
    """Commands that must remain usable even when Route state needs reset."""

    return getattr(args, "command", "") in {
        "config",
        "mcp",
        "notify-popup",
        "serve",
        "service",
    }


def run_dev_reset(args: argparse.Namespace) -> dict[str, Any]:
    if not args.yes:
        return {
            "status": "confirmation_required",
            "reason": "pass --yes to reset shared-context local state",
        }
    paths = ContextPaths(
        Path(args.home) if args.home else None,
        Path(args.team_home) if args.team_home else None,
    )
    return reset_dev_state(
        paths,
        remove_central=args.all,
        remove_mcp=args.remove_mcp,
        clear_workspaces=(args.clear_workspaces or args.all),
        workspace_path=Path(args.workspace_path),
    )


def run_dev_clean_cutover(args: argparse.Namespace) -> dict[str, Any]:
    """Ensure local derived planes are cleanly initialized for v4 MD-first."""

    if not args.yes:
        return {
            "status": "confirmation_required",
            "reason": "pass --yes to perform the schema clean cutover",
        }
    preserved = [
        "identity",
        "device",
        "enabled_workspaces",
        "local_policies",
        "runtime_config",
        "credentials",
        "business_workspace_files",
    ]
    return {
        "status": "ok",
        "clean_cutover_performed": False,
        "preserved": preserved,
    }


def run_dev_check_central_schema(args: argparse.Namespace) -> dict[str, Any]:
    """Inspect central v4 MD-first planes without mutating central or local state."""

    paths = ContextPaths(
        Path(args.home) if args.home else None,
        Path(args.team_home) if args.team_home else None,
    )
    from .central.control_plane import CentralGovernanceControlPlane

    preserved = [
        "central_data",
        "local_derived_state",
        "identity",
        "device",
        "enabled_workspaces",
        "local_policies",
        "runtime_config",
        "credentials",
        "business_workspace_files",
    ]
    if not paths.team_root.exists():
        return {
            "status": "ok",
            "checked_central": True,
            "central_data_preserved": True,
            "planes": {},
            "preserved": preserved,
        }
    planes = CentralGovernanceControlPlane(paths).plane_manager.status()
    return {
        "status": "ok",
        "checked_central": True,
        "central_data_preserved": True,
        "planes": planes.get("planes", {}),
        "preserved": preserved,
    }


def reset_preflight_safety_error(args: argparse.Namespace) -> dict[str, Any] | None:
    if getattr(args, "command", "") != "dev" or getattr(
        args, "dev_command", ""
    ) not in {"reset", "clean-cutover"}:
        return None
    paths = ContextPaths(Path(args.home) if args.home else None, Path(args.team_home) if args.team_home else None)
    targets = [paths.root]
    include_central_reset = bool(getattr(args, "all", False))
    if include_central_reset:
        if not getattr(args, "allow_central_reset", False):
            return {
                "status": "safety_error",
                "reason": "central_reset_requires_explicit_allow",
                "target": str(paths.team_root),
                "hint": "Use the Windows reset_all script on the central server machine, or pass --allow-central-reset only for an intentional central reset.",
            }
        targets.append(paths.team_root)
        local_root = paths.root.expanduser().resolve()
        central_root = paths.team_root.expanduser().resolve()
        if central_root == local_root or local_root.is_relative_to(central_root):
            return {
                "status": "safety_error",
                "reason": "central_reset_must_not_contain_local_state_root",
                "target": str(central_root),
                "hint": "Configure the disposable central state as a separate directory or a child of the local shared-context root.",
            }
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


def exact_selector_argument(value: str) -> dict[str, Any]:
    raw = str(value)
    if raw.startswith("@"):
        selector_path = Path(raw[1:]).expanduser()
        try:
            raw = selector_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise argparse.ArgumentTypeError(
                f"cannot read exact selector file: {exc}"
            ) from exc
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(
            "exact selector must be a JSON object"
        ) from exc
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError(
            "exact selector must be a JSON object"
        )
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ctx", description="shared-context local CLI")
    parser.add_argument("--home", default="", help="Override SHARED_CONTEXT_HOME")
    parser.add_argument("--team-home", default="", help="Override SHARED_CONTEXT_TEAM_HOME")
    sub = parser.add_subparsers(dest="command", required=True)

    register = sub.add_parser("register")
    register.add_argument("user_id")
    register.add_argument("--display-name", default="")
    register.add_argument("--job-title", default="")
    register.add_argument("--team-id", default="")

    ready = sub.add_parser("ready")
    ready.add_argument("--workspace-path", default=".")
    ready.add_argument("--user-id-hint", default="")

    setup = sub.add_parser("setup")
    setup.add_argument("--workspace-path", default=".")
    setup.add_argument("--user-id", default="")
    setup.add_argument("--display-name", default="")
    setup.add_argument("--user-display-name", default="")
    setup.add_argument("--job-title", default="")
    setup.add_argument("--team-id", default="")
    setup.add_argument("--workspace-id", default="")
    setup.add_argument("--opened-by-agent", default="cli")
    setup.add_argument("--confirmed-by-user", action="store_true")
    setup.add_argument("--prompt-user-id", action="store_true")
    setup.add_argument(
        "--force",
        action="store_true",
        help=(
            "Create a new workspace enable generation; use 'ctx trigger run' "
            "for an ordinary context refresh"
        ),
    )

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

    recovery = sub.add_parser("background-recovery")
    recovery_sub = recovery.add_subparsers(
        dest="background_recovery_command",
        required=True,
    )
    recovery_inspect = recovery_sub.add_parser("inspect")
    recovery_inspect.add_argument("--workspace-path", default=".")
    recovery_confirm = recovery_sub.add_parser("confirm")
    recovery_confirm.add_argument("--workspace-path", default=".")
    recovery_confirm.add_argument("--reason", required=True)
    recovery_confirm.add_argument("--window-id-hash", default="")
    recovery_confirm.add_argument("--agent-name", default="")
    recovery_confirm.add_argument("--guard-kind", default="")
    recovery_confirm.add_argument("--expected-generation", type=int, required=True)
    recovery_confirm.add_argument("--confirmed-by-user", action="store_true")
    recovery_status = recovery_sub.add_parser("status")
    recovery_status.add_argument("--recovery-id", required=True)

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
    inspect.add_argument(
        "--exact-selector",
        type=exact_selector_argument,
        default=None,
        help="Exact selector JSON from recommend; prefix a path with @ to read JSON from a file.",
    )

    check = sub.add_parser("check-access")
    check.add_argument("resource_id")
    check.add_argument("--workspace-path", default=".")
    check.add_argument(
        "--exact-selector",
        type=exact_selector_argument,
        default=None,
        help="Exact selector JSON from recommend; prefix a path with @ to read JSON from a file.",
    )

    read = sub.add_parser("read-resource")
    read.add_argument("resource_id")
    read.add_argument(
        "--operation",
        default="summary",
        choices=["summary", "search", "line_range", "full_text"],
    )
    read.add_argument("--query", default="")
    read.add_argument("--start-line", type=int, default=1)
    read.add_argument("--line-count", type=int, default=80)
    read.add_argument("--max-results", type=int, default=20)
    read.add_argument("--workspace-path", default=".")
    read.add_argument(
        "--exact-selector",
        type=exact_selector_argument,
        default=None,
        help="Exact selector JSON from recommend; prefix a path with @ to read JSON from a file.",
    )

    pack = sub.add_parser("pack")
    pack.add_argument("resource_ids", nargs="+")
    pack.add_argument("--task", default="当前任务")
    pack.add_argument("--load-mode", default="full_text")
    pack.add_argument("--scope", default="workspace")
    pack.add_argument("--workspace-path", default=".")
    pack.add_argument("--max-tokens", type=int, default=6000)
    pack.add_argument(
        "--exact-selector",
        dest="exact_selectors",
        action="append",
        type=exact_selector_argument,
        default=[],
        help="Repeat once per central resource; accepts selector JSON or @path.",
    )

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

    revoke = sub.add_parser("revoke")
    revoke.add_argument("resource_id")

    doctor = sub.add_parser("doctor")
    doctor.add_argument("--workspace-path", default=".")
    doctor.add_argument(
        "--check-llm",
        action="store_true",
        help=(
            "Run bounded live probes for the local plugin LLM and the "
            "Broker-owned Central Steward LLM; default doctor is static"
        ),
    )
    sub.add_parser("health")

    config = sub.add_parser("config")
    config_sub = config.add_subparsers(dest="config_command", required=True)
    config_init = config_sub.add_parser("init")
    config_init.add_argument("--project-root", default="")
    config_init.add_argument("--overwrite", action="store_true")
    config_sub.add_parser("show")
    budget = config_sub.add_parser("llm-budget")
    budget_sub = budget.add_subparsers(dest="llm_budget_command", required=True)
    budget_sub.add_parser("show")
    budget_sub.add_parser("unlimited")
    budget_limit = budget_sub.add_parser("limit")
    for option_name in (
        "endpoint-daily-calls",
        "workspace-daily-calls",
        "endpoint-explicit-reserved-calls",
        "workspace-explicit-reserved-calls",
        "route1-calls-per-pass",
        "user-daily-calls",
        "user-daily-input-tokens",
        "user-daily-output-tokens",
        "user-triage-calls-per-cycle",
        "user-deep-calls-per-cycle",
        "user-input-tokens-per-cycle",
        "user-output-tokens-per-cycle",
        "explicit-owner-daily-calls",
        "explicit-owner-daily-input-tokens",
        "explicit-owner-daily-output-tokens",
        "central-user-daily-calls",
        "central-user-daily-input-tokens",
        "central-user-daily-output-tokens",
    ):
        budget_limit.add_argument(f"--{option_name}", type=non_negative_int)

    serve = sub.add_parser("serve")
    serve.add_argument("mode", choices=["sidecar", "broker"])
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--token", default="")

    service = sub.add_parser("service")
    service_sub = service.add_subparsers(dest="service_command", required=True)
    service_start = service_sub.add_parser("start")
    service_start.add_argument("mode", choices=["all", "central", "broker", "sidecar"])
    service_start.add_argument(
        "--host",
        default="",
        help="Bind host (sidecar defaults to config owner_endpoint.host, else 127.0.0.1)",
    )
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
    mcp_install.add_argument(
        "--target",
        choices=["cursor", "codex", "codex-snippet", "claude-code", "antigravity", "codemaker", "all"],
        default="all",
    )
    mcp_install.add_argument(
        "--path", default="", help="Override MCP config path (Antigravity hooks use sibling hooks.json)"
    )
    mcp_install.add_argument("--workspace-path", default=".")
    mcp_uninstall = mcp_sub.add_parser("uninstall")
    mcp_uninstall.add_argument("--workspace-path", default=".")
    mcp_uninstall.add_argument("--target", choices=["antigravity", "codemaker", "all"], default="all")
    mcp_uninstall.add_argument("--path", default="", help="MCP config override for an explicit target")
    mcp_sub.add_parser("status")

    dev = sub.add_parser("dev")
    dev_sub = dev.add_subparsers(dest="dev_command", required=True)
    reset = dev_sub.add_parser("reset")
    reset.add_argument("--yes", action="store_true")
    reset.add_argument("--all", action="store_true", help="Also remove central/team broker state")
    reset.add_argument("--allow-central-reset", action="store_true", help="Required with --all to explicitly permit deleting central/team broker state")
    reset.add_argument("--remove-mcp", action="store_true", help="Remove shared-context MCP entries from supported agent configs")
    reset.add_argument(
        "--clear-workspaces",
        action="store_true",
        help="Remove enabled workspace registrations after MCP cleanup so no project is rebuilt on restart",
    )
    reset.add_argument("--workspace-path", default=".", help="Workspace whose .mcp.json should be cleaned when --remove-mcp is used")
    clean_cutover = dev_sub.add_parser("clean-cutover")
    clean_cutover.add_argument("--yes", action="store_true")
    dev_sub.add_parser(
        "check-central-schema",
        help="Inspect the local central progress schema without changing central or local state",
    )
    popup_cmd = sub.add_parser(
        "notify-popup",
        help="Open or preview the custom desktop collaboration notification card",
    )
    popup_cmd.add_argument("--preview", action="store_true", help="Show a sample collaboration card")
    popup_cmd.add_argument("--auto-close-ms", type=int, default=0, help="Optional auto-close delay in ms")

    conflict_cmd = sub.add_parser(
        "conflict",
        help="Detect Git WIP file overlaps and run multi-peer conflict pre-review",
    )
    conflict_sub = conflict_cmd.add_subparsers(dest="conflict_command", required=True)
    conflict_check = conflict_sub.add_parser("check", help="Zero-disturbance file-level conflict check")
    conflict_check.add_argument("--workspace-path", default=".")
    conflict_check.add_argument("--files", nargs="*", default=[])
    conflict_check.add_argument("--only-current-repo", action="store_true")
    conflict_check.add_argument("--include-stale", action="store_true")

    conflict_review = conflict_sub.add_parser("review", help="Start multi-peer bundled conflict pre-review")
    conflict_review.add_argument("--workspace-path", default=".")
    conflict_review.add_argument("--files", nargs="*", default=[])
    conflict_review.add_argument("--peers", nargs="*", default=[])
    conflict_review.add_argument("--mode", choices=["auto", "patch", "excel_diff", "ask_ai"], default="auto")
    conflict_review.add_argument("--goal", default="")
    conflict_review.add_argument("--wait", type=float, default=30.0)
    conflict_review.add_argument("--only-current-repo", action="store_true")
    conflict_review.add_argument("--include-stale", action="store_true")
    conflict_review.add_argument("--force-fanout", action="store_true")

    conflict_status = conflict_sub.add_parser("status", help="Inspect async multi-peer review results")
    conflict_status.add_argument("review_id")
    conflict_status.add_argument("--peek", action="store_true", help="Inspect without consuming ephemeral patches")

    conflict_sync = conflict_sub.add_parser("sync", help="Force-sync local Git WIP presence snapshot")
    conflict_sync.add_argument("--workspace-path", default=".")
    conflict_sync.add_argument("--only-current-repo", action="store_true")

    conflict_roots = conflict_sub.add_parser("roots", help="Inspect or manage tracked Git scan roots")
    conflict_roots_sub = conflict_roots.add_subparsers(dest="conflict_roots_command", required=True)
    conflict_roots_list = conflict_roots_sub.add_parser("list", help="List all discovered Git repositories")
    conflict_roots_list.add_argument("--workspace-path", default="")
    conflict_roots_add = conflict_roots_sub.add_parser("add", help="Add a Git repo or container dir (e.g. qz_unity)")
    conflict_roots_add.add_argument("path")
    conflict_roots_rm = conflict_roots_sub.add_parser("remove", help="Remove a custom scan root")
    conflict_roots_rm.add_argument("path")

    playbooks_cmd = sub.add_parser(
        "playbooks",
        help="Distill, search, and read v4 AI-to-AI workflow playbooks",
    )
    playbooks_sub = playbooks_cmd.add_subparsers(dest="playbooks_command", required=True)
    pb_distill = playbooks_sub.add_parser("distill", help="Distill workflow playbooks from recent sessions")
    pb_distill.add_argument("--workspace-path", default=".")
    pb_distill.add_argument("--dry-run", action="store_true")
    pb_distill.add_argument("--limit", type=int, default=12)

    pb_list = playbooks_sub.add_parser("list", help="Search or list visible team/personal playbooks")
    pb_list.add_argument("--query", default="")
    pb_list.add_argument("--project-id", default="")
    pb_list.add_argument("--owner", default="")
    pb_list.add_argument("--kind", default="")
    pb_list.add_argument("--limit", type=int, default=20)

    pb_read = playbooks_sub.add_parser("read", help="Read full Markdown body of a playbook")
    pb_read.add_argument("playbook_id")

    admin_cmd = sub.add_parser(
        "admin",
        help="Manage central MD-first storage planes without touching identity",
    )
    admin_sub = admin_cmd.add_subparsers(dest="admin_command", required=True)
    admin_planes = admin_sub.add_parser("planes", help="Inspect, reindex, or reset central data planes")
    admin_planes_sub = admin_planes.add_subparsers(dest="planes_command", required=True)
    admin_planes_sub.add_parser("status", help="Show status of all central planes")
    planes_reindex = admin_planes_sub.add_parser("reindex", help="Rebuild disposable SQLite cache from Markdown files")
    planes_reindex.add_argument("--plane", default="all")
    planes_reset = admin_planes_sub.add_parser("reset", help="Reset a single business plane (identity is always protected)")
    planes_reset.add_argument("--plane", required=True)
    planes_reset.add_argument("--project-id", default="")
    planes_reset.add_argument("--yes", action="store_true")
    return parser


def dispatch(
    args: argparse.Namespace,
    sidecar: LocalSidecar | None,
) -> dict[str, Any]:
    command = args.command
    if is_sidecar_independent_command(args):
        return dispatch_sidecar_independent(
            args,
            paths=sidecar.paths if sidecar is not None else None,
        )
    if sidecar is None:
        raise RuntimeError("local_sidecar_required_for_command")
    if command == "register":
        return sidecar.setup_identity(
            args.user_id, args.display_name, args.team_id, job_title=args.job_title,
        )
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
            user_display_name=getattr(args, "user_display_name", ""),
            job_title=getattr(args, "job_title", ""),
            team_id=getattr(args, "team_id", ""),
            workspace_id=getattr(args, "workspace_id", ""),
            opened_by_agent=getattr(args, "opened_by_agent", "cli"),
            confirmed_by_user=args.confirmed_by_user,
            force=getattr(args, "force", False),
        )
    if command == "index":
        return sidecar.run_explicit_route1_workflow(
            args.workspace_path,
            source="cli",
        )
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
    if command == "background-recovery":
        if args.background_recovery_command == "inspect":
            return sidecar.inspect_background_recovery(args.workspace_path)
        if args.background_recovery_command == "confirm":
            return sidecar.confirm_background_recovery(
                args.workspace_path,
                reason=args.reason,
                window_id_hash=args.window_id_hash,
                agent_name=args.agent_name,
                guard_kind=args.guard_kind,
                expected_generation=args.expected_generation,
                confirmed_by_user=args.confirmed_by_user,
            )
        if args.background_recovery_command == "status":
            return sidecar.get_background_recovery_status(args.recovery_id)
    if command == "shared-context":
        return sidecar.route_shared_context_command("@shared-context " + " ".join(args.text), args.workspace_path, args.user_id_hint, args.limit)
    if command == "recommend":
        return sidecar.recommend_context_resources(args.query, args.scope, args.workspace_path, args.limit)
    if command == "inspect":
        return sidecar.inspect_context_resource(
            args.resource_id,
            args.workspace_path,
            exact_selector=args.exact_selector,
        )
    if command == "check-access":
        return sidecar.check_context_access(
            args.resource_id,
            args.workspace_path,
            exact_selector=args.exact_selector,
        )
    if command == "read-resource":
        return sidecar.read_context_resource(
            args.resource_id,
            operation=args.operation,
            query=args.query,
            start_line=args.start_line,
            line_count=args.line_count,
            max_results=args.max_results,
            workspace_path=args.workspace_path,
            exact_selector=args.exact_selector,
        )
    if command == "pack":
        return sidecar.get_context_pack(
            args.resource_ids,
            args.task,
            args.load_mode,
            args.scope,
            args.workspace_path,
            max_tokens=args.max_tokens,
            exact_selectors=args.exact_selectors,
        )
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
    if command == "revoke":
        return sidecar.revoke_context_resource(args.resource_id)
    if command == "doctor":
        return sidecar.doctor_context(args.workspace_path, check_llm=args.check_llm)
    if command == "health":
        return sidecar.health()
    if command == "conflict":
        if args.conflict_command == "check":
            return sidecar.check_conflicts(
                workspace_path=args.workspace_path,
                target_files=list(args.files or []) or None,
                include_related_repos=not bool(args.only_current_repo),
                include_stale=bool(args.include_stale),
            )
        if args.conflict_command == "review":
            return sidecar.review_conflicts(
                workspace_path=args.workspace_path,
                target_files=list(args.files or []) or None,
                peers=list(args.peers or []) or None,
                exchange_mode=args.mode,
                goal=args.goal,
                wait_seconds=float(args.wait),
                include_related_repos=not bool(args.only_current_repo),
                include_stale=bool(args.include_stale),
                force_fanout=bool(args.force_fanout),
                trigger_source="cli",
            )
        if args.conflict_command == "status":
            return sidecar.get_conflict_review_status(
                args.review_id,
                consume_payloads=not bool(args.peek),
            )
        if args.conflict_command == "sync":
            return sidecar.sync_conflict_presence(
                workspace_path=args.workspace_path,
                force=True,
                all_workspaces=not bool(args.only_current_repo),
            )
        if args.conflict_command == "roots":
            if args.conflict_roots_command == "list":
                return sidecar.list_conflict_repos(
                    workspace_path=args.workspace_path or None,
                    include_related=True,
                )
            if args.conflict_roots_command == "add":
                return sidecar.add_conflict_scan_root(args.path)
            if args.conflict_roots_command == "remove":
                return sidecar.remove_conflict_scan_root(args.path)
    if command == "playbooks":
        if args.playbooks_command == "distill":
            return sidecar.distill_playbooks_now(
                workspace_path=args.workspace_path,
                dry_run=bool(args.dry_run),
                max_sessions=int(args.limit),
            )
        if args.playbooks_command == "list":
            if str(args.query or "").strip():
                return sidecar.search_playbooks(
                    query=str(args.query),
                    project_id=str(args.project_id or ""),
                    owner_user_id=str(args.owner or ""),
                    kind=str(args.kind or ""),
                    limit=int(args.limit),
                )
            return sidecar.list_playbooks(
                project_id=str(args.project_id or ""),
                owner_user_id=str(args.owner or ""),
                kind=str(args.kind or ""),
                limit=int(args.limit),
            )
        if args.playbooks_command == "read":
            return sidecar.read_playbook(args.playbook_id)
    if command == "admin":
        if args.admin_command == "planes":
            if args.planes_command == "status":
                return sidecar.admin_planes_status()
            if args.planes_command == "reindex":
                return sidecar.admin_planes_reindex(plane=str(args.plane or "all"))
            if args.planes_command == "reset":
                if not args.yes:
                    return {
                        "status": "confirmation_required",
                        "reason": "pass --yes to reset central business plane",
                        "plane": args.plane,
                    }
                return sidecar.admin_planes_reset(
                    plane=str(args.plane),
                    project_id=str(args.project_id or ""),
                    confirmed=True,
                )
    return {"status": "unknown_command", "command": command}


def dispatch_sidecar_independent(
    args: argparse.Namespace,
    *,
    paths: ContextPaths | None = None,
) -> dict[str, Any]:
    """Run infrastructure/config commands without opening Route databases."""

    command = args.command
    home = Path(args.home) if args.home else None
    team_home = Path(args.team_home) if args.team_home else None
    paths = paths or ContextPaths(home, team_home)
    home = paths.root
    team_home = paths.team_root
    if command == "notify-popup":
        from .plugin.desktop_notifier import main as popup_main

        popup_args = ["--home", str(home), "--team-home", str(team_home)]
        if getattr(args, "preview", False):
            popup_args.append("--preview")
        if int(getattr(args, "auto_close_ms", 0) or 0) > 0:
            popup_args.extend(["--auto-close-ms", str(int(args.auto_close_ms))])
        rc = popup_main(popup_args)
        return {"status": "ok" if rc == 0 else "error", "exit_code": rc}
    if command == "config":
        if args.config_command == "init":
            project_root = Path(args.project_root) if args.project_root else None
            config = ensure_local_config(
                paths,
                project_root=project_root,
                overwrite=args.overwrite,
            )
            return {
                "status": "ok",
                "config_path": str(paths.config),
                "config": public_config(config),
            }
        if args.config_command == "show":
            return {
                "status": "ok",
                "config_path": str(paths.config),
                "config": public_config(load_local_config(paths)),
            }
        if args.config_command == "llm-budget":
            if args.llm_budget_command == "show":
                config = load_local_config(paths)
            elif args.llm_budget_command == "unlimited":
                config = update_local_llm_budget_config(paths, enabled=False)
            else:
                overrides = {
                    field_name: value
                    for field_name, value in vars(args).items()
                    if field_name in config_llm_budget_fields()
                    and value is not None
                }
                config = update_local_llm_budget_config(
                    paths,
                    enabled=True,
                    overrides=overrides,
                )
            budget_config = dict(config["llm_budget"])
            return {
                "status": "ok",
                "config_path": str(paths.config),
                "llm_budget": {
                    **budget_config,
                    "mode": (
                        "limited" if budget_config["enabled"] else "unlimited"
                    ),
                },
                "applies_immediately": True,
            }
    if command == "serve":
        from .contracts.llm_usage import configure_usage_home

        configure_usage_home(home)
        service_token = args.token or os.environ.get(
            "SHARED_CONTEXT_SERVICE_TOKEN",
            "",
        )
        if args.mode == "sidecar":
            os.environ["SHARED_CONTEXT_HOME"] = str(home)
            os.environ["SHARED_CONTEXT_TEAM_HOME"] = str(team_home)
            os.environ["SHARED_CONTEXT_AUTOLOAD_ENV_FILES"] = "0"
            os.environ["SHARED_CONTEXT_MANAGED_ENV_FILE"] = str(
                home / "member.env"
            )
            os.environ["SHARED_CONTEXT_ENV_FILE"] = str(home / "member.env")
            from .plugin.http_server import make_sidecar_server

            server = make_sidecar_server(
                args.host,
                args.port,
                home,
                team_home,
                service_token,
            )
        else:
            from .central.http_server import make_broker_server
            from .central.steward_llm import load_env_file

            os.environ["SHARED_CONTEXT_HOME"] = str(home)
            os.environ["SHARED_CONTEXT_TEAM_HOME"] = str(team_home)
            os.environ["SHARED_CONTEXT_AUTOLOAD_ENV_FILES"] = "0"
            os.environ["SHARED_CONTEXT_TEAM_ENV_FILE"] = str(
                home.parent / "shared-context.team.env"
            )
            load_env_file()
            server = make_broker_server(
                args.host,
                args.port,
                team_home,
                service_token,
            )
        print(
            json.dumps(
                {
                    "status": "serving",
                    "mode": args.mode,
                    "host": args.host,
                    "port": args.port,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        try:
            server.serve_forever()
        finally:
            server.server_close()
        return {"status": "stopped"}
    if command == "service":
        if args.service_command == "start":
            auto_port = not bool(getattr(args, "no_auto_port", False))
            explicit_host = str(args.host or "").strip() or None
            if args.mode == "all":
                return start_all(
                    host=explicit_host,
                    broker_port=args.broker_port,
                    sidecar_port=args.sidecar_port,
                    token=args.token,
                    home=home,
                    team_home=team_home,
                    auto_sidecar_port=auto_port,
                )
            port = args.port or (
                args.sidecar_port
                if args.mode == "sidecar"
                else args.broker_port
            )
            return start_service(
                args.mode,
                host=explicit_host,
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
            if args.target == "all":
                return install_all_agent_mcp(
                    Path(args.workspace_path),
                    shared_home=home,
                    team_home=team_home,
                )
            config_result = install_shared_context_config(home)
            if args.target == "cursor":
                result = install_cursor_mcp(
                    Path(args.path) if args.path else None,
                    shared_home=home,
                    team_home=team_home,
                )
                result["hooks"] = install_cursor_hooks(shared_home=home)
                result["config"] = config_result
                return result
            if args.target == "codex":
                result = install_codex_mcp_config(
                    Path(args.path) if args.path else None,
                    shared_home=home,
                    team_home=team_home,
                )
                result["hooks"] = install_codex_hooks(shared_home=home)
                result["config"] = config_result
                return result
            if args.target == "codex-snippet":
                result = install_codex_mcp_snippet(
                    Path(args.path or "shared-context-codex-mcp.toml"),
                    shared_home=home,
                    team_home=team_home,
                )
                result["config"] = config_result
                return result
            if args.target == "claude-code":
                result = install_claude_code_mcp(
                    Path(args.workspace_path),
                    shared_home=home,
                    team_home=team_home,
                )
                result["hooks"] = install_claude_code_hooks(
                    shared_home=home
                )
                result["config"] = config_result
                return result
            if args.target in {"antigravity", "codemaker"}:
                install_target = (
                    install_antigravity_mcp if args.target == "antigravity" else install_codemaker_mcp
                )
                result = install_target(
                    Path(args.path).expanduser() if args.path else None,
                    shared_home=home,
                    team_home=team_home,
                )
                result["config"] = config_result
                return result
        if args.mcp_command == "uninstall":
            config_path = Path(args.path).expanduser() if args.path else None
            if args.target == "antigravity":
                result = uninstall_antigravity_mcp(config_path)
                result["hooks"] = uninstall_antigravity_hooks(config_path)
                if result["hooks"]["status"] != "ok":
                    result["status"] = "mcp_cleanup_incomplete"
                return result
            if args.target == "codemaker":
                return uninstall_codemaker_mcp(config_path)
            if config_path is not None:
                return {"status": "invalid_target", "reason": "--path requires antigravity or codemaker"}
            return uninstall_all_agent_mcp(Path(args.workspace_path))
        return {
            "status": "ok",
            "server": "shared-context",
            "command": "shared-context-mcp",
        }
    return {"status": "unknown_command", "command": command}


def non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("value must be non-negative")
    return parsed


def config_llm_budget_fields() -> frozenset[str]:
    return frozenset(
        {
            "endpoint_daily_calls",
            "workspace_daily_calls",
            "endpoint_explicit_reserved_calls",
            "workspace_explicit_reserved_calls",
            "route1_calls_per_pass",
            "user_daily_calls",
            "user_daily_input_tokens",
            "user_daily_output_tokens",
            "user_triage_calls_per_cycle",
            "user_deep_calls_per_cycle",
            "user_input_tokens_per_cycle",
            "user_output_tokens_per_cycle",
            "explicit_owner_daily_calls",
            "explicit_owner_daily_input_tokens",
            "explicit_owner_daily_output_tokens",
            "central_user_daily_calls",
            "central_user_daily_input_tokens",
            "central_user_daily_output_tokens",
        }
    )


def reset_dev_state(
    paths: ContextPaths,
    remove_central: bool,
    remove_mcp: bool,
    clear_workspaces: bool,
    workspace_path: Path,
    stop_all_local_services: bool = False,
) -> dict[str, Any]:
    for target in [paths.root, paths.team_root] if remove_central else [paths.root]:
        reason = unsafe_reset_target_reason(target)
        if reason:
            return {"status": "safety_error", "reason": reason, "target": str(target)}
    mcp_workspace_paths: list[Path] = []
    mcp_workspace_discovery: dict[str, Any] = {}
    if remove_central or stop_all_local_services:
        stop_result = stop_all(home=paths.root, team_home=paths.team_root)
    else:
        sidecar_stop = stop_service(
            "sidecar",
            home=paths.root,
            team_home=paths.team_root,
        )
        stop_result = {
            "status": (
                "ok" if sidecar_stop.get("status") == "stopped" else "blocked"
            ),
            "services": [sidecar_stop],
        }
    unfinished_services = [
        item
        for item in stop_result.get("services", [])
        if not isinstance(item, dict) or item.get("status") != "stopped"
    ]
    if stop_result.get("status") != "ok" or unfinished_services:
        return {
            "status": "safety_error",
            "reason": "service_stop_not_verified_before_reset",
            "stopped_services": stop_result,
            "removed_paths": [],
            "removed_central": False,
        }
    if remove_mcp:
        mcp_workspace_paths, mcp_workspace_discovery = discover_reset_mcp_workspaces(
            paths,
            workspace_path,
        )
    removed_paths = remove_local_derived_state(
        paths,
        clear_workspaces=clear_workspaces,
    )
    if remove_central:
        central_root = paths.team_root.expanduser().resolve()
        local_root = paths.root.expanduser().resolve()
        if central_root == local_root or local_root.is_relative_to(central_root):
            return {
                "status": "safety_error",
                "reason": "central_reset_must_not_contain_local_state_root",
                "target": str(central_root),
            }
        if central_root.exists():
            shutil.rmtree(central_root)
            removed_paths.append(str(central_root))
    result: dict[str, Any] = {
        "status": "ok",
        "stopped_services": stop_result,
        "removed_paths": removed_paths,
        "removed_central": remove_central,
        "cleared_workspaces": clear_workspaces,
    }
    if remove_mcp:
        mcp_result = uninstall_agent_mcp_for_workspaces(mcp_workspace_paths)
        result["mcp"] = {
            **mcp_result,
            "workspace_discovery": mcp_workspace_discovery,
        }
        if mcp_result["status"] != "ok":
            result["status"] = mcp_result["status"]
    return result


def discover_reset_mcp_workspaces(
    paths: ContextPaths,
    explicit_workspace_path: Path,
) -> tuple[list[Path], dict[str, Any]]:
    """Read workspace roots without constructing LocalState or LocalSidecar.

    A malformed registry is treated atomically: no partially parsed root is
    trusted, and MCP cleanup falls back to the explicit workspace only.
    """

    explicit = explicit_workspace_path.expanduser().resolve()
    registry_path = paths.workspaces.expanduser().resolve()
    response: dict[str, Any] = {
        "status": "registered_workspaces_loaded",
        "registry_path": str(registry_path),
        "fallback_to_explicit_only": False,
        "reason": "",
    }
    if not registry_path.exists():
        response.update(
            {
                "status": "workspace_registry_missing",
                "reason": "workspaces_json_not_found",
            }
        )
        response["workspace_paths"] = [str(explicit)]
        return [explicit], response

    try:
        payload = json.loads(registry_path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict) or not isinstance(payload.get("workspaces"), list):
            raise ValueError("workspaces_registry_shape_invalid")
        registered: list[Path] = []
        for item in payload["workspaces"]:
            if not isinstance(item, dict):
                raise ValueError("workspace_record_not_object")
            raw_root = item.get("root_path")
            if not isinstance(raw_root, str) or not raw_root.strip():
                raise ValueError("workspace_root_path_missing")
            candidate = Path(raw_root.strip()).expanduser()
            if not candidate.is_absolute():
                raise ValueError("workspace_root_path_not_absolute")
            registered.append(candidate.resolve())
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, RuntimeError) as exc:
        response.update(
            {
                "status": "fallback_explicit_only",
                "fallback_to_explicit_only": True,
                "reason": str(exc) or type(exc).__name__,
                "workspace_paths": [str(explicit)],
            }
        )
        return [explicit], response

    workspaces: list[Path] = []
    seen: set[str] = set()
    for candidate in [explicit, *registered]:
        key = str(candidate).casefold() if os.name == "nt" else str(candidate)
        if key in seen:
            continue
        seen.add(key)
        workspaces.append(candidate)
    response["workspace_paths"] = [str(workspace) for workspace in workspaces]
    return workspaces, response


def remove_local_derived_state(
    paths: ContextPaths,
    *,
    clear_workspaces: bool = False,
) -> list[str]:
    """Remove only rebuildable plugin state.

    Identity, device credentials, LocalPolicies, runtime configuration, auth
    credentials, and any unknown user-owned file are deliberately outside
    this allowlist.  The explicit clean-test mode additionally removes the
    workspace registry after callers have used it to clean per-workspace MCP
    entries.
    """

    local_root = paths.root.expanduser().resolve()
    targets = [
        paths.resources,
        paths.runtime,
        paths.queue,
        paths.logs,
        paths.cache,
        paths.local_resources_root,
        local_root / "registry",
    ]
    if clear_workspaces:
        targets.append(paths.workspaces)
    removed: list[str] = []
    for target in targets:
        resolved = target.expanduser().resolve()
        if resolved == local_root or not resolved.is_relative_to(local_root):
            raise RuntimeError(f"unsafe_local_derived_reset_target:{resolved}")
        if resolved.is_symlink() or resolved.is_file():
            resolved.unlink()
            removed.append(str(resolved))
        elif resolved.is_dir():
            shutil.rmtree(resolved)
            removed.append(str(resolved))
    return removed


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
