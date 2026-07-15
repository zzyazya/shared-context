from __future__ import annotations

from pathlib import Path
from typing import Any

from .paths import ContextPaths
from .storage import JsonStore
from .utils import now_iso


class AuditLog:
    def __init__(self, paths: ContextPaths):
        self.paths = paths
        self.store = JsonStore(paths)

    def record(
        self,
        event_type: str,
        actor_user_id: str = "",
        action: str = "",
        decision: str = "",
        reason: str = "",
        resource_id: str = "",
        payload: dict[str, Any] | None = None,
        target: Path | None = None,
    ) -> None:
        with self.store.lock():
            self.store.append_jsonl(
                target or (self.paths.logs / "audit.jsonl"),
                {
                    "time": now_iso(),
                    "event_type": event_type,
                    "actor_user_id": actor_user_id,
                    "action": action,
                    "decision": decision,
                    "reason": reason,
                    "resource_id": resource_id,
                    "payload": payload or {},
                },
            )
