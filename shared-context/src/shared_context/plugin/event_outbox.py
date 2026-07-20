from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from ..contracts.models import ContextEvent, WorkspaceRecord
from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ..contracts.utils import now_iso, stable_id, to_plain


CONTEXT_EVENT_OUTBOX_SCHEMA = "context_event_outbox.v1"


class DurableContextEventOutbox:
    """Durable, Route-neutral delivery queue for ContextEvent facts."""

    def __init__(self, root: Path) -> None:
        self.db_path = Path(root) / "runtime" / "context_event_outbox.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=(
                """CREATE TABLE IF NOT EXISTS event_outbox_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS context_events (
                    event_id TEXT PRIMARY KEY,
                    dedupe_key TEXT NOT NULL UNIQUE,
                    workspace_id TEXT NOT NULL,
                    workspace_generation INTEGER NOT NULL,
                    event_action TEXT NOT NULL,
                    event_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    pending_route_scopes_json TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL,
                    retry_after_epoch INTEGER NOT NULL,
                    lease_token TEXT NOT NULL,
                    lease_expires_at_epoch INTEGER NOT NULL,
                    last_error TEXT NOT NULL,
                    last_result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL
                )""",
                """CREATE INDEX IF NOT EXISTS idx_context_events_due
                ON context_events(status, retry_after_epoch, created_at)""",
                """CREATE TABLE IF NOT EXISTS event_route_receipts (
                    event_id TEXT NOT NULL,
                    route_scope TEXT NOT NULL,
                    delivery_status TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL,
                    last_result_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(event_id, route_scope),
                    FOREIGN KEY(event_id) REFERENCES context_events(event_id)
                        ON DELETE CASCADE
                )""",
            ),
            meta_table="event_outbox_meta",
            schema_version=CONTEXT_EVENT_OUTBOX_SCHEMA,
            reset_required_error="context_event_outbox_schema_reset_required",
            foreign_keys=True,
        )

    def publish(
        self,
        event: ContextEvent,
        workspace: WorkspaceRecord,
        *,
        dedupe_key: str,
    ) -> dict[str, Any]:
        normalized_key = str(dedupe_key).strip()
        if not normalized_key:
            raise ValueError("context_event_dedupe_key_required")
        event_id = stable_id("context-event", normalized_key)
        serialized = json.dumps(
            to_plain(event),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        created_at = now_iso()
        with runtime_sqlite_transaction(
            self.db_path,
            foreign_keys=True,
        ) as db:
            inserted = db.execute(
                """INSERT OR IGNORE INTO context_events(
                    event_id, dedupe_key, workspace_id, workspace_generation,
                    event_action, event_json, status,
                    pending_route_scopes_json, attempt_count,
                    retry_after_epoch, lease_token, lease_expires_at_epoch,
                    last_error, last_result_json, created_at, updated_at,
                    completed_at
                ) VALUES(?, ?, ?, ?, ?, ?, 'pending', '[]', 0, 0, '', 0,
                    '', '{}', ?, ?, '')""",
                (
                    event_id,
                    normalized_key,
                    workspace.workspace_id,
                    int(workspace.enable_generation),
                    event.action,
                    serialized,
                    created_at,
                    created_at,
                ),
            ).rowcount == 1
            row = db.execute(
                "SELECT * FROM context_events WHERE dedupe_key=?",
                (normalized_key,),
            ).fetchone()
            if row is None:
                raise RuntimeError("context_event_publish_receipt_missing")
            return {
                "status": "published" if inserted else "already_published",
                **public_event_row(row),
            }

    def claim_due(
        self,
        *,
        limit: int = 1,
        lease_seconds: int = 900,
        now_epoch: int | None = None,
    ) -> list[dict[str, Any]]:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        claimed: list[dict[str, Any]] = []
        with runtime_sqlite_transaction(
            self.db_path,
            foreign_keys=True,
        ) as db:
            rows = db.execute(
                """SELECT * FROM context_events
                WHERE (
                    status IN ('pending', 'retryable')
                    AND retry_after_epoch<=?
                ) OR (
                    status='running' AND lease_expires_at_epoch<=?
                )
                ORDER BY created_at, event_id
                LIMIT ?""",
                (now_value, now_value, max(1, min(32, int(limit)))),
            ).fetchall()
            for row in rows:
                token = stable_id(
                    "context-event-lease",
                    f"{row['event_id']}:{int(row['attempt_count']) + 1}:{time.time_ns()}",
                )
                updated = db.execute(
                    """UPDATE context_events SET status='running',
                        attempt_count=attempt_count+1, lease_token=?,
                        lease_expires_at_epoch=?, updated_at=?
                    WHERE event_id=? AND (
                        (status IN ('pending', 'retryable') AND retry_after_epoch<=?)
                        OR (status='running' AND lease_expires_at_epoch<=?)
                    )""",
                    (
                        token,
                        now_value + max(60, int(lease_seconds)),
                        now_iso(),
                        str(row["event_id"]),
                        now_value,
                        now_value,
                    ),
                )
                if updated.rowcount != 1:
                    continue
                current = db.execute(
                    "SELECT * FROM context_events WHERE event_id=?",
                    (str(row["event_id"]),),
                ).fetchone()
                if current is not None:
                    claimed.append(public_event_row(current))
        return claimed

    def complete_delivery(
        self,
        *,
        event_id: str,
        lease_token: str,
        dispatch_result: dict[str, Any],
        retry_delay_seconds: int | None = None,
    ) -> dict[str, Any]:
        route_results = [
            dict(item)
            for item in dispatch_result.get("route_results", [])
            if isinstance(item, dict)
        ]
        failed_scopes = sorted(
            {
                str(item.get("route_scope", ""))
                for item in route_results
                if item.get("route_scope")
                and str(item.get("status", "")) in {"error", "failed"}
            }
        )
        if str(dispatch_result.get("status", "")) in {
            "error",
            "rejected",
        } and not failed_scopes:
            failed_scopes = [
                str(item)
                for item in dispatch_result.get("routes_considered", [])
                if str(item)
            ]
        compact_result = compact_dispatch_result(dispatch_result)
        result_json = json.dumps(
            compact_result,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        now_epoch = int(time.time())
        updated_at = now_iso()
        with runtime_sqlite_transaction(
            self.db_path,
            foreign_keys=True,
        ) as db:
            row = db.execute(
                "SELECT * FROM context_events WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) != "running"
                or str(row["lease_token"]) != str(lease_token)
            ):
                return {"status": "lease_lost", "event_id": event_id}
            attempt_count = int(row["attempt_count"])
            for item in route_results:
                route_scope = str(item.get("route_scope", ""))
                if not route_scope:
                    continue
                self._upsert_receipt(
                    db,
                    event_id=event_id,
                    route_scope=route_scope,
                    delivery_status=(
                        "retryable"
                        if route_scope in failed_scopes
                        else "delivered"
                    ),
                    attempt_count=attempt_count,
                    result=compact_route_result(item),
                    updated_at=updated_at,
                )
            for item in dispatch_result.get("skipped_routes", []):
                if not isinstance(item, dict):
                    continue
                route_scope = str(item.get("route_scope", ""))
                if route_scope:
                    self._upsert_receipt(
                        db,
                        event_id=event_id,
                        route_scope=route_scope,
                        delivery_status="not_subscribed",
                        attempt_count=attempt_count,
                        result=item,
                        updated_at=updated_at,
                    )
            if failed_scopes:
                delay = (
                    event_retry_delay_seconds(attempt_count)
                    if retry_delay_seconds is None
                    else max(1, int(retry_delay_seconds))
                )
                db.execute(
                    """UPDATE context_events SET status='retryable',
                        pending_route_scopes_json=?, retry_after_epoch=?,
                        lease_token='', lease_expires_at_epoch=0,
                        last_error=?, last_result_json=?, updated_at=?
                    WHERE event_id=? AND lease_token=?""",
                    (
                        json.dumps(failed_scopes),
                        now_epoch + delay,
                        "route_delivery_failed:" + ",".join(failed_scopes),
                        result_json,
                        updated_at,
                        event_id,
                        lease_token,
                    ),
                )
                return {
                    "status": "retryable",
                    "event_id": event_id,
                    "pending_route_scopes": failed_scopes,
                    "retry_after_epoch": now_epoch + delay,
                }
            db.execute(
                """UPDATE context_events SET status='completed',
                    pending_route_scopes_json='[]', retry_after_epoch=0,
                    lease_token='', lease_expires_at_epoch=0, last_error='',
                    last_result_json=?, updated_at=?, completed_at=?
                WHERE event_id=? AND lease_token=?""",
                (
                    result_json,
                    updated_at,
                    updated_at,
                    event_id,
                    lease_token,
                ),
            )
            return {"status": "completed", "event_id": event_id}

    def renew(
        self,
        *,
        event_id: str,
        lease_token: str,
        lease_seconds: int = 900,
        now_epoch: int | None = None,
    ) -> bool:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        with runtime_sqlite_transaction(self.db_path) as db:
            updated = db.execute(
                """UPDATE context_events SET lease_expires_at_epoch=?,
                    updated_at=?
                WHERE event_id=? AND status='running' AND lease_token=?""",
                (
                    now_value + max(60, int(lease_seconds)),
                    now_iso(),
                    event_id,
                    lease_token,
                ),
            )
            return updated.rowcount == 1

    def fail_delivery(
        self,
        *,
        event_id: str,
        lease_token: str,
        error: str,
        retry_delay_seconds: int | None = None,
    ) -> dict[str, Any]:
        now_epoch = int(time.time())
        with runtime_sqlite_transaction(self.db_path) as db:
            row = db.execute(
                "SELECT * FROM context_events WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) != "running"
                or str(row["lease_token"]) != str(lease_token)
            ):
                return {"status": "lease_lost", "event_id": event_id}
            delay = (
                event_retry_delay_seconds(int(row["attempt_count"]))
                if retry_delay_seconds is None
                else max(1, int(retry_delay_seconds))
            )
            db.execute(
                """UPDATE context_events SET status='retryable',
                    retry_after_epoch=?, lease_token='',
                    lease_expires_at_epoch=0, last_error=?, updated_at=?
                WHERE event_id=? AND lease_token=?""",
                (
                    now_epoch + delay,
                    str(error)[:1000],
                    now_iso(),
                    event_id,
                    lease_token,
                ),
            )
            return {
                "status": "retryable",
                "event_id": event_id,
                "retry_after_epoch": now_epoch + delay,
            }

    def discard(
        self,
        *,
        event_id: str,
        lease_token: str,
        reason: str,
    ) -> dict[str, Any]:
        completed_at = now_iso()
        with runtime_sqlite_transaction(self.db_path) as db:
            updated = db.execute(
                """UPDATE context_events SET status='discarded',
                    lease_token='', lease_expires_at_epoch=0,
                    last_error=?, updated_at=?, completed_at=?
                WHERE event_id=? AND status='running' AND lease_token=?""",
                (
                    str(reason)[:1000],
                    completed_at,
                    completed_at,
                    event_id,
                    lease_token,
                ),
            )
            return {
                "status": "discarded" if updated.rowcount == 1 else "lease_lost",
                "event_id": event_id,
                "reason": reason,
            }

    def get(self, event_id: str) -> dict[str, Any] | None:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                "SELECT * FROM context_events WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if row is None:
                return None
            receipts = db.execute(
                """SELECT * FROM event_route_receipts
                WHERE event_id=? ORDER BY route_scope""",
                (event_id,),
            ).fetchall()
            return {
                **public_event_row(row),
                "route_receipts": [public_receipt_row(item) for item in receipts],
            }

    def status_summary(self) -> dict[str, Any]:
        now_epoch = int(time.time())
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                """SELECT status, COUNT(*) AS count FROM context_events
                GROUP BY status ORDER BY status"""
            ).fetchall()
            runnable = db.execute(
                """SELECT COUNT(*) AS count FROM context_events
                WHERE (status IN ('pending', 'retryable') AND retry_after_epoch<=?)
                   OR (status='running' AND lease_expires_at_epoch<=?)""",
                (now_epoch, now_epoch),
            ).fetchone()
            return {
                "counts": {
                    str(row["status"]): int(row["count"])
                    for row in rows
                },
                "runnable_count": int(runnable["count"] if runnable else 0),
            }

    @staticmethod
    def _upsert_receipt(
        db: sqlite3.Connection,
        *,
        event_id: str,
        route_scope: str,
        delivery_status: str,
        attempt_count: int,
        result: dict[str, Any],
        updated_at: str,
    ) -> None:
        db.execute(
            """INSERT INTO event_route_receipts(
                event_id, route_scope, delivery_status, attempt_count,
                last_result_json, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_id, route_scope) DO UPDATE SET
                delivery_status=excluded.delivery_status,
                attempt_count=excluded.attempt_count,
                last_result_json=excluded.last_result_json,
                updated_at=excluded.updated_at""",
            (
                event_id,
                route_scope,
                delivery_status,
                attempt_count,
                json.dumps(
                    to_plain(result),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                updated_at,
            ),
        )


def context_event_from_row(row: dict[str, Any]) -> ContextEvent:
    raw = row.get("event")
    if not isinstance(raw, dict):
        raise ValueError("context_event_payload_invalid")
    return ContextEvent(**raw)


def public_event_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "event_id": str(row["event_id"]),
        "dedupe_key": str(row["dedupe_key"]),
        "workspace_id": str(row["workspace_id"]),
        "workspace_generation": int(row["workspace_generation"]),
        "event_action": str(row["event_action"]),
        "event": json.loads(str(row["event_json"])),
        "delivery_status": str(row["status"]),
        "pending_route_scopes": json.loads(
            str(row["pending_route_scopes_json"])
        ),
        "attempt_count": int(row["attempt_count"]),
        "retry_after_epoch": int(row["retry_after_epoch"]),
        "lease_token": str(row["lease_token"]),
        "lease_expires_at_epoch": int(row["lease_expires_at_epoch"]),
        "last_error": str(row["last_error"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "completed_at": str(row["completed_at"]),
    }


def public_receipt_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "event_id": str(row["event_id"]),
        "route_scope": str(row["route_scope"]),
        "delivery_status": str(row["delivery_status"]),
        "attempt_count": int(row["attempt_count"]),
        "last_result": json.loads(str(row["last_result_json"])),
        "updated_at": str(row["updated_at"]),
    }


def event_retry_delay_seconds(attempt_count: int) -> int:
    return min(300, max(2, 2 ** min(8, max(1, int(attempt_count)))))


def compact_route_result(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "route_scope": str(result.get("route_scope", "")),
        "status": str(result.get("status", "")),
        "route_action": str(result.get("route_action", "")),
        "reason": str(result.get("reason", ""))[:500],
        "retry_required": bool(result.get("retry_required", False)),
        "runtime_summary": to_plain(result.get("runtime_summary", {})),
    }


def compact_dispatch_result(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": str(result.get("status", "")),
        "routes_considered": [
            str(item) for item in result.get("routes_considered", [])
        ],
        "routes_executed": int(result.get("routes_executed", 0) or 0),
        "routes_failed": int(result.get("routes_failed", 0) or 0),
        "routes_deferred": int(result.get("routes_deferred", 0) or 0),
        "routes_skipped": int(result.get("routes_skipped", 0) or 0),
        "route_results": [
            compact_route_result(dict(item))
            for item in result.get("route_results", [])
            if isinstance(item, dict)
        ],
    }


__all__ = [
    "CONTEXT_EVENT_OUTBOX_SCHEMA",
    "DurableContextEventOutbox",
    "context_event_from_row",
    "event_retry_delay_seconds",
]
