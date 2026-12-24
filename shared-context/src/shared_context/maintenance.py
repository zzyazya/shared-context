from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

from .contracts.paths import ContextPaths
from .contracts.storage import process_file_lock
from .contracts.utils import now_iso

LOCAL_TARGETS = (
    "identity.json",
    "device.json",
    "workspaces.json",
    "resources.local.json",
    "queue",
    "cache",
    "resources",
    "registry",
)


def _snapshot_prior_central_endpoint_ids(team_root: Path) -> list[str]:
    ids: set[str] = set()
    for rel in ("authenticated-endpoints.json", "users/owner-endpoints.json"):
        path = team_root / rel
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        endpoints = data.get("endpoints") if isinstance(data, dict) else None
        if isinstance(endpoints, dict):
            for endpoint_id in endpoints:
                cleaned = str(endpoint_id or "").strip()
                if cleaned:
                    ids.add(cleaned)
    return sorted(ids)


def _write_revoked_endpoint_tombstones(team_root: Path, endpoint_ids: list[str]) -> None:
    if not endpoint_ids:
        return
    stamp = now_iso()
    payload = {
        "schema": "authenticated_endpoints.v3",
        "revision": 1,
        "endpoints": {
            endpoint_id: {
                "endpoint_id": endpoint_id,
                "user_id": "",
                "team_id": "",
                "roles": [],
                "secret_digest": "",
                "credential_generation": 1,
                "status": "revoked",
                "revoked_reason": "central_cleanup_reset",
                "revoked_at": stamp,
                "created_at": stamp,
                "updated_at": stamp,
            }
            for endpoint_id in endpoint_ids
        },
    }
    (team_root / "authenticated-endpoints.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def reject_link(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    attributes = getattr(path.lstat(), "st_file_attributes", 0)
    if path.is_symlink() or attributes & 0x400:
        raise ValueError("cleanup_link_target_refused")


def validate_targets(paths: ContextPaths, scope: str, targets: list[Path]) -> None:
    from .cli import unsafe_reset_target_reason

    home, team = paths.root.resolve(), paths.team_root.resolve()
    if unsafe_reset_target_reason(home):
        raise ValueError("cleanup_unsafe_state_home")
    if scope == "central" and (
        unsafe_reset_target_reason(team) or team == home or home.is_relative_to(team)
    ):
        raise ValueError("cleanup_unsafe_central_home")
    for target in targets:
        reject_link(target)
        resolved = target.resolve()
        if scope == "central" and resolved == team:
            continue
        if (
            resolved == home or not resolved.is_relative_to(home)
            or resolved == team or team.is_relative_to(resolved)
        ):
            raise ValueError("cleanup_unsafe_local_target")


def cleanup_plan(paths: ContextPaths, scope: str) -> dict[str, Any]:
    if scope not in {"local", "central"}:
        raise ValueError("cleanup_scope_invalid")
    reject_link(paths.root)
    targets = [paths.root / name for name in LOCAL_TARGETS]
    for parent in (paths.runtime, paths.logs):
        reject_link(parent)
        if parent.is_dir():
            targets.extend(sorted(
                (path for path in parent.iterdir() if path.name != "services"),
                key=lambda path: path.name,
            ))
    if scope == "central":
        targets.append(paths.team_root)
    validate_targets(paths, scope, targets)
    workspace_bytes = paths.workspaces.read_bytes() if paths.workspaces.exists() else b""
    try:
        workspace_data = json.loads(workspace_bytes) if workspace_bytes else {"workspaces": []}
        workspaces = workspace_data["workspaces"]
        if not isinstance(workspaces, list) or any(not isinstance(item, dict) for item in workspaces):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ValueError("cleanup_workspace_registry_invalid") from None
    plan: dict[str, Any] = {
        "cleanup_contract": "shared_context_fresh_start_cleanup.v1",
        "scope": scope, "home": str(paths.root), "team_home": str(paths.team_root),
        "targets": [str(path) for path in targets],
        "target_scope": {
            "fixed_paths": [str(paths.root / name) for name in LOCAL_TARGETS],
            "derived_parent_paths": [str(paths.runtime), str(paths.logs)],
            "preserved_child_names": ["services"],
            "central_path": str(paths.team_root) if scope == "central" else "",
        },
        "stops_services": ["broker", "sidecar"] if scope == "central" else ["sidecar"],
        "preserved": [
            "api_keys", "local_policies", "runtime_config",
            "local_credentials", "business_workspace_files",
        ],
        "workspace_reset": {
            "enabled_workspace_ids": [
                str(item.get("workspace_id", "")) for item in workspaces if item.get("enabled") is True
            ],
            "registry_digest": hashlib.sha256(json.dumps(
                workspace_data, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")).hexdigest(),
            "requires_explicit_reenable": True,
        },
        "clears": [
            "identity", "device",
            "enabled_workspaces", "local_derived_indexes", "local_processing_queues",
            "local_logs_and_caches", "local_generated_context",
        ],
        "services_remain_stopped": True,
    }
    if scope == "central":
        plan["clears"].extend([
            "central_resources", "central_indexes", "central_user_and_project_records",
            "central_acl_and_endpoint_registrations", "central_queues_and_history",
            "revoked_prior_central_endpoints",
        ])
    else:
        plan["preserved"].extend(["central_data", "broker_process_and_service_records"])
    digest = hashlib.sha256(
        json.dumps(
            {key: value for key, value in plan.items() if key != "targets"},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {"status": "ok", **plan, "plan_digest": digest}


def execute_cleanup(
    paths: ContextPaths, scope: str, *, expected_digest: str, confirmed: bool,
) -> dict[str, Any]:
    from .service_manager import service_launch_lock_path, service_status, stop_service

    plan = cleanup_plan(paths, scope)
    if confirmed is not True or not expected_digest or expected_digest != plan["plan_digest"]:
        return {"status": "blocked", "reason": "cleanup_confirmation_or_plan_mismatch", "removed_paths": []}
    removed: list[str] = []
    with process_file_lock(paths.root / "member-install.lock", timeout=5):
        for mode in plan["stops_services"]:
            result = stop_service(mode, home=paths.root, team_home=paths.team_root)
            if result.get("status") != "stopped":
                return {"status": "blocked", "reason": "cleanup_service_stop_unverified",
                        "service": mode, "removed_paths": []}
        with ExitStack() as stack:
            for mode in plan["stops_services"]:
                stack.enter_context(process_file_lock(service_launch_lock_path(paths, mode), timeout=5))
                if service_status(mode, paths.root, paths.team_root).get("status") != "stopped":
                    return {"status": "blocked", "reason": "cleanup_service_restarted", "removed_paths": []}
            with process_file_lock(paths.lock_path, timeout=5):
                current_plan = cleanup_plan(paths, scope)
                if current_plan["workspace_reset"] != plan["workspace_reset"]:
                    return {
                        "status": "blocked", "reason": "cleanup_confirmation_or_plan_mismatch",
                        "removed_paths": [], "services_remain_stopped": True,
                    }
                targets = [Path(path) for path in current_plan["targets"]]
                validate_targets(paths, scope, targets)
                for target in targets:
                    if target.is_dir():
                        for directory, folders, files in os.walk(target, followlinks=False):
                            for name in folders + files:
                                reject_link(Path(directory) / name)
                prior_central_endpoints = (
                    _snapshot_prior_central_endpoint_ids(paths.team_root)
                    if scope == "central"
                    else []
                )
                for target in targets:
                    validate_targets(paths, scope, [target])
                    try:
                        if target.is_dir():
                            shutil.rmtree(target)
                            removed.append(str(target))
                            if scope == "central" and target.resolve() == paths.team_root.resolve():
                                target.mkdir()
                                _write_revoked_endpoint_tombstones(
                                    target,
                                    prior_central_endpoints,
                                )
                        elif target.is_file():
                            target.unlink()
                            removed.append(str(target))
                    except OSError:
                        return {
                            "status": "blocked", "reason": "cleanup_files_in_use_or_unwritable",
                            "scope": scope, "removed_paths": removed, "services_remain_stopped": True,
                        }
    return {
        "status": "ok", "scope": scope, "removed_paths": removed,
        "preserved": plan["preserved"], "services_remain_stopped": True,
        **(
            {"revoked_endpoint_ids": prior_central_endpoints}
            if scope == "central" and prior_central_endpoints
            else {}
        ),
    }


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["preview", "apply"])
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--team-home", type=Path, required=True)
    args = parser.parse_args(arguments)
    try:
        paths = ContextPaths(args.home, args.team_home)
        if args.action == "preview":
            result = cleanup_plan(paths, "local")
        else:
            payload = json.loads(sys.stdin.read(8193))
            result = execute_cleanup(
                paths, "local", expected_digest=payload.get("plan_digest", ""),
                confirmed=payload.get("confirmed") is True,
            )
    except Exception as error:
        reason = str(error)
        result = {
            "status": "blocked",
            "reason": reason if reason.startswith("cleanup_") else "cleanup_operation_failed",
        }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
