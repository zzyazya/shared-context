from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, TYPE_CHECKING
from uuid import uuid4

from ..contracts.change_bundle import is_change_bundle_media
from ..contracts.models import ContextEvent
from ..contracts.policy import PolicyGate
from ..contracts.utils import now_iso
from ..contracts.work_intent import (
    AGENT_ACTIONABLE_COLLABORATION_MODES,
    COLLABORATION_CLI_PERMISSION_MODE_ENV,
    build_inbound_collaboration_prompt,
    build_reply_continuation_prompt,
    format_human_readable_intent,
    normalize_cli_permission_mode,
    work_intent_id,
)
from ..contracts.conflict_review import (
    CONFLICT_REVIEW_NOTIFICATION_EVENT,
    CONFLICT_REVIEW_RESULT_EVENT,
)
from .agent_launcher import (
    VisibleAgentLauncher,
    copy_text_to_clipboard,
    detect_available_agents,
    extract_last_assistant_message_from_codex_jsonl,
    find_latest_codex_session,
)
from .collaboration_state import CollaborationLocalStore
from .desktop_notifier import spawn_desktop_popup

if TYPE_CHECKING:
    from .sidecar import LocalSidecar


class CollaborationCoordinator:
    """Orchestrates desktop notifications, visible CLI launches, audit records,
    reply-back delivery, and bi-directional session continuation."""

    def __init__(self, sidecar: LocalSidecar):
        self.sidecar = sidecar
        self.paths = sidecar.paths
        self.store = CollaborationLocalStore(self.paths)
        self.launcher = VisibleAgentLauncher(self.paths)

    def _emit_desktop_event(self, event_type: str, payload: dict[str, Any]) -> bool:
        """Push real-time event to connected Desktop Workbench SSE clients.

        Returns True when at least one workbench client is subscribed (so legacy
        Tkinter popups can be suppressed).
        """
        hub = getattr(self.sidecar, "_desktop_event_hub", None)
        if hub is None:
            return False
        try:
            hub.publish(event_type, payload)
            return int(hub.subscriber_count()) > 0
        except Exception:
            return False

    def _sidecar_callback_connection(self) -> tuple[str, str]:
        services = self.paths.runtime / "services"
        token = ""
        try:
            auth = json.loads((services / "sidecar-auth" / "auth.json").read_text(encoding="utf-8"))
            token = str(auth.get("token") or "")
        except (OSError, ValueError, KeyError, TypeError):
            pass
        bound_port = int(getattr(self.sidecar, "_bound_local_port", 0) or 0)
        if 1 <= bound_port <= 65535 and token:
            return f"http://127.0.0.1:{bound_port}/collaboration/launch-finished", token
        try:
            record = json.loads((services / "sidecar.json").read_text(encoding="utf-8"))
            port = int(record["port"])
            if 1 <= port <= 65535 and token:
                return f"http://127.0.0.1:{port}/collaboration/launch-finished", token
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return "", ""

    def _match_workspace_path(self, workspace_id: str) -> str:
        ws_id = str(workspace_id or "").strip()
        if ws_id:
            ws = self.sidecar.state.find_workspace(workspace_id=ws_id)
            if ws is not None and ws.root_path:
                return ws.root_path
        enabled = [w for w in self.sidecar.state.list_workspaces() if w.enabled and w.root_path]
        return enabled[0].root_path if enabled else ""

    def record_outbound_anchor(
        self,
        *,
        handoff_id: str,
        thread_id: str,
        workspace_id: str,
        workspace_path: str,
        summary: str,
        explicit_origin: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Bind A-side's active local session to this collaboration thread."""

        active = self.store.latest_active_session(workspace_path=workspace_path) or {}
        origin = {
            "agent": str((explicit_origin or {}).get("agent") or active.get("agent") or "").strip().casefold(),
            "session_id": str((explicit_origin or {}).get("session_id") or active.get("session_id") or "").strip(),
            "workspace_id": str(workspace_id or "").strip(),
            "summary": str(summary or "").strip()[:600],
        }
        origin = {k: v for k, v in origin.items() if v}
        if thread_id or handoff_id:
            self.store.bind_thread_session(
                thread_id=thread_id or handoff_id,
                handoff_id=handoff_id,
                agent=origin.get("agent", ""),
                session_id=origin.get("session_id", ""),
                workspace_path=workspace_path,
                workspace_id=workspace_id,
                summary=origin.get("summary", ""),
                transcript_path=str(active.get("transcript_path") or ""),
            )
        return origin

    def on_incoming_notification(
        self,
        notification: dict[str, Any],
        *,
        spawn_ui: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(notification, dict):
            return {"status": "invalid_request", "reason": "notification_object_required"}
        event_type = str(notification.get("event_type") or "").strip()
        if event_type not in {
            "work_intent_handoff",
            "work_intent_reply",
            "reply_preview",
            CONFLICT_REVIEW_NOTIFICATION_EVENT,
            CONFLICT_REVIEW_RESULT_EVENT,
        }:
            return {"status": "invalid_request", "reason": "unsupported_notification_event_type"}

        if event_type == CONFLICT_REVIEW_NOTIFICATION_EVENT:
            review_id = str(notification.get("review_id") or "").strip()
            if self.sidecar.conflicts.can_auto_respond_from_grant(notification):
                notif_copy = dict(notification)
                threading.Thread(
                    target=self.sidecar.conflicts.try_auto_respond_from_grant,
                    args=(notif_copy,),
                    name="shared-context-conflict-auto-grant",
                    daemon=True,
                ).start()
                identity = self.sidecar.state.get_identity()
                self.sidecar.audit.record(
                    "conflict_review_auto_responded",
                    actor_user_id=identity.user_id if identity else "",
                    action="auto_respond_grant",
                    decision="allow",
                    reason="active_short_grant",
                    resource_id=review_id,
                    payload={
                        "requester_user_id": str(notification.get("requester_user_id") or ""),
                        "repo_key": str(notification.get("repo_key") or ""),
                        "file_count": int(notification.get("file_count") or len(notification.get("files") or [])),
                    },
                )
                return {
                    "status": "ok",
                    "event_key": f"conflict:{review_id}",
                    "auto_responded": True,
                    "popup_spawned": False,
                }
            event_key = f"conflict:{review_id}"
            enriched = dict(notification)
            matched_ws = self._match_workspace_path(str(enriched.get("workspace_id") or ""))
            if matched_ws and not enriched.get("matched_workspace_path"):
                enriched["matched_workspace_path"] = matched_ws
            is_new = self.store.enqueue_notification(event_key, enriched)
            popup_spawned = False
            if is_new:
                handled_by_workbench = self._emit_desktop_event(
                    "notification",
                    {"event_key": event_key, "notification": enriched},
                )
                if spawn_ui and not handled_by_workbench:
                    bound_port = int(getattr(self.sidecar, "_bound_local_port", 0) or 0)
                    popup_spawned = spawn_desktop_popup(
                        self.paths.root,
                        team_home=self.paths.team_root,
                        sidecar_port=bound_port,
                    )
            return {
                "status": "ok",
                "event_key": event_key,
                "is_new": is_new,
                "popup_spawned": popup_spawned,
            }

        if event_type == CONFLICT_REVIEW_RESULT_EVENT:
            review_id = str(notification.get("review_id") or "").strip()
            peer_uid = str(notification.get("peer_user_id") or "").strip()
            event_key = f"conflict_result:{review_id}:{peer_uid}"
            enriched = dict(notification)
            peer_label = str(enriched.get("peer_display_name") or peer_uid or "同事")
            resp_mode = str(enriched.get("response_mode") or "")
            summary_preview = str(enriched.get("summary_preview") or enriched.get("note") or "").strip()
            injection_text = (
                f"[shared-context 冲突预审回执] 同事 {peer_label} 已响应冲突预审 {review_id}"
                f"（方式={resp_mode}，状态={enriched.get('review_status', '')}）。"
                + (f"摘要：{summary_preview[:240]} " if summary_preview else "")
                + f"可调用 review_conflicts(action='status', review_id='{review_id}') 获取完整冲突评估。"
            )
            self.store.enqueue_session_injection(
                prompt_text=injection_text,
                handoff_id=review_id,
                thread_id=review_id,
                reply_id=f"{review_id}:{peer_uid}",
                agent="",
                session_id="",
                workspace_path=self._match_workspace_path(str(enriched.get("workspace_id") or "")),
            )
            is_new = self.store.enqueue_notification(event_key, enriched)
            popup_spawned = False
            if is_new:
                handled_by_workbench = self._emit_desktop_event(
                    "notification",
                    {"event_key": event_key, "notification": enriched},
                )
                if spawn_ui and not handled_by_workbench:
                    bound_port = int(getattr(self.sidecar, "_bound_local_port", 0) or 0)
                    popup_spawned = spawn_desktop_popup(
                        self.paths.root,
                        team_home=self.paths.team_root,
                        sidecar_port=bound_port,
                    )
            return {
                "status": "ok",
                "event_key": event_key,
                "is_new": is_new,
                "popup_spawned": popup_spawned,
            }

        handoff_id = str(notification.get("handoff_id") or "").strip()
        reply_id = str(notification.get("reply_id") or "").strip()
        thread_id = str(notification.get("thread_id") or handoff_id).strip()
        if event_type == "work_intent_reply":
            event_key = f"reply:{reply_id or handoff_id}"
        elif event_type == "reply_preview":
            event_key = f"preview:{notification.get('launch_id') or handoff_id}"
        else:
            event_key = f"handoff:{handoff_id}"

        enriched = dict(notification)
        workspace_id = str(enriched.get("workspace_id") or "")
        matched_ws = self._match_workspace_path(workspace_id)
        if matched_ws and not enriched.get("matched_workspace_path"):
            enriched["matched_workspace_path"] = matched_ws

        thread_anchor = self.store.get_thread_session(thread_id) if thread_id else None
        if thread_anchor and thread_anchor.get("session_id"):
            enriched["local_thread_session_id"] = thread_anchor["session_id"]
            enriched["local_thread_agent"] = thread_anchor.get("agent", "")
            if thread_anchor.get("workspace_path"):
                enriched["matched_workspace_path"] = thread_anchor["workspace_path"]

        identity = self.sidecar.state.get_identity()
        actor_uid = identity.user_id if identity else ""

        # For AI collaboration replies returning to requester A, automatically arm Hook continuation.
        # For human-readable messages/replies (notify or execution_mode=human_message), do NOT
        # auto-trigger A's AI; display as a large reading card instead.
        injection_entry: dict[str, Any] | None = None
        if event_type == "work_intent_reply":
            is_human_message = (
                str(enriched.get("collaboration_mode") or "") == "notify"
                or str(enriched.get("execution_mode") or "") == "human_message"
            )
            origin = dict(enriched.get("origin_session") or {})
            if thread_anchor:
                origin.setdefault("agent", thread_anchor.get("agent", ""))
                origin.setdefault("session_id", thread_anchor.get("session_id", ""))
                origin.setdefault("summary", thread_anchor.get("summary", ""))
            enriched["origin_session"] = origin
            if is_human_message:
                self.sidecar.audit.record(
                    "collaboration_reply_received",
                    actor_user_id=actor_uid,
                    action="receive_reply",
                    decision="allow",
                    reason="human_message_notified",
                    resource_id=handoff_id,
                    payload={
                        "reply_id": reply_id,
                        "thread_id": thread_id,
                        "author_user_id": str(enriched.get("author_user_id") or ""),
                        "collaboration_mode": str(enriched.get("collaboration_mode") or ""),
                        "execution_mode": str(enriched.get("execution_mode") or ""),
                    },
                )
            else:
                continuation_prompt = build_reply_continuation_prompt(
                    handoff_id=handoff_id,
                    thread_id=thread_id,
                    replier_user_id=str(enriched.get("author_user_id") or ""),
                    replier_display_name=str(enriched.get("author_display_name") or ""),
                    summary=str(enriched.get("summary") or ""),
                    details=str(enriched.get("details") or ""),
                    status_hint=str(enriched.get("status_hint") or "replied"),
                    execution_agent=str(enriched.get("execution_agent") or ""),
                    execution_mode=str(enriched.get("execution_mode") or ""),
                    remote_session_id=str(enriched.get("remote_session_id") or ""),
                    origin_summary=str(origin.get("summary") or enriched.get("handoff_goal") or ""),
                )
                archive = self.store.archive_prompt(continuation_prompt, label="reply-inbound")
                enriched["continuation_prompt_sha256"] = archive["prompt_sha256"]
                injection_entry = self.store.enqueue_session_injection(
                    prompt_text=continuation_prompt,
                    handoff_id=handoff_id,
                    thread_id=thread_id,
                    reply_id=reply_id,
                    agent=str(origin.get("agent") or ""),
                    session_id=str(origin.get("session_id") or ""),
                    workspace_path=str(enriched.get("matched_workspace_path") or ""),
                )
                self.sidecar.audit.record(
                    "collaboration_reply_received",
                    actor_user_id=actor_uid,
                    action="receive_reply",
                    decision="allow",
                    reason="reply_hook_armed",
                    resource_id=handoff_id,
                    payload={
                        "reply_id": reply_id,
                        "thread_id": thread_id,
                        "author_user_id": str(enriched.get("author_user_id") or ""),
                        "origin_agent": str(origin.get("agent") or ""),
                        "origin_session_id": str(origin.get("session_id") or ""),
                        "injection_id": injection_entry.get("injection_id", ""),
                        **archive,
                    },
                )
        elif event_type == "work_intent_handoff":
            self.sidecar.audit.record(
                "collaboration_handoff_notified",
                actor_user_id=actor_uid,
                action="notify",
                decision="allow",
                reason=str(enriched.get("collaboration_mode") or "handoff"),
                resource_id=handoff_id,
                payload={
                    "thread_id": thread_id,
                    "sender_user_id": str(enriched.get("sender_user_id") or ""),
                    "collaboration_mode": str(enriched.get("collaboration_mode") or "handoff"),
                    "intent_type": str(enriched.get("intent_type") or ""),
                },
            )

        is_new = self.store.enqueue_notification(event_key, enriched)
        popup_spawned = False
        if is_new:
            handled_by_workbench = self._emit_desktop_event(
                "notification",
                {"event_key": event_key, "notification": enriched},
            )
            if spawn_ui and not handled_by_workbench:
                bound_port = int(getattr(self.sidecar, "_bound_local_port", 0) or 0)
                popup_spawned = spawn_desktop_popup(
                    self.paths.root,
                    team_home=self.paths.team_root,
                    sidecar_port=bound_port,
                )
        return {
            "status": "ok",
            "event_key": event_key,
            "is_new": is_new,
            "popup_spawned": popup_spawned,
            **({"injection_id": injection_entry["injection_id"]} if injection_entry else {}),
        }

    def poll_central_notifications(self, *, spawn_ui: bool = True) -> dict[str, Any]:
        """Fallback poller converging unseen incoming handoffs & replies."""

        identity = self.sidecar.state.get_identity()
        policies = self.sidecar.state.get_policies()
        if identity is None or not policies.route_enabled or not policies.team_broker_enabled:
            return {"status": "skipped", "reason": "identity_or_broker_disabled"}
        new_count = 0
        inbox = self.sidecar.list_work_intents(limit=20, direction="incoming")
        if inbox.get("status") == "ok":
            for item in inbox.get("items", []):
                if not isinstance(item, dict):
                    continue
                if str(item.get("recipient_status") or "pending") != "pending":
                    hid = str(item.get("handoff_id") or "").strip()
                    if hid:
                        self.store.mark_handoff_notifications_handled(
                            hid,
                            status="synced_handled",
                            include_previews=False,
                        )
                    continue
                res = self.on_incoming_notification(
                    {
                        "event_type": "work_intent_handoff",
                        "handoff_id": item.get("handoff_id", ""),
                        "thread_id": item.get("thread_id", item.get("handoff_id", "")),
                        "workspace_id": item.get("workspace_id", ""),
                        "sender_user_id": item.get("sender_user_id", ""),
                        "sender_display_name": item.get("sender_display_name", ""),
                        "title": item.get("title", ""),
                        "goal": item.get("goal", ""),
                        **({"body_text": item["body_text"]} if item.get("body_text") else {}),
                        "next_action": item.get("next_action", ""),
                        "intent_type": item.get("intent_type", "general_intent"),
                        "collaboration_mode": item.get("collaboration_mode", "handoff"),
                        **({"change_bundle": item["change_bundle"]} if item.get("change_bundle") else {}),
                        "created_at": item.get("created_at", ""),
                    },
                    spawn_ui=spawn_ui,
                )
                if res.get("is_new"):
                    new_count += 1
        replies = self.sidecar.list_work_handoff_replies(limit=20)
        if replies.get("status") == "ok":
            for item in replies.get("items", []):
                if not isinstance(item, dict):
                    continue
                res = self.on_incoming_notification(
                    {
                        "event_type": "work_intent_reply",
                        **item,
                    },
                    spawn_ui=spawn_ui,
                )
                if res.get("is_new"):
                    new_count += 1
        try:
            pending_conflicts = self.sidecar.team.list_pending_conflict_reviews(limit=20)
            if isinstance(pending_conflicts, dict) and pending_conflicts.get("status") == "ok":
                for item in pending_conflicts.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    res = self.on_incoming_notification(
                        {
                            "event_type": CONFLICT_REVIEW_NOTIFICATION_EVENT,
                            **item,
                        },
                        spawn_ui=spawn_ui,
                    )
                    if res.get("is_new"):
                        new_count += 1
        except Exception:
            pass
        return {"status": "ok", "new_notifications": new_count}

    def _resolve_cli_permission_mode(self, payload: dict[str, Any] | None = None) -> str:
        raw_explicit = str((payload or {}).get("permission_mode") or "").strip()
        if raw_explicit:
            resolved = normalize_cli_permission_mode(raw_explicit, default="full_access")
            if bool((payload or {}).get("save_permission_mode", False)):
                policies = self.sidecar.state.get_policies()
                if policies.collaboration_cli_permission_mode != resolved:
                    policies.collaboration_cli_permission_mode = resolved
                    self.sidecar.state.save_policies(policies)
            return resolved
        raw_env = str(os.environ.get(COLLABORATION_CLI_PERMISSION_MODE_ENV, "")).strip()
        if raw_env:
            try:
                return normalize_cli_permission_mode(raw_env, default="full_access")
            except ValueError:
                pass
        policies = self.sidecar.state.get_policies()
        try:
            return normalize_cli_permission_mode(
                getattr(policies, "collaboration_cli_permission_mode", "full_access"),
                default="full_access",
            )
        except ValueError:
            return "full_access"

    def pending_popup_payload(self) -> dict[str, Any]:
        policies = self.sidecar.state.get_policies()
        workspaces = [
            {
                "workspace_id": ws.workspace_id,
                "display_name": ws.display_name,
                "root_path": ws.root_path,
            }
            for ws in self.sidecar.state.list_workspaces()
            if ws.enabled and ws.root_path
        ]
        items = list(reversed(self.store.list_notifications(pending_only=True)))
        for item in items:
            notif = item.get("notification")
            if isinstance(notif, dict):
                thread_id = str(notif.get("thread_id") or notif.get("handoff_id") or "")
                anchor = self.store.get_thread_session(thread_id) if thread_id else None
                if anchor and anchor.get("session_id"):
                    notif["local_thread_session_id"] = anchor["session_id"]
                    notif["local_thread_agent"] = anchor.get("agent", "")
                if (
                    str(notif.get("event_type") or "") == "work_intent_handoff"
                    and str(notif.get("collaboration_mode") or "") == "notify"
                    and not str(notif.get("body_text") or "").strip()
                    and str(notif.get("handoff_id") or "").strip()
                ):
                    try:
                        detail = self.sidecar.read_work_intent(handoff_id=str(notif["handoff_id"]))
                        if detail.get("status") == "ok" and isinstance(detail.get("intent"), dict):
                            notif["body_text"] = format_human_readable_intent(detail["intent"])[:12000]
                    except Exception:
                        pass
        return {
            "status": "ok",
            "items": items,
            "count": len(items),
            "agents": detect_available_agents(),
            "workspaces": workspaces,
            "remote_agent_interaction_enabled": bool(policies.remote_agent_interaction_enabled),
            "collaboration_cli_permission_mode": self._resolve_cli_permission_mode(),
        }

    def _build_handoff_prompt_and_media(
        self,
        handoff_id: str,
        *,
        workspace_label: str,
        expect_reply: bool,
        fallback_notif: dict[str, Any] | None = None,
        download_images: bool = False,
    ) -> tuple[str, dict[str, Any], list[str], list[str]]:
        identity = self.sidecar.state.get_identity()
        recipient_uid = identity.user_id if identity else ""
        detail = (
            self.sidecar.read_work_intent(
                handoff_id=handoff_id,
                auto_extract_bundle=download_images,
            )
            if handoff_id
            else {}
        )
        if detail.get("status") != "ok":
            notif = fallback_notif or {}
            detail = {
                "handoff_id": handoff_id,
                "thread_id": notif.get("thread_id") or handoff_id,
                "workspace_id": notif.get("workspace_id") or "",
                "sender_user_id": notif.get("sender_user_id") or "colleague",
                "sender_display_name": notif.get("sender_display_name") or "",
                "collaboration_mode": notif.get("collaboration_mode") or "handoff",
                "intent": {
                    "intent_type": notif.get("intent_type") or "general_intent",
                    "title": notif.get("title") or "",
                    "goal": notif.get("goal") or notif.get("next_action") or "",
                    "next_action": notif.get("next_action") or "",
                    "collaboration_mode": notif.get("collaboration_mode") or "handoff",
                    "thread_id": notif.get("thread_id") or handoff_id,
                    **({"change_bundle": notif["change_bundle"]} if notif.get("change_bundle") else {}),
                },
            }
        intent = detail.get("intent") if isinstance(detail.get("intent"), dict) else {}
        image_paths: list[str] = []
        downloaded_paths: list[str] = []
        extra_dirs: list[str] = []
        extracted_bundle = (
            detail.get("change_bundle_extracted")
            if isinstance(detail.get("change_bundle_extracted"), dict)
            else None
        )
        if extracted_bundle and extracted_bundle.get("extracted_dir"):
            extra_dirs.append(str(extracted_bundle["extracted_dir"]))
        if download_images and handoff_id:
            for media_item in intent.get("media", []):
                if not isinstance(media_item, dict):
                    continue
                mid = str(media_item.get("media_id") or "")
                fname = str(media_item.get("file_name") or "")
                if not mid:
                    continue
                if is_change_bundle_media(media_item):
                    if extracted_bundle is None:
                        dl = self.sidecar.read_work_intent(handoff_id=handoff_id, media_id=mid)
                        if isinstance(dl.get("change_bundle_extracted"), dict):
                            extracted_bundle = dl["change_bundle_extracted"]
                            if extracted_bundle.get("extracted_dir"):
                                extra_dirs.append(str(extracted_bundle["extracted_dir"]))
                    continue
                dl = self.sidecar.read_work_intent(handoff_id=handoff_id, media_id=mid)
                if dl.get("status") == "ok" and dl.get("local_path"):
                    local_path = str(dl["local_path"])
                    downloaded_paths.append(local_path)
                    if Path(fname or local_path).suffix.casefold() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
                        image_paths.append(local_path)
        replies = (
            [item for item in detail.get("replies", []) if isinstance(item, dict)]
            if isinstance(detail.get("replies"), list)
            else None
        )
        prompt = build_inbound_collaboration_prompt(
            handoff_id=handoff_id,
            thread_id=str(detail.get("thread_id") or intent.get("thread_id") or handoff_id),
            sender_user_id=str(detail.get("sender_user_id") or ""),
            sender_display_name=str(detail.get("sender_display_name") or ""),
            recipient_user_id=recipient_uid,
            workspace_label=workspace_label,
            collaboration_mode=str(detail.get("collaboration_mode") or intent.get("collaboration_mode") or "handoff"),
            intent=intent,
            downloaded_media_paths=downloaded_paths,
            extracted_change_bundle=extracted_bundle,
            replies=replies,
            expect_reply=expect_reply,
        )
        return prompt, detail, image_paths, extra_dirs

    def _acknowledge_handoff_on_broker(
        self,
        handoff_id: str,
        *,
        note: str,
    ) -> dict[str, Any]:
        clean_hid = str(handoff_id or "").strip()
        if not clean_hid:
            return {}
        try:
            return self.sidecar.update_work_handoff_status(
                clean_hid,
                "acknowledged",
                note=note,
            )
        except Exception:
            return {}

    def handle_popup_action(
        self,
        payload: dict[str, Any],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        identity = self.sidecar.state.get_identity()
        actor_uid = identity.user_id if identity else ""
        action = str(payload.get("action") or "").strip().lower()
        event_key = str(payload.get("event_key") or "").strip()
        handoff_id = str(payload.get("handoff_id") or "").strip()
        workspace_path = str(payload.get("workspace_path") or "").strip()

        all_queued = self.store.list_notifications(pending_only=False)
        queued_by_key = {
            str(item.get("event_key") or "").strip(): item
            for item in all_queued
            if isinstance(item, dict) and str(item.get("event_key") or "").strip()
        }
        queued_item = queued_by_key.get(event_key)
        queued_notif = (queued_item or {}).get("notification") if isinstance(queued_item, dict) else {}
        if not isinstance(queued_notif, dict):
            queued_notif = {}

        if action == "dismiss":
            raw_keys = payload.get("event_keys")
            target_keys: list[str] = []
            if isinstance(raw_keys, list):
                for raw_key in raw_keys:
                    cleaned = str(raw_key or "").strip()
                    if cleaned and cleaned not in target_keys:
                        target_keys.append(cleaned)
            if event_key and event_key not in target_keys:
                target_keys.append(event_key)
            self.store.mark_notifications_handled(target_keys, status="dismissed")

            handoff_ids_to_ack: list[str] = []
            for key in target_keys:
                item = queued_by_key.get(key)
                notif = item.get("notification") if isinstance(item, dict) and isinstance(item.get("notification"), dict) else {}
                item_event_type = str(notif.get("event_type") or "")
                item_hid = str(notif.get("handoff_id") or "").strip()
                if item_event_type == "work_intent_handoff" and item_hid and item_hid not in handoff_ids_to_ack:
                    handoff_ids_to_ack.append(item_hid)
            if (
                not handoff_ids_to_ack
                and handoff_id
                and str(payload.get("event_type") or queued_notif.get("event_type") or "") == "work_intent_handoff"
            ):
                handoff_ids_to_ack.append(handoff_id)

            broker_acked: list[str] = []
            note = str(payload.get("note") or "已关闭")
            for hid in handoff_ids_to_ack:
                ack_res = self._acknowledge_handoff_on_broker(hid, note=note)
                if ack_res.get("status") == "ok":
                    broker_acked.append(hid)

            self.sidecar.audit.record(
                "collaboration_popup_action",
                actor_user_id=actor_uid,
                action="dismiss",
                decision="allow",
                reason="user_dismissed",
                resource_id=handoff_id or (handoff_ids_to_ack[0] if handoff_ids_to_ack else ""),
                payload={
                    "event_key": event_key,
                    "event_keys": target_keys,
                    "dismissed_count": len(target_keys),
                    "broker_acked_handoffs": broker_acked,
                },
            )
            return {
                "status": "ok",
                "action": "dismiss",
                "event_key": event_key,
                "event_keys": target_keys,
                "dismissed_count": len(target_keys),
                **({"broker_acked_handoffs": broker_acked} if broker_acked else {}),
            }

        if action == "acknowledge":
            event_type = str(payload.get("event_type") or queued_notif.get("event_type") or "work_intent_handoff")
            self.store.mark_notification_handled(event_key, status="acknowledged")
            broker_ack: dict[str, Any] = {}
            if event_type == "work_intent_handoff" and handoff_id:
                broker_ack = self._acknowledge_handoff_on_broker(
                    handoff_id,
                    note=str(payload.get("note") or "已阅"),
                )
            self.sidecar.audit.record(
                "collaboration_popup_action",
                actor_user_id=actor_uid,
                action="acknowledge",
                decision="allow",
                reason="user_acknowledged",
                resource_id=handoff_id,
                payload={"event_key": event_key, "event_type": event_type},
            )
            return {
                "status": "ok",
                "action": "acknowledge",
                "event_key": event_key,
                **({"broker_status": broker_ack.get("recipient_status")} if broker_ack.get("status") == "ok" else {}),
            }

        if action == "conflict_respond":
            review_id = str(payload.get("review_id") or queued_notif.get("review_id") or "").strip()
            response_mode = str(payload.get("response_mode") or "patch").strip().casefold()
            res = self.sidecar.respond_conflict_review(
                review_id=review_id,
                response_mode=response_mode,
                repo_key=str(payload.get("repo_key") or queued_notif.get("repo_key") or ""),
                workspace_id=str(payload.get("workspace_id") or queued_notif.get("workspace_id") or ""),
                files=list(payload.get("files") or queued_notif.get("files") or []),
                requester_user_id=str(payload.get("requester_user_id") or queued_notif.get("requester_user_id") or ""),
                requester_display_name=str(payload.get("requester_display_name") or queued_notif.get("requester_display_name") or ""),
                goal=str(payload.get("goal") or queued_notif.get("goal") or ""),
                note=str(payload.get("note") or ""),
                summary_text=str(payload.get("summary_text") or ""),
                remember_grant=bool(payload.get("remember_grant", False)),
                agent=str(payload.get("agent") or "codex"),
                permission_mode=self._resolve_cli_permission_mode(payload),
                allow_ai_fallback=bool(payload.get("allow_ai_fallback", False)),
                dry_run=dry_run,
            )
            if res.get("status") in {"ok", "fallback_clipboard"} and event_key:
                self.store.mark_notification_handled(event_key, status=f"conflict_{response_mode}")
            return res

        if action == "quick_reply":
            text = str(payload.get("text") or "").strip()
            if not text or not handoff_id:
                return {"status": "invalid_request", "reason": "quick_reply_text_and_handoff_required"}
            res = self.sidecar.reply_work_handoff(
                handoff_id=handoff_id,
                summary=text[:1800],
                details=text[:15000],
                status_hint=str(payload.get("status_hint") or "replied"),
                execution_mode="human_message",
            )
            if res.get("status") == "ok":
                if event_key:
                    self.store.mark_notification_handled(event_key, status="replied")
                self.sidecar.audit.record(
                    "collaboration_popup_action",
                    actor_user_id=actor_uid,
                    action="quick_reply",
                    decision="allow",
                    reason="human_message_sent",
                    resource_id=handoff_id,
                    payload={
                        "event_key": event_key,
                        "reply_id": str(res.get("reply_id") or ""),
                    },
                )
            return res

        if action == "copy":
            event_type = str(payload.get("event_type") or queued_notif.get("event_type") or "work_intent_handoff")
            is_human_card = (
                (event_type == "work_intent_handoff" and str(queued_notif.get("collaboration_mode") or "") == "notify")
                or (
                    event_type == "work_intent_reply"
                    and (
                        str(queued_notif.get("collaboration_mode") or "") == "notify"
                        or str(queued_notif.get("execution_mode") or "") == "human_message"
                    )
                )
            )
            if is_human_card and not payload.get("as_ai_prompt"):
                if event_type == "work_intent_reply":
                    title = str(queued_notif.get("handoff_title") or "").strip()
                    body = str(queued_notif.get("details") or queued_notif.get("summary") or "").strip()
                    plain = f"{title}\n\n{body}".strip() if title and not body.startswith(title) else body
                else:
                    title = str(queued_notif.get("title") or "").strip()
                    body = str(queued_notif.get("body_text") or "").strip()
                    if not body and handoff_id:
                        detail = self.sidecar.read_work_intent(handoff_id=handoff_id)
                        if detail.get("status") == "ok" and isinstance(detail.get("intent"), dict):
                            body = format_human_readable_intent(detail["intent"])
                    if not body:
                        body = str(queued_notif.get("goal") or queued_notif.get("next_action") or "").strip()
                    plain = f"{title}\n\n{body}".strip() if title and body else (title or body)
                copied = True if dry_run else copy_text_to_clipboard(plain)
                if copied and bool(payload.get("mark_handled", True)):
                    if event_key:
                        self.store.mark_notification_handled(event_key, status="copied")
                    if event_type == "work_intent_handoff" and handoff_id:
                        self._acknowledge_handoff_on_broker(handoff_id, note="已复制内容")
                self.sidecar.audit.record(
                    "collaboration_popup_action",
                    actor_user_id=actor_uid,
                    action="copy_message",
                    decision="allow",
                    reason="clipboard_copied" if copied else "clipboard_failed",
                    resource_id=handoff_id,
                    payload={"event_key": event_key, "copied": copied, "mode": "human_readable"},
                )
                return {
                    "status": "ok" if copied else "error",
                    "reason": "" if copied else "clipboard_copy_failed",
                    "text": plain,
                    "human_readable": True,
                }
            if event_type == "work_intent_reply":
                origin = queued_notif.get("origin_session") or {}
                prompt = build_reply_continuation_prompt(
                    handoff_id=handoff_id,
                    thread_id=str(queued_notif.get("thread_id") or handoff_id),
                    replier_user_id=str(queued_notif.get("author_user_id") or ""),
                    replier_display_name=str(queued_notif.get("author_display_name") or ""),
                    summary=str(queued_notif.get("summary") or ""),
                    details=str(queued_notif.get("details") or ""),
                    status_hint=str(queued_notif.get("status_hint") or "replied"),
                    execution_agent=str(queued_notif.get("execution_agent") or ""),
                    execution_mode=str(queued_notif.get("execution_mode") or ""),
                    remote_session_id=str(queued_notif.get("remote_session_id") or ""),
                    origin_summary=str(origin.get("summary") or queued_notif.get("handoff_goal") or ""),
                )
            else:
                prompt, _, _, _ = self._build_handoff_prompt_and_media(
                    handoff_id,
                    workspace_label=workspace_path or str(queued_notif.get("matched_workspace_path") or ""),
                    expect_reply=bool(payload.get("auto_reply", False)),
                    fallback_notif=queued_notif,
                    download_images=False,
                )
            archive = self.store.archive_prompt(prompt, label="copy")
            copied = True if dry_run else copy_text_to_clipboard(prompt)
            if copied and bool(payload.get("mark_handled", True)):
                if event_key:
                    self.store.mark_notification_handled(event_key, status="copied")
                if event_type == "work_intent_handoff" and handoff_id:
                    self._acknowledge_handoff_on_broker(handoff_id, note="已复制内容")
            self.sidecar.audit.record(
                "collaboration_popup_action",
                actor_user_id=actor_uid,
                action="copy_prompt",
                decision="allow",
                reason="clipboard_copied" if copied else "clipboard_failed",
                resource_id=handoff_id,
                payload={"event_key": event_key, "copied": copied, **archive},
            )
            return {
                "status": "ok" if copied else "error",
                "reason": "" if copied else "clipboard_copy_failed",
                "prompt": prompt,
                **archive,
            }

        if action == "confirm_reply":
            res = self.sidecar.reply_work_handoff(
                handoff_id=handoff_id,
                summary=str(payload.get("summary") or ""),
                details=str(payload.get("details") or ""),
                status_hint=str(payload.get("status_hint") or "replied"),
                execution_agent=str(payload.get("execution_agent") or ""),
                execution_mode=str(payload.get("execution_mode") or ""),
                remote_session_id=str(payload.get("remote_session_id") or ""),
                audit_prompt_sha256=str(payload.get("audit_prompt_sha256") or ""),
            )
            if res.get("status") == "ok":
                self.store.mark_notification_handled(event_key, status="replied")
            return res

        if action == "continue_reply":
            origin = dict(queued_notif.get("origin_session") or {})
            thread_id = str(queued_notif.get("thread_id") or handoff_id)
            anchor = self.store.get_thread_session(thread_id) if thread_id else None
            if anchor:
                origin.setdefault("agent", anchor.get("agent", ""))
                origin.setdefault("session_id", anchor.get("session_id", ""))
                origin.setdefault("summary", anchor.get("summary", ""))
            ws_dir = workspace_path or str(
                (anchor or {}).get("workspace_path")
                or queued_notif.get("matched_workspace_path")
                or self._match_workspace_path(str(queued_notif.get("workspace_id") or ""))
                or ""
            )
            prompt = build_reply_continuation_prompt(
                handoff_id=handoff_id,
                thread_id=thread_id,
                replier_user_id=str(queued_notif.get("author_user_id") or ""),
                replier_display_name=str(queued_notif.get("author_display_name") or ""),
                summary=str(queued_notif.get("summary") or ""),
                details=str(queued_notif.get("details") or ""),
                status_hint=str(queued_notif.get("status_hint") or "replied"),
                execution_agent=str(queued_notif.get("execution_agent") or ""),
                execution_mode=str(queued_notif.get("execution_mode") or ""),
                remote_session_id=str(queued_notif.get("remote_session_id") or ""),
                origin_summary=str(origin.get("summary") or queued_notif.get("handoff_goal") or ""),
            )
            explicit_agent = str(payload.get("agent") or "").strip().casefold()
            force_launch = bool(payload.get("force_launch", False))
            target_agent = explicit_agent if (force_launch and explicit_agent) else str(
                origin.get("agent") or explicit_agent or "codex"
            ).strip().casefold()
            origin_sid = str(origin.get("session_id") or "").strip()
            can_resume = bool(origin_sid and target_agent in {"codex", "claude-code", "codemaker"})
            if (can_resume or force_launch) and ws_dir and Path(ws_dir).is_dir():
                callback_url, callback_token = self._sidecar_callback_connection()
                launch = self.launcher.launch(
                    actor_user_id=actor_uid,
                    agent=target_agent,
                    workspace_path=Path(ws_dir),
                    prompt_text=prompt,
                    handoff_id=handoff_id,
                    thread_id=thread_id,
                    mode="interactive",
                    resume_session_id=origin_sid if can_resume else "",
                    sidecar_callback_url=callback_url,
                    sidecar_token=callback_token,
                    window_title=f"shared-context 续接 | {target_agent}",
                    permission_mode=self._resolve_cli_permission_mode(payload),
                    dry_run=dry_run,
                )
                if launch.get("status") in {"ok", "fallback_clipboard"}:
                    # Consume pending hook injection so it won't double-inject.
                    self.store.claim_session_injections(
                        agent=target_agent,
                        session_id=origin_sid,
                        workspace_path=ws_dir,
                    )
                    self.store.mark_notification_handled(event_key, status="continued")
                return launch

            # Antigravity / GUI or no resumable session: arm hook + copy clipboard!
            archive = self.store.archive_prompt(prompt, label="reply-continue-copy")
            copied = True if dry_run else copy_text_to_clipboard(prompt)
            self.store.mark_notification_handled(event_key, status="continued_hook")
            self.sidecar.audit.record(
                "collaboration_popup_action",
                actor_user_id=actor_uid,
                action="continue_reply_hook",
                decision="allow",
                reason="hook_armed_and_copied",
                resource_id=handoff_id,
                payload={
                    "target_agent": target_agent,
                    "origin_session_id": origin_sid,
                    "clipboard_copied": copied,
                    **archive,
                },
            )
            return {
                "status": "fallback_clipboard",
                "reason": "hook_armed_and_copied",
                "target_agent": target_agent,
                "origin_session_id": origin_sid,
                "clipboard_copied": copied,
                **archive,
            }

        if action == "launch":
            requested_agent = str(payload.get("agent") or "codex").strip().casefold()
            requested_mode = str(payload.get("mode") or "interactive").strip().casefold()
            auto_reply = bool(payload.get("auto_reply", False))
            launch_source = str(payload.get("source") or "desktop_popup").strip() or "desktop_popup"
            collab_mode = str(
                queued_notif.get("collaboration_mode")
                or payload.get("collaboration_mode")
                or "handoff"
            ).strip()
            # Gate remote-initiated CLI interaction by dedicated personal permission!
            requires_remote_perm = (
                collab_mode in {"quick_query", "collaborate"}
                or requested_mode == "quick_query"
                or auto_reply
            )
            if requires_remote_perm:
                policies = self.sidecar.state.get_policies()
                decision = PolicyGate(policies).decide(
                    ContextEvent(
                        actor_user_id=actor_uid,
                        action="remote_agent_interaction",
                        source=launch_source,
                        workspace_path=workspace_path,
                        resource_id=handoff_id,
                        payload={
                            "agent": requested_agent,
                            "mode": requested_mode,
                            "collaboration_mode": collab_mode,
                        },
                    ),
                    identity=identity,
                )
                if not decision.allowed:
                    self.sidecar.audit.record(
                        "collaboration_agent_launch",
                        actor_user_id=actor_uid,
                        action="remote_agent_interaction",
                        decision="deny",
                        reason=decision.reason,
                        resource_id=handoff_id,
                        payload={
                            "agent": requested_agent,
                            "mode": requested_mode,
                            "collaboration_mode": collab_mode,
                            "source": launch_source,
                        },
                    )
                    return {
                        "status": "forbidden",
                        "reason": decision.reason,
                        "hint": "请先通过 @shared-context 或 shared_context_setup 开启 remote_agent_interaction_enabled 权限。",
                    }

            ws_dir = workspace_path or str(
                queued_notif.get("matched_workspace_path")
                or self._match_workspace_path(
                    str(queued_notif.get("workspace_id") or payload.get("workspace_id") or "")
                )
                or ""
            )
            if not ws_dir or not Path(ws_dir).is_dir():
                return {"status": "invalid_request", "reason": "workspace_directory_not_found"}

            prompt, detail, image_paths, extra_dirs = self._build_handoff_prompt_and_media(
                handoff_id,
                workspace_label=ws_dir,
                expect_reply=auto_reply or collab_mode in {"quick_query", "collaborate"},
                fallback_notif=queued_notif,
                download_images=(not dry_run),
            )
            thread_id = str(detail.get("thread_id") or handoff_id)
            thread_anchor = self.store.get_thread_session(thread_id)
            resume_sid = ""
            if (
                thread_anchor
                and thread_anchor.get("session_id")
                and thread_anchor.get("agent") == requested_agent
            ):
                resume_sid = str(thread_anchor["session_id"])

            callback_url, callback_token = self._sidecar_callback_connection()
            launch = self.launcher.launch(
                actor_user_id=actor_uid,
                agent=requested_agent,
                workspace_path=Path(ws_dir),
                prompt_text=prompt,
                handoff_id=handoff_id,
                thread_id=thread_id,
                mode=requested_mode,
                resume_session_id=resume_sid,
                image_paths=image_paths,
                auto_reply_on_exit=auto_reply,
                sidecar_callback_url=callback_url,
                sidecar_token=callback_token,
                window_title=f"shared-context | {detail.get('intent', {}).get('title', handoff_id)[:28]}",
                permission_mode=self._resolve_cli_permission_mode(payload),
                add_dirs=extra_dirs,
                dry_run=dry_run,
            )
            if launch.get("status") in {"ok", "fallback_clipboard"}:
                self.store.mark_notification_handled(event_key, status="launched")
                if handoff_id:
                    try:
                        self.sidecar.update_work_handoff_status(
                            handoff_id,
                            "acknowledged",
                            note=f"已在本机通过 {requested_agent} ({requested_mode}) 接手处理",
                        )
                    except Exception:
                        pass
            return launch

        return {"status": "invalid_request", "reason": f"unknown_popup_action:{action}"}

    def handle_owner_cli_launch(
        self,
        payload: dict[str, Any],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Handle an authenticated CLI launch request forwarded for the local owner (e.g. from Web Workspace)."""

        identity = self.sidecar.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "reason": "local_identity_missing"}
        actor_user_id = str(payload.get("actor_user_id") or "").strip()
        if not actor_user_id or actor_user_id != identity.user_id:
            return {"status": "forbidden", "reason": "owner_launch_identity_mismatch"}
        handoff_id = str(payload.get("handoff_id") or "").strip()
        try:
            work_intent_id(handoff_id)
        except ValueError:
            return {"status": "invalid_request", "reason": "work_intent_id_invalid"}
        agent = str(payload.get("agent") or "codex").strip().casefold()
        if agent not in {"codex", "antigravity", "claude-code", "codemaker"}:
            return {"status": "invalid_request", "reason": "unsupported_agent"}

        # Verify the handoff directly from Broker when available so we never trust unverified mode/workspace.
        detail = self.sidecar.read_work_intent(handoff_id=handoff_id)
        if detail.get("status") == "ok":
            collab_mode = str(detail.get("collaboration_mode") or "handoff").strip().casefold()
            workspace_id = str(detail.get("workspace_id") or payload.get("workspace_id") or "").strip()
        else:
            collab_mode = str(payload.get("collaboration_mode") or "handoff").strip().casefold()
            workspace_id = str(payload.get("workspace_id") or "").strip()

        if collab_mode not in AGENT_ACTIONABLE_COLLABORATION_MODES:
            return {
                "status": "invalid_request",
                "reason": "handoff_not_agent_actionable",
                "hint": "该记录属于纯消息/日常通知，无需启动 CLI。",
            }

        mode = str(payload.get("mode") or ("quick_query" if collab_mode == "quick_query" else "interactive")).strip().casefold()
        if mode not in {"interactive", "quick_query"}:
            mode = "interactive"
        auto_reply = bool(payload.get("auto_reply", False))
        ws_dir = self._match_workspace_path(workspace_id)
        return self.handle_popup_action(
            {
                "action": "launch",
                "event_key": f"handoff:{handoff_id}",
                "handoff_id": handoff_id,
                "workspace_id": workspace_id,
                "workspace_path": ws_dir,
                "collaboration_mode": collab_mode,
                "agent": agent,
                "mode": mode,
                "auto_reply": auto_reply,
                **({"permission_mode": payload["permission_mode"]} if payload.get("permission_mode") else {}),
                "source": str(payload.get("source") or "web_workspace"),
            },
            dry_run=dry_run,
        )

    def handle_launch_finished(
        self,
        payload: dict[str, Any],
        *,
        spawn_ui: bool = True,
    ) -> dict[str, Any]:
        """Process completion callback from a visible collaboration terminal."""

        identity = self.sidecar.state.get_identity()
        actor_uid = identity.user_id if identity else ""
        launch_id = str(payload.get("launch_id") or "").strip()
        handoff_id = str(payload.get("handoff_id") or "").strip()
        thread_id = str(payload.get("thread_id") or handoff_id).strip()
        agent = str(payload.get("agent") or "").strip().casefold()
        mode = str(payload.get("mode") or "interactive").strip().casefold()
        workspace_path = str(payload.get("workspace_path") or "").strip()
        resume_sid = str(payload.get("resume_session_id") or "").strip()
        started_epoch = float(payload.get("started_epoch") or 0.0)
        exit_code = int(payload.get("exit_code") or 0)
        reply_text = str(payload.get("reply_text") or "").strip()
        auto_reply_on_exit = bool(payload.get("auto_reply_on_exit", False))
        audit_sha = str(payload.get("audit_prompt_sha256") or "").strip()

        session_id = resume_sid
        transcript_path = ""
        if agent == "codex":
            discovered = find_latest_codex_session(
                since_mtime=started_epoch,
                workspace_path=workspace_path,
                prompt_marker=handoff_id,
            )
            if discovered:
                session_id = discovered["session_id"]
                transcript_path = discovered["transcript_path"]
            if not reply_text and transcript_path:
                reply_text = extract_last_assistant_message_from_codex_jsonl(Path(transcript_path))
        elif agent == "codemaker" and not session_id:
            active_cm = self.store.latest_active_session(
                workspace_path=workspace_path,
                agent="codemaker",
            )
            if active_cm and active_cm.get("session_id"):
                session_id = str(active_cm["session_id"])

        if session_id and thread_id:
            ws = self.sidecar.state.find_workspace(workspace_path=Path(workspace_path), exact=False) if workspace_path else None
            self.store.bind_thread_session(
                thread_id=thread_id,
                handoff_id=handoff_id,
                agent=agent,
                session_id=session_id,
                workspace_path=workspace_path,
                workspace_id=ws.workspace_id if ws else "",
                transcript_path=transcript_path,
            )

        self.sidecar.audit.record(
            "collaboration_agent_finished",
            actor_user_id=actor_uid,
            action="launch_finished",
            decision="allow",
            reason=f"exit_{exit_code}",
            resource_id=handoff_id,
            payload={
                "launch_id": launch_id,
                "thread_id": thread_id,
                "agent": agent,
                "mode": mode,
                "session_id": session_id,
                "transcript_path": transcript_path,
                "exit_code": exit_code,
                "auto_reply_on_exit": auto_reply_on_exit,
                "has_reply_text": bool(reply_text),
                "audit_prompt_sha256": audit_sha,
            },
        )

        reply_status = "none"
        reply_result: dict[str, Any] = {}
        if auto_reply_on_exit and reply_text and handoff_id:
            if handoff_id.startswith("crev_"):
                reply_result = self.sidecar.respond_conflict_review(
                    review_id=handoff_id,
                    response_mode="ai_summary",
                    summary_text=reply_text[:12000],
                    note=f"由本机 {agent} 只读查验回传",
                )
                reply_status = "conflict_ai_replied" if reply_result.get("status") == "ok" else "reply_failed"
            elif mode == "quick_query":
                reply_result = self.sidecar.reply_work_handoff(
                    handoff_id=handoff_id,
                    summary=reply_text[:1800],
                    details=reply_text[:15000],
                    status_hint="replied",
                    execution_agent=agent,
                    execution_mode=mode,
                    remote_session_id=session_id,
                    audit_prompt_sha256=audit_sha,
                )
                reply_status = "auto_replied" if reply_result.get("status") == "ok" else "reply_failed"
            else:
                # For interactive sessions, let B preview/confirm extracted conclusion before sending.
                self.on_incoming_notification(
                    {
                        "event_type": "reply_preview",
                        "launch_id": launch_id or uuid4().hex[:10],
                        "handoff_id": handoff_id,
                        "thread_id": thread_id,
                        "draft_reply": reply_text[:15000],
                        "execution_agent": agent,
                        "execution_mode": mode,
                        "remote_session_id": session_id,
                        "audit_prompt_sha256": audit_sha,
                        "matched_workspace_path": workspace_path,
                        "created_at": now_iso(),
                    },
                    spawn_ui=spawn_ui,
                )
                reply_status = "preview_enqueued"

        return {
            "status": "ok",
            "launch_id": launch_id,
            "handoff_id": handoff_id,
            "thread_id": thread_id,
            "session_id": session_id,
            "transcript_path": transcript_path,
            "reply_status": reply_status,
            **({"reply_result": reply_result} if reply_result else {}),
        }
