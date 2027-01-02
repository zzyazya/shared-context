"""Loopback-only Desktop Workbench Control API mounted on LocalSidecar HTTP server.

Strictly respects package boundaries: NEVER imports ``shared_context.central``.
All team queries go through ``LocalSidecar``'s authenticated ``HttpTeamBrokerClient``,
and host-only Broker controls run via the registered ``broker-host.json`` runtime.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http import HTTPStatus
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
from typing import Any, TYPE_CHECKING
from urllib.parse import parse_qs, quote, urlsplit

from ..contracts.change_bundle import is_change_bundle_media
from ..contracts.config import broker_url
from ..contracts.llm_transport import codex_cli_status, codemaker_hub_status
from ..contracts.llm_usage import usage_summary
from ..contracts.playbooks import WEB_IMPACT_SUMMARY_PATH
from ..contracts.utils import now_iso, to_plain
from ..contracts.work_intent import QUICK_LAUNCH_PROMPT_PREFIX
from .agent_launcher import VisibleAgentLauncher, copy_text_to_clipboard
from .agent_sessions import (
    extract_session_context_excerpt,
    list_recent_agent_sessions,
    resolve_local_session_detail,
)
from ..installer import (
    CODEMAKER_HOOK_FILENAME,
    CODEMAKER_HOOK_MARKER,
    SHARED_CONTEXT_MCP_BEGIN,
    SHARED_CONTEXT_MCP_NAME,
    antigravity_mcp_config_path,
    claude_code_hooks_config_path,
    codemaker_mcp_config_path,
    codex_hooks_config_path,
    codex_mcp_config_path,
    cursor_hooks_config_path,
    cursor_mcp_config_path,
    install_antigravity_mcp,
    install_claude_code_hooks,
    install_claude_code_mcp,
    install_codemaker_mcp,
    install_codex_hooks,
    install_codex_mcp_config,
    install_cursor_hooks,
    install_cursor_mcp,
    is_antigravity_hook_entry,
    is_antigravity_mcp_entry,
    is_codemaker_mcp_entry,
    is_shared_context_hook_command,
    read_json,
    uninstall_antigravity_hooks,
    uninstall_antigravity_mcp,
    uninstall_claude_code_hooks,
    uninstall_claude_code_mcp,
    uninstall_codemaker_mcp,
    uninstall_codex_hooks,
    uninstall_codex_mcp_config,
    uninstall_cursor_hooks,
    uninstall_cursor_mcp,
)
from ..maintenance import cleanup_plan, execute_cleanup
from ..member_settings import (
    list_member_models,
    member_settings_status,
    probe_cli_inference,
    probe_http_inference,
    save_member_settings,
)
from ..version import __version__
from .agent_launcher import detect_available_agents
from .central_client import BrokerHttpError, HttpTeamBrokerClient
from .change_bundle import extract_change_bundle, probe_extracted_change_bundle
from .help_service import switch_or_reset_local_account
from .state import repo_fingerprints_for_path
from .playbooks.anchor_health import (
    evaluate_playbooks_anchor_health,
    render_playbook_as_repo_skill,
    write_promoted_skill,
)
from .desktop_projections import (
    MEDIA_MIME_TYPES,
    ProjectionUnavailable,
    _call_project_web_resources,
    build_module_brief,
    fetch_source_content,
    list_authorized_projects,
    parse_design_outline,
    parse_excel_diff_markdown,
    project_designs_page,
    project_docs_page,
    project_handoff_content,
    project_inbox,
    project_member_items_page,
    project_methods_page,
    project_overview_data,
    project_workspace_data,
)

if TYPE_CHECKING:
    from .sidecar import LocalSidecar


MAX_PREVIEW_TEXT_BYTES = 512 * 1024
MAX_LOG_TAIL_LINES = 500
HOST_REGISTRATION_SCHEMA = "shared_context_broker_host.v1"
SUPPORTED_AGENTS = ("codex", "codemaker", "claude-code", "antigravity", "cursor")


class DesktopEventHub:
    """In-process fan-out hub powering ``GET /desktop/events`` Server-Sent Events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[dict[str, Any] | None]] = set()
        self._closed = False
        self._seq = 0

    def subscribe(self) -> queue.Queue[dict[str, Any] | None]:
        q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=128)
        with self._lock:
            if self._closed:
                q.put_nowait(None)
                return q
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def publish(self, event_type: str, data: dict[str, Any]) -> int:
        with self._lock:
            if self._closed:
                return 0
            self._seq += 1
            envelope = {
                "id": self._seq,
                "event": str(event_type or "message"),
                "data": dict(data),
                "ts": now_iso(),
            }
            targets = list(self._subscribers)
        delivered = 0
        for q in targets:
            try:
                q.put_nowait(envelope)
                delivered += 1
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(envelope)
                    delivered += 1
                except queue.Empty:
                    pass
        return delivered

    def close(self) -> None:
        with self._lock:
            self._closed = True
            targets = list(self._subscribers)
            self._subscribers.clear()
        for q in targets:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except queue.Empty:
                    pass


def _manager_root() -> Path:
    configured = os.environ.get("QZ_MCP_HOME", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share"))
    return local / "QZ" / "Mcp"


def _agent_home() -> Path:
    configured = os.environ.get("SHARED_CONTEXT_AGENT_HOME", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path.home()


def _read_broker_host_registration() -> dict[str, Any] | None:
    reg_path = _manager_root() / "broker-host.json"
    if not reg_path.is_file():
        return None
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != HOST_REGISTRATION_SCHEMA:
        return None
    home = Path(str(data.get("home") or "")).expanduser()
    team_home = Path(str(data.get("team_home") or "")).expanduser()
    python_exe = Path(str(data.get("python") or "")).expanduser()
    source_root = Path(str(data.get("source_root") or "")).expanduser()
    if not home.is_dir() or not team_home.is_dir() or not python_exe.is_file() or not source_root.is_dir():
        return None
    central_url = ""
    port = 8766
    try:
        cfg = json.loads((home / "config.json").read_text(encoding="utf-8-sig"))
        central_url = str((cfg.get("central") or {}).get("url") or "").strip()
        parsed = urlsplit(central_url)
        if parsed.port:
            port = int(parsed.port)
    except (OSError, ValueError):
        pass
    return {
        "registration_path": str(reg_path),
        "python": str(python_exe),
        "source_root": str(source_root),
        "home": str(home),
        "team_home": str(team_home),
        "bind_host": str(data.get("bind_host") or "0.0.0.0"),
        "central_url": central_url,
        "port": port,
    }


def _tail_file_lines(path: Path, max_lines: int = 120) -> list[str]:
    count = max(1, min(int(max_lines or 120), MAX_LOG_TAIL_LINES))
    if not path.is_file():
        return []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return [line.rstrip("\r\n") for line in deque(fh, maxlen=count)]
    except OSError:
        return []


def _has_nested_shared_hook(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        data = read_json(path, {})
    except (OSError, ValueError):
        return False
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return False
    for items in hooks.values():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            nested = item.get("hooks")
            if isinstance(nested, list):
                if any(isinstance(h, dict) and is_shared_context_hook_command(h.get("command")) for h in nested):
                    return True
            elif is_shared_context_hook_command(item.get("command")):
                return True
    return False


def _has_flat_shared_hook(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        data = read_json(path, {})
    except (OSError, ValueError):
        return False
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return False
    for items in hooks.values():
        if isinstance(items, list) and any(
            isinstance(item, dict) and is_shared_context_hook_command(item.get("command"))
            for item in items
        ):
            return True
    return False


class DesktopControlApi:
    """Controller implementing ``/desktop/*`` routes on the local Sidecar HTTP server."""

    def __init__(self, sidecar: LocalSidecar):
        self.sidecar = sidecar
        self.paths = sidecar.paths
        self.events = DesktopEventHub()
        self._ref_lock = threading.Lock()
        self._references: OrderedDict[tuple[str, str], tuple[str, Any, Any]] = OrderedDict()
        self._bundle_probe_cache: dict[str, dict[str, Any]] = {}
        self._cache_lock = threading.Lock()
        self._projects_cache: tuple[float, dict[str, dict[str, Any]]] | None = None
        self._env_probe_cache: tuple[float, str, dict[str, Any]] | None = None

    def _invalidate_projects_cache(self) -> None:
        with self._cache_lock:
            self._projects_cache = None

    def _invalidate_env_probe_cache(self) -> None:
        with self._cache_lock:
            self._env_probe_cache = None

    def _remember_references(self, project_id: str, refs: dict[str, tuple[str, Any, Any]]) -> None:
        if not refs:
            return
        with self._ref_lock:
            for identifier, ref in refs.items():
                key = (project_id, identifier)
                if key in self._references:
                    self._references.move_to_end(key)
                self._references[key] = ref
            while len(self._references) > 8000:
                self._references.popitem(last=False)

    def _get_authorized_projects(
        self,
        call: Any,
        *,
        force_refresh: bool = False,
        ttl_seconds: float = 15.0,
    ) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        if not force_refresh:
            with self._cache_lock:
                cached = self._projects_cache
                if cached is not None and (now - cached[0]) < ttl_seconds:
                    return cached[1]
        projects = list_authorized_projects(call)
        with self._cache_lock:
            self._projects_cache = (time.monotonic(), projects)
        return projects

    # ------------------------------------------------------------------
    # Route Dispatch
    # ------------------------------------------------------------------
    def handle_get(self, raw_path: str) -> dict[str, Any]:
        parsed = urlsplit(raw_path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query, max_num_fields=16)

        def q(name: str, default: str = "") -> str:
            values = qs.get(name)
            return str(values[0]) if values else default

        if path == "/desktop/bootstrap":
            force = q("force", "0") in {"1", "true", "yes"}
            return self.bootstrap(force=force)
        if path == "/desktop/agents":
            return {"status": "ok", "agents": self.inspect_agents()}
        if path == "/desktop/policies":
            return self.get_policies()
        if path == "/desktop/llm-settings":
            return self.get_llm_settings()
        if path == "/desktop/workspaces":
            return self.get_workspaces()
        if path == "/desktop/notifications":
            include_all = q("all", "0") in {"1", "true", "yes"}
            return self.get_notifications(include_all=include_all)
        if path == "/desktop/logs":
            target = q("target", "sidecar").strip().lower()
            try:
                lines = int(q("lines", "120") or 120)
            except ValueError:
                lines = 120
            return self.get_logs(target=target, lines=lines)
        if path == "/desktop/host/status":
            include_endpoints = q("endpoints", "0") in {"1", "true", "yes"}
            return self.host_status(include_endpoints=include_endpoints)
        if path == "/desktop/team/projects":
            return self.team_projects(force_refresh=q("refresh", "0") in {"1", "true", "yes"})
        if path == "/desktop/team/projects/manage":
            return self.team_projects_manage()
        if path == "/desktop/account/users":
            return self.account_users()
        if path == "/desktop/team/overview":
            return self.team_overview(
                project_id=q("project"),
                force_refresh=q("refresh", "0") in {"1", "true", "yes"},
            )
        if path == "/desktop/team/docs":
            try:
                offset = int(q("offset", "0") or 0)
            except ValueError:
                offset = 0
            try:
                limit = int(q("limit", "30") or 30)
            except ValueError:
                limit = 30
            return self.team_docs(
                project_id=q("project"),
                query=q("q")[:160],
                resource_type=q("type")[:64],
                owner_user_id=q("owner")[:64],
                include_archived=q("include_archived", "0") in {"1", "true", "yes"},
                offset=offset,
                limit=limit,
            )
        if path == "/desktop/team/designs":
            try:
                offset = int(q("offset", "0") or 0)
            except ValueError:
                offset = 0
            try:
                limit = int(q("limit", "30") or 30)
            except ValueError:
                limit = 30
            return self.team_designs(
                project_id=q("project"),
                query=q("q")[:160],
                context_filter=q("context")[:64],
                owner_user_id=q("owner")[:64],
                include_archived=q("include_archived", "0") in {"1", "true", "yes"},
                offset=offset,
                limit=limit,
            )
        if path == "/desktop/team/methods":
            try:
                offset = int(q("offset", "0") or 0)
            except ValueError:
                offset = 0
            try:
                limit = int(q("limit", "30") or 30)
            except ValueError:
                limit = 30
            return self.team_methods(
                project_id=q("project"),
                query=q("q")[:160],
                kind=q("kind")[:64],
                mine_only=q("mine_only", "0") in {"1", "true", "yes"},
                owner_user_id=q("owner")[:64],
                offset=offset,
                limit=limit,
            )
        if path == "/desktop/team/members":
            try:
                offset = int(q("offset", "0") or 0)
            except ValueError:
                offset = 0
            try:
                limit = int(q("limit", "20") or 20)
            except ValueError:
                limit = 20
            return self.team_members(
                project_id=q("project"),
                member_user_id=q("user")[:64],
                kind=q("kind", "all")[:32],
                query=q("q")[:160],
                offset=offset,
                limit=limit,
            )
        if path == "/desktop/team/workspace":
            return self.team_workspace(project_id=q("project"), query=q("q")[:160])
        if path == "/desktop/team/source":
            return self.team_source(
                project_id=q("project"),
                item_id=q("id"),
                playbook_id=q("playbook_id")[:128],
            )
        if path == "/desktop/team/inbox":
            try:
                offset = int(q("offset", "0") or 0)
            except ValueError:
                offset = 0
            try:
                limit = int(q("limit", "50") or 50)
            except ValueError:
                limit = 50
            return self.team_inbox(
                status_filter=q("status")[:32],
                query=q("q")[:160],
                offset=offset,
                limit=limit,
                summary_only=q("summary_only", "0") in {"1", "true", "yes"},
                direction=q("direction", "received")[:16],
                has_replies=q("has_replies", "0") in {"1", "true", "yes"},
                archived=q("archived", "active")[:16],
            )
        if path == "/desktop/team/handoff/detail":
            return self.team_handoff_detail(handoff_id=q("handoff_id"))
        if path == "/desktop/team/handoff/bundle-preview":
            return self.team_handoff_bundle_preview(handoff_id=q("handoff_id"))
        if path == "/desktop/team/handoff/bundle-probe":
            return self.team_handoff_bundle_probe(handoff_id=q("handoff_id"))
        if path == "/desktop/team/changes":
            return self.team_changes(
                project_id=q("project"),
                all_repos=q("all_repos", "0") in {"1", "true", "yes"},
                user_filter=q("user")[:32],
                repo_filter=q("repo")[:128],
                include_stale=q("include_stale", "1") not in {"0", "false", "no"},
                summary_only=q("summary_only", "0") in {"1", "true", "yes"},
            )
        if path == "/desktop/team/brief":
            return self.team_brief(project_id=q("project"), module=q("module")[:120])
        if path == "/desktop/team/diagnostics":
            return self.team_diagnostics()
        if path == "/desktop/team/planes/status":
            return self.team_planes_status()
        if path == "/desktop/team/methods/stale-summary":
            return self.team_methods_stale_summary(
                project_id=q("project"),
                limit=int(q("limit", "10") or 10),
            )
        if path == "/desktop/value-summary":
            try:
                days = int(q("days", "7") or 7)
            except ValueError:
                days = 7
            return self.value_summary(days=days)
        if path == "/desktop/quick-launch/options":
            try:
                limit = int(q("limit", "20") or 20)
            except ValueError:
                limit = 20
            return self.quick_launch_options(
                agent=q("agent", "codex")[:32],
                project_id=q("project")[:128],
                workspace_path=q("workspace_path")[:512],
                limit=limit,
            )
        return {"status": "not_found", "path": path}

    def handle_post(self, raw_path: str, payload: dict[str, Any]) -> dict[str, Any]:
        path = urlsplit(raw_path).path.rstrip("/") or "/"
        body = payload if isinstance(payload, dict) else {}

        if path == "/desktop/onboarding":
            return self.onboarding(body)
        if path == "/desktop/profile":
            return self.update_profile(body)
        if path == "/desktop/account/rename":
            return self.rename_account(body)
        if path == "/desktop/account/switch":
            return self.switch_account(body)
        if path == "/desktop/agents":
            return self.manage_agents(body)
        if path == "/desktop/policies":
            return self.update_policies(body)
        if path == "/desktop/llm-settings":
            return self.manage_llm_settings(body)
        if path == "/desktop/workspaces":
            return self.manage_workspaces(body)
        if path == "/desktop/notifications/action":
            return self.notification_action(body)
        if path == "/desktop/cleanup":
            return self.local_cleanup(body)
        if path == "/desktop/quick-launch":
            return self.quick_launch(body)
        if path == "/desktop/host/action":
            return self.host_action(body)
        if path == "/desktop/team/inbox/status":
            return self.team_inbox_status(body)
        if path == "/desktop/team/inbox/archive":
            return self.team_inbox_archive(body)
        if path == "/desktop/team/inbox/reply":
            return self.team_inbox_reply(body)
        if path == "/desktop/team/inbox/launch-cli":
            return self.team_inbox_launch_cli(body)
        if path == "/desktop/team/projects/manage":
            return self.team_projects_manage_action(body)
        if path == "/desktop/team/changes/mutate":
            return self.team_changes_mutate(body)
        if path == "/desktop/team/conflicts/check":
            return self.sidecar.check_conflicts(
                workspace_path=str(body.get("workspace_path") or "."),
                target_files=body.get("target_files"),
                include_related_repos=bool(body.get("include_related_repos", True)),
                include_stale=bool(body.get("include_stale", False)),
                sync_first=bool(body.get("sync_first", True)),
            )
        if path == "/desktop/team/conflicts/review":
            return self.sidecar.review_conflicts(
                workspace_path=str(body.get("workspace_path") or "."),
                target_files=body.get("target_files"),
                peers=body.get("peers"),
                exchange_mode=str(body.get("exchange_mode") or "auto"),
                goal=str(body.get("goal") or ""),
                wait_seconds=float(body.get("wait_seconds", 30.0) or 30.0),
                include_related_repos=bool(body.get("include_related_repos", True)),
                include_stale=bool(body.get("include_stale", False)),
                force_fanout=bool(body.get("force_fanout", False)),
                trigger_source="desktop_workbench",
            )
        if path == "/desktop/team/conflicts/status":
            return self.sidecar.get_conflict_review_status(
                str(body.get("review_id") or ""),
                consume_payloads=bool(body.get("consume_payloads", True)),
            )
        if path == "/desktop/team/conflicts/respond":
            return self.sidecar.respond_conflict_review(
                review_id=str(body.get("review_id") or ""),
                response_mode=str(body.get("response_mode") or "patch"),
                repo_key=str(body.get("repo_key") or ""),
                workspace_id=str(body.get("workspace_id") or ""),
                files=list(body.get("files") or []),
                requester_user_id=str(body.get("requester_user_id") or ""),
                requester_display_name=str(body.get("requester_display_name") or ""),
                goal=str(body.get("goal") or ""),
                note=str(body.get("note") or ""),
                summary_text=str(body.get("summary_text") or ""),
                remember_grant=bool(body.get("remember_grant", False)),
                agent=str(body.get("agent") or "codex"),
                allow_ai_fallback=bool(body.get("allow_ai_fallback", False)),
                dry_run=bool(body.get("dry_run", False)),
            )
        if path == "/desktop/team/feedback":
            return self.team_feedback(body)
        if path == "/desktop/team/design/action":
            return self.team_design_action(body)
        if path == "/desktop/team/methods/action":
            return self.team_methods_action(body)
        if path == "/desktop/team/methods/export-skill":
            return self.team_methods_export_skill(body)
        if path == "/desktop/team/methods/check-anchors":
            return self.team_methods_check_anchors(body)
        if path == "/desktop/playbooks/distill":
            return self.distill_playbooks(body)
        if path == "/desktop/team/planes/reindex":
            return self.team_planes_reindex(body)
        if path == "/desktop/team/planes/reset":
            return self.team_planes_reset(body)
        return {"status": "not_found", "path": path}

    # ------------------------------------------------------------------
    # Streamed GET routes (SSE + Verified Media Streaming)
    # ------------------------------------------------------------------
    def stream_events(self, handler: Any, _payload: dict[str, Any]) -> None:
        sub = self.events.subscribe()
        try:
            handler.send_response(HTTPStatus.OK.value)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-cache")
            handler.send_header("Connection", "keep-alive")
            handler.send_header("X-Accel-Buffering", "no")
            handler.end_headers()

            pending = self.sidecar.collaboration.store.list_notifications(pending_only=True)
            hello = json.dumps(
                {
                    "status": "connected",
                    "unread_notifications": len(pending),
                    "ts": now_iso(),
                },
                ensure_ascii=False,
            )
            handler.wfile.write(f"event: connected\ndata: {hello}\n\n".encode("utf-8"))
            handler.wfile.flush()

            while True:
                try:
                    msg = sub.get(timeout=15.0)
                except queue.Empty:
                    handler.wfile.write(b": heartbeat\n\n")
                    handler.wfile.flush()
                    continue
                if msg is None:
                    break
                encoded = json.dumps(to_plain(msg["data"]), ensure_ascii=False)
                chunk = (
                    f"id: {msg['id']}\n"
                    f"event: {msg['event']}\n"
                    f"data: {encoded}\n\n"
                ).encode("utf-8")
                handler.wfile.write(chunk)
                handler.wfile.flush()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            handler.close_connection = True
        finally:
            self.events.unsubscribe(sub)

    def stream_handoff_media(self, handler: Any, _payload: dict[str, Any]) -> None:
        qs = parse_qs(urlsplit(handler.path).query, max_num_fields=8)
        handoff_id = str((qs.get("handoff_id") or [""])[0]).strip()
        media_id = str((qs.get("media_id") or [""])[0]).strip()
        if not handoff_id or not media_id:
            handler._send({"status": "invalid_request", "reason": "handoff_id_and_media_id_required"}, HTTPStatus.BAD_REQUEST)
            return
        try:
            call = self._broker_caller()
            entry = call("/work-intents/read", {"handoff_id": handoff_id})
        except Exception as exc:
            handler._send({"status": "unavailable", "error": str(exc)}, HTTPStatus.SERVICE_UNAVAILABLE)
            return
        intent = entry.get("intent") if isinstance(entry, dict) else None
        if entry.get("status") != "ok" or not isinstance(intent, dict):
            handler._send({"status": "not_found", "reason": "handoff_not_found"}, HTTPStatus.NOT_FOUND)
            return
        attachment = next(
            (row for row in (intent.get("media") or []) if isinstance(row, dict) and row.get("media_id") == media_id),
            None,
        )
        if not attachment:
            handler._send({"status": "not_found", "reason": "media_not_found"}, HTTPStatus.NOT_FOUND)
            return
        file_name = str(attachment.get("file_name") or "")
        mime = MEDIA_MIME_TYPES.get(Path(file_name).suffix.lower())
        size = int(attachment.get("size_bytes") or 0)
        if not mime or not 0 < size <= 256 * 1024 * 1024:
            handler._send({"status": "invalid_request", "reason": "unsupported_media_type_or_size"}, HTTPStatus.BAD_REQUEST)
            return

        cache_root = self.paths.cache / "desktop-media"
        suffix = Path(file_name).suffix.casefold()
        cached_path = cache_root / f"{media_id}{suffix}"
        if not (cached_path.is_file() and cached_path.stat().st_size == size):
            cache_root.mkdir(parents=True, exist_ok=True)
            team = self._require_http_team()
            dl = team.download_work_handoff_media(handoff_id, attachment, cache_root)
            if dl.get("status") != "ok" or not dl.get("local_path"):
                handler._send({"status": "unavailable", "reason": "media_download_failed"}, HTTPStatus.BAD_GATEWAY)
                return
            cached_path = Path(str(dl["local_path"]))

        actual_size = cached_path.stat().st_size
        first, last = 0, actual_size - 1
        partial = handler.headers.get("Range", "") if mime.startswith("video/") else ""
        if partial:
            match = re.fullmatch(r"bytes=(\d{0,16})-(\d{0,16})", partial)
            start, end = match.groups() if match else ("", "")
            first = int(start) if start else max(0, actual_size - int(end or 0))
            last = min(actual_size - 1, int(end)) if start and end else actual_size - 1
            if first > last or first >= actual_size:
                handler.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE.value)
                handler.send_header("Content-Range", f"bytes */{actual_size}")
                handler.end_headers()
                return
        try:
            with cached_path.open("rb") as fh:
                fh.seek(first)
                handler.send_response(HTTPStatus.PARTIAL_CONTENT.value if partial else HTTPStatus.OK.value)
                if mime.startswith("video/"):
                    handler.send_header("Accept-Ranges", "bytes")
                if partial:
                    handler.send_header("Content-Range", f"bytes {first}-{last}/{actual_size}")
                handler.send_header("Content-Type", mime)
                handler.send_header("Content-Length", str(last - first + 1))
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("X-Content-Type-Options", "nosniff")
                handler.end_headers()
                remaining = last - first + 1
                while remaining > 0:
                    chunk = fh.read(min(remaining, 256 * 1024))
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                    remaining -= len(chunk)
                handler.wfile.flush()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            handler.close_connection = True

    # ------------------------------------------------------------------
    # Local Control Implementations
    # ------------------------------------------------------------------
    def _central_health_summary(self) -> dict[str, Any]:
        url = broker_url(self.sidecar.runtime_config)
        if not url:
            return {"configured": False, "url": "", "reachable": False, "status": "not_configured"}
        team = self.sidecar.team
        if not isinstance(team, HttpTeamBrokerClient):
            return {"configured": True, "url": url, "reachable": False, "status": "disabled"}
        health = team.health(timeout=1.2)
        reachable = health.get("status") in {"ok", "partial"}
        return {
            "configured": True,
            "url": url,
            "reachable": reachable,
            "status": str(health.get("status") or "unknown"),
            "version": str(health.get("package_version") or ""),
            "reason": str(health.get("reason") or ""),
        }

    def bootstrap(self, *, force: bool = False) -> dict[str, Any]:
        identity = self.sidecar.state.get_identity()
        device = self.sidecar.state.get_device()
        policies = self.sidecar.state.get_policies()
        host_reg = _read_broker_host_registration()
        pending = self.sidecar.collaboration.store.list_notifications(pending_only=True)
        workspaces = [to_plain(w) for w in self.sidecar.state.list_workspaces()]
        llm_settings = member_settings_status(self.paths.root)
        api_protocol = str(llm_settings.get("api_protocol") or "")
        hub_ep = (
            llm_settings.get("endpoint")
            if api_protocol == "codemaker_hub" and llm_settings.get("endpoint")
            else None
        )
        probe_key = f"{api_protocol}|{hub_ep or ''}|{len(workspaces)}"
        now = time.monotonic()
        probes: dict[str, Any] | None = None
        if not force:
            with self._cache_lock:
                cached = self._env_probe_cache
                if cached is not None and cached[1] == probe_key and (now - cached[0]) < 30.0:
                    probes = cached[2]
        if probes is None:
            def _probe_hub() -> dict[str, Any]:
                if api_protocol != "codemaker_hub" and not hub_ep:
                    return {"status": "unchecked", "reason": "lazy_probe_skipped"}
                return (
                    codemaker_hub_status(hub_ep, timeout=0.6)
                    if hub_ep
                    else codemaker_hub_status(timeout=0.6)
                )

            with ThreadPoolExecutor(max_workers=4) as pool:
                f_central = pool.submit(self._central_health_summary)
                f_agents = pool.submit(self.inspect_agents)
                f_cli = pool.submit(codex_cli_status)
                f_hub = pool.submit(_probe_hub)
                probes = {
                    "central": f_central.result(),
                    "agents": f_agents.result(),
                    "codex_cli": f_cli.result(),
                    "codemaker_hub": f_hub.result(),
                }
            with self._cache_lock:
                self._env_probe_cache = (time.monotonic(), probe_key, probes)

        return {
            "status": "ok",
            "version": __version__,
            "ctx_home": str(self.paths.root),
            "team_home": str(self.paths.team_root),
            "sidecar_port": int(getattr(self.sidecar, "_bound_local_port", 0) or 0),
            "identity": (
                {
                    "exists": True,
                    "user_id": identity.user_id,
                    "display_name": identity.display_name,
                    "job_title": identity.job_title,
                    "team_id": identity.team_id,
                    "local_device_id": identity.local_device_id,
                }
                if identity is not None
                else {"exists": False, "user_id": "", "display_name": "", "job_title": "", "team_id": "", "local_device_id": ""}
            ),
            "device": to_plain(device) if device is not None else None,
            "central": probes["central"],
            "is_broker_host": host_reg is not None,
            "broker_host": (
                {
                    "is_host": True,
                    "central_url": host_reg["central_url"],
                    "bind_host": host_reg["bind_host"],
                    "port": host_reg["port"],
                    "home": host_reg["home"],
                    "team_home": host_reg["team_home"],
                }
                if host_reg is not None
                else {"is_host": False}
            ),
            "policies": to_plain(policies),
            "llm_settings": llm_settings,
            "codex_cli": probes["codex_cli"],
            "codemaker_hub": probes["codemaker_hub"],
            "agents": probes["agents"],
            "workspaces": workspaces,
            "unread_notifications": len(pending),
            "local_llm_usage": usage_summary(self.paths.root, include_plugin=True, days=1),
        }

    def onboarding(self, body: dict[str, Any]) -> dict[str, Any]:
        user_id = str(body.get("user_id") or "").strip()
        display_name = str(body.get("display_name") or "").strip()
        job_title = str(body.get("job_title") or "").strip()
        team_id = str(body.get("team_id") or "").strip()
        confirm_shared = bool(body.get("confirm_shared_user_id", False))
        selected_agents = body.get("agents")
        workspace_path = str(body.get("workspace_path") or "").strip()

        existing = self.sidecar.state.get_identity()
        if existing is not None and not user_id:
            user_id = existing.user_id

        identity_result = self.sidecar.setup_identity(
            user_id=user_id,
            display_name=display_name,
            team_id=team_id,
            job_title=job_title,
            confirm_shared_user_id=confirm_shared,
        )
        if identity_result.get("status") not in {"ready", "partial"}:
            return identity_result

        # Best-effort sync of display_name / job_title to Broker member profile.
        if (display_name or job_title) and isinstance(self.sidecar.team, HttpTeamBrokerClient):
            try:
                self.sidecar.refresh_identity_binding()
                profile_args: dict[str, str] = {}
                if display_name:
                    profile_args["display_name"] = display_name
                if job_title:
                    profile_args["job_title"] = job_title
                self.sidecar.team.register_member_profile(**profile_args)
            except Exception:
                pass

        agent_results: list[dict[str, Any]] = []
        if isinstance(selected_agents, list):
            for raw_target in selected_agents:
                target = str(raw_target or "").strip().lower()
                if target in SUPPORTED_AGENTS:
                    agent_results.append(
                        self.manage_agents(
                            {
                                "target": target,
                                "action": "install",
                                "workspace_path": workspace_path,
                            }
                        )
                    )

        workspace_result: dict[str, Any] | None = None
        if workspace_path:
            workspace_result = self.sidecar.setup_workspace(
                workspace_path=workspace_path,
                confirmed_by_user=True,
                opened_by_agent="desktop_workbench",
            )

        self._invalidate_projects_cache()
        self._invalidate_env_probe_cache()
        self.events.publish("state_changed", {"scope": "onboarding"})
        return {
            "status": "ok",
            "identity_result": identity_result,
            "agent_results": agent_results,
            "workspace_result": workspace_result,
            "bootstrap": self.bootstrap(force=True),
        }

    def update_profile(self, body: dict[str, Any]) -> dict[str, Any]:
        identity = self.sidecar.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "reason": "local_identity_missing"}
        display_name = str(body.get("display_name") or "").strip()
        job_title = str(body.get("job_title") or "").strip()
        updated = self.sidecar.state.register_identity(
            identity.user_id,
            display_name=display_name or identity.display_name,
            team_id=identity.team_id,
            job_title=job_title or identity.job_title,
        )
        broker_synced = False
        if isinstance(self.sidecar.team, HttpTeamBrokerClient):
            try:
                self.sidecar.refresh_identity_binding()
                profile_args: dict[str, str] = {}
                if updated.display_name:
                    profile_args["display_name"] = updated.display_name
                if updated.job_title:
                    profile_args["job_title"] = updated.job_title
                if profile_args:
                    res = self.sidecar.team.register_member_profile(**profile_args)
                    broker_synced = res.get("status") == "ok"
            except Exception:
                broker_synced = False
        self.events.publish("state_changed", {"scope": "profile"})
        return {
            "status": "ok",
            "identity": to_plain(updated),
            "broker_synced": broker_synced,
        }

    def account_users(self) -> dict[str, Any]:
        try:
            call = self._broker_caller()
            data = call("/identity/users", {})
        except ProjectionUnavailable as exc:
            return {
                "status": "unavailable",
                "error": str(exc),
                "viewer": self._viewer_user_id(),
                "is_admin": False,
                "users": [],
            }
        return {
            "status": str(data.get("status") or "ok"),
            "viewer": str(data.get("viewer") or self._viewer_user_id()),
            "is_admin": bool(data.get("is_admin", False)),
            "users": [u for u in (data.get("users") or []) if isinstance(u, dict)],
        }

    def rename_account(self, body: dict[str, Any]) -> dict[str, Any]:
        new_user_id = str(body.get("new_user_id") or "").strip()
        target_user_id = str(body.get("target_user_id") or body.get("old_user_id") or "").strip()
        dry_run = bool(body.get("dry_run", False))
        res = self.sidecar.rename_account(
            new_user_id,
            target_user_id=target_user_id,
            dry_run=dry_run,
        )
        if not dry_run and res.get("status") == "ok":
            self._invalidate_projects_cache()
            self._invalidate_env_probe_cache()
            self.events.publish(
                "state_changed",
                {
                    "scope": "onboarding",
                    "action": "account_renamed",
                    "old_user_id": res.get("old_user_id", ""),
                    "new_user_id": res.get("new_user_id", ""),
                },
            )
        return res

    def switch_account(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "preview").strip().lower()
        new_user_id = str(body.get("new_user_id") or "").strip()
        new_display_name = str(body.get("new_display_name") or "").strip()
        new_job_title = str(body.get("new_job_title") or "").strip()
        plan_digest = str(body.get("plan_digest") or "").strip()
        if action == "preview":
            return switch_or_reset_local_account(
                self.sidecar,
                mode="switch_account",
                new_user_id=new_user_id,
                new_display_name=new_display_name,
                new_job_title=new_job_title,
                confirmed_by_user=False,
                restart_sidecar=False,
            )
        if action == "apply":
            return switch_or_reset_local_account(
                self.sidecar,
                mode="switch_account",
                new_user_id=new_user_id,
                new_display_name=new_display_name,
                new_job_title=new_job_title,
                confirmed_by_user=body.get("confirmed") is True,
                plan_digest=plan_digest,
                restart_sidecar=False,
            )
        return {"status": "invalid_request", "reason": "account_switch_action_invalid"}

    def inspect_agents(self) -> list[dict[str, Any]]:
        home = _agent_home()
        detected_cli = {
            str(item.get("agent") or ""): item
            for item in detect_available_agents()
            if isinstance(item, dict)
        }
        enabled_workspaces = [w for w in self.sidecar.state.list_workspaces() if w.enabled and w.root_path]

        # 1. Codex
        codex_mcp_path = codex_mcp_config_path(home)
        codex_hook_path = codex_hooks_config_path(home)
        codex_mcp_installed = False
        if codex_mcp_path.is_file():
            try:
                text = codex_mcp_path.read_text(encoding="utf-8-sig")
                codex_mcp_installed = (
                    SHARED_CONTEXT_MCP_BEGIN in text
                    or f"[mcp_servers.{SHARED_CONTEXT_MCP_NAME}]" in text
                    or f'[mcp_servers."{SHARED_CONTEXT_MCP_NAME}"]' in text
                )
            except OSError:
                pass
        codex_hook_installed = _has_nested_shared_hook(codex_hook_path)
        codex_cli_info = detected_cli.get("codex") or {}

        # 2. CodeMaker
        cm_mcp_path = codemaker_mcp_config_path(home)
        cm_hook_path = cm_mcp_path.with_name(CODEMAKER_HOOK_FILENAME)
        cm_mcp_installed = False
        if cm_mcp_path.is_file():
            try:
                cm_data = read_json(cm_mcp_path, {})
                cm_entry = (cm_data.get("mcp") or {}).get(SHARED_CONTEXT_MCP_NAME) if isinstance(cm_data, dict) else None
                cm_mcp_installed = is_codemaker_mcp_entry(cm_entry)
            except (OSError, ValueError):
                pass
        cm_hook_installed = False
        if cm_hook_path.is_file():
            try:
                cm_hook_installed = CODEMAKER_HOOK_MARKER in cm_hook_path.read_text(encoding="utf-8")
            except OSError:
                pass
        cm_cli_info = detected_cli.get("codemaker") or {}
        cm_detected = bool(cm_cli_info.get("cli_available")) or (home / ".codemaker").is_dir()

        # 3. Claude Code
        cc_hook_path = claude_code_hooks_config_path(home)
        cc_hook_installed = _has_nested_shared_hook(cc_hook_path)
        cc_mcp_paths: list[str] = []
        cc_mcp_installed = False
        for ws in enabled_workspaces:
            candidate = Path(ws.root_path) / ".mcp.json"
            if candidate.is_file():
                try:
                    data = read_json(candidate, {})
                    if isinstance(data, dict) and SHARED_CONTEXT_MCP_NAME in (data.get("mcpServers") or {}):
                        cc_mcp_installed = True
                        cc_mcp_paths.append(str(candidate))
                except (OSError, ValueError):
                    pass
        cc_cli_info = detected_cli.get("claude-code") or {}
        cc_detected = bool(cc_cli_info.get("cli_available")) or (home / ".claude").is_dir()

        # 4. Antigravity
        ag_mcp_path = antigravity_mcp_config_path(home)
        ag_hook_path = ag_mcp_path.with_name("hooks.json")
        ag_mcp_installed = False
        if ag_mcp_path.is_file():
            try:
                ag_data = read_json(ag_mcp_path, {})
                ag_entry = (ag_data.get("mcpServers") or {}).get(SHARED_CONTEXT_MCP_NAME) if isinstance(ag_data, dict) else None
                ag_mcp_installed = is_antigravity_mcp_entry(ag_entry)
            except (OSError, ValueError):
                pass
        ag_hook_installed = False
        if ag_hook_path.is_file():
            try:
                ag_hooks = read_json(ag_hook_path, {})
                ag_hook_installed = is_antigravity_hook_entry(
                    ag_hooks.get(SHARED_CONTEXT_MCP_NAME) if isinstance(ag_hooks, dict) else None
                )
            except (OSError, ValueError):
                pass
        ag_cli_info = detected_cli.get("antigravity") or {}
        ag_detected = (
            bool(ag_cli_info.get("cli_available") or ag_cli_info.get("app_available"))
            or any(
                (home / ".gemini" / name).is_dir()
                for name in ("antigravity", "antigravity-cli", "antigravity-ide")
            )
            or ag_mcp_path.is_file()
        )

        # 5. Cursor
        cur_mcp_path = cursor_mcp_config_path(home)
        cur_hook_path = cursor_hooks_config_path(home)
        cur_mcp_installed = False
        if cur_mcp_path.is_file():
            try:
                cur_data = read_json(cur_mcp_path, {})
                cur_mcp_installed = isinstance(cur_data, dict) and SHARED_CONTEXT_MCP_NAME in (cur_data.get("mcpServers") or {})
            except (OSError, ValueError):
                pass
        cur_hook_installed = _has_flat_shared_hook(cur_hook_path)
        cur_detected = (home / ".cursor").is_dir()

        return [
            {
                "id": "codex",
                "name": "Codex",
                "detected": bool(codex_cli_info.get("cli_available")) or (home / ".codex").is_dir(),
                "cli_available": bool(codex_cli_info.get("cli_available")),
                "cli_executable": str(codex_cli_info.get("cli_path") or ""),
                "mcp_installed": codex_mcp_installed,
                "hooks_installed": codex_hook_installed,
                "config_paths": [str(codex_mcp_path), str(codex_hook_path)],
                "supports_cli_launch": True,
                "restart_hint": "修改 MCP/Hook 后请重启 Codex 客户端；首次安装 Hook 需在 Codex 内确认 /hooks 信任。",
            },
            {
                "id": "codemaker",
                "name": "CodeMaker",
                "detected": cm_detected,
                "cli_available": bool(cm_cli_info.get("cli_available")),
                "cli_executable": str(cm_cli_info.get("cli_path") or ""),
                "mcp_installed": cm_mcp_installed,
                "hooks_installed": cm_hook_installed,
                "config_paths": [str(cm_mcp_path), str(cm_hook_path)],
                "supports_cli_launch": True,
                "restart_hint": "修改 MCP/插件 Hook 后请重启 CodeMaker 会话或客户端。",
            },
            {
                "id": "claude-code",
                "name": "Claude Code",
                "detected": cc_detected,
                "cli_available": bool(cc_cli_info.get("cli_available")),
                "cli_executable": str(cc_cli_info.get("cli_path") or ""),
                "mcp_installed": cc_mcp_installed,
                "hooks_installed": cc_hook_installed,
                "config_paths": [*cc_mcp_paths, str(cc_hook_path)],
                "supports_cli_launch": True,
                "restart_hint": "MCP 写入工作区 .mcp.json，用户 Hook 写入 ~/.claude/settings.json；修改后请重启 Claude Code。",
            },
            {
                "id": "antigravity",
                "name": "Antigravity",
                "detected": ag_detected,
                "cli_available": bool(ag_cli_info.get("cli_available")),
                "cli_executable": str(ag_cli_info.get("cli_path") or ag_cli_info.get("app_path") or ""),
                "mcp_installed": ag_mcp_installed,
                "hooks_installed": ag_hook_installed,
                "config_paths": [str(ag_mcp_path), str(ag_hook_path)],
                "supports_cli_launch": bool(ag_cli_info.get("cli_available")),
                "restart_hint": "修改 MCP/Hook 后请重启 Antigravity 生效。",
            },
            {
                "id": "cursor",
                "name": "Cursor",
                "detected": cur_detected,
                "cli_available": False,
                "cli_executable": "",
                "mcp_installed": cur_mcp_installed,
                "hooks_installed": cur_hook_installed,
                "config_paths": [str(cur_mcp_path), str(cur_hook_path)],
                "supports_cli_launch": False,
                "restart_hint": "修改 MCP/Hook 后请重新加载 Cursor 窗口。",
            },
        ]

    def manage_agents(self, body: dict[str, Any]) -> dict[str, Any]:
        target = str(body.get("target") or "").strip().lower()
        action = str(body.get("action") or "install").strip().lower()
        workspace_path = str(body.get("workspace_path") or "").strip()
        if action not in {"install", "uninstall", "repair"}:
            return {"status": "invalid_request", "reason": "agent_action_invalid"}
        targets = list(SUPPORTED_AGENTS) if target == "all" else [target]
        if any(t not in SUPPORTED_AGENTS for t in targets):
            return {"status": "invalid_request", "reason": "agent_target_invalid"}

        home = _agent_home()
        shared_home = self.paths.root
        team_home = self.paths.team_root
        enabled_workspaces = [
            Path(w.root_path)
            for w in self.sidecar.state.list_workspaces()
            if w.enabled and w.root_path and Path(w.root_path).is_dir()
        ]
        if workspace_path and Path(workspace_path).is_dir():
            ws_p = Path(workspace_path).resolve()
            if ws_p not in enabled_workspaces:
                enabled_workspaces.insert(0, ws_p)

        results: list[dict[str, Any]] = []
        for item in targets:
            if action in {"install", "repair"}:
                if item == "codex":
                    results.append(install_codex_mcp_config(agent_home=home, shared_home=shared_home, team_home=team_home))
                    results.append(install_codex_hooks(agent_home=home, shared_home=shared_home))
                elif item == "codemaker":
                    results.append(install_codemaker_mcp(agent_home=home, shared_home=shared_home, team_home=team_home))
                elif item == "claude-code":
                    results.append(install_claude_code_hooks(agent_home=home, shared_home=shared_home))
                    for ws_dir in enabled_workspaces:
                        results.append(install_claude_code_mcp(ws_dir, shared_home=shared_home, team_home=team_home))
                elif item == "antigravity":
                    results.append(install_antigravity_mcp(agent_home=home, shared_home=shared_home, team_home=team_home))
                elif item == "cursor":
                    results.append(install_cursor_mcp(agent_home=home, shared_home=shared_home, team_home=team_home))
                    results.append(install_cursor_hooks(agent_home=home, shared_home=shared_home))
            else:
                if item == "codex":
                    results.append(uninstall_codex_mcp_config(agent_home=home))
                    results.append(uninstall_codex_hooks(agent_home=home))
                elif item == "codemaker":
                    results.append(uninstall_codemaker_mcp(agent_home=home))
                elif item == "claude-code":
                    results.append(uninstall_claude_code_hooks(agent_home=home))
                    for ws_dir in enabled_workspaces:
                        results.append(uninstall_claude_code_mcp(ws_dir))
                elif item == "antigravity":
                    results.append(uninstall_antigravity_mcp(agent_home=home))
                    results.append(uninstall_antigravity_hooks(agent_home=home))
                elif item == "cursor":
                    results.append(uninstall_cursor_mcp(agent_home=home))
                    results.append(uninstall_cursor_hooks(agent_home=home))

        all_ok = all(r.get("status") == "ok" for r in results)
        self._invalidate_env_probe_cache()
        self.events.publish("state_changed", {"scope": "agents", "target": target, "action": action})
        return {
            "status": "ok" if all_ok else "partial",
            "target": target,
            "action": action,
            "results": results,
            "agents": self.inspect_agents(),
        }

    def get_policies(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "policies": to_plain(self.sidecar.state.get_policies()),
        }

    def update_policies(self, body: dict[str, Any]) -> dict[str, Any]:
        allowed_keys = {
            "preset",
            "route_enabled",
            "hook_observation_enabled",
            "upload_enabled",
            "share_enabled",
            "workspace_index_enabled",
            "artifact_index_enabled",
            "owner_read_through_enabled",
            "team_broker_enabled",
            "snapshot_fallback_enabled",
            "distill_enabled",
            "remote_agent_interaction_enabled",
            "collaboration_cli_permission_mode",
            "allowed_personal_asset_roots",
            "append_personal_asset_roots",
            "remove_personal_asset_roots",
            "blocked_patterns",
            "allowed_text_extensions",
            "max_read_bytes",
            "dry_run",
        }
        kwargs = {k: body[k] for k in body if k in allowed_keys}
        kwargs["confirmed_by_user"] = True
        result = self.sidecar.set_personal_permissions(**kwargs)
        if result.get("updated"):
            self.events.publish("state_changed", {"scope": "policies"})
        return {
            **result,
            "policies": to_plain(self.sidecar.state.get_policies()),
        }

    def get_llm_settings(self) -> dict[str, Any]:
        settings = member_settings_status(self.paths.root)
        hub_ep = (
            settings.get("endpoint")
            if settings.get("api_protocol") == "codemaker_hub" and settings.get("endpoint")
            else None
        )
        return {
            "status": "ok",
            "settings": settings,
            "codex_cli": codex_cli_status(),
            "codemaker_hub": codemaker_hub_status(hub_ep) if hub_ep else codemaker_hub_status(),
            "local_llm_usage": usage_summary(self.paths.root, include_plugin=True, days=7),
        }

    def manage_llm_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "set").strip().lower()
        settings = body.get("settings") if isinstance(body.get("settings"), dict) else {}
        if action == "check_cli":
            return {"status": "ok", "codex_cli": codex_cli_status()}
        if action == "check_hub":
            ep = str(settings.get("endpoint") or "").strip()
            return {"status": "ok", "codemaker_hub": codemaker_hub_status(ep) if ep else codemaker_hub_status()}
        if action == "models":
            return list_member_models(self.paths.root, settings)
        if action == "test_cli":
            return probe_cli_inference(settings)
        if action == "test_api":
            return probe_http_inference(self.paths.root, settings)
        if action == "clear_key":
            res = save_member_settings(self.paths.root, {"clear_api_key": True})
            self._invalidate_env_probe_cache()
            self.events.publish("state_changed", {"scope": "llm_settings"})
            return res
        if action == "set":
            res = save_member_settings(self.paths.root, settings)
            if res.get("status") == "ok":
                self._invalidate_env_probe_cache()
                self.events.publish("state_changed", {"scope": "llm_settings"})
            return res
        return {"status": "invalid_request", "reason": "llm_settings_action_invalid"}

    def get_workspaces(self) -> dict[str, Any]:
        workspaces = [to_plain(w) for w in self.sidecar.state.list_workspaces()]
        try:
            conflict_repos = self.sidecar.list_conflict_repos()
        except Exception as exc:
            conflict_repos = {"status": "error", "reason": str(exc), "repos": [], "scan_roots": []}
        return {
            "status": "ok",
            "workspaces": workspaces,
            "conflict_repos": conflict_repos,
        }

    def manage_workspaces(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "").strip().lower()
        if action == "enable":
            ws_path = str(body.get("workspace_path") or "").strip()
            if not ws_path:
                return {"status": "invalid_request", "reason": "workspace_path_required"}
            res = self.sidecar.setup_workspace(
                workspace_path=ws_path,
                display_name=str(body.get("display_name") or "").strip(),
                opened_by_agent="desktop_workbench",
                confirmed_by_user=True,
                force=bool(body.get("force", False)),
                target_project_id=str(body.get("target_project_id") or "").strip(),
                access_mode=str(body.get("access_mode") or "").strip(),
            )
            self._invalidate_projects_cache()
            self._invalidate_env_probe_cache()
            self.events.publish("state_changed", {"scope": "workspaces"})
            return {**res, "workspaces": [to_plain(w) for w in self.sidecar.state.list_workspaces()]}
        if action == "disable":
            ws_id = str(body.get("workspace_id") or "").strip()
            ws_path = str(body.get("workspace_path") or "").strip()
            record = self.sidecar.state.find_workspace(
                workspace_id=ws_id or None,
                workspace_path=Path(ws_path) if ws_path else None,
                exact=True,
            )
            if record is None:
                return {"status": "not_found", "reason": "workspace_not_found"}
            updated = self.sidecar.state.mark_workspace_decision(
                Path(record.root_path),
                decision="disabled",
                workspace_id=record.workspace_id,
                display_name=record.display_name,
            )
            self.events.publish("state_changed", {"scope": "workspaces"})
            return {
                "status": "ok",
                "workspace": to_plain(updated),
                "workspaces": [to_plain(w) for w in self.sidecar.state.list_workspaces()],
            }
        if action == "add_conflict_root":
            root_path = str(body.get("root_path") or "").strip()
            if not root_path:
                return {"status": "invalid_request", "reason": "root_path_required"}
            res = self.sidecar.add_conflict_scan_root(root_path)
            self.events.publish("state_changed", {"scope": "workspaces"})
            return res
        if action == "remove_conflict_root":
            root_path = str(body.get("root_path") or "").strip()
            if not root_path:
                return {"status": "invalid_request", "reason": "root_path_required"}
            res = self.sidecar.remove_conflict_scan_root(root_path)
            self.events.publish("state_changed", {"scope": "workspaces"})
            return res
        if action == "sync_now":
            ws_path = str(body.get("workspace_path") or ".").strip()
            return self.sidecar.run_context_triggers(
                workspace_path=ws_path,
                trigger_name="explicit_refresh",
                force=True,
                all_workspaces=bool(body.get("all_workspaces", False)),
            )
        return {"status": "invalid_request", "reason": "workspace_action_invalid"}

    def get_notifications(self, *, include_all: bool = False) -> dict[str, Any]:
        base = self.sidecar.pending_collaboration_notifications()
        if include_all:
            base["all_items"] = self.sidecar.collaboration.store.list_notifications(pending_only=False)
        return base

    def notification_action(self, body: dict[str, Any]) -> dict[str, Any]:
        result = self.sidecar.handle_collaboration_popup_action(body)
        self.events.publish("state_changed", {"scope": "notifications", "action": str(body.get("action") or "")})
        return result

    def local_cleanup(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "preview").strip().lower()
        if action == "preview":
            return cleanup_plan(self.paths, "local")
        if action == "apply":
            return execute_cleanup(
                self.paths,
                "local",
                expected_digest=str(body.get("plan_digest") or ""),
                confirmed=body.get("confirmed") is True,
            )
        return {"status": "invalid_request", "reason": "cleanup_action_invalid"}

    def get_logs(self, *, target: str = "sidecar", lines: int = 120) -> dict[str, Any]:
        if target == "broker":
            host_reg = _read_broker_host_registration()
            if host_reg is None:
                return {"status": "forbidden", "reason": "not_broker_host"}
            log_path = Path(host_reg["home"]) / "logs" / "services" / "broker.log"
        elif target == "sidecar":
            log_path = self.paths.logs / "services" / "sidecar.log"
        else:
            return {"status": "invalid_request", "reason": "log_target_invalid"}
        return {
            "status": "ok",
            "target": target,
            "log_path": str(log_path),
            "exists": log_path.is_file(),
            "lines": _tail_file_lines(log_path, lines),
        }

    # ------------------------------------------------------------------
    # Host-only Broker Control (runs registered python subprocess; zero central import)
    # ------------------------------------------------------------------
    def _run_host_cli(
        self,
        host_reg: dict[str, Any],
        action: str,
        *,
        extra_args: list[str] | None = None,
        stdin_payload: dict[str, Any] | None = None,
        timeout: float = 25.0,
    ) -> dict[str, Any]:
        env = os.environ.copy()
        src_path = str(Path(host_reg["source_root"]) / "src")
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_path}{os.pathsep}{existing_pp}" if existing_pp else src_path
        cmd = [
            host_reg["python"],
            "-m",
            "shared_context.broker_host",
            action,
            "--registration",
            host_reg["registration_path"],
            *(extra_args or []),
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=host_reg["source_root"],
                input=json.dumps(stdin_payload, ensure_ascii=False) if stdin_payload is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return {"status": "failed", "reason": "broker_host_timeout"}
        except OSError as exc:
            return {"status": "failed", "reason": f"broker_host_spawn_error:{exc}"}
        raw_out = (proc.stdout or "").strip()
        for line in reversed(raw_out.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        return parsed
                except ValueError:
                    pass
        return {
            "status": "failed",
            "reason": "broker_host_invalid_output",
            "returncode": proc.returncode,
            "stderr": (proc.stderr or "")[:600],
        }

    def host_status(self, *, include_endpoints: bool = False) -> dict[str, Any]:
        host_reg = _read_broker_host_registration()
        if host_reg is None:
            return {"status": "ok", "is_host": False}
        result = self._run_host_cli(host_reg, "status", timeout=10.0)
        response: dict[str, Any] = {
            "status": "ok",
            "is_host": True,
            "broker": result,
            "registration": {
                "central_url": host_reg["central_url"],
                "bind_host": host_reg["bind_host"],
                "port": host_reg["port"],
                "home": host_reg["home"],
                "team_home": host_reg["team_home"],
            },
        }
        if include_endpoints:
            response["endpoints"] = self._run_host_cli(host_reg, "list-endpoints", timeout=10.0)
        return response

    def host_action(self, body: dict[str, Any]) -> dict[str, Any]:
        host_reg = _read_broker_host_registration()
        if host_reg is None:
            return {"status": "forbidden", "reason": "not_broker_host"}
        action = str(body.get("action") or "").strip().lower()
        if action == "restart":
            stopped = self._run_host_cli(host_reg, "stop", timeout=20.0)
            started = self._run_host_cli(host_reg, "start", timeout=25.0)
            self.events.publish("state_changed", {"scope": "host_broker", "action": "restart"})
            return {"status": started.get("status", "failed"), "stop": stopped, "start": started}
        if action in {"status", "start", "stop", "list-endpoints", "cleanup-preview"}:
            res = self._run_host_cli(host_reg, action, timeout=25.0)
            if action in {"start", "stop"}:
                self.events.publish("state_changed", {"scope": "host_broker", "action": action})
            return res
        if action == "revoke-endpoint":
            endpoint_id = str(body.get("endpoint_id") or "").strip()
            reason = str(body.get("reason") or "admin_revoked").strip()
            if not endpoint_id:
                return {"status": "invalid_request", "reason": "endpoint_id_required"}
            res = self._run_host_cli(
                host_reg,
                "revoke-endpoint",
                extra_args=["--endpoint-id", endpoint_id, "--reason", reason],
                timeout=15.0,
            )
            self.events.publish("state_changed", {"scope": "host_endpoints"})
            return res
        if action == "cleanup":
            return self._run_host_cli(
                host_reg,
                "cleanup",
                stdin_payload={
                    "plan_digest": str(body.get("plan_digest") or ""),
                    "confirmed": body.get("confirmed") is True,
                },
                timeout=30.0,
            )
        return {"status": "invalid_request", "reason": "broker_host_action_invalid"}

    # ------------------------------------------------------------------
    # Team Proxy Helpers (via Sidecar's authenticated HttpTeamBrokerClient)
    # ------------------------------------------------------------------
    def _require_http_team(self) -> HttpTeamBrokerClient:
        identity = self.sidecar.state.get_identity()
        if identity is None:
            raise ProjectionUnavailable("请先完成本机成员登记")
        self.sidecar.refresh_identity_binding()
        team = self.sidecar.team
        if not isinstance(team, HttpTeamBrokerClient):
            raise ProjectionUnavailable("尚未配置中央服地址")
        if not team.endpoint_id or not team.endpoint_secret:
            raise ProjectionUnavailable("本机设备凭据未就绪，请先检查身份登记")
        return team

    def _broker_caller(self) -> Any:
        team = self._require_http_team()

        def call(route: str, payload: dict[str, Any]) -> dict[str, Any]:
            try:
                return team.post_route(route, payload, timeout=12.0)
            except BrokerHttpError as exc:
                raise ProjectionUnavailable(exc.reason or f"中央服返回错误 ({exc.status_code})") from exc
            except Exception as exc:
                raise ProjectionUnavailable(f"无法连接中央服：{exc}") from exc

        return call

    def _viewer_user_id(self) -> str:
        identity = self.sidecar.state.get_identity()
        return identity.user_id if identity is not None else ""

    def _resolve_cached_reference(self, project_id: str, item_id: str) -> tuple[str, Any, Any] | None:
        with self._ref_lock:
            return self._references.get((project_id, item_id))

    def _resolve_resource_id(self, project_id: str, item_id: str, explicit_resource_id: str = "") -> str:
        if explicit_resource_id.strip():
            return explicit_resource_id.strip()
        ref = self._resolve_cached_reference(project_id, item_id)
        if not ref:
            return ""
        kind, selector, _ = ref
        if kind == "method":
            return str(selector.get("canonical_resource_id") or "")
        return str(
            selector.get("resource_id")
            or selector.get("canonical_view_id")
            or selector.get("canonical_resource_id")
            or ""
        )

    def team_projects(self, *, force_refresh: bool = False) -> dict[str, Any]:
        try:
            call = self._broker_caller()
            projects = self._get_authorized_projects(call, force_refresh=force_refresh)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc), "projects": []}
        return {
            "status": "ok",
            "viewer": self._viewer_user_id(),
            "projects": [
                {
                    "id": pid,
                    "project_id": str(rec.get("project_id") or ""),
                    "name": str(rec.get("display_name") or ""),
                    "governance": str(rec.get("governance_state") or "private"),
                    "workspace_ids": list(rec.get("workspace_ids") or []),
                }
                for pid, rec in projects.items()
            ],
        }

    def team_projects_manage(self) -> dict[str, Any]:
        try:
            call = self._broker_caller()
            data = call("/projects/manage/list", {})
        except ProjectionUnavailable as exc:
            return {
                "status": "unavailable",
                "error": str(exc),
                "viewer": self._viewer_user_id(),
                "is_admin": False,
                "admin_user_ids": [],
                "projects": [],
                "workspace_bindings": [],
            }
        projects = [row for row in (data.get("projects") or []) if isinstance(row, dict)]
        active_projects = [p for p in projects if str(p.get("status") or "active") == "active"]
        local_workspaces = self.sidecar.state.list_workspaces()
        bindings: list[dict[str, Any]] = []
        for ws in local_workspaces:
            ws_fps: list[str] = []
            try:
                if ws.root_path and Path(ws.root_path).exists():
                    ws_fps = repo_fingerprints_for_path(Path(ws.root_path))
            except OSError:
                ws_fps = []
            matched: dict[str, Any] | None = None
            matched_by = ""
            for proj in active_projects:
                pid = str(proj.get("project_id") or "")
                wids = set(str(x) for x in (proj.get("workspace_ids") or []))
                if ws.workspace_id == pid or ws.workspace_id in wids:
                    matched = proj
                    matched_by = "workspace_id"
                    break
            if matched is None and ws_fps:
                fp_set = set(ws_fps)
                for proj in active_projects:
                    proj_fps = set(str(x) for x in (proj.get("repo_fingerprints") or []))
                    if fp_set & proj_fps:
                        matched = proj
                        matched_by = "repo_fingerprint"
                        break
            bindings.append(
                {
                    "workspace_id": ws.workspace_id,
                    "display_name": ws.display_name,
                    "root_path": ws.root_path,
                    "enabled": bool(ws.enabled),
                    "matched_project_id": str(matched.get("project_id") or "") if matched else "",
                    "matched_project_name": str(matched.get("display_name") or "") if matched else "",
                    "matched_by": matched_by,
                }
            )
        return {
            "status": str(data.get("status") or "ok"),
            "viewer": str(data.get("viewer") or self._viewer_user_id()),
            "is_admin": bool(data.get("is_admin", False)),
            "admin_user_ids": list(data.get("admin_user_ids") or []),
            "projects": projects,
            "workspace_bindings": bindings,
        }

    def team_projects_manage_action(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "").strip().lower()
        try:
            call = self._broker_caller()
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "reason": str(exc)}

        if action == "update":
            project_id = str(body.get("project_id") or "").strip()
            if not project_id:
                return {"status": "invalid_request", "reason": "project_id_required"}
            req: dict[str, Any] = {"project_id": project_id}
            for key in (
                "display_name",
                "aliases",
                "governance_state",
                "access_mode",
                "allowed_user_ids",
                "maintainer_user_ids",
                "status",
            ):
                if key in body and body[key] is not None:
                    req[key] = body[key]
            try:
                res = call("/projects/manage/update", req)
            except ProjectionUnavailable as exc:
                return {"status": "unavailable", "reason": str(exc)}
        elif action == "merge":
            source_id = str(body.get("source_project_id") or "").strip()
            target_id = str(body.get("target_project_id") or "").strip()
            if not source_id or not target_id:
                return {"status": "invalid_request", "reason": "source_and_target_project_id_required"}
            try:
                res = call(
                    "/projects/manage/merge",
                    {
                        "source_project_id": source_id,
                        "target_project_id": target_id,
                    },
                )
            except ProjectionUnavailable as exc:
                return {"status": "unavailable", "reason": str(exc)}
        elif action == "bind_workspace":
            project_id = str(body.get("project_id") or "").strip()
            ws_id = str(body.get("workspace_id") or "").strip()
            ws_path = str(body.get("workspace_path") or "").strip()
            if not project_id or (not ws_id and not ws_path):
                return {"status": "invalid_request", "reason": "project_id_and_workspace_required"}
            record = self.sidecar.state.find_workspace(
                workspace_id=ws_id or None,
                workspace_path=Path(ws_path) if ws_path else None,
                exact=True,
            )
            effective_ws_id = record.workspace_id if record is not None else ws_id
            fps: list[str] = []
            if record is not None and record.root_path and Path(record.root_path).exists():
                try:
                    fps = repo_fingerprints_for_path(Path(record.root_path))
                except OSError:
                    fps = []
            try:
                res = call(
                    "/projects/bind-workspace",
                    {
                        "project_id": project_id,
                        "workspace_id": effective_ws_id,
                        "repo_fingerprints": fps,
                        "detach_from_project_id": str(body.get("detach_from_project_id") or "").strip(),
                    },
                )
            except ProjectionUnavailable as exc:
                return {"status": "unavailable", "reason": str(exc)}
        else:
            return {"status": "invalid_request", "reason": "project_manage_action_invalid"}

        if res.get("status") == "ok":
            identity = self.sidecar.state.get_identity()
            if identity is not None:
                try:
                    self.sidecar.governance_sync.sync_scopes(identity)
                except Exception:
                    pass
            self._invalidate_projects_cache()
            self.events.publish("state_changed", {"scope": "projects", "action": action})
            return {**res, "management": self.team_projects_manage()}
        return res

    def team_overview(self, *, project_id: str = "", force_refresh: bool = False) -> dict[str, Any]:
        try:
            call = self._broker_caller()
            projects = self._get_authorized_projects(call, force_refresh=force_refresh)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc), "projects": [], "current": None}
        project_list = [
            {
                "id": pid,
                "project_id": str(rec.get("project_id") or ""),
                "name": str(rec.get("display_name") or ""),
                "governance": str(rec.get("governance_state") or "private"),
            }
            for pid, rec in projects.items()
        ]
        if not projects:
            return {
                "status": "ok",
                "viewer": self._viewer_user_id(),
                "projects": [],
                "current": None,
            }
        selected_pid = project_id if project_id in projects else next(iter(projects))
        record = projects[selected_pid]
        viewer = self._viewer_user_id()
        warnings: list[str] = []

        def _fetch_res_summary() -> tuple[dict[str, Any], dict[str, str]]:
            local_warn: list[str] = []
            res, hint = _call_project_web_resources(
                call,
                record,
                {"section": "summary", "limit": 8, "rerank": "off"},
                local_warn,
                "项目概览",
            )
            warnings.extend(local_warn)
            return res, hint

        def _fetch_pb_summary() -> dict[str, Any]:
            try:
                return call(
                    "/playbooks/list",
                    {
                        "project_id": record["project_id"],
                        "include_body": False,
                        "include_archived": False,
                        "summary_only": True,
                        "limit": 6,
                    },
                )
            except Exception:
                return {}

        def _fetch_inbox_summary() -> dict[str, Any]:
            try:
                return project_inbox(call, projects, direction="all", limit=6, summary_only=True)
            except Exception:
                return {"items": [], "pending_count": 0, "received_pending_count": 0, "total_all": 0}

        def _fetch_conflict_summary() -> dict[str, Any]:
            try:
                return call(
                    "/web/conflicts/files",
                    {
                        "project_id": str(record.get("project_id") or ""),
                        "include_stale": True,
                        "summary_only": True,
                    },
                )
            except Exception:
                return {}

        with ThreadPoolExecutor(max_workers=4) as pool:
            f_res = pool.submit(_fetch_res_summary)
            f_pb = pool.submit(_fetch_pb_summary)
            f_inbox = pool.submit(_fetch_inbox_summary)
            f_conf = pool.submit(_fetch_conflict_summary)
            res_summary, res_hint = f_res.result()
            pb_summary = f_pb.result()
            inbox_summary = f_inbox.result()
            conflict_summary = f_conf.result()

        overview, refs = project_overview_data(
            record,
            viewer,
            resources_summary=res_summary,
            resources_hint=res_hint,
            playbooks_summary=pb_summary,
            inbox_summary=inbox_summary,
            conflict_summary=conflict_summary,
            warnings=warnings,
        )
        self._remember_references(selected_pid, refs)
        return {
            "status": "ok",
            "viewer": viewer,
            "projects": project_list,
            "current": overview,
        }

    def team_docs(
        self,
        *,
        project_id: str = "",
        query: str = "",
        resource_type: str = "",
        owner_user_id: str = "",
        include_archived: bool = False,
        offset: int = 0,
        limit: int = 30,
    ) -> dict[str, Any]:
        try:
            call = self._broker_caller()
            projects = self._get_authorized_projects(call)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc), "items": [], "total": 0, "has_more": False}
        if not projects:
            return {"status": "ok", "project_id": "", "items": [], "total": 0, "total_all": 0, "has_more": False, "type_counts": {}}
        selected_pid = project_id if project_id in projects else next(iter(projects))
        page, refs = project_docs_page(
            call,
            projects[selected_pid],
            self._viewer_user_id(),
            query=query,
            resource_type=resource_type,
            owner_user_id=owner_user_id,
            include_archived=include_archived,
            offset=offset,
            limit=limit,
        )
        self._remember_references(selected_pid, refs)
        return {"status": "ok", "viewer": self._viewer_user_id(), **page}

    def team_designs(
        self,
        *,
        project_id: str = "",
        query: str = "",
        context_filter: str = "",
        owner_user_id: str = "",
        include_archived: bool = False,
        offset: int = 0,
        limit: int = 30,
    ) -> dict[str, Any]:
        try:
            call = self._broker_caller()
            projects = self._get_authorized_projects(call)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc), "items": [], "total": 0, "has_more": False}
        if not projects:
            return {"status": "ok", "project_id": "", "items": [], "total": 0, "total_all": 0, "has_more": False, "context_counts": {}}
        selected_pid = project_id if project_id in projects else next(iter(projects))
        page, refs = project_designs_page(
            call,
            projects[selected_pid],
            self._viewer_user_id(),
            query=query,
            context_filter=context_filter,
            owner_user_id=owner_user_id,
            include_archived=include_archived,
            offset=offset,
            limit=limit,
        )
        self._remember_references(selected_pid, refs)
        return {"status": "ok", "viewer": self._viewer_user_id(), **page}

    def team_methods(
        self,
        *,
        project_id: str = "",
        query: str = "",
        kind: str = "",
        mine_only: bool = False,
        owner_user_id: str = "",
        offset: int = 0,
        limit: int = 30,
    ) -> dict[str, Any]:
        try:
            call = self._broker_caller()
            projects = self._get_authorized_projects(call)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc), "items": [], "total": 0, "has_more": False}
        if not projects:
            return {"status": "ok", "project_id": "", "items": [], "total": 0, "total_all": 0, "confirmed_count": 0, "has_more": False, "kind_counts": {}}
        selected_pid = project_id if project_id in projects else next(iter(projects))
        page, refs = project_methods_page(
            call,
            projects[selected_pid],
            self._viewer_user_id(),
            query=query,
            kind=kind,
            mine_only=mine_only,
            owner_user_id=owner_user_id,
            offset=offset,
            limit=limit,
        )
        self._remember_references(selected_pid, refs)
        return {"status": "ok", "viewer": self._viewer_user_id(), **page}

    def team_members(
        self,
        *,
        project_id: str = "",
        member_user_id: str = "",
        kind: str = "all",
        query: str = "",
        offset: int = 0,
        limit: int = 20,
    ) -> dict[str, Any]:
        try:
            call = self._broker_caller()
            projects = self._get_authorized_projects(call)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc), "members": [], "items": [], "total": 0, "has_more": False}
        if not projects:
            return {"status": "ok", "project_id": "", "members": [], "selected_user": "", "items": [], "total": 0, "kind_counts": {}, "has_more": False}
        selected_pid = project_id if project_id in projects else next(iter(projects))
        page, refs = project_member_items_page(
            call,
            projects[selected_pid],
            self._viewer_user_id(),
            member_user_id=member_user_id,
            kind=kind,
            query=query,
            offset=offset,
            limit=limit,
        )
        self._remember_references(selected_pid, refs)
        return {"status": "ok", "viewer": self._viewer_user_id(), **page}

    def team_workspace(self, *, project_id: str = "", query: str = "") -> dict[str, Any]:
        try:
            call = self._broker_caller()
            projects = self._get_authorized_projects(call)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc), "projects": []}
        project_list = [
            {
                "id": pid,
                "project_id": str(rec.get("project_id") or ""),
                "name": str(rec.get("display_name") or ""),
                "governance": str(rec.get("governance_state") or "private"),
            }
            for pid, rec in projects.items()
        ]
        if not projects:
            return {"status": "ok", "viewer": self._viewer_user_id(), "projects": [], "current": None}
        selected_pid = project_id if project_id in projects else next(iter(projects))
        data, refs = project_workspace_data(call, projects[selected_pid], self._viewer_user_id(), query)
        self._remember_references(selected_pid, refs)
        return {
            "status": "ok",
            "viewer": self._viewer_user_id(),
            "projects": project_list,
            "current": data,
        }

    def team_source(self, *, project_id: str, item_id: str, playbook_id: str = "") -> dict[str, Any]:
        if not project_id or not item_id:
            if playbook_id:
                try:
                    call = self._broker_caller()
                    content = fetch_source_content(call, ("playbook", {"playbook_id": playbook_id}, None))
                    return {"status": "ok", "format": "text", "content": content}
                except ProjectionUnavailable as exc:
                    return {"status": "unavailable", "error": str(exc)}
            return {"status": "invalid_request", "error": "project_and_id_required"}
        ref = self._resolve_cached_reference(project_id, item_id)
        if not ref and playbook_id:
            ref = ("playbook", {"playbook_id": playbook_id}, None)
        if not ref:
            return {"status": "stale", "error": "资料版本已变化，请刷新列表后重试"}
        try:
            call = self._broker_caller()
            content = fetch_source_content(call, ref)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}
        response: dict[str, Any] = {"status": "ok", "format": "text", "content": content}
        if ref[0] == "generated":
            response["outline"] = parse_design_outline(content)
        return response

    def team_inbox(
        self,
        *,
        status_filter: str = "",
        query: str = "",
        offset: int = 0,
        limit: int = 50,
        summary_only: bool = False,
        direction: str = "received",
        has_replies: bool = False,
        archived: str = "active",
    ) -> dict[str, Any]:
        try:
            call = self._broker_caller()
            projects = self._get_authorized_projects(call)
            projected = project_inbox(
                call,
                projects,
                status_filter=status_filter,
                query=query,
                offset=offset,
                limit=limit,
                summary_only=summary_only,
                direction=direction,
                has_replies=has_replies,
                archived=archived,
            )
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc), "items": [], "by_project": {}}
        return {
            "status": "ok",
            "viewer": self._viewer_user_id(),
            **projected,
        }

    def team_handoff_detail(self, *, handoff_id: str) -> dict[str, Any]:
        clean_id = str(handoff_id or "").strip()
        if not clean_id:
            return {"status": "invalid_request", "error": "handoff_id_required"}
        try:
            call = self._broker_caller()
            entry = call("/work-intents/read", {"handoff_id": clean_id})
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}
        if entry.get("status") != "ok" or not isinstance(entry.get("intent"), dict):
            return {"status": "not_found", "error": "交接记录不可用"}
        intent = entry["intent"]
        viewer = self._viewer_user_id()
        content = project_handoff_content(
            intent,
            lambda item: (
                f"/desktop/team/handoff/media?handoff_id={quote(clean_id)}"
                f"&media_id={quote(str(item.get('media_id') or ''))}"
            ),
        )
        thread_id = str(intent.get("thread_id") or clean_id)
        thread_messages: list[dict[str, Any]] = []
        thread_handoffs: list[dict[str, Any]] = []
        try:
            thread_res = call("/work-intents/thread", {"thread_id": thread_id})
            if thread_res.get("status") == "ok":
                thread_messages = [
                    {
                        **r,
                        "handoff_id": str(r.get("handoff_id") or clean_id),
                        "thread_id": str(r.get("thread_id") or thread_id),
                    }
                    for r in (thread_res.get("replies") or [])
                    if isinstance(r, dict)
                ]
                for h in thread_res.get("handoffs") or []:
                    if not isinstance(h, dict):
                        continue
                    h_intent = h.get("intent") if isinstance(h.get("intent"), dict) else {}
                    h_id = str(h.get("handoff_id") or "")
                    h_sender = str(h.get("sender_user_id") or "")
                    h_recs = (
                        [r for r in h.get("recipient_statuses") if isinstance(r, dict)]
                        if isinstance(h.get("recipient_statuses"), list)
                        else []
                    )
                    h_is_sender = bool(h.get("is_sender", h_sender == viewer))
                    h_is_recipient = bool(
                        h.get("is_recipient", any(r.get("user_id") == viewer for r in h_recs))
                    )
                    h_direction = str(
                        h.get("direction")
                        or (
                            "both"
                            if (h_is_sender and h_is_recipient)
                            else ("sent" if h_is_sender else "received")
                        )
                    )
                    thread_handoffs.append(
                        {
                            "handoff_id": h_id,
                            "thread_id": str(h.get("thread_id") or thread_id),
                            "title": str(h_intent.get("title") or ""),
                            "next_action": str(h_intent.get("next_action") or ""),
                            "sender_user_id": h_sender,
                            "sender_display_name": str(h.get("sender_display_name") or ""),
                            "direction": h_direction,
                            "is_sender": h_is_sender,
                            "is_recipient": h_is_recipient,
                            "collaboration_mode": str(
                                h.get("collaboration_mode")
                                or h_intent.get("collaboration_mode")
                                or "handoff"
                            ),
                            "has_change_bundle": bool(
                                h.get("has_change_bundle") or h_intent.get("change_bundle")
                            ),
                            "recipient_status": str(h.get("effective_status") or "pending"),
                            "recipients": h_recs,
                            "recipient_summary": (
                                h.get("recipient_summary")
                                if isinstance(h.get("recipient_summary"), dict)
                                else {"total": len(h_recs), "pending": 0, "acknowledged": 0, "resolved": 0}
                            ),
                            "created_at": str(h.get("created_at") or ""),
                            "is_current": h_id == clean_id,
                        }
                    )
        except ProjectionUnavailable:
            pass

        raw_rec_statuses = entry.get("recipient_statuses")
        if isinstance(raw_rec_statuses, list):
            recipients_list = [r for r in raw_rec_statuses if isinstance(r, dict)]
        else:
            recipients_list = [
                {
                    "user_id": str(r.get("ref") or ""),
                    "display_name": "",
                    "status": "pending",
                    "note": "",
                    "updated_at": "",
                }
                for r in (entry.get("recipients") or [])
                if isinstance(r, dict) and r.get("ref")
            ]
        sender_uid = str(entry.get("sender_user_id") or "")
        is_sender = bool(entry.get("is_sender", sender_uid == viewer))
        is_recipient = bool(
            entry.get(
                "is_recipient",
                any(r.get("user_id") == viewer for r in recipients_list) or not is_sender,
            )
        )
        direction = str(
            entry.get("direction")
            or (
                "both"
                if (is_sender and is_recipient)
                else ("sent" if is_sender else "received")
            )
        )
        recipient_summary = (
            entry.get("recipient_summary")
            if isinstance(entry.get("recipient_summary"), dict)
            else {
                "total": len(recipients_list),
                "pending": sum(1 for r in recipients_list if r.get("status") == "pending"),
                "acknowledged": sum(1 for r in recipients_list if r.get("status") == "acknowledged"),
                "resolved": sum(1 for r in recipients_list if r.get("status") == "resolved"),
            }
        )
        return {
            "status": "ok",
            "handoff_id": clean_id,
            "workspace_id": str(entry.get("workspace_id") or ""),
            "sender_user_id": sender_uid,
            "sender_display_name": str(entry.get("sender_display_name") or ""),
            "is_sender": is_sender,
            "is_recipient": is_recipient,
            "direction": direction,
            "recipients": recipients_list,
            "recipient_summary": recipient_summary,
            "recipient_status": str(entry.get("recipient_status") or "pending"),
            "recipient_note": str(entry.get("recipient_note") or ""),
            "archived": bool(entry.get("archived", False)),
            "archived_at": str(entry.get("archived_at") or ""),
            "created_at": str(entry.get("created_at") or ""),
            "thread_id": thread_id,
            "thread_handoffs": thread_handoffs,
            "thread_replies": thread_messages,
            **content,
        }

    def team_handoff_bundle_preview(self, *, handoff_id: str) -> dict[str, Any]:
        clean_id = str(handoff_id or "").strip()
        if not clean_id:
            return {"status": "invalid_request", "error": "handoff_id_required"}
        try:
            team = self._require_http_team()
            call = self._broker_caller()
            entry = call("/work-intents/read", {"handoff_id": clean_id})
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}
        intent = entry.get("intent") if isinstance(entry, dict) else None
        if entry.get("status") != "ok" or not isinstance(intent, dict):
            return {"status": "not_found", "error": "交接记录不可用"}

        bundle_media = next(
            (m for m in (intent.get("media") or []) if isinstance(m, dict) and is_change_bundle_media(m)),
            None,
        )
        if not bundle_media:
            return {"status": "not_found", "reason": "no_change_bundle_attached", "error": "该交接单未附带变更包"}

        media_id = str(bundle_media.get("media_id") or "")
        bundle_root = self.paths.cache / "desktop-bundles" / f"{clean_id}-{media_id[:12]}"
        zip_dir = bundle_root / "zip"
        extract_dir = bundle_root / "extracted"
        zip_path = zip_dir / f"{media_id}.zip"
        if not (zip_path.is_file() and zip_path.stat().st_size == int(bundle_media.get("size_bytes") or 0)):
            zip_dir.mkdir(parents=True, exist_ok=True)
            dl = team.download_work_handoff_media(clean_id, bundle_media, zip_dir)
            if dl.get("status") != "ok" or not dl.get("local_path"):
                return {"status": "unavailable", "error": "变更包下载失败", "detail": dl}
            zip_path = Path(str(dl["local_path"]))

        try:
            extracted = extract_change_bundle(zip_path, extract_dir)
        except Exception as exc:
            return {"status": "error", "reason": f"change_bundle_extract_failed:{exc}", "error": f"变更包解包失败：{exc}"}
        if extracted.get("status") != "ok":
            return extracted

        summary_md = ""
        summary_path = Path(extracted["summary_path"]) if extracted.get("summary_path") else None
        if summary_path and summary_path.is_file():
            summary_md = summary_path.read_text(encoding="utf-8", errors="replace")[:MAX_PREVIEW_TEXT_BYTES]

        patches: list[dict[str, Any]] = []
        for raw_p in extracted.get("patch_files") or []:
            p = Path(raw_p)
            rel = p.relative_to(extract_dir).as_posix()
            raw_bytes = p.read_bytes()
            truncated = len(raw_bytes) > MAX_PREVIEW_TEXT_BYTES
            patches.append(
                {
                    "path": rel,
                    "file_name": p.name,
                    "repo_slug": p.stem,
                    "size_bytes": len(raw_bytes),
                    "truncated": truncated,
                    "content": raw_bytes[:MAX_PREVIEW_TEXT_BYTES].decode("utf-8", errors="replace"),
                }
            )

        excel_diffs: list[dict[str, Any]] = []
        for raw_d in extracted.get("diff_files") or []:
            p = Path(raw_d)
            rel = p.relative_to(extract_dir).as_posix()
            raw_bytes = p.read_bytes()
            truncated = len(raw_bytes) > MAX_PREVIEW_TEXT_BYTES
            md_text = raw_bytes[:MAX_PREVIEW_TEXT_BYTES].decode("utf-8", errors="replace")
            excel_diffs.append(
                {
                    "path": rel,
                    "file_name": p.name,
                    "size_bytes": len(raw_bytes),
                    "truncated": truncated,
                    "markdown": md_text,
                    "sheets": parse_excel_diff_markdown(md_text),
                }
            )

        blobs: list[dict[str, Any]] = []
        for raw_b in extracted.get("blob_files") or []:
            p = Path(raw_b)
            rel = p.relative_to(extract_dir).as_posix()
            blobs.append(
                {
                    "path": rel,
                    "file_name": p.name,
                    "local_path": str(p),
                    "size_bytes": p.stat().st_size if p.is_file() else 0,
                }
            )

        return {
            "status": "ok",
            "handoff_id": clean_id,
            "media_id": media_id,
            "extracted_dir": str(extract_dir),
            "manifest": extracted.get("manifest") or {},
            "summary_md": summary_md,
            "patches": patches,
            "excel_diffs": excel_diffs,
            "blobs": blobs,
        }

    def team_handoff_bundle_probe(self, *, handoff_id: str) -> dict[str, Any]:
        """Run a zero-pollution local git merge-file dry-run probe on a Change Bundle (S2)."""
        preview = self.team_handoff_bundle_preview(handoff_id=handoff_id)
        if preview.get("status") != "ok":
            return preview
        extract_dir = Path(str(preview.get("extracted_dir") or ""))
        manifest = preview.get("manifest") if isinstance(preview.get("manifest"), dict) else {}
        media_id = str(preview.get("media_id") or "")

        local_repos_by_key: dict[str, Path] = {}
        repo_state_fingerprint: list[str] = []
        try:
            discovered = self.sidecar.conflicts._enabled_git_workspaces(include_related=True)
        except Exception:
            discovered = []
        for item in discovered:
            rk = str(item.get("repo_key") or "").strip()
            root_str = str(item.get("repo_root") or "").strip()
            if not rk or not root_str:
                continue
            rp = Path(root_str)
            if not rp.is_dir():
                continue
            local_repos_by_key[rk] = rp
            head_sha = str(item.get("head_sha") or "")
            idx_path = rp / ".git" / "index"
            try:
                idx_mtime = int(idx_path.stat().st_mtime_ns) if idx_path.is_file() else 0
            except OSError:
                idx_mtime = 0
            repo_state_fingerprint.append(f"{rk}:{head_sha}:{idx_mtime}")

        cache_key = f"{handoff_id}|{media_id}|{'|'.join(sorted(repo_state_fingerprint))}"
        with self._ref_lock:
            cached = self._bundle_probe_cache.get(cache_key)
            if cached is not None:
                return {**cached, "cached": True}

        probed = probe_extracted_change_bundle(
            extract_dir,
            manifest,
            local_repos_by_key,
        )
        result = {
            **probed,
            "handoff_id": str(preview.get("handoff_id") or handoff_id),
            "media_id": media_id,
            "cached": False,
        }
        with self._ref_lock:
            if len(self._bundle_probe_cache) >= 64:
                self._bundle_probe_cache.pop(next(iter(self._bundle_probe_cache)))
            self._bundle_probe_cache[cache_key] = result
        return result

    def team_inbox_status(self, body: dict[str, Any]) -> dict[str, Any]:
        handoff_id = str(body.get("handoff_id") or "").strip()
        status = str(body.get("status") or "acknowledged").strip().lower()
        note = str(body.get("note") or "").strip()
        if not handoff_id or status not in {"pending", "acknowledged", "resolved"}:
            return {"status": "invalid_request", "error": "无效的收件箱状态请求"}
        try:
            call = self._broker_caller()
            result = call(
                "/web/inbox/status",
                {"handoff_id": handoff_id, "status": status, "note": note},
            )
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}
        if status in {"acknowledged", "resolved"}:
            self.sidecar.collaboration.store.mark_handoff_notifications_handled(handoff_id, status=status)
        self.events.publish("state_changed", {"scope": "inbox", "handoff_id": handoff_id, "status": status})
        return result

    def team_inbox_archive(self, body: dict[str, Any]) -> dict[str, Any]:
        archive_resolved = bool(body.get("archive_resolved", False))
        archived = bool(body.get("archived", True))
        req_payload: dict[str, Any]
        if archive_resolved:
            direction = str(body.get("direction") or "all").strip().lower()
            if direction not in {"all", "received", "sent"}:
                direction = "all"
            req_payload = {"archive_resolved": True, "direction": direction}
        else:
            raw_ids = body.get("handoff_ids")
            if isinstance(raw_ids, list) and raw_ids:
                ids = [str(item or "").strip() for item in raw_ids if str(item or "").strip()]
            else:
                single = str(body.get("handoff_id") or "").strip()
                ids = [single] if single else []
            if not ids:
                return {"status": "invalid_request", "error": "缺少要归档的协作单编号"}
            req_payload = {"handoff_ids": ids, "archived": archived}
        try:
            call = self._broker_caller()
            result = call("/web/inbox/archive", req_payload)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}
        if result.get("status") == "ok" and (archive_resolved or archived):
            for hid in (result.get("handoff_ids") or []):
                clean_hid = str(hid or "").strip()
                if clean_hid:
                    self.sidecar.collaboration.store.mark_handoff_notifications_handled(
                        clean_hid, status="archived"
                    )
        self.events.publish(
            "state_changed",
            {
                "scope": "inbox",
                "action": "archive" if (archive_resolved or archived) else "unarchive",
                "handoff_ids": result.get("handoff_ids") or [],
            },
        )
        return result

    def team_inbox_reply(self, body: dict[str, Any]) -> dict[str, Any]:
        handoff_id = str(body.get("handoff_id") or "").strip()
        summary = str(body.get("summary") or body.get("text") or "").strip()
        details = str(body.get("details") or summary).strip()
        status_hint = str(body.get("status_hint") or "replied").strip()
        if not handoff_id or not summary:
            return {"status": "invalid_request", "error": "回复内容和交接单编号不能为空"}
        result = self.sidecar.reply_work_handoff(
            handoff_id=handoff_id,
            summary=summary[:1800],
            details=details[:15000],
            status_hint=status_hint,
            execution_mode=str(body.get("execution_mode") or "human_message"),
        )
        if result.get("status") == "ok":
            self.sidecar.collaboration.store.mark_handoff_notifications_handled(handoff_id, status="replied")
            self.events.publish("state_changed", {"scope": "inbox", "handoff_id": handoff_id, "action": "reply"})
        return result

    def team_inbox_launch_cli(self, body: dict[str, Any]) -> dict[str, Any]:
        identity = self.sidecar.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "error": "请先完成本机成员登记"}
        handoff_id = str(body.get("handoff_id") or "").strip()
        agent = str(body.get("agent") or "codex").strip().lower()
        auto_reply = bool(body.get("auto_reply", False))
        mode = str(body.get("mode") or "").strip().lower()
        permission_mode = str(body.get("permission_mode") or "").strip().lower()
        dry_run = bool(body.get("dry_run", False))
        payload: dict[str, Any] = {
            "actor_user_id": identity.user_id,
            "handoff_id": handoff_id,
            "agent": agent,
            "auto_reply": auto_reply,
            "source": "desktop_workbench",
        }
        if mode:
            payload["mode"] = mode
        if permission_mode:
            payload["permission_mode"] = permission_mode
        result = self.sidecar.collaboration.handle_owner_cli_launch(payload, dry_run=dry_run)
        if result.get("status") in {"ok", "fallback_clipboard"}:
            self.events.publish("state_changed", {"scope": "inbox", "handoff_id": handoff_id, "action": "launch_cli"})
        return result

    def team_changes(
        self,
        *,
        project_id: str = "",
        all_repos: bool = False,
        user_filter: str = "",
        repo_filter: str = "",
        include_stale: bool = True,
        summary_only: bool = False,
    ) -> dict[str, Any]:
        try:
            call = self._broker_caller()
            projects = self._get_authorized_projects(call)
            selected_pid = project_id if project_id in projects else next(iter(projects), "")
            if not all_repos and (not projects or selected_pid not in projects):
                return {"status": "ok", "files": [], "repos": [], "collisions": [], "summary": {"overlap_files": 0}}
            real_project_id = "" if all_repos else str(projects[selected_pid]["project_id"])
            return call(
                "/web/conflicts/files",
                {
                    "project_id": real_project_id,
                    "user_id": user_filter,
                    "repo_key": repo_filter,
                    "include_stale": include_stale,
                    "summary_only": summary_only,
                },
            )
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}

    def team_changes_mutate(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "").strip().lower()
        if action not in {"remove_file", "add_file", "clear_repo", "restore_suppressed"}:
            return {"status": "invalid_request", "error": "无效的改动文件操作"}
        try:
            call = self._broker_caller()
            payload: dict[str, Any] = {"action": action}
            if action == "add_file":
                projects = list_authorized_projects(call)
                pid = str(body.get("project_id") or "").strip()
                if not pid or pid not in projects:
                    return {"status": "not_found", "error": "项目已不可访问，请重新选择"}
                record = projects[pid]
                payload["project_id"] = record["project_id"]
                ws_list = list(record.get("workspace_ids") or [])
                payload["workspace_id"] = ws_list[0] if ws_list else record["project_id"]
                for key in ("repo_key", "repo_name", "repo_root", "origin_url", "branch", "rel_path", "change_kind"):
                    if key in body and body[key] is not None:
                        payload[key] = str(body[key])
                if isinstance(body.get("rel_paths"), list):
                    payload["rel_paths"] = [str(item) for item in body["rel_paths"][:50]]
            else:
                for key in ("repo_key", "rel_path"):
                    if key in body and body[key] is not None:
                        payload[key] = str(body[key])
            result = call("/web/conflicts/files/mutate", payload)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}
        self.events.publish("state_changed", {"scope": "changes", "action": action})
        return result

    def team_feedback(self, body: dict[str, Any]) -> dict[str, Any]:
        pid = str(body.get("project_id") or "").strip()
        item_id = str(body.get("item_id") or "").strip()
        resource_id = self._resolve_resource_id(pid, item_id, str(body.get("resource_id") or ""))
        if not resource_id:
            return {"status": "invalid_request", "error": "资源标识缺失或已过期，请刷新后重试"}
        payload: dict[str, Any] = {"resource_id": resource_id}
        for field in ("vote", "note", "archived", "pinned", "summary_override"):
            if field in body and body[field] is not None:
                payload[field] = body[field]
        try:
            return self._broker_caller()("/web/feedback", payload)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}

    def team_design_action(self, body: dict[str, Any]) -> dict[str, Any]:
        pid = str(body.get("project_id") or "").strip()
        item_id = str(body.get("item_id") or "").strip()
        resource_id = self._resolve_resource_id(pid, item_id, str(body.get("resource_id") or ""))
        action = str(body.get("action") or "").strip().lower()
        if not resource_id or action not in {"archive", "unarchive", "pin", "unpin", "edit_summary"}:
            return {"status": "invalid_request", "error": "无效的设计治理操作"}
        payload: dict[str, Any] = {"resource_id": resource_id, "action": action}
        if "summary" in body and body["summary"] is not None:
            payload["summary"] = str(body["summary"])
        try:
            return self._broker_caller()("/web/design/action", payload)
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}

    def team_methods_action(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "").strip().lower()
        if action == "create":
            payload = dict(body.get("playbook") or body)
            try:
                res = self._broker_caller()("/playbooks/upsert", {"playbook": payload})
                if res.get("status") == "ok":
                    self.events.publish("state_changed", {"scope": "methods", "action": "create"})
                return res
            except ProjectionUnavailable as exc:
                return {"status": "unavailable", "error": str(exc)}

        playbook_id = str(
            body.get("playbook_id")
            or body.get("canonical_resource_id")
            or ""
        ).strip()
        if not playbook_id:
            pid = str(body.get("project_id") or "").strip()
            item_id = str(body.get("item_id") or "").strip()
            ref = self._resolve_cached_reference(pid, item_id)
            if ref and ref[0] in {"playbook", "method"}:
                playbook_id = str(
                    ref[1].get("playbook_id") or ref[1].get("canonical_resource_id") or ""
                )
        if not playbook_id:
            return {"status": "conflict", "error": "流程卡片已过期，请刷新列表"}
        if action not in {"confirm", "revoke", "archive", "restore", "edit", "set_visibility", "delete"}:
            return {"status": "invalid_request", "error": "无效的实战流程操作"}
        updates = {
            k: v
            for k, v in body.items()
            if k not in {"project_id", "item_id", "playbook_id", "canonical_resource_id", "action", "expected_revision"}
        }
        req_body: dict[str, Any] = {"playbook_id": playbook_id, "action": action}
        if updates:
            req_body["updates"] = updates
        if body.get("expected_revision") is not None:
            req_body["expected_revision"] = int(body["expected_revision"])
        try:
            res = self._broker_caller()("/playbooks/action", req_body)
            if res.get("status") == "ok":
                self.events.publish("state_changed", {"scope": "methods", "action": action, "playbook_id": playbook_id})
            return res
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}

    def team_methods_stale_summary(
        self,
        *,
        project_id: str = "",
        limit: int = 10,
    ) -> dict[str, Any]:
        """Fetch maintainer-facing Top N stale/downvoted playbooks (S4)."""
        try:
            return self._broker_caller()(
                "/playbooks/stale-summary",
                {"project_id": str(project_id or ""), "limit": max(1, min(int(limit or 10), 50))},
            )
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}

    def team_methods_check_anchors(self, body: dict[str, Any]) -> dict[str, Any]:
        """Run zero-LLM origin/HEAD anchor health check across matching local workspaces (S4)."""
        project_id = str(body.get("project_id") or "").strip()
        try:
            call = self._broker_caller()
            listed = call(
                "/playbooks/list",
                {"project_id": project_id, "include_archived": False, "include_body": False},
            )
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}
        if not isinstance(listed, dict) or listed.get("status") != "ok":
            return {"status": "unavailable", "error": "无法拉取项目 Playbook 列表"}

        playbooks = list(listed.get("playbooks") or [])
        playbooks_by_project: dict[str, list[dict[str, Any]]] = {}
        for pb in playbooks:
            if not isinstance(pb, dict):
                continue
            pb_proj = str(pb.get("project_id") or project_id or "").strip()
            if not pb_proj:
                continue
            playbooks_by_project.setdefault(pb_proj.casefold(), []).append(pb)

        merged_reports: dict[str, dict[str, Any]] = {}
        scanned_workspaces: list[dict[str, Any]] = []
        for ws in self.sidecar.state.list_workspaces():
            if not ws.enabled or not ws.root_path:
                continue
            ws_root = Path(ws.root_path)
            if not ws_root.is_dir():
                continue
            ws_proj = str(
                self.sidecar._resolve_project_id_for_workspace(ws) or ws.workspace_id or ""
            ).strip()
            if project_id and ws_proj.casefold() != project_id.casefold():
                continue
            matched_playbooks = playbooks_by_project.get(ws_proj.casefold(), [])
            if not matched_playbooks:
                continue
            eval_res = evaluate_playbooks_anchor_health(ws_root, matched_playbooks)
            scanned_workspaces.append(
                {
                    "workspace_id": ws.workspace_id,
                    "project_id": ws_proj,
                    "root_path": str(ws_root),
                    "status": eval_res.get("status"),
                    "ref_name": eval_res.get("ref_name", ""),
                    "missing_total": eval_res.get("missing_total", 0),
                }
            )
            if eval_res.get("status") != "ok":
                continue
            # Merge multi-repo results for the same project so a second workspace
            # never overwrites a present/global anchor with a false missing report.
            for rep in eval_res.get("reports") or []:
                pb_id = str(rep.get("playbook_id") or "").strip()
                if not pb_id:
                    continue
                slot = merged_reports.setdefault(
                    pb_id,
                    {
                        "playbook_id": pb_id,
                        "ref_name": str(rep.get("ref_name") or "origin/HEAD"),
                        "present": set(),
                        "global": set(),
                        "missing": set(),
                    },
                )
                slot["present"].update(rep.get("present_anchors") or [])
                slot["global"].update(rep.get("global_anchors") or [])
                slot["missing"].update(rep.get("missing_anchors") or [])

        all_reports: list[dict[str, Any]] = []
        for slot in merged_reports.values():
            present_set = set(slot["present"])
            global_set = set(slot["global"]) - present_set
            missing_set = set(slot["missing"]) - present_set - global_set
            all_reports.append(
                {
                    "playbook_id": slot["playbook_id"],
                    "ref_name": slot["ref_name"],
                    "present_anchors": sorted(present_set),
                    "global_anchors": sorted(global_set),
                    "missing_anchors": sorted(missing_set),
                }
            )

        central_res: dict[str, Any] = {}
        if all_reports:
            try:
                central_res = call("/playbooks/anchor-health", {"reports": all_reports})
                if central_res.get("status") == "ok":
                    self.events.publish("state_changed", {"scope": "methods", "action": "check_anchors"})
            except ProjectionUnavailable as exc:
                return {"status": "unavailable", "error": str(exc)}

        return {
            "status": "ok",
            "scanned_workspaces": scanned_workspaces,
            "reports_submitted": len(all_reports),
            "central": central_res,
        }

    def team_methods_export_skill(self, body: dict[str, Any]) -> dict[str, Any]:
        """Preview or write a promoted Playbook as a standard repo SKILL.md or .cursor/rules/*.mdc (S4)."""
        playbook_id = str(body.get("playbook_id") or body.get("id") or "").strip()
        if not playbook_id:
            return {"status": "invalid_request", "error": "缺少 playbook_id"}
        fmt = str(body.get("format") or "skill_md").strip().casefold()
        dry_run = bool(body.get("dry_run", True))
        overwrite = bool(body.get("overwrite", False))

        try:
            read_res = self._broker_caller()("/playbooks/read", {"playbook_id": playbook_id})
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}
        pb = read_res.get("playbook") if isinstance(read_res, dict) else None
        if not isinstance(pb, dict):
            return {"status": "not_found", "error": "未找到对应的实战流程卡片"}

        try:
            rendered = render_playbook_as_repo_skill(pb, target_format=fmt)
        except ValueError as exc:
            return {"status": "invalid_request", "error": str(exc)}

        if dry_run:
            return {
                **rendered,
                "dry_run": True,
            }

        ws_path_str = str(body.get("workspace_path") or "").strip()
        enabled_ws = [w for w in self.sidecar.state.list_workspaces() if w.enabled and w.root_path]
        target_ws_root: Path | None = None
        if ws_path_str:
            req_resolved = Path(ws_path_str).expanduser().resolve()
            for w in enabled_ws:
                if Path(w.root_path).expanduser().resolve() == req_resolved:
                    target_ws_root = req_resolved
                    break
            if target_ws_root is None:
                return {"status": "forbidden", "error": "仅允许导出到已启用的本地工作区目录"}
        elif len(enabled_ws) == 1:
            target_ws_root = Path(enabled_ws[0].root_path).expanduser().resolve()
        else:
            return {"status": "invalid_request", "error": "请指定要写入的本地工作区目录"}

        rel_target = str(body.get("rel_path") or rendered["suggested_rel_path"]).strip()
        written = write_promoted_skill(
            target_ws_root,
            rel_target,
            rendered["content"],
            overwrite=overwrite,
        )
        return {
            **rendered,
            **written,
            "dry_run": False,
        }

    def distill_playbooks(self, body: dict[str, Any]) -> dict[str, Any]:
        ws_path = str(body.get("workspace_path") or "").strip()
        if not ws_path:
            enabled = [w for w in self.sidecar.state.list_workspaces() if w.enabled and w.root_path]
            ws_path = enabled[0].root_path if enabled else "."
        result = self.sidecar.distill_playbooks_now(
            workspace_path=ws_path,
            dry_run=bool(body.get("dry_run", False)),
            max_sessions=int(body.get("max_sessions", 6) or 6),
        )
        if result.get("created") or result.get("updated"):
            self.events.publish("state_changed", {"scope": "methods", "action": "distill"})
        return result

    def team_planes_status(self) -> dict[str, Any]:
        try:
            return self._broker_caller()("/admin/planes/status", {})
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}

    def team_planes_reindex(self, body: dict[str, Any]) -> dict[str, Any]:
        plane = str(body.get("plane") or "all").strip()
        try:
            return self._broker_caller()("/admin/planes/reindex", {"plane": plane})
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}

    def team_planes_reset(self, body: dict[str, Any]) -> dict[str, Any]:
        plane = str(body.get("plane") or "").strip()
        project_id = str(body.get("project_id") or "").strip()
        confirmed = bool(body.get("confirmed", False))
        try:
            res = self._broker_caller()(
                "/admin/planes/reset",
                {"plane": plane, "project_id": project_id, "confirmed": confirmed},
            )
            if res.get("status") == "ok":
                self._invalidate_projects_cache()
                self.events.publish("state_changed", {"scope": "planes", "plane": plane})
            return res
        except ProjectionUnavailable as exc:
            return {"status": "unavailable", "error": str(exc)}

    def team_brief(self, *, project_id: str = "", module: str = "") -> dict[str, Any]:
        ws = self.team_workspace(project_id=project_id, query=module)
        if ws.get("status") != "ok" or not ws.get("current"):
            return ws
        return build_module_brief(ws["current"], topic=module)

    def team_diagnostics(self) -> dict[str, Any]:
        local_usage = usage_summary(self.paths.root, include_plugin=True, days=7)
        try:
            remote = self._broker_caller()("/web/diagnostics", {})
            return {**remote, "local_llm_usage": local_usage}
        except ProjectionUnavailable as exc:
            return {
                "status": "unavailable",
                "error": str(exc),
                "local_llm_usage": local_usage,
            }

    def value_summary(self, *, days: int = 7) -> dict[str, Any]:
        window = max(1, min(30, int(days or 7)))
        ledger = getattr(self.sidecar, "value_ledger", None)
        local_summary = (
            ledger.summary(days=window)
            if ledger is not None
            else {
                "window_days": window,
                "totals": {},
                "totals_30d": {},
                "recent_events": [],
                "updated_at": "",
            }
        )
        team_impact: dict[str, Any] = {
            "window_days": window,
            "unique_teammates_helped": 0,
            "total_reuses": 0,
            "top_resources": [],
            "reachable": False,
        }
        try:
            remote = self._broker_caller()(
                WEB_IMPACT_SUMMARY_PATH,
                {"days": window, "limit": 6},
            )
            if isinstance(remote, dict) and remote.get("status") == "ok":
                team_impact = {
                    "window_days": int(remote.get("window_days") or window),
                    "unique_teammates_helped": int(remote.get("unique_teammates_helped") or 0),
                    "total_reuses": int(remote.get("total_reuses") or 0),
                    "top_resources": list(remote.get("top_resources") or []),
                    "reachable": True,
                }
        except Exception:
            pass
        return {
            "status": "ok",
            "window_days": window,
            "local": local_summary,
            "team_impact": team_impact,
        }

    def quick_launch_options(
        self,
        *,
        agent: str = "codex",
        project_id: str = "",
        workspace_path: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        viewer = self._viewer_user_id()
        clean_pid = str(project_id or "").strip()
        clean_agent = str(agent or "codex").strip().casefold()

        projects_map: dict[str, dict[str, Any]] = {}
        central_users: list[dict[str, Any]] = []
        try:
            call = self._broker_caller()
            projects_map = self._get_authorized_projects(call)
            try:
                users_res = call("/identity/users", {})
                if isinstance(users_res, dict) and users_res.get("status") == "ok":
                    central_users = [
                        u for u in (users_res.get("users") or []) if isinstance(u, dict)
                    ]
            except Exception:
                central_users = []
        except ProjectionUnavailable:
            projects_map = {}

        user_profile_map: dict[str, dict[str, str]] = {}
        for u in central_users:
            uid = str(u.get("user_id") or "").strip()
            if not uid:
                continue
            user_profile_map[uid] = {
                "display_name": str(u.get("display_name") or "").strip(),
                "job_title": str(u.get("job_title") or "").strip(),
            }
        identity = self.sidecar.state.get_identity()
        if identity is not None and identity.user_id:
            user_profile_map.setdefault(
                identity.user_id,
                {
                    "display_name": str(identity.display_name or "").strip(),
                    "job_title": str(identity.job_title or "").strip(),
                },
            )

        enabled_ws = [
            ws
            for ws in self.sidecar.state.list_workspaces()
            if getattr(ws, "enabled", False)
            and str(getattr(ws, "root_path", "") or getattr(ws, "workspace_path", "") or "").strip()
        ]

        # Build enriched workspace options linked with central project metadata
        workspace_options: list[dict[str, Any]] = []
        ws_ids_by_project: dict[str, list[str]] = {}
        active_ws_path = str(workspace_path or "").strip()

        for ws in enabled_ws:
            root = str(getattr(ws, "root_path", "") or getattr(ws, "workspace_path", "") or "").strip()
            wid = str(getattr(ws, "workspace_id", "") or "").strip()
            dname = str(getattr(ws, "display_name", "") or wid or Path(root).name).strip()
            ws_fps: set[str] = set()
            try:
                p = Path(root).expanduser().resolve()
                if p.exists():
                    ws_fps = set(repo_fingerprints_for_path(p))
            except OSError:
                ws_fps = set()

            matched_proj_key = ""
            matched_proj: dict[str, Any] | None = None
            for pk, prec in projects_map.items():
                if not isinstance(prec, dict):
                    continue
                rec_pid = str(prec.get("project_id") or "")
                rec_wids = {str(x).strip().casefold() for x in (prec.get("workspace_ids") or []) if str(x).strip()}
                rec_fps = {str(x).strip() for x in (prec.get("repo_fingerprints") or []) if str(x).strip()}
                if (
                    wid.casefold() in rec_wids
                    or wid.casefold() == rec_pid.casefold()
                    or wid.casefold() == pk.casefold()
                    or (ws_fps and (ws_fps & rec_fps))
                ):
                    matched_proj_key = pk
                    matched_proj = prec
                    break

            proj_pid = str(matched_proj.get("project_id") or "") if matched_proj else ""
            proj_name = str(matched_proj.get("display_name") or "") if matched_proj else ""
            proj_aliases = [
                str(a).strip()
                for a in ((matched_proj.get("aliases") or []) if matched_proj else [])
                if str(a).strip()
            ]
            proj_members: list[str] = []
            if matched_proj:
                seen_m: set[str] = set()
                for entry in (matched_proj.get("maintainers") or []):
                    uid = str(entry.get("user_id") or "").strip() if isinstance(entry, dict) else ""
                    if uid and uid not in seen_m:
                        seen_m.add(uid)
                        proj_members.append(uid)
                for uid in (matched_proj.get("member_user_ids") or []):
                    clean_u = str(uid or "").strip()
                    if clean_u and clean_u not in seen_m:
                        seen_m.add(clean_u)
                        proj_members.append(clean_u)
                creator = str(matched_proj.get("created_by") or "").strip()
                if creator and creator not in seen_m:
                    seen_m.add(creator)
                    proj_members.append(creator)

            is_active = bool(
                clean_pid
                and (
                    clean_pid.casefold() in {matched_proj_key.casefold(), proj_pid.casefold(), wid.casefold()}
                )
            )
            if is_active and not active_ws_path:
                active_ws_path = root

            if matched_proj_key:
                ws_ids_by_project.setdefault(matched_proj_key, []).append(wid)
            if proj_pid:
                ws_ids_by_project.setdefault(proj_pid, []).append(wid)

            workspace_options.append(
                {
                    "workspace_id": wid,
                    "display_name": dname,
                    "root_path": root,
                    "project_key": matched_proj_key,
                    "project_id": proj_pid,
                    "project_name": proj_name or dname,
                    "aliases": proj_aliases,
                    "member_user_ids": proj_members,
                    "is_active_project": is_active,
                }
            )

        # Build unified member directory across active project + all visible projects + central users
        member_agg: dict[str, dict[str, Any]] = {}

        def _ensure_member(uid: str) -> dict[str, Any]:
            clean_u = str(uid or "").strip()
            if clean_u not in member_agg:
                prof = user_profile_map.get(clean_u) or {}
                member_agg[clean_u] = {
                    "user_id": clean_u,
                    "display_name": prof.get("display_name") or "",
                    "job_title": prof.get("job_title") or "",
                    "role": "",
                    "project_ids": [],
                    "workspace_ids": [],
                    "in_active_project": False,
                    "is_self": (bool(viewer) and clean_u == viewer),
                }
            return member_agg[clean_u]

        for pk, prec in projects_map.items():
            if not isinstance(prec, dict):
                continue
            rec_pid = str(prec.get("project_id") or pk)
            is_act_proj = bool(clean_pid and clean_pid.casefold() in {pk.casefold(), rec_pid.casefold()})
            linked_wids = list(dict.fromkeys([*ws_ids_by_project.get(pk, []), *ws_ids_by_project.get(rec_pid, [])]))
            maintainers = {
                str(e.get("user_id") or "").strip()
                for e in (prec.get("maintainers") or [])
                if isinstance(e, dict) and str(e.get("user_id") or "").strip()
            }
            creator = str(prec.get("created_by") or "").strip()
            all_uids = list(
                dict.fromkeys(
                    [
                        *maintainers,
                        *[str(u or "").strip() for u in (prec.get("member_user_ids") or []) if str(u or "").strip()],
                        *([creator] if creator else []),
                    ]
                )
            )
            for uid in all_uids:
                rec = _ensure_member(uid)
                if rec_pid and rec_pid not in rec["project_ids"]:
                    rec["project_ids"].append(rec_pid)
                for wid in linked_wids:
                    if wid not in rec["workspace_ids"]:
                        rec["workspace_ids"].append(wid)
                if is_act_proj:
                    rec["in_active_project"] = True
                    if uid in maintainers:
                        rec["role"] = "项目维护者"
                    elif uid == creator and not rec["role"]:
                        rec["role"] = "项目创建者"
                    elif not rec["role"]:
                        rec["role"] = "项目成员"

        for u in central_users:
            uid = str(u.get("user_id") or "").strip()
            if not uid:
                continue
            rec = _ensure_member(uid)
            if not rec["role"]:
                rec["role"] = "团队成员"

        members_list = sorted(
            member_agg.values(),
            key=lambda m: (
                1 if m["is_self"] else 0,
                0 if m["in_active_project"] else 1,
                0 if m["workspace_ids"] else 1,
                str(m["display_name"] or m["user_id"]).casefold(),
            ),
        )

        sessions = list_recent_agent_sessions(
            clean_agent,
            workspaces=workspace_options,
            workspace_path=active_ws_path,
            limit=limit,
            home=self.paths.root,
        )

        return {
            "status": "ok",
            "viewer": viewer,
            "active_project_id": clean_pid,
            "agent": clean_agent,
            "workspaces": workspace_options,
            "members": members_list,
            "sessions": sessions,
        }

    def _resolve_quick_launch_workspace(
        self,
        *,
        workspace_path: str = "",
        project_id: str = "",
        session_workspace_path: str = "",
    ) -> tuple[Path | None, str]:
        enabled = [
            ws
            for ws in self.sidecar.state.list_workspaces()
            if getattr(ws, "enabled", False)
            and str(getattr(ws, "root_path", "") or getattr(ws, "workspace_path", "") or "").strip()
        ]

        def _ws_dir(ws: Any) -> Path | None:
            raw = str(getattr(ws, "root_path", "") or getattr(ws, "workspace_path", "") or "").strip()
            if not raw:
                return None
            cand = Path(raw).expanduser().resolve()
            return cand if cand.is_dir() else None

        def _label_for_dir(target: Path) -> str:
            tkey = str(target.resolve()).casefold()
            for ws in enabled:
                cand = _ws_dir(ws)
                if cand is not None and str(cand.resolve()).casefold() == tkey:
                    return str(getattr(ws, "display_name", "") or getattr(ws, "workspace_id", "") or cand.name).strip()
            return target.name

        for candidate_raw in (workspace_path, session_workspace_path):
            raw_ws = str(candidate_raw or "").strip()
            if raw_ws:
                try:
                    cand = Path(raw_ws).expanduser().resolve()
                    if cand.is_dir():
                        return cand, _label_for_dir(cand)
                except OSError:
                    pass

        if project_id:
            clean_pid = str(project_id).strip()
            candidate_ws_ids: set[str] = {clean_pid}
            try:
                projects = self._get_authorized_projects(self._broker_caller())
                proj_rec = projects.get(clean_pid)
                if not isinstance(proj_rec, dict):
                    for prec in projects.values():
                        if isinstance(prec, dict) and str(prec.get("project_id") or "").strip().casefold() == clean_pid.casefold():
                            proj_rec = prec
                            break
                if isinstance(proj_rec, dict):
                    if proj_rec.get("project_id"):
                        candidate_ws_ids.add(str(proj_rec["project_id"]).strip())
                    for wid in proj_rec.get("workspace_ids") or []:
                        if str(wid).strip():
                            candidate_ws_ids.add(str(wid).strip())
            except Exception:
                pass
            candidate_cf = {cid.casefold() for cid in candidate_ws_ids if cid}
            for ws in enabled:
                wid = str(getattr(ws, "workspace_id", "") or "").strip().casefold()
                dname = str(getattr(ws, "display_name", "") or "").strip().casefold()
                cand = _ws_dir(ws)
                if cand is None:
                    continue
                if (
                    wid in candidate_cf
                    or dname in candidate_cf
                    or cand.name.casefold() in candidate_cf
                ):
                    return cand, _label_for_dir(cand)
        for ws in enabled:
            cand = _ws_dir(ws)
            if cand is not None:
                return cand, _label_for_dir(cand)
        return None, ""

    @staticmethod
    def _build_quick_launch_prompt(
        body: dict[str, Any],
        *,
        resolved_workspace_name: str = "",
        session_context_block: str = "",
    ) -> tuple[str, str]:
        scenario = str(body.get("scenario") or "help").strip().casefold()
        target_name = str(body.get("target_name") or "").strip()
        target_id = str(body.get("target_id") or "").strip()
        topic = str(body.get("topic") or "").strip()
        task_kind = str(body.get("task_kind") or "bug").strip().casefold()
        custom_prompt = str(body.get("prompt") or "").strip()
        ws_label = str(resolved_workspace_name or body.get("workspace_name") or "").strip()

        def _who_text(default: str = "") -> str:
            if target_name and target_id and target_name.casefold() != target_id.casefold():
                return f"{target_name}（{target_id}）"
            return target_name or target_id or default

        ws_clause = f"【目标工作区：{ws_label}】\n" if ws_label else ""
        session_suffix = f"\n\n{session_context_block}" if session_context_block else ""

        if scenario == "roleplay":
            who = _who_text("指定同事")
            focus_clause = f"重点针对「{topic}」" if topic else "结合当前会话上下文、方案或改动"
            return (
                f"{QUICK_LAUNCH_PROMPT_PREFIX} 扮演同事视角（{who}）\n"
                f"{ws_clause}"
                f"请先通过 shared-context（consult_context / manage_my_methods）检索同事 {who} "
                f"已分享的评审标尺、判断框架、代码习惯与工作流，精读后以 TA 的专业视角为我开展评审、开发或给出具体修改建议（{focus_clause}）。"
                f"{session_suffix}",
                f"扮演 {who}",
            )
        if scenario == "submit_review":
            who = _who_text("")
            who_clause = f"同事 {who}" if who else "合适同事（请结合当前工作区成员确认）"
            topic_clause = f"（补充说明：{topic}）" if topic else ""
            return (
                f"{QUICK_LAUNCH_PROMPT_PREFIX} 请求同事协助提审（{who or '待确认'}）\n"
                f"{ws_clause}"
                f"请结合当前会话上下文与本工作区最新改动，先快速核查代码/配置规范与改动范围，整理清晰的提审摘要（背景、改动点、自测结果、风险注意项），"
                f"确认后调用 handoff_work_intent(action='handoff', include_local_changes='auto') 投递给 {who_clause}，明确请求对方协助评审并帮忙提审{topic_clause}。"
                f"{session_suffix}",
                f"请 {who or '同事'} 帮我提审",
            )
        if scenario == "handoff":
            who = _who_text("")
            who_clause = f"同事 {who}" if who else "相关同事（请结合当前工作区成员确认）"
            topic_clause = f"（补充说明：{topic}）" if topic else ""
            return (
                f"{QUICK_LAUNCH_PROMPT_PREFIX} 打包上下文与改动交接（{who or '待确认'}）\n"
                f"{ws_clause}"
                f"请结合当前会话的关键上下文结论以及本地未提交的代码 Diff / Excel 配置表变更，"
                f"整理成结构化交接摘要并确认收件人与期望动作，随后调用 handoff_work_intent(action='handoff', include_local_changes='auto') 打包投递给 {who_clause}{topic_clause}，让对方 AI 可直接接力。"
                f"{session_suffix}",
                f"打包交接给 {who or '同事'}",
            )
        if scenario == "delegate_task":
            kind_labels = {
                "bug": "Bug 修复",
                "optimize": "优化改造",
                "feature": "新需求开发",
            }
            kind_label = kind_labels.get(task_kind, "Bug / 优化 / 需求")
            who = _who_text("")
            who_clause = f"同事 {who}" if who else "负责该模块的同事（请结合当前工作区成员确认）"
            desc_clause = f"需求/问题描述：「{topic}」" if topic else "请先结合当前会话上下文整理具体的 Bug/优化/需求描述"
            return (
                f"{QUICK_LAUNCH_PROMPT_PREFIX} 投递{kind_label}任务（{who or '待确认'}）\n"
                f"{ws_clause}"
                f"{desc_clause}。请整理清晰的背景、涉及模块/文件线索、预期改动目标与验收口径，"
                f"确认后调用 handoff_work_intent(action='handoff', include_local_changes='auto') 投递给 {who_clause}，请对方 AI 直接接手开发/修改并在完成后回传结论。"
                f"{session_suffix}",
                f"投递{kind_label}给 {who or '同事'}",
            )
        if scenario == "conflict":
            who = _who_text("")
            who_clause = f"，并重点核对与同事 {who} 的重叠改动" if who else ""
            topic_clause = f"（重点关注：{topic}）" if topic else ""
            return (
                f"{QUICK_LAUNCH_PROMPT_PREFIX} 开启改动冲突预审\n"
                f"{ws_clause}"
                f"请调用 review_conflicts(action='check', include_related_repos=True)，"
                f"检查我当前未提交的代码和 Excel 配置表改动是否与同事撞车{who_clause}{topic_clause}；若有重叠请按规则发起冲突预审并给出合并建议。"
                f"{session_suffix}",
                "开启冲突预审",
            )
        if scenario == "workflow":
            title = topic or "当前任务"
            if target_id.startswith("pb_"):
                pb_title = target_name or topic or "团队实战工作流"
                return (
                    f"{QUICK_LAUNCH_PROMPT_PREFIX} 按工作流开发（{pb_title}）\n"
                    f"{ws_clause}"
                    f"请先调用 read_context(resource_id='{target_id}', operation='full_text') "
                    f"读取团队实战工作流《{pb_title}》的完整步骤、工具链与避坑要求"
                    + (f"，然后围绕「{topic}」带我逐步开发执行。" if topic else "，然后核对当前任务并带我按步骤开发执行。")
                    + session_suffix,
                    f"按工作流开发：{pb_title}",
                )
            who = _who_text("")
            if who:
                return (
                    f"{QUICK_LAUNCH_PROMPT_PREFIX} 按同事工作流开发（{who}）\n"
                    f"{ws_clause}"
                    f"请优先检索同事 {who} 在本项目中沉淀的实战工作流（Playbooks）与开发规范（consult_context / manage_my_methods），"
                    f"围绕「{title}」列出关键 Skill、工具链与避坑步骤，并带我按该工作流逐步开发执行。"
                    f"{session_suffix}",
                    f"按 {who} 工作流开发",
                )
            return (
                f"{QUICK_LAUNCH_PROMPT_PREFIX} 按工作流开发（AI 自动匹配）\n"
                f"{ws_clause}"
                f"请调用 consult_context(goal='{title}', domains=['team_methods', 'project_rules'])，"
                "由你自主判断并检索当前项目最匹配的团队实战工作流（Playbooks），列出关键 Skill/工具链与避坑步骤，带我按步骤开发执行。"
                f"{session_suffix}",
                f"按工作流开发：{title}",
            )
        if scenario == "brief":
            mod = topic or "当前核心模块"
            who = _who_text("")
            who_clause = f"（并重点整理同事 {who} 在该模块下的相关沉淀与约定）" if who else ""
            return (
                f"{QUICK_LAUNCH_PROMPT_PREFIX} 获取模块相关信息（{mod}）\n"
                f"{ws_clause}"
                f"请调用 get_module_brief(module_or_topic='{mod}', include_methods=True)，"
                f"为我聚合输出《{mod}》的必守项目规则、设计演进背景、关联文档与团队实战工作流{who_clause}。"
                f"{session_suffix}",
                f"模块信息：{mod}",
            )
        if scenario == "custom" and custom_prompt:
            who = _who_text("")
            who_line = f"【关联同事：{who}】\n" if who else ""
            if custom_prompt.lstrip().startswith(QUICK_LAUNCH_PROMPT_PREFIX):
                prompt_text = f"{custom_prompt}{session_suffix}"
            else:
                prompt_text = f"{QUICK_LAUNCH_PROMPT_PREFIX}\n{ws_clause}{who_line}{custom_prompt}{session_suffix}"
            return prompt_text, topic or "自定义快启"
        return (
            f"{QUICK_LAUNCH_PROMPT_PREFIX} 能力导航与状态自检\n"
            f"{ws_clause}"
            "请调用 shared_context_help(action='overview')，告诉我当前账号与项目共享状态，以及最适合我马上试用的核心能力。",
            "能力导航",
        )

    def quick_launch(self, body: dict[str, Any]) -> dict[str, Any]:
        identity = self.sidecar.state.get_identity()
        actor_uid = str(identity.user_id) if identity is not None else "local_user"
        agent = str(body.get("agent") or "codex").strip().lower()
        dry_run = bool(body.get("dry_run", False))
        session_id = str(body.get("session_id") or "").strip()
        session_agent = str(body.get("session_agent") or "").strip().lower()
        session_title = str(body.get("session_title") or "").strip()

        enabled_ws = [
            ws
            for ws in self.sidecar.state.list_workspaces()
            if getattr(ws, "enabled", False)
        ]

        session_detail: dict[str, Any] | None = None
        if session_id:
            session_detail = resolve_local_session_detail(
                session_agent or (agent if agent != "clipboard" else ""),
                session_id,
                workspaces=enabled_ws,
                home=self.paths.root,
            )
            if session_detail and not session_agent:
                session_agent = str(session_detail.get("agent") or "").strip().lower()
            if session_detail and not session_title:
                session_title = str(session_detail.get("title") or "").strip()

        ws_dir, resolved_ws_name = self._resolve_quick_launch_workspace(
            workspace_path=str(body.get("workspace_path") or ""),
            project_id=str(body.get("project_id") or ""),
            session_workspace_path=str((session_detail or {}).get("workspace_path") or ""),
        )

        can_native_resume = bool(
            session_id
            and agent in {"codex", "claude-code", "codemaker"}
            and (not session_agent or session_agent == agent)
        )

        def _build_session_context_block() -> str:
            if not session_id:
                return ""
            extracted = extract_session_context_excerpt(
                session_agent or (agent if agent != "clipboard" else ""),
                session_id,
                workspaces=enabled_ws,
                home=self.paths.root,
            )
            excerpt = str(extracted.get("excerpt") or "").strip()
            title = str(extracted.get("title") or session_title or session_id[:12]).strip()
            if not excerpt:
                return ""
            return f"【关联本地会话上下文：{title}】\n{excerpt}"

        session_context_block = "" if can_native_resume else _build_session_context_block()
        prompt_text, window_label = self._build_quick_launch_prompt(
            body,
            resolved_workspace_name=resolved_ws_name,
            session_context_block=session_context_block,
        )
        ledger = getattr(self.sidecar, "value_ledger", None)

        if agent == "clipboard":
            copied = copy_text_to_clipboard(prompt_text) if not dry_run else True
            if ledger is not None:
                try:
                    ledger.record_metric("quick_launches", 1)
                except Exception:
                    pass
            return {
                "status": "clipboard_copied",
                "agent": "clipboard",
                "clipboard_copied": copied,
                "prompt_text": prompt_text,
                "label": window_label,
                "resolved_workspace_path": str(ws_dir) if ws_dir else "",
                "resolved_workspace_name": resolved_ws_name,
                "resumed_session_id": "",
                "session_context_attached": bool(session_context_block),
            }

        if ws_dir is None:
            fallback_block = session_context_block or _build_session_context_block()
            fallback_prompt, _ = self._build_quick_launch_prompt(
                body,
                resolved_workspace_name=resolved_ws_name,
                session_context_block=fallback_block,
            )
            copied = copy_text_to_clipboard(fallback_prompt) if not dry_run else True
            return {
                "status": "fallback_clipboard",
                "reason": "no_enabled_workspace_found",
                "agent": agent,
                "clipboard_copied": copied,
                "prompt_text": fallback_prompt,
                "label": window_label,
                "resolved_workspace_path": "",
                "resolved_workspace_name": resolved_ws_name,
                "resumed_session_id": "",
                "session_context_attached": bool(fallback_block),
            }

        policies = self.sidecar.state.get_policies()
        perm_mode = str(
            body.get("permission_mode")
            or getattr(policies, "collaboration_cli_permission_mode", "default")
            or "default"
        ).strip().lower()
        launcher = VisibleAgentLauncher(self.paths)
        launch_id = f"ql-{int(time.time())}"
        result = launcher.launch(
            actor_user_id=actor_uid,
            agent=agent,
            workspace_path=ws_dir,
            prompt_text=prompt_text,
            handoff_id=launch_id,
            mode="interactive",
            resume_session_id=session_id if can_native_resume else "",
            window_title=f"shared-context | {window_label}",
            permission_mode=perm_mode,
            dry_run=dry_run,
        )
        # If CLI was unavailable and fell back to clipboard while native resume was planned,
        # re-copy with session excerpt attached so context is preserved.
        attached_context = bool(session_context_block)
        final_prompt = prompt_text
        if result.get("status") == "fallback_clipboard" and can_native_resume and session_id:
            fallback_block = _build_session_context_block()
            if fallback_block:
                final_prompt, _ = self._build_quick_launch_prompt(
                    body,
                    resolved_workspace_name=resolved_ws_name,
                    session_context_block=fallback_block,
                )
                if not dry_run:
                    copy_text_to_clipboard(final_prompt)
                attached_context = True

        if ledger is not None and result.get("status") in {"ok", "fallback_clipboard"}:
            try:
                ledger.record_metric("quick_launches", 1)
            except Exception:
                pass
        return {
            **result,
            "prompt_text": final_prompt,
            "label": window_label,
            "resolved_workspace_path": str(ws_dir),
            "resolved_workspace_name": resolved_ws_name,
            "resumed_session_id": (
                session_id if (can_native_resume and result.get("status") == "ok") else ""
            ),
            "session_context_attached": attached_context,
        }
