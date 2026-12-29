from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..contracts.auth import AuthManager
from ..contracts.http_server import JsonHandler
from ..contracts.paths import ContextPaths
from ..contracts.service_control import (
    CONTROL_SHUTDOWN_PATH,
    shutdown_response_payload,
    validate_shutdown_request,
    validate_shutdown_response,
)
from ..contracts.service_identity import service_instance_id_from_environment
from ..contracts.sidecar_runtime import (
    SIDECAR_SERVICE_NAME,
    sidecar_build_contract_payload,
)
from ..contracts.storage import ProcessFileLock
from ..contracts.utils import to_plain
from ..contracts.work_intent import OWNER_LAUNCH_CLI_PATH, OWNER_NOTIFY_PATH
from ..runtime_launch import distribution_root
from ..service_manager import configure_service_token, service_auth_paths, service_owner_lock_path
from .desktop_api import DesktopControlApi
from .hook_runtime import PersistentHookIngress, host_adapter
from .owner_endpoint import OwnerLocalSidecar
from .sidecar import LocalSidecar


class SidecarHTTPServer(ThreadingHTTPServer):
    def __init__(self, *args: Any, **kwargs: Any):
        self.maintenance_stop_event = threading.Event()
        self.durable_work_wake_event = threading.Event()
        self.hook_ingress: PersistentHookIngress | None = None
        self.desktop_api: DesktopControlApi | None = None
        self.process_owner_lock: ProcessFileLock | None = None
        self.owned_worker_threads: list[threading.Thread] = []
        super().__init__(*args, **kwargs)

    def shutdown(self) -> None:
        self.maintenance_stop_event.set()
        self.durable_work_wake_event.set()
        if self.desktop_api is not None:
            self.desktop_api.events.close()
        if self.hook_ingress is not None:
            self.hook_ingress.close()
        super().shutdown()

    def server_close(self) -> None:
        self.maintenance_stop_event.set()
        self.durable_work_wake_event.set()
        if self.desktop_api is not None:
            self.desktop_api.events.close()
        ingress_stopped = True
        if self.hook_ingress is not None:
            ingress_stopped = self.hook_ingress.close()
        workers_stopped = _join_workers(
            tuple(self.owned_worker_threads),
            timeout_seconds=1.0,
        )
        try:
            super().server_close()
        finally:
            if self.process_owner_lock is not None:
                owner_lock = self.process_owner_lock
                self.process_owner_lock = None
                if (
                    (ingress_stopped or self.hook_ingress is None)
                    and workers_stopped
                ):
                    owner_lock.release()
                else:
                    threading.Thread(
                        target=_release_owner_after_workers_stop,
                        args=(
                            self.hook_ingress,
                            tuple(self.owned_worker_threads),
                            owner_lock,
                        ),
                        name="shared-context-sidecar-owner-release",
                        daemon=True,
                    ).start()


def _join_workers(
    workers: tuple[threading.Thread, ...],
    *,
    timeout_seconds: float,
) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    current = threading.current_thread()
    for worker in workers:
        if worker.ident is None or worker is current:
            continue
        worker.join(timeout=max(0.0, deadline - time.monotonic()))
    return all(
        worker.ident is None or not worker.is_alive()
        for worker in workers
    )


def _release_owner_after_workers_stop(
    ingress: PersistentHookIngress | None,
    workers: tuple[threading.Thread, ...],
    owner_lock: ProcessFileLock,
) -> None:
    """Never admit a replacement Sidecar while any old worker can mutate."""

    try:
        if ingress is not None:
            ingress.wait_closed()
        current = threading.current_thread()
        for worker in workers:
            if worker.ident is not None and worker is not current:
                worker.join()
    finally:
        owner_lock.release()


def _running_member_release_id() -> str:
    if not getattr(sys, "frozen", False):
        return ""
    try:
        manifest = json.loads((distribution_root() / "client-release.json").read_bytes())
    except (OSError, ValueError):
        return ""
    release_id = manifest.get("release_id") if isinstance(manifest, dict) else None
    return release_id if isinstance(release_id, str) and re.fullmatch(r"[0-9a-f]{64}", release_id) else ""


def make_sidecar_server(host: str, port: int, home: Path | None = None, team_home: Path | None = None, token: str = "") -> ThreadingHTTPServer:
    auth_paths = ContextPaths(home, team_home)
    service_instance_id = service_instance_id_from_environment()
    member_release_id = _running_member_release_id()
    owner_lock = ProcessFileLock(
        service_owner_lock_path(auth_paths, "sidecar")
    )
    try:
        owner_lock.acquire(timeout=0.0)
    except TimeoutError as exc:
        raise RuntimeError("sidecar_process_owner_active") from exc
    auth_manager = AuthManager(service_auth_paths(auth_paths, "sidecar"))
    try:
        configure_service_token(auth_paths, "sidecar", token)
        sidecar = LocalSidecar(home, team_home)
        desktop_api = DesktopControlApi(sidecar)
        sidecar._desktop_event_hub = desktop_api.events  # type: ignore[attr-defined]
        hook_ingress = PersistentHookIngress(sidecar)
    except Exception:
        owner_lock.release()
        raise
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
    context_event_delivery: dict[str, Any] = {
        "status": "pending",
        "poll_interval_seconds": 5,
        "runs_in_durable_event_worker": True,
    }
    fast_artifact_sync: dict[str, Any] = {
        "status": "pending",
        "interval_seconds": fast_artifact_sync_interval_seconds(),
        "runs_in_sidecar_worker": True,
        "contains_route_work": False,
        "contains_llm_work": False,
    }
    worker_state_lock = threading.Lock()

    def replace_worker_state(
        target: dict[str, Any],
        value: dict[str, Any],
    ) -> None:
        with worker_state_lock:
            target.clear()
            target.update(value)

    def worker_state_snapshot() -> tuple[
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
    ]:
        with worker_state_lock:
            return (
                dict(startup_triggers),
                dict(background_maintenance),
                dict(fast_artifact_sync),
                dict(context_event_delivery),
            )

    def run_startup_triggers() -> None:
        try:
            result = sidecar.run_context_triggers(trigger_name="service_reconcile", all_workspaces=True)
        except Exception as exc:
            result = {"status": "error", "trigger_name": "service_reconcile", "error_type": type(exc).__name__, "error": str(exc)}
        replace_worker_state(startup_triggers, result)

    def run_background_worker() -> None:
        run_startup_triggers()
        interval = background_maintenance_interval_seconds()
        # Startup reconciliation may have just materialized a large durable
        # backfill. Give the dispatcher an immediate first drain opportunity.
        next_wait_seconds = 1.0
        while True:
            woke_for_durable_work = (
                server.durable_work_wake_event.wait(next_wait_seconds)
            )
            if woke_for_durable_work:
                server.durable_work_wake_event.clear()
            if server.maintenance_stop_event.is_set():
                break
            cycle_started = time.monotonic()
            try:
                result = sidecar.run_background_maintenance_once()
            except Exception as exc:
                result = {"status": "error", "error_type": type(exc).__name__, "error": str(exc)}
            elapsed_seconds = max(0.0, time.monotonic() - cycle_started)
            next_wait_seconds = background_maintenance_next_delay_seconds(
                interval,
                elapsed_seconds,
                continuous_drain_recommended=bool(
                    result.get("continuous_drain_recommended", False)
                ),
                next_due_at_epoch=int(
                    result.get("next_due_at_epoch", 0) or 0
                ),
            )
            replace_worker_state(
                background_maintenance,
                {
                    **result,
                    "interval_seconds": interval,
                    "run_elapsed_seconds": elapsed_seconds,
                    "next_run_delay_seconds": next_wait_seconds,
                    "runs_in_sidecar_worker": True,
                },
            )

    def run_context_event_worker() -> None:
        next_wait_seconds = 1.0
        startup_reconcile_pending = True
        while True:
            if server.maintenance_stop_event.wait(next_wait_seconds):
                break
            cycle_started = time.monotonic()
            try:
                publication_reconcile = (
                    sidecar.reconcile_workspace_enabled_event_publications()
                    if startup_reconcile_pending
                    else {"status": "already_reconciled"}
                )
                startup_reconcile_pending = (
                    publication_reconcile.get("status") == "error"
                )
                result = sidecar.drain_context_event_outbox_once(limit=1)
            except Exception as exc:
                startup_reconcile_pending = True
                publication_reconcile = {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
                result = {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            next_wait_seconds = (
                1.0
                if bool(result.get("continuous_drain_recommended", False))
                else 5.0
            )
            replace_worker_state(
                context_event_delivery,
                {
                    **result,
                    "publication_reconcile": publication_reconcile,
                    "run_elapsed_seconds": max(
                        0.0,
                        time.monotonic() - cycle_started,
                    ),
                    "next_run_delay_seconds": next_wait_seconds,
                    "runs_in_durable_event_worker": True,
                },
            )
            # Event delivery may have materialized Route-neutral durable work.
            # Wake the generic maintenance dispatcher immediately instead of
            # making it wait for the next 300-second observation cadence.  The
            # signal contains no Route name and does not execute work itself.
            if context_event_delivery_should_wake_durable_work(result):
                server.durable_work_wake_event.set()
    def run_fast_artifact_sync_worker() -> None:
        interval = fast_artifact_sync_interval_seconds()
        while not server.maintenance_stop_event.wait(interval):
            try:
                result = sidecar.run_fast_artifact_sync_once()
            except Exception as exc:
                result = {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            replace_worker_state(
                fast_artifact_sync,
                {
                    **result,
                    "interval_seconds": interval,
                    "runs_in_sidecar_worker": True,
                    "contains_route_work": False,
                    "contains_llm_work": False,
                },
            )

    def run_collaboration_poll_worker() -> None:
        interval = collaboration_poll_interval_seconds()
        if interval <= 0:
            return
        while not server.maintenance_stop_event.wait(interval):
            try:
                sidecar.poll_collaboration_notifications()
            except Exception:
                pass
            try:
                sidecar.sync_conflict_presence(all_workspaces=True)
            except Exception:
                continue

    def run_client_auto_update_worker() -> None:
        if os.environ.get("SHARED_CONTEXT_DISABLE_CLIENT_AUTO_UPDATE", "").strip() in {"1", "true", "yes"}:
            return
        from .client_auto_updater import (
            CLIENT_AUTO_UPDATE_INTERVAL_SECONDS,
            CLIENT_AUTO_UPDATE_STARTUP_DELAY_SECONDS,
            check_and_apply_client_auto_update,
        )

        # Wait briefly on startup so Workbench (if open) leads; thereafter poll every 3 min
        if server.maintenance_stop_event.wait(CLIENT_AUTO_UPDATE_STARTUP_DELAY_SECONDS):
            return
        while not server.maintenance_stop_event.is_set():
            try:
                res = check_and_apply_client_auto_update(
                    home=sidecar.state.paths.home,
                    team_home=sidecar.state.paths.team_root,
                )
                if res.get("status") == "restarting":
                    return
            except Exception:
                pass
            if server.maintenance_stop_event.wait(CLIENT_AUTO_UPDATE_INTERVAL_SECONDS):
                return

    def route_get(path: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if path == "/desktop" or path.startswith("/desktop/"):
            return desktop_api.handle_get(path)
        if path == "/assist/status":
            return hook_ingress.status()
        if path == "/collaboration/pending":
            return sidecar.pending_collaboration_notifications()
        if path == "/health":
            base = sidecar.health()
            hook_governance = hook_ingress.metrics()
            hook_governance_status = str(hook_governance.get("status", "blocked"))
            assist_hook_status = (
                "ready"
                if hook_governance_status == "running"
                else "blocked"
                if hook_governance_status == "blocked"
                else "draining"
            )
            (
                startup,
                background,
                artifact_sync,
                event_delivery,
            ) = worker_state_snapshot()
            startup_status = str(startup.get("status", "pending"))
            maintenance_status = str(
                background.get("status", "pending")
            )
            artifact_sync_status = str(
                artifact_sync.get("status", "pending")
            )
            degraded = [
                status
                for status in (
                    startup_status,
                    maintenance_status,
                    artifact_sync_status,
                    str(event_delivery.get("status", "pending")),
                )
                if status in {"partial", "error"}
            ]
            if assist_hook_status == "blocked":
                overall_status = "error"
            elif assist_hook_status == "draining":
                overall_status = "partial"
            elif "error" in degraded:
                overall_status = "error"
            elif degraded:
                overall_status = "partial"
            else:
                overall_status = str(base.get("status", "ok"))
            return {
                **base,
                **sidecar_build_contract_payload(),
                "service_instance_id": service_instance_id,
                "service_pid": os.getpid(),
                "member_release_id": member_release_id,
                "status": overall_status,
                "startup_triggers": startup,
                "background_maintenance": background,
                "fast_artifact_sync": artifact_sync,
                "context_event_delivery": event_delivery,
                "assist_hook_runtime": {
                    "schema": "assist_hook_runtime_health.v1",
                    "status": assist_hook_status,
                    "accepting_new_hooks": bool(
                        hook_governance.get("accepting_new_hooks", False)
                    ),
                    "transport": "authenticated_local_http",
                    "endpoints": [
                        "/assist/turn-start",
                        "/assist/event",
                        "/assist/stop",
                        "/assist/status",
                    ],
                    "host_capabilities": [
                        host_adapter(agent_name).capability_report()
                        for agent_name in ("cursor", "codex", "claude-code", "antigravity", "codemaker")
                    ],
                    "governance": hook_governance,
                },
            }
        return {"status": "not_found", "path": path}

    def route_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if path == "/desktop" or path.startswith("/desktop/"):
            return desktop_api.handle_post(path, payload)
        if path == CONTROL_SHUTDOWN_PATH:
            service_pid = os.getpid()
            validate_shutdown_request(
                payload,
                expected_service=SIDECAR_SERVICE_NAME,
                expected_service_instance_id=service_instance_id,
                expected_service_pid=service_pid,
            )
            shutdown_fence = hook_ingress.prepare_shutdown(
                timeout_seconds=5.0
            )
            if shutdown_fence.get("status") != "ready":
                raise RuntimeError(
                    str(
                        shutdown_fence.get(
                            "reason",
                            "hook_governance_shutdown_fence_incomplete",
                        )
                    )
                )
            try:
                sidecar.clear_conflict_presence()
            except Exception:
                pass
            return shutdown_response_payload(
                service=SIDECAR_SERVICE_NAME,
                service_instance_id=service_instance_id,
                service_pid=service_pid,
            )
        if path == "/assist/turn-start":
            return hook_ingress.handle_native("turn_start", payload)
        if path == "/assist/event":
            modified = payload.get("modified_files") if isinstance(payload, dict) else None
            if isinstance(modified, list) and modified:
                try:
                    ws_hint = str(payload.get("workspace_path") or payload.get("cwd") or ".")
                    sidecar.record_agent_touched_files(ws_hint, [str(p) for p in modified if isinstance(p, str)])
                except Exception:
                    pass
            return hook_ingress.handle_native("observable_event", payload)
        if path == "/assist/stop":
            modified = payload.get("modified_files") if isinstance(payload, dict) else None
            if isinstance(modified, list) and modified:
                try:
                    ws_hint = str(payload.get("workspace_path") or payload.get("cwd") or ".")
                    sidecar.record_agent_touched_files(ws_hint, [str(p) for p in modified if isinstance(p, str)])
                except Exception:
                    pass
            return hook_ingress.handle_native("stop", payload)
        if path == "/assist/status":
            return hook_ingress.status(payload)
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
        if path == OWNER_NOTIFY_PATH:
            return sidecar.receive_owner_notification(
                payload.get("notification", {}) if isinstance(payload, dict) else {},
            )
        if path == OWNER_LAUNCH_CLI_PATH:
            return sidecar.handle_owner_cli_launch(
                payload if isinstance(payload, dict) else {},
            )
        if path == "/collaboration/action":
            return sidecar.handle_collaboration_popup_action(
                payload if isinstance(payload, dict) else {},
            )
        if path == "/collaboration/launch-finished":
            return sidecar.handle_collaboration_launch_finished(
                payload if isinstance(payload, dict) else {},
            )
        if path == "/conflicts/check":
            return sidecar.check_conflicts(
                workspace_path=str(payload.get("workspace_path") or "."),
                target_files=payload.get("target_files"),
                include_related_repos=bool(payload.get("include_related_repos", True)),
                include_stale=bool(payload.get("include_stale", False)),
                sync_first=bool(payload.get("sync_first", True)),
            )
        if path == "/conflicts/review":
            return sidecar.review_conflicts(
                workspace_path=str(payload.get("workspace_path") or "."),
                target_files=payload.get("target_files"),
                peers=payload.get("peers"),
                exchange_mode=str(payload.get("exchange_mode") or "auto"),
                goal=str(payload.get("goal") or ""),
                wait_seconds=float(payload.get("wait_seconds", 30.0) or 30.0),
                include_related_repos=bool(payload.get("include_related_repos", True)),
                include_stale=bool(payload.get("include_stale", False)),
                force_fanout=bool(payload.get("force_fanout", False)),
                trigger_source=str(payload.get("trigger_source") or "cli"),
            )
        if path == "/conflicts/status":
            return sidecar.get_conflict_review_status(
                str(payload.get("review_id") or ""),
                consume_payloads=bool(payload.get("consume_payloads", True)),
            )
        if path == "/conflicts/respond":
            return sidecar.respond_conflict_review(
                review_id=str(payload.get("review_id") or ""),
                response_mode=str(payload.get("response_mode") or "patch"),
                repo_key=str(payload.get("repo_key") or ""),
                workspace_id=str(payload.get("workspace_id") or ""),
                files=list(payload.get("files") or []),
                requester_user_id=str(payload.get("requester_user_id") or ""),
                requester_display_name=str(payload.get("requester_display_name") or ""),
                goal=str(payload.get("goal") or ""),
                note=str(payload.get("note") or ""),
                summary_text=str(payload.get("summary_text") or ""),
                remember_grant=bool(payload.get("remember_grant", False)),
                agent=str(payload.get("agent") or "codex"),
                dry_run=bool(payload.get("dry_run", False)),
            )
        return {"status": "not_found", "path": path}

    try:
        server = SidecarHTTPServer((host, port), JsonHandler)
    except Exception:
        ingress_stopped = hook_ingress.close()
        if ingress_stopped:
            owner_lock.release()
        else:
            threading.Thread(
                target=_release_owner_after_workers_stop,
                args=(hook_ingress, (), owner_lock),
                name="shared-context-sidecar-bind-owner-release",
                daemon=True,
            ).start()
        raise
    server.hook_ingress = hook_ingress
    server.desktop_api = desktop_api
    server.process_owner_lock = owner_lock
    server.auth_manager = auth_manager  # type: ignore[attr-defined]
    sidecar._bound_local_port = int(server.server_port)  # type: ignore[attr-defined]
    server.local_only_prefixes = ("/desktop/", "/desktop")  # type: ignore[attr-defined]
    server.stream_get_routes = {  # type: ignore[attr-defined]
        "/desktop/events": desktop_api.stream_events,
        "/desktop/team/handoff/media": desktop_api.stream_handoff_media,
    }
    server.local_only_paths = frozenset(
        {
            CONTROL_SHUTDOWN_PATH,
            "/collaboration/pending",
            "/collaboration/action",
            "/collaboration/launch-finished",
            "/conflicts/check",
            "/conflicts/review",
            "/conflicts/status",
            "/conflicts/respond",
        }
    )
    server.service_instance_id = service_instance_id  # type: ignore[attr-defined]
    server.route_get = route_get  # type: ignore[attr-defined]
    server.route_post = route_post  # type: ignore[attr-defined]
    shutdown_schedule_lock = threading.Lock()
    shutdown_scheduled = threading.Event()

    def after_response(path: str, result: dict[str, Any]) -> None:
        if path != CONTROL_SHUTDOWN_PATH:
            return
        validate_shutdown_response(
            result,
            expected_service=SIDECAR_SERVICE_NAME,
            expected_service_instance_id=service_instance_id,
            expected_service_pid=os.getpid(),
        )
        with shutdown_schedule_lock:
            if shutdown_scheduled.is_set():
                return
            shutdown_scheduled.set()
            threading.Thread(
                target=server.shutdown,
                name="shared-context-sidecar-control-shutdown",
                daemon=True,
            ).start()

    server.after_response = after_response  # type: ignore[attr-defined]
    server.owned_worker_threads.extend(
        (
            threading.Thread(
                target=run_background_worker,
                name="shared-context-background-maintenance",
                daemon=True,
            ),
            threading.Thread(
                target=run_context_event_worker,
                name="shared-context-durable-event-delivery",
                daemon=True,
            ),
            threading.Thread(
                target=run_fast_artifact_sync_worker,
                name="shared-context-fast-artifact-sync",
                daemon=True,
            ),
            threading.Thread(
                target=run_collaboration_poll_worker,
                name="shared-context-collaboration-poll",
                daemon=True,
            ),
            threading.Thread(
                target=run_client_auto_update_worker,
                name="shared-context-client-auto-updater",
                daemon=True,
            ),
        )
    )
    try:
        for worker in server.owned_worker_threads:
            worker.start()
    except Exception:
        server.server_close()
        raise
    return server


def background_maintenance_interval_seconds() -> int:
    raw = os.environ.get("SHARED_CONTEXT_BACKGROUND_MAINTENANCE_SECONDS", "300")
    try:
        return max(60, min(86400, int(raw)))
    except ValueError:
        return 300


def background_maintenance_next_delay_seconds(
    interval_seconds: float,
    run_elapsed_seconds: float,
    *,
    continuous_drain_recommended: bool = False,
    next_due_at_epoch: int = 0,
    now_epoch: float | None = None,
) -> float:
    """Keep the normal cadence while waking exactly for durable retries.

    Long-silence discovery remains governed by ``interval_seconds``.  Only a
    Route-owned durable task with an explicit ``next_due_at_epoch`` may wake
    the worker earlier, so a one-minute retry is not accidentally delayed by
    the five-minute maintenance cadence.
    """

    interval = max(0.01, float(interval_seconds))
    elapsed = max(0.0, float(run_elapsed_seconds))
    if continuous_drain_recommended:
        return min(2.0, interval)
    minimum_rest = min(60.0, interval)
    periodic_delay = max(minimum_rest, interval - elapsed)
    due_epoch = max(0, int(next_due_at_epoch or 0))
    if due_epoch <= 0:
        return periodic_delay
    current_epoch = time.time() if now_epoch is None else float(now_epoch)
    durable_delay = max(1.0, float(due_epoch) - current_epoch)
    return min(periodic_delay, durable_delay)


def context_event_delivery_should_wake_durable_work(
    result: dict[str, Any],
) -> bool:
    """Return whether event delivery may have committed generic Route work."""

    return any(
        str(item.get("status", "")) == "completed"
        or any(
            str(route.get("status", "")) == "ok"
            for route in item.get("route_results", [])
            if isinstance(route, dict)
        )
        for item in result.get("results", [])
        if isinstance(item, dict)
    )


def fast_artifact_sync_interval_seconds() -> int:
    raw = os.environ.get(
        "SHARED_CONTEXT_FAST_ARTIFACT_SYNC_SECONDS",
        "2",
    )
    try:
        return max(1, min(60, int(raw)))
    except ValueError:
        return 2


def collaboration_poll_interval_seconds() -> int:
    raw = os.environ.get(
        "SHARED_CONTEXT_COLLABORATION_POLL_SECONDS",
        "15",
    )
    try:
        parsed = int(raw)
    except ValueError:
        return 15
    if parsed <= 0:
        return 0
    return max(3, min(300, parsed))


def first_invalid_json_boolean(
    payload: dict[str, Any],
    field_names: tuple[str, ...],
) -> str:
    for field_name in field_names:
        if field_name in payload and not isinstance(payload[field_name], bool):
            return field_name
    return ""


def main(argv: list[str] | None = None) -> int:
    from ..contracts.llm_usage import configure_usage_home
    from ..contracts.paths import default_home

    parser = argparse.ArgumentParser(prog="shared-context-sidecar")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--home", default="")
    parser.add_argument("--team-home", default="")
    parser.add_argument("--token", default="")
    args = parser.parse_args(argv)
    configure_usage_home(Path(args.home) if args.home else default_home())
    server = make_sidecar_server(args.host, args.port, Path(args.home) if args.home else None, Path(args.team_home) if args.team_home else None, args.token)
    print(json.dumps({"status": "serving", "mode": "sidecar", "host": args.host, "port": args.port}, ensure_ascii=False), flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
