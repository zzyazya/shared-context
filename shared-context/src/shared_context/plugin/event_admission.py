from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterator

from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ..contracts.utils import make_id, now_iso


EVENT_ADMISSION_SCHEMA = "event_admission.v1"


class DurableEventAdmissionLedger:
    """Cross-process admission and lease authority for generic events/triggers."""

    def __init__(self, root: Path) -> None:
        self.db_path = Path(root) / "runtime" / "event_admission.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=(
                """CREATE TABLE IF NOT EXISTS admission_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS admissions (
                    admission_kind TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    event_key TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    lease_expires_at INTEGER NOT NULL,
                    last_completed_epoch INTEGER NOT NULL,
                    last_completed_at TEXT NOT NULL,
                    last_success INTEGER NOT NULL,
                    last_error TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(admission_kind, workspace_id, event_key)
                )""",
            ),
            meta_table="admission_meta",
            schema_version=EVENT_ADMISSION_SCHEMA,
            reset_required_error="event_admission_schema_reset_required",
        )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with runtime_sqlite_transaction(self.db_path) as connection:
            yield connection

    def claim(
        self,
        *,
        admission_kind: str,
        workspace_id: str,
        event_key: str,
        min_interval_seconds: int,
        force: bool,
        lease_seconds: int = 1800,
        now_epoch: int | None = None,
    ) -> dict[str, Any]:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._transaction() as db:
            row = db.execute(
                """SELECT * FROM admissions
                WHERE admission_kind=? AND workspace_id=? AND event_key=?""",
                (admission_kind, workspace_id, event_key),
            ).fetchone()
            generation = int(row["generation"] if row else 0) + 1
            if (
                row is not None
                and str(row["status"]) == "running"
                and int(row["lease_expires_at"]) > now_value
            ):
                return {
                    "status": "coalesced_running",
                    "generation": int(row["generation"]),
                    "lease_expires_at": int(row["lease_expires_at"]),
                }
            last_completed = int(row["last_completed_epoch"] if row else 0)
            interval = max(0, int(min_interval_seconds))
            if (
                not force
                and last_completed > 0
                and now_value - last_completed < interval
            ):
                return {
                    "status": "min_interval_not_elapsed",
                    "generation": int(row["generation"]),
                    "last_completed_epoch": last_completed,
                    "age_seconds": now_value - last_completed,
                    "retry_after_seconds": interval - (now_value - last_completed),
                }
            token = make_id("event_lease")
            db.execute(
                """INSERT INTO admissions(
                    admission_kind, workspace_id, event_key, generation, status,
                    lease_token, lease_expires_at, last_completed_epoch,
                    last_completed_at, last_success, last_error, updated_at
                ) VALUES(?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(admission_kind, workspace_id, event_key) DO UPDATE SET
                    generation=excluded.generation,
                    status='running',
                    lease_token=excluded.lease_token,
                    lease_expires_at=excluded.lease_expires_at,
                    last_error='',
                    updated_at=excluded.updated_at""",
                (
                    admission_kind,
                    workspace_id,
                    event_key,
                    generation,
                    token,
                    now_value + max(60, int(lease_seconds)),
                    last_completed,
                    str(row["last_completed_at"] if row else ""),
                    int(row["last_success"] if row else 0),
                    str(row["last_error"] if row else ""),
                    now_iso(),
                ),
            )
            return {
                "status": "claimed",
                "generation": generation,
                "lease_token": token,
            }

    def renew(
        self,
        *,
        admission_kind: str,
        workspace_id: str,
        event_key: str,
        lease_token: str,
        lease_seconds: int = 1800,
        now_epoch: int | None = None,
    ) -> bool:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._transaction() as db:
            cursor = db.execute(
                """UPDATE admissions SET lease_expires_at=?, updated_at=?
                WHERE admission_kind=? AND workspace_id=? AND event_key=?
                    AND status='running' AND lease_token=?""",
                (
                    now_value + max(60, int(lease_seconds)),
                    now_iso(),
                    admission_kind,
                    workspace_id,
                    event_key,
                    lease_token,
                ),
            )
            return cursor.rowcount == 1

    def complete(
        self,
        *,
        admission_kind: str,
        workspace_id: str,
        event_key: str,
        lease_token: str,
        success: bool,
        error: str = "",
        now_epoch: int | None = None,
    ) -> dict[str, Any]:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._transaction() as db:
            row = db.execute(
                """SELECT * FROM admissions
                WHERE admission_kind=? AND workspace_id=? AND event_key=?""",
                (admission_kind, workspace_id, event_key),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) != "running"
                or str(row["lease_token"]) != lease_token
            ):
                return {"status": "lease_lost"}
            completed_epoch = now_value if success else int(row["last_completed_epoch"])
            completed_at = now_iso() if success else str(row["last_completed_at"])
            db.execute(
                """UPDATE admissions SET status='idle', lease_token='',
                    lease_expires_at=0, last_completed_epoch=?, last_completed_at=?,
                    last_success=?, last_error=?, updated_at=?
                WHERE admission_kind=? AND workspace_id=? AND event_key=?
                    AND lease_token=?""",
                (
                    completed_epoch,
                    completed_at,
                    int(success),
                    "" if success else str(error)[:500],
                    now_iso(),
                    admission_kind,
                    workspace_id,
                    event_key,
                    lease_token,
                ),
            )
            return {"status": "completed" if success else "failed"}

    def get(
        self,
        admission_kind: str,
        workspace_id: str,
        event_key: str,
    ) -> dict[str, Any] | None:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                """SELECT * FROM admissions
                WHERE admission_kind=? AND workspace_id=? AND event_key=?""",
                (admission_kind, workspace_id, event_key),
            ).fetchone()
            return dict(row) if row is not None else None


__all__ = ["DurableEventAdmissionLedger", "EVENT_ADMISSION_SCHEMA"]
