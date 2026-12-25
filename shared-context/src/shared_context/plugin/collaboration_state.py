from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from ..contracts.paths import ContextPaths
from ..contracts.storage import ProcessFileLock
from ..contracts.utils import now_iso


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


MAX_ACTIVE_SESSIONS = 64
MAX_THREAD_ANCHORS = 256
MAX_NOTIFIED_KEYS = 512
MAX_PENDING_INJECTIONS = 128
MAX_NOTIFICATION_QUEUE = 64


def _normalize_workspace_key(workspace_path: str) -> str:
    raw = str(workspace_path or "").strip()
    if not raw:
        return ""
    try:
        resolved = str(Path(raw).expanduser().resolve())
    except OSError:
        resolved = raw
    return resolved.casefold() if os.name == "nt" else resolved


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{uuid4().hex[:8]}.tmp")
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    try:
        tmp.write_text(encoded, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_json_dict(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.is_file():
        return dict(default)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(default)
    return data if isinstance(data, dict) else dict(default)


class CollaborationLocalStore:
    """Process-safe local store for collaboration notifications, session anchors,
    pending hook injections, and full prompt audit archives."""

    def __init__(self, paths: ContextPaths):
        self.paths = paths
        self.root = paths.runtime / "collaboration"
        self.lock_path = self.root / ".store.lock"
        self.active_sessions_path = self.root / "active-sessions.json"
        self.thread_sessions_path = self.root / "thread-sessions.json"
        self.notified_path = self.root / "notified-events.json"
        self.notification_queue_path = self.root / "notification-queue.json"
        self.pending_injections_path = self.root / "pending-injections.json"
        self.prompt_audit_dir = self.root / "prompt-audit"
        self.launches_dir = self.root / "launches"

    @contextmanager
    def _lock(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        lock = ProcessFileLock(self.lock_path)
        lock.acquire(timeout=5.0)
        try:
            yield
        finally:
            lock.release()

    # ------------------------------------------------------------------
    # Prompt Audit Archive (immutable by SHA-256)
    # ------------------------------------------------------------------
    def archive_prompt(self, prompt_text: str, *, label: str = "prompt") -> dict[str, str]:
        digest = _sha256_hex(prompt_text)
        self.prompt_audit_dir.mkdir(parents=True, exist_ok=True)
        safe_label = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in label)[:32] or "prompt"
        target = self.prompt_audit_dir / f"{safe_label}-{digest[:16]}.txt"
        if not target.exists():
            tmp = target.with_suffix(f".{uuid4().hex[:6]}.tmp")
            try:
                tmp.write_text(prompt_text, encoding="utf-8")
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
        return {
            "prompt_sha256": digest,
            "prompt_archive_path": str(target),
            "prompt_chars": str(len(prompt_text)),
        }

    # ------------------------------------------------------------------
    # Active Host Session Anchors (captured by hook_adapter)
    # ------------------------------------------------------------------
    def record_active_session(
        self,
        *,
        agent: str,
        session_id: str,
        workspace_path: str,
        transcript_path: str = "",
    ) -> None:
        clean_agent = str(agent or "").strip().casefold()
        clean_session = str(session_id or "").strip()
        ws_key = _normalize_workspace_key(workspace_path)
        if not clean_agent or not clean_session:
            return
        with self._lock():
            data = _read_json_dict(self.active_sessions_path, {"sessions": []})
            items = [
                item for item in data.get("sessions", [])
                if isinstance(item, dict)
                and not (
                    item.get("agent") == clean_agent
                    and item.get("session_id") == clean_session
                )
            ]
            items.insert(
                0,
                {
                    "agent": clean_agent,
                    "session_id": clean_session,
                    "workspace_path": str(workspace_path or "").strip(),
                    "workspace_key": ws_key,
                    "transcript_path": str(transcript_path or "").strip(),
                    "updated_at": now_iso(),
                },
            )
            _atomic_write_json(
                self.active_sessions_path,
                {"sessions": items[:MAX_ACTIVE_SESSIONS]},
            )

    def latest_active_session(
        self,
        *,
        workspace_path: str = "",
        agent: str = "",
    ) -> dict[str, Any] | None:
        ws_key = _normalize_workspace_key(workspace_path)
        clean_agent = str(agent or "").strip().casefold()
        data = _read_json_dict(self.active_sessions_path, {"sessions": []})
        items = [item for item in data.get("sessions", []) if isinstance(item, dict)]
        if ws_key:
            for item in items:
                if item.get("workspace_key") != ws_key:
                    continue
                if clean_agent and item.get("agent") != clean_agent:
                    continue
                return dict(item)
        if clean_agent:
            for item in items:
                if item.get("agent") == clean_agent:
                    return dict(item)
        return dict(items[0]) if items else None

    # ------------------------------------------------------------------
    # Thread <-> Local Session Anchor Binding (A-side & B-side)
    # ------------------------------------------------------------------
    def bind_thread_session(
        self,
        *,
        thread_id: str,
        agent: str,
        session_id: str,
        workspace_path: str = "",
        workspace_id: str = "",
        handoff_id: str = "",
        summary: str = "",
        transcript_path: str = "",
    ) -> dict[str, Any]:
        clean_thread = str(thread_id or "").strip()
        if not clean_thread:
            return {}
        record = {
            "thread_id": clean_thread,
            "handoff_id": str(handoff_id or "").strip(),
            "agent": str(agent or "").strip().casefold(),
            "session_id": str(session_id or "").strip(),
            "workspace_path": str(workspace_path or "").strip(),
            "workspace_id": str(workspace_id or "").strip(),
            "summary": str(summary or "").strip()[:600],
            "transcript_path": str(transcript_path or "").strip(),
            "updated_at": now_iso(),
        }
        with self._lock():
            data = _read_json_dict(self.thread_sessions_path, {"threads": {}})
            threads = dict(data.get("threads", {}))
            existing = threads.get(clean_thread)
            if isinstance(existing, dict):
                merged = dict(existing)
                for key, val in record.items():
                    if val:
                        merged[key] = val
                record = merged
            threads[clean_thread] = record
            if len(threads) > MAX_THREAD_ANCHORS:
                ordered = sorted(
                    threads.items(),
                    key=lambda kv: str(kv[1].get("updated_at", "")),
                    reverse=True,
                )[:MAX_THREAD_ANCHORS]
                threads = dict(ordered)
            _atomic_write_json(self.thread_sessions_path, {"threads": threads})
        return record

    def get_thread_session(self, thread_id: str) -> dict[str, Any] | None:
        clean_thread = str(thread_id or "").strip()
        if not clean_thread:
            return None
        data = _read_json_dict(self.thread_sessions_path, {"threads": {}})
        record = data.get("threads", {}).get(clean_thread)
        return dict(record) if isinstance(record, dict) else None

    # ------------------------------------------------------------------
    # Notification Deduplication & Queue (Push + Polling convergence)
    # ------------------------------------------------------------------
    def enqueue_notification(self, event_key: str, notification: dict[str, Any]) -> bool:
        """Record an event if unseen; return True only on first sighting."""

        clean_key = str(event_key or "").strip()
        if not clean_key:
            return False
        with self._lock():
            seen_data = _read_json_dict(self.notified_path, {"keys": []})
            seen_keys = [str(k) for k in seen_data.get("keys", []) if str(k)]
            if clean_key in seen_keys:
                return False
            seen_keys.append(clean_key)
            _atomic_write_json(
                self.notified_path,
                {"keys": seen_keys[-MAX_NOTIFIED_KEYS:]},
            )
            queue_data = _read_json_dict(self.notification_queue_path, {"items": []})
            items = [item for item in queue_data.get("items", []) if isinstance(item, dict)]
            items.append(
                {
                    "event_key": clean_key,
                    "status": "pending",
                    "received_at": now_iso(),
                    "notification": dict(notification),
                }
            )
            _atomic_write_json(
                self.notification_queue_path,
                {"items": items[-MAX_NOTIFICATION_QUEUE:]},
            )
        return True

    def list_notifications(self, *, pending_only: bool = True) -> list[dict[str, Any]]:
        data = _read_json_dict(self.notification_queue_path, {"items": []})
        items = [item for item in data.get("items", []) if isinstance(item, dict)]
        if pending_only:
            return [item for item in items if item.get("status") == "pending"]
        return items

    def mark_notifications_handled(
        self,
        event_keys: list[str],
        *,
        status: str = "handled",
    ) -> list[str]:
        clean_keys = {str(k or "").strip() for k in event_keys if str(k or "").strip()}
        if not clean_keys:
            return []
        updated: list[str] = []
        with self._lock():
            data = _read_json_dict(self.notification_queue_path, {"items": []})
            items = [item for item in data.get("items", []) if isinstance(item, dict)]
            ts = now_iso()
            for item in items:
                ek = str(item.get("event_key") or "").strip()
                if ek in clean_keys:
                    item["status"] = status
                    item["handled_at"] = ts
                    updated.append(ek)
            if updated:
                _atomic_write_json(self.notification_queue_path, {"items": items})
        return updated

    def mark_notification_handled(self, event_key: str, *, status: str = "handled") -> bool:
        clean_key = str(event_key or "").strip()
        if not clean_key:
            return False
        return bool(self.mark_notifications_handled([clean_key], status=status))

    def mark_handoff_notifications_handled(
        self,
        handoff_id: str,
        *,
        status: str = "handled",
        include_previews: bool = True,
    ) -> list[str]:
        clean_hid = str(handoff_id or "").strip()
        if not clean_hid:
            return []
        target_handoff_key = f"handoff:{clean_hid}"
        updated: list[str] = []
        with self._lock():
            data = _read_json_dict(self.notification_queue_path, {"items": []})
            items = [item for item in data.get("items", []) if isinstance(item, dict)]
            ts = now_iso()
            for item in items:
                if item.get("status") != "pending":
                    continue
                ek = str(item.get("event_key") or "").strip()
                notif = item.get("notification") if isinstance(item.get("notification"), dict) else {}
                is_handoff = ek == target_handoff_key
                is_preview = (
                    include_previews
                    and str(notif.get("event_type") or "") == "reply_preview"
                    and str(notif.get("handoff_id") or "").strip() == clean_hid
                )
                if is_handoff or is_preview:
                    item["status"] = status
                    item["handled_at"] = ts
                    updated.append(ek)
            if updated:
                _atomic_write_json(self.notification_queue_path, {"items": items})
        return updated

    # ------------------------------------------------------------------
    # Pending Hook Injections (for Antigravity PreInvocation / Codex etc.)
    # ------------------------------------------------------------------
    def enqueue_session_injection(
        self,
        *,
        prompt_text: str,
        handoff_id: str,
        thread_id: str = "",
        reply_id: str = "",
        agent: str = "",
        session_id: str = "",
        workspace_path: str = "",
    ) -> dict[str, Any]:
        entry = {
            "injection_id": f"inj-{uuid4().hex[:12]}",
            "handoff_id": str(handoff_id or "").strip(),
            "thread_id": str(thread_id or handoff_id or "").strip(),
            "reply_id": str(reply_id or "").strip(),
            "agent": str(agent or "").strip().casefold(),
            "session_id": str(session_id or "").strip(),
            "workspace_path": str(workspace_path or "").strip(),
            "workspace_key": _normalize_workspace_key(workspace_path),
            "prompt_text": str(prompt_text or ""),
            "prompt_sha256": _sha256_hex(str(prompt_text or "")),
            "created_at": now_iso(),
            "consumed": False,
        }
        with self._lock():
            data = _read_json_dict(self.pending_injections_path, {"items": []})
            items = [item for item in data.get("items", []) if isinstance(item, dict)]
            # Deduplicate by (reply_id or handoff_id, session_id)
            dedupe_id = entry["reply_id"] or entry["handoff_id"]
            if dedupe_id and any(
                (item.get("reply_id") or item.get("handoff_id")) == dedupe_id
                and item.get("session_id") == entry["session_id"]
                for item in items
            ):
                return entry
            items.append(entry)
            _atomic_write_json(
                self.pending_injections_path,
                {"items": items[-MAX_PENDING_INJECTIONS:]},
            )
        return entry

    def claim_session_injections(
        self,
        *,
        agent: str,
        session_id: str = "",
        workspace_path: str = "",
    ) -> list[dict[str, Any]]:
        """Atomically claim unconsumed injections matching this session (or workspace fallback)."""

        clean_agent = str(agent or "").strip().casefold()
        clean_session = str(session_id or "").strip()
        ws_key = _normalize_workspace_key(workspace_path)
        if not clean_session and not ws_key:
            return []
        claimed: list[dict[str, Any]] = []
        with self._lock():
            data = _read_json_dict(self.pending_injections_path, {"items": []})
            items = [item for item in data.get("items", []) if isinstance(item, dict)]
            changed = False
            for item in items:
                if item.get("consumed"):
                    continue
                target_agent = str(item.get("agent") or "").strip().casefold()
                if target_agent and clean_agent and target_agent != clean_agent:
                    continue
                target_session = str(item.get("session_id") or "").strip()
                target_ws = str(item.get("workspace_key") or "").strip()
                matched = False
                if target_session:
                    matched = bool(clean_session and target_session == clean_session)
                elif target_ws and ws_key:
                    matched = target_ws == ws_key
                if matched:
                    item["consumed"] = True
                    item["consumed_at"] = now_iso()
                    claimed.append(dict(item))
                    changed = True
            if changed:
                _atomic_write_json(self.pending_injections_path, {"items": items})
                claimed_reply_keys = {
                    f"reply:{str(c.get('reply_id') or '').strip()}"
                    for c in claimed
                    if str(c.get("reply_id") or "").strip()
                }
                if claimed_reply_keys:
                    q_data = _read_json_dict(self.notification_queue_path, {"items": []})
                    q_items = [q for q in q_data.get("items", []) if isinstance(q, dict)]
                    q_changed = False
                    ts = now_iso()
                    for q_item in q_items:
                        if q_item.get("status") == "pending" and q_item.get("event_key") in claimed_reply_keys:
                            q_item["status"] = "hook_injected"
                            q_item["handled_at"] = ts
                            q_changed = True
                    if q_changed:
                        _atomic_write_json(self.notification_queue_path, {"items": q_items})
        return claimed

    def peek_session_injections(
        self,
        *,
        session_id: str = "",
        handoff_id: str = "",
    ) -> list[dict[str, Any]]:
        data = _read_json_dict(self.pending_injections_path, {"items": []})
        items = [item for item in data.get("items", []) if isinstance(item, dict)]
        out = []
        for item in items:
            if item.get("consumed"):
                continue
            if session_id and item.get("session_id") != session_id:
                continue
            if handoff_id and item.get("handoff_id") != handoff_id:
                continue
            out.append(dict(item))
        return out
