from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..contracts.auth import AuthManager
from ..contracts.http_server import JsonHandler
from ..contracts.sidecar_runtime import sidecar_build_contract_payload
from ..contracts.utils import to_plain
from .owner_endpoint import OwnerLocalSidecar
from .sidecar import LocalSidecar


class SidecarHTTPServer(ThreadingHTTPServer):
    def __init__(self, *args: Any, **kwargs: Any):
        self.maintenance_stop_event = threading.Event()
        super().__init__(*args, **kwargs)

    def shutdown(self) -> None:
        self.maintenance_stop_event.set()
        super().shutdown()

    def server_close(self) -> None:
        self.maintenance_stop_event.set()
        super().server_close()

def make_sidecar_server(host: str, port: int, home: Path | None = None, team_home: Path | None = None, token: str = "") -> ThreadingHTTPServer:
    sidecar = LocalSidecar(home, team_home)
    auth_paths = sidecar.paths
    if token:
        sidecar.state.store.write_json(auth_paths.root / "auth.json", {"token": token})
    startup_triggers: dict[str, Any] = {
        "status": "pending",
        "trigger_name": "service_reconcile",
        "runs_after_server_bind": True,
    }
    background_maintenance: dict[str, Any] = {
        "status": "pending",
        "interval_seconds": background_maintenance_interval_seconds(),
        "runs_in_sidecar_worker": True,
    }

    def run_startup_triggers() -> None:
        try:
            result = sidecar.run_context_triggers(trigger_name="service_reconcile", all_workspaces=True)
        except Exception as exc:
            result = {"status": "error", "trigger_name": "service_reconcile", "error_type": type(exc).__name__, "error": str(exc)}
        startup_triggers.clear()
        startup_triggers.update(result)

    def run_background_worker() -> None:
        run_startup_triggers()
        interval = background_maintenance_interval_seconds()
        while True:
            if server.maintenance_stop_event.wait(interval):
                break
            try:
                result = sidecar.run_background_maintenance_once()
            except Exception as exc:
                result = {"status": "error", "error_type": type(exc).__name__, "error": str(exc)}
            background_maintenance.clear()
            background_maintenance.update(
                {
                    **result,
                    "interval_seconds": interval,
                    "runs_in_sidecar_worker": True,
                }
            )

    def route_get(path: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if path == "/health":
            base = sidecar.health()
            startup_status = str(startup_triggers.get("status", "pending"))
            maintenance_status = str(
                background_maintenance.get("status", "pending")
            )
            degraded = [
                status
                for status in (startup_status, maintenance_status)
                if status in {"partial", "error"}
            ]
            return {
                **base,
                **sidecar_build_contract_payload(),
                "status": (
                    "error"
                    if "error" in degraded
                    else "partial"
                    if degraded
                    else str(base.get("status", "ok"))
                ),
                "startup_triggers": dict(startup_triggers),
                "background_maintenance": dict(background_maintenance),
            }
        return {"status": "not_found", "path": path}

    def route_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if path == "/ready":
            return sidecar.ensure_workspace_ready(payload.get("workspace_path", "."), payload.get("user_id_hint", ""))
        if path == "/setup":
            return sidecar.setup_workspace(**payload)
        if path == "/recommend":
            return sidecar.recommend_context_resources(**payload)
        if path == "/triggers/run":
            invalid_boolean = first_invalid_json_boolean(
                payload,
                ("force", "all_workspaces"),
            )
            if invalid_boolean:
                return {
                    "status": "invalid_request",
                    "reason": f"json_boolean_required:{invalid_boolean}",
                }
            return sidecar.run_context_triggers(
                workspace_path=payload.get("workspace_path", "."),
                trigger_name=payload.get("trigger_name") or payload.get("event") or "explicit_refresh",
                min_interval_seconds=payload.get("min_interval_seconds"),
                force=(payload.get("force", False) is True),
                all_workspaces=(
                    payload.get("all_workspaces", False) is True
                ),
            )
        if path == "/background-recovery/inspect":
            return sidecar.inspect_background_recovery(
                payload.get("workspace_path", ".")
            )
        if path == "/background-recovery/confirm":
            invalid_boolean = first_invalid_json_boolean(
                payload,
                ("confirmed_by_user",),
            )
            if invalid_boolean:
                return {
                    "status": "invalid_request",
                    "reason": f"json_boolean_required:{invalid_boolean}",
                }
            return sidecar.confirm_background_recovery(
                payload.get("workspace_path", "."),
                reason=str(payload.get("reason", "")),
                window_id_hash=str(payload.get("window_id_hash", "")),
                agent_name=str(payload.get("agent_name", "")),
                guard_kind=str(payload.get("guard_kind", "")),
                expected_generation=int(payload.get("expected_generation", 0) or 0),
                confirmed_by_user=(
                    payload.get("confirmed_by_user", False) is True
                ),
            )
        if path == "/background-recovery/status":
            return sidecar.get_background_recovery_status(
                str(payload.get("recovery_id", ""))
            )
        if path == "/inspect":
            return sidecar.inspect_context_resource(
                payload["resource_id"],
                payload.get("workspace_path", "."),
                exact_selector=payload.get("exact_selector"),
            )
        if path == "/check-access":
            return sidecar.check_context_access(
                payload["resource_id"],
                payload.get("workspace_path", "."),
                exact_selector=payload.get("exact_selector"),
            )
        if path == "/read-resource":
            return sidecar.read_context_resource(
                resource_id=payload["resource_id"],
                operation=payload.get("operation", "summary"),
                query=payload.get("query", ""),
                start_line=int(payload.get("start_line", 1) or 1),
                line_count=int(payload.get("line_count", 80) or 80),
                max_results=int(payload.get("max_results", 20) or 20),
                workspace_path=payload.get("workspace_path", "."),
                exact_selector=payload.get("exact_selector"),
            )
        if path == "/resolve-design-member":
            return sidecar.resolve_design_artifact_member(
                payload["parent_exact_selector"],
                payload["member_canonical_view_id"],
                operation=payload.get("operation", "availability"),
                query=payload.get("query", ""),
                start_line=payload.get("start_line", 1),
                line_count=payload.get("line_count", 80),
                max_results=payload.get("max_results", 20),
            )
        if path == "/pack":
            return sidecar.get_context_pack(**payload)
        if path == "/request-access":
            return sidecar.request_context_access(**payload)
        if path == "/owner/read":
            result = OwnerLocalSidecar(sidecar.paths.root, sidecar.paths.team_root).read_resource_content(
                capability=payload.get("capability", {}),
                request=payload.get("request", {}),
            )
            return to_plain(result)
        if path == "/owner/read-slice":
            return OwnerLocalSidecar(sidecar.paths.root, sidecar.paths.team_root).read_resource_slice(
                capability=payload.get("capability", {}),
                request=payload.get("request", {}),
            )
        return {"status": "not_found", "path": path}

    server = SidecarHTTPServer((host, port), JsonHandler)
    server.auth_manager = AuthManager(auth_paths)  # type: ignore[attr-defined]
    server.route_get = route_get  # type: ignore[attr-defined]
    server.route_post = route_post  # type: ignore[attr-defined]
    threading.Thread(target=run_background_worker, name="shared-context-background-maintenance", daemon=True).start()
    return server


def background_maintenance_interval_seconds() -> int:
    raw = os.environ.get("SHARED_CONTEXT_BACKGROUND_MAINTENANCE_SECONDS", "300")
    try:
        return max(60, min(86400, int(raw)))
    except ValueError:
        return 300


def first_invalid_json_boolean(
    payload: dict[str, Any],
    field_names: tuple[str, ...],
) -> str:
    for field_name in field_names:
        if field_name in payload and not isinstance(payload[field_name], bool):
            return field_name
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shared-context-sidecar")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--home", default="")
    parser.add_argument("--team-home", default="")
    parser.add_argument("--token", default="")
    args = parser.parse_args(argv)
    server = make_sidecar_server(args.host, args.port, Path(args.home) if args.home else None, Path(args.team_home) if args.team_home else None, args.token)
    print(json.dumps({"status": "serving", "mode": "sidecar", "host": args.host, "port": args.port}, ensure_ascii=False), flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
