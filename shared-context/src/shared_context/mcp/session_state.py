from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
import threading
import time
from typing import Any, Mapping


MAX_SESSION_TICKETS = 256


@dataclass
class AssistSessionTicket:
    """Server-managed Assist ticket state for one (workspace, session_key) pair."""

    workspace_path: str
    session_key: str
    task_id: str = ""
    task_generation: int = 0
    task_revision: int = 0
    directive_nonce: str = ""
    last_domains: tuple[str, ...] = ()
    active_lenses: dict[str, dict[str, str]] = field(default_factory=dict)
    updated_at: float = field(default_factory=time.monotonic)

    @property
    def has_ticket(self) -> bool:
        return bool(self.task_id and self.task_generation > 0 and self.task_revision > 0)


class AssistSessionStore:
    """Thread-safe bounded store that hides Assist Ticket ceremony from MCP callers."""

    def __init__(self, *, max_entries: int = MAX_SESSION_TICKETS) -> None:
        self._max_entries = max(16, int(max_entries))
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, str], AssistSessionTicket] = OrderedDict()
        self._cited: OrderedDict[tuple[str, str], set[str]] = OrderedDict()

    @staticmethod
    def _key(workspace_path: str, session_key: str) -> tuple[str, str]:
        try:
            resolved = str(Path(workspace_path or ".").resolve())
        except OSError:
            resolved = str(workspace_path or ".").strip() or "."
        normalized_session = (session_key or "default").strip() or "default"
        return (resolved, normalized_session)

    def get(self, workspace_path: str, session_key: str = "default") -> AssistSessionTicket | None:
        key = self._key(workspace_path, session_key)
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            self._entries.move_to_end(key)
            return AssistSessionTicket(
                workspace_path=item.workspace_path,
                session_key=item.session_key,
                task_id=item.task_id,
                task_generation=item.task_generation,
                task_revision=item.task_revision,
                directive_nonce=item.directive_nonce,
                last_domains=item.last_domains,
                active_lenses={k: dict(v) for k, v in item.active_lenses.items()},
                updated_at=item.updated_at,
            )

    def reset(self, workspace_path: str, session_key: str = "default") -> None:
        key = self._key(workspace_path, session_key)
        with self._lock:
            self._entries.pop(key, None)
            self._cited.pop(key, None)

    def clear_all(self) -> None:
        with self._lock:
            self._entries.clear()
            self._cited.clear()

    def get_cited_keys(self, workspace_path: str, session_key: str = "default") -> set[str]:
        key = self._key(workspace_path, session_key)
        with self._lock:
            existing = self._cited.get(key)
            if existing is None:
                return set()
            self._cited.move_to_end(key)
            return set(existing)

    def mark_cited(self, workspace_path: str, session_key: str, keys: list[str] | tuple[str, ...]) -> None:
        clean = [str(k).strip() for k in keys if str(k).strip()]
        if not clean:
            return
        key = self._key(workspace_path, session_key)
        with self._lock:
            bucket = self._cited.setdefault(key, set())
            bucket.update(clean)
            if len(bucket) > 128:
                # Keep bounded per session
                self._cited[key] = set(list(bucket)[-96:])
            self._cited.move_to_end(key)
            while len(self._cited) > self._max_entries:
                self._cited.popitem(last=False)

    def update_from_result(
        self,
        workspace_path: str,
        session_key: str,
        result: Mapping[str, Any],
        *,
        domains: tuple[str, ...] = (),
    ) -> AssistSessionTicket | None:
        task_id = str(result.get("task_id") or "").strip()
        task_generation = int(result.get("task_generation") or 0)
        task_revision = int(result.get("task_revision") or 0)
        if not task_id or task_generation <= 0 or task_revision <= 0:
            return None

        directive = result.get("next_checkpoint_directive")
        directive_nonce = ""
        if isinstance(directive, Mapping):
            directive_nonce = str(directive.get("directive_nonce") or "").strip()

        key = self._key(workspace_path, session_key)
        with self._lock:
            existing = self._entries.get(key)
            if existing is not None and not directive_nonce and existing.task_id == task_id:
                directive_nonce = existing.directive_nonce

            active_lenses: dict[str, dict[str, str]] = {}
            raw_modes = result.get("active_modes")
            if isinstance(raw_modes, list):
                for mode in raw_modes:
                    if not isinstance(mode, Mapping):
                        continue
                    if str(mode.get("mode_kind") or "") != "professional_lens":
                        continue
                    if str(mode.get("status") or "active") != "active":
                        continue
                    subject_user = str(mode.get("subject_user_id") or "").strip()
                    focus_identity = str(
                        mode.get("focus_identity")
                        or mode.get("mode_title")
                        or mode.get("title")
                        or ""
                    ).strip()
                    if subject_user:
                        active_lenses[focus_identity or subject_user] = {
                            "subject_user_id": subject_user,
                            "focus_identity": focus_identity,
                        }

            ticket = AssistSessionTicket(
                workspace_path=key[0],
                session_key=key[1],
                task_id=task_id,
                task_generation=task_generation,
                task_revision=task_revision,
                directive_nonce=directive_nonce,
                last_domains=domains or (existing.last_domains if existing else ()),
                active_lenses=active_lenses,
                updated_at=time.monotonic(),
            )
            self._entries[key] = ticket
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
            return ticket


DEFAULT_ASSIST_SESSION_STORE = AssistSessionStore()
