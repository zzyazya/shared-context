from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from ..contracts.sqlite_runtime import (
    assert_exact_runtime_sqlite_schema,
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
    secure_checkpoint_runtime_sqlite,
)
from ..contracts.utils import now_iso, sha256_text, stable_id


HOOK_GOVERNANCE_INGRESS_SCHEMA = "hook_governance_ingress.v5"
DEFAULT_MAX_DELIVERY_ATTEMPTS = 8
DEFAULT_RAW_PAYLOAD_RETENTION_SECONDS = 24 * 60 * 60
DEFAULT_RECEIPT_RETENTION_SECONDS = 7 * 24 * 60 * 60
MAX_RECEIPT_PRUNE_ROWS = 10_000

_HOOK_INGRESS_TABLE_COLUMNS = {
    "hook_ingress_meta": ("key", "value"),
    "hook_jobs": (
        "request_id",
        "payload_digest",
        "agent_name",
        "native_hook_event",
        "workspace_path",
        "observed_order",
        "native_payload_json",
        "raw_payload_expires_at_epoch",
        "activity_status",
        "activity_result_json",
        "activity_committed_at",
        "redaction_pending",
        "status",
        "attempt_count",
        "retry_after_epoch",
        "lease_token",
        "lease_expires_at_epoch",
        "last_error_type",
        "terminal_reason",
        "created_at",
        "updated_at",
        "completed_at",
        "completed_at_epoch",
        "terminal_at",
        "terminal_at_epoch",
    ),
}


@dataclass(frozen=True)
class GovernanceHookJob:
    request_id: str
    agent_name: str
    native_hook_event: str
    workspace_path: str
    observed_order: int
    native_payload: dict[str, Any]


class DurableHookGovernanceIngress:
    """Durable hand-off from the latency-sensitive Hook path to governance.

    The row is the delivery authority. Raw native input exists only while a
    job is pending, running, or retryable; successful delivery replaces it
    with an empty object while retaining a compact request receipt for
    deduplication.
    Delivery is bounded at-least-once: a process crash can replay a live job,
    while an attempt ceiling and raw-retention deadline prevent poison jobs
    from retaining prompts, commands, or tool results forever. Existing
    governance admission and inbox identities make an admitted replay
    effectively-once.
    """

    def __init__(
        self,
        root: Path,
        *,
        max_delivery_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
        raw_payload_retention_seconds: int = (
            DEFAULT_RAW_PAYLOAD_RETENTION_SECONDS
        ),
    ) -> None:
        if (
            isinstance(max_delivery_attempts, bool)
            or not isinstance(max_delivery_attempts, int)
            or not 1 <= max_delivery_attempts <= 1_000
        ):
            raise ValueError("hook_governance_max_delivery_attempts_invalid")
        if (
            isinstance(raw_payload_retention_seconds, bool)
            or not isinstance(raw_payload_retention_seconds, int)
            or not 1 <= raw_payload_retention_seconds <= 30 * 24 * 60 * 60
        ):
            raise ValueError("hook_governance_raw_retention_invalid")
        self.max_delivery_attempts = max_delivery_attempts
        self.raw_payload_retention_seconds = raw_payload_retention_seconds
        self.db_path = Path(root) / "runtime" / "hook_governance_ingress.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        assert_exact_runtime_sqlite_schema(
            self.db_path,
            table_columns=_HOOK_INGRESS_TABLE_COLUMNS,
            meta_table="hook_ingress_meta",
            schema_version=HOOK_GOVERNANCE_INGRESS_SCHEMA,
            reset_required_error=(
                "hook_governance_ingress_schema_reset_required"
            ),
        )
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=(
                """CREATE TABLE IF NOT EXISTS hook_ingress_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS hook_jobs (
                    request_id TEXT PRIMARY KEY,
                    payload_digest TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    native_hook_event TEXT NOT NULL,
                    workspace_path TEXT NOT NULL,
                    observed_order INTEGER NOT NULL,
                    native_payload_json TEXT NOT NULL,
                    raw_payload_expires_at_epoch INTEGER NOT NULL,
                    activity_status TEXT NOT NULL
                        CHECK(activity_status IN ('pending', 'committed')),
                    activity_result_json TEXT NOT NULL,
                    activity_committed_at TEXT NOT NULL,
                    redaction_pending INTEGER NOT NULL
                        CHECK(redaction_pending IN (0, 1)),
                    status TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL,
                    retry_after_epoch INTEGER NOT NULL,
                    lease_token TEXT NOT NULL,
                    lease_expires_at_epoch INTEGER NOT NULL,
                    last_error_type TEXT NOT NULL,
                    terminal_reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    completed_at_epoch INTEGER NOT NULL,
                    terminal_at TEXT NOT NULL,
                    terminal_at_epoch INTEGER NOT NULL
                )""",
                """CREATE INDEX IF NOT EXISTS idx_hook_jobs_due
                ON hook_jobs(status, retry_after_epoch, created_at)""",
                """CREATE INDEX IF NOT EXISTS idx_hook_jobs_redaction
                ON hook_jobs(redaction_pending, created_at)""",
            ),
            meta_table="hook_ingress_meta",
            schema_version=HOOK_GOVERNANCE_INGRESS_SCHEMA,
            reset_required_error="hook_governance_ingress_schema_reset_required",
        )
        # A new process may only recover an expired lease. The process-level
        # Sidecar owner mutex prevents normal overlap, while this fence keeps
        # a manually started or shutting-down peer from losing live work.
        self.recover_abandoned()

    @staticmethod
    def _serialized_payload(job: GovernanceHookJob) -> str:
        return json.dumps(
            job.native_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def _payload_digest(cls, job: GovernanceHookJob) -> str:
        return sha256_text(
            json.dumps(
                {
                    "agent_name": job.agent_name,
                    "native_hook_event": job.native_hook_event,
                    "workspace_path": job.workspace_path,
                    "native_payload": job.native_payload,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )

    def publish(self, job: GovernanceHookJob) -> dict[str, Any]:
        request_id = str(job.request_id).strip()
        if not request_id:
            raise ValueError("hook_governance_request_id_required")
        if int(job.observed_order) <= 0:
            raise ValueError("hook_governance_observed_order_invalid")
        serialized = self._serialized_payload(job)
        digest = self._payload_digest(job)
        created_at = now_iso()
        raw_payload_expires_at_epoch = (
            int(time.time()) + self.raw_payload_retention_seconds
        )
        with runtime_sqlite_transaction(self.db_path) as db:
            inserted = db.execute(
                """INSERT OR IGNORE INTO hook_jobs(
                    request_id, payload_digest, agent_name,
                    native_hook_event, workspace_path, observed_order,
                    native_payload_json, raw_payload_expires_at_epoch,
                    activity_status, activity_result_json,
                    activity_committed_at,
                    redaction_pending,
                    status, attempt_count,
                    retry_after_epoch, lease_token,
                    lease_expires_at_epoch, last_error_type,
                    terminal_reason, created_at, updated_at,
                    completed_at, completed_at_epoch,
                    terminal_at, terminal_at_epoch
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'pending', '{}', '',
                    0, 'pending', 0, 0, '', 0,
                    '', '', ?, ?, '', 0, '', 0)""",
                (
                    request_id,
                    digest,
                    str(job.agent_name),
                    str(job.native_hook_event),
                    str(job.workspace_path),
                    int(job.observed_order),
                    serialized,
                    raw_payload_expires_at_epoch,
                    created_at,
                    created_at,
                ),
            ).rowcount == 1
            row = db.execute(
                "SELECT * FROM hook_jobs WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("hook_governance_publish_receipt_missing")
            if str(row["payload_digest"]) != digest:
                return {
                    "status": "conflict",
                    "request_id": request_id,
                    "reason": "hook_governance_request_payload_conflict",
                    "raw_text_returned": False,
                }
            return {
                "status": "accepted" if inserted else "duplicate",
                "request_id": request_id,
                "delivery_status": str(row["status"]),
                "activity_status": str(row["activity_status"]),
                "attempt_count": int(row["attempt_count"]),
                "raw_text_returned": False,
            }

    def recover_abandoned(self, *, now_epoch: int | None = None) -> int:
        current_epoch = int(time.time()) if now_epoch is None else int(now_epoch)
        with runtime_sqlite_transaction(self.db_path) as db:
            self._terminalize_unclaimable_locked(
                db,
                current_epoch=current_epoch,
            )
            recovered = db.execute(
                """UPDATE hook_jobs SET status='retryable',
                    retry_after_epoch=0, lease_token='',
                    lease_expires_at_epoch=0, updated_at=?
                WHERE status='running' AND lease_expires_at_epoch<=?""",
                (now_iso(), current_epoch),
            ).rowcount
        self.retry_pending_redactions()
        return recovered

    def claim_due(
        self,
        *,
        limit: int = 8,
        lease_seconds: int = 30,
        now_epoch: int | None = None,
    ) -> list[dict[str, Any]]:
        current_epoch = int(time.time()) if now_epoch is None else int(now_epoch)
        claimed: list[dict[str, Any]] = []
        with runtime_sqlite_transaction(self.db_path) as db:
            self._terminalize_unclaimable_locked(
                db,
                current_epoch=current_epoch,
            )
            rows = db.execute(
                """SELECT * FROM hook_jobs
                WHERE (
                    status IN ('pending', 'retryable')
                    AND retry_after_epoch<=?
                ) OR (
                    status='running' AND lease_expires_at_epoch<=?
                )
                ORDER BY created_at, request_id
                LIMIT ?""",
                (current_epoch, current_epoch, max(1, min(64, int(limit)))),
            ).fetchall()
            for row in rows:
                request_id = str(row["request_id"])
                lease_token = stable_id(
                    "hooklease",
                    f"{request_id}:{int(row['attempt_count']) + 1}:{time.time_ns()}",
                )
                changed = db.execute(
                    """UPDATE hook_jobs SET status='running',
                        attempt_count=attempt_count+1, lease_token=?,
                        lease_expires_at_epoch=?, updated_at=?
                    WHERE request_id=? AND (
                        (status IN ('pending', 'retryable')
                         AND retry_after_epoch<=?)
                        OR (status='running' AND lease_expires_at_epoch<=?)
                    )""",
                    (
                        lease_token,
                        current_epoch + max(5, int(lease_seconds)),
                        now_iso(),
                        request_id,
                        current_epoch,
                        current_epoch,
                    ),
                ).rowcount
                if changed != 1:
                    continue
                current = db.execute(
                    "SELECT * FROM hook_jobs WHERE request_id=?",
                    (request_id,),
                ).fetchone()
                if current is not None:
                    claimed.append(_job_row(current))
        self.retry_pending_redactions()
        return claimed

    def complete(self, *, request_id: str, lease_token: str) -> bool:
        completed_at = now_iso()
        completed_at_epoch = int(time.time())
        with runtime_sqlite_transaction(self.db_path) as db:
            changed = db.execute(
                """UPDATE hook_jobs SET status='completed',
                    native_payload_json='{}', retry_after_epoch=0,
                    redaction_pending=1,
                    lease_token='', lease_expires_at_epoch=0,
                    last_error_type='', updated_at=?, completed_at=?,
                    completed_at_epoch=?
                WHERE request_id=? AND status='running'
                    AND lease_token=? AND activity_status='committed'""",
                (
                    completed_at,
                    completed_at,
                    completed_at_epoch,
                    request_id,
                    lease_token,
                ),
            ).rowcount
        if changed == 1:
            # The governance worker is off the latency-sensitive Hook path.
            # Truncate historical WAL frames here so successful delivery has
            # the same physical redaction guarantee as terminal dead-lettering.
            self.retry_pending_redactions()
        return changed == 1

    def mark_activity_committed(
        self,
        *,
        request_id: str,
        activity_result: dict[str, Any],
    ) -> bool:
        """Acknowledge the WindowActivity transaction for this durable job."""

        serialized = json.dumps(
            activity_result,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        committed_at = now_iso()
        with runtime_sqlite_transaction(self.db_path) as db:
            row = db.execute(
                """SELECT activity_status FROM hook_jobs
                   WHERE request_id=?""",
                (str(request_id),),
            ).fetchone()
            if row is None:
                return False
            if str(row["activity_status"]) == "committed":
                return True
            changed = db.execute(
                """UPDATE hook_jobs SET activity_status='committed',
                    activity_result_json=?, activity_committed_at=?,
                    updated_at=?
                   WHERE request_id=? AND activity_status='pending'
                    AND status IN ('pending', 'retryable', 'running')""",
                (
                    serialized,
                    committed_at,
                    committed_at,
                    str(request_id),
                ),
            ).rowcount
        return changed == 1

    def fail(
        self,
        *,
        request_id: str,
        lease_token: str,
        error_type: str,
        now_epoch: int | None = None,
        retry_delay_seconds: int | None = None,
    ) -> dict[str, Any]:
        current_epoch = int(time.time()) if now_epoch is None else int(now_epoch)
        terminalized = False
        with runtime_sqlite_transaction(self.db_path) as db:
            row = db.execute(
                "SELECT * FROM hook_jobs WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) != "running"
                or str(row["lease_token"]) != str(lease_token)
            ):
                return {"status": "lease_lost", "request_id": request_id}
            error_name = str(error_type).strip()[:160] or "HookGovernanceError"
            raw_expired = (
                int(row["raw_payload_expires_at_epoch"]) <= current_epoch
            )
            attempts_exhausted = (
                int(row["attempt_count"]) >= self.max_delivery_attempts
            )
            if raw_expired or attempts_exhausted:
                terminal_reason = (
                    "raw_payload_retention_expired"
                    if raw_expired
                    else "attempt_limit_exhausted"
                )
                terminal_at = now_iso()
                db.execute(
                    """UPDATE hook_jobs SET status='terminal_failed',
                        agent_name='', native_hook_event='',
                        workspace_path='', observed_order=0,
                        native_payload_json='{}', activity_result_json='{}',
                        activity_committed_at='', redaction_pending=1,
                        retry_after_epoch=0,
                        lease_token='', lease_expires_at_epoch=0,
                        last_error_type=?, terminal_reason=?, updated_at=?,
                        terminal_at=?, terminal_at_epoch=?
                    WHERE request_id=? AND status='running'
                        AND lease_token=?""",
                    (
                        error_name,
                        terminal_reason,
                        terminal_at,
                        terminal_at,
                        current_epoch,
                        request_id,
                        lease_token,
                    ),
                )
                terminalized = True
            else:
                delay = (
                    hook_retry_delay_seconds(int(row["attempt_count"]))
                    if retry_delay_seconds is None
                    else min(300, max(0, int(retry_delay_seconds)))
                )
                retry_after = current_epoch + delay
                db.execute(
                    """UPDATE hook_jobs SET status='retryable',
                        retry_after_epoch=?, lease_token='',
                        lease_expires_at_epoch=0, last_error_type=?,
                        updated_at=?
                    WHERE request_id=? AND lease_token=?""",
                    (
                        retry_after,
                        error_name,
                        now_iso(),
                        request_id,
                        lease_token,
                    ),
                )
        if terminalized:
            self.retry_pending_redactions()
            return {
                "status": "terminal_failed",
                "request_id": request_id,
                "reason": terminal_reason,
            }
        return {
            "status": "retryable",
            "request_id": request_id,
            "retry_after_epoch": retry_after,
        }

    def _terminalize_unclaimable_locked(
        self,
        db: sqlite3.Connection,
        *,
        current_epoch: int,
    ) -> int:
        """Redact work that can no longer lawfully retain its native input."""

        terminal_at = now_iso()
        return db.execute(
            """UPDATE hook_jobs SET status='terminal_failed',
                agent_name='', native_hook_event='', workspace_path='',
                observed_order=0, native_payload_json='{}',
                activity_result_json='{}', activity_committed_at='',
                redaction_pending=1,
                retry_after_epoch=0, lease_token='',
                lease_expires_at_epoch=0,
                last_error_type=CASE
                    WHEN last_error_type='' THEN
                        CASE WHEN raw_payload_expires_at_epoch<=?
                            THEN 'HookGovernanceRawPayloadExpired'
                            ELSE 'HookGovernanceAttemptsExhausted'
                        END
                    ELSE last_error_type
                END,
                terminal_reason=CASE
                    WHEN raw_payload_expires_at_epoch<=?
                        THEN 'raw_payload_retention_expired'
                    ELSE 'attempt_limit_exhausted'
                END,
                updated_at=?, terminal_at=?, terminal_at_epoch=?
            WHERE (
                status IN ('pending', 'retryable')
                AND (
                    raw_payload_expires_at_epoch<=?
                    OR attempt_count>=?
                )
            ) OR (
                status='running' AND lease_expires_at_epoch<=?
                AND (
                    raw_payload_expires_at_epoch<=?
                    OR attempt_count>=?
                )
            )""",
            (
                current_epoch,
                current_epoch,
                terminal_at,
                terminal_at,
                current_epoch,
                current_epoch,
                self.max_delivery_attempts,
                current_epoch,
                current_epoch,
                self.max_delivery_attempts,
            ),
        ).rowcount

    def retry_pending_redactions(self) -> dict[str, int | str]:
        """Physically erase every committed raw payload before clearing fences.

        Request IDs are snapshotted before the secure checkpoint and only that
        exact snapshot is acknowledged afterwards. A concurrent later
        redaction therefore keeps its own durable pending fence.
        """

        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                """SELECT request_id FROM hook_jobs
                   WHERE redaction_pending=1
                   ORDER BY created_at, request_id"""
            ).fetchall()
        request_ids = [str(row["request_id"]) for row in rows]
        if not request_ids:
            return {
                "status": "clear",
                "redactions_cleared": 0,
                "redactions_pending": 0,
            }
        secure_checkpoint_runtime_sqlite(self.db_path)
        with runtime_sqlite_transaction(self.db_path) as db:
            before = db.total_changes
            db.executemany(
                """UPDATE hook_jobs SET redaction_pending=0, updated_at=?
                   WHERE request_id=? AND redaction_pending=1""",
                ((now_iso(), request_id) for request_id in request_ids),
            )
            cleared = db.total_changes - before
            remaining_row = db.execute(
                """SELECT COUNT(*) AS count FROM hook_jobs
                   WHERE redaction_pending=1"""
            ).fetchone()
        remaining = int(remaining_row["count"] if remaining_row else 0)
        return {
            "status": "clear" if remaining == 0 else "pending",
            "redactions_cleared": int(cleared),
            "redactions_pending": remaining,
        }

    def pending_redaction_count(self) -> int:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                """SELECT COUNT(*) AS count FROM hook_jobs
                   WHERE redaction_pending=1"""
            ).fetchone()
        return int(row["count"] if row else 0)

    def status_summary(self) -> dict[str, Any]:
        current_epoch = int(time.time())
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                """SELECT status, COUNT(*) AS count FROM hook_jobs
                GROUP BY status ORDER BY status"""
            ).fetchall()
            due = db.execute(
                """SELECT COUNT(*) AS count FROM hook_jobs
                WHERE (status IN ('pending', 'retryable')
                       AND retry_after_epoch<=?)
                   OR (status='running' AND lease_expires_at_epoch<=?)""",
                (current_epoch, current_epoch),
            ).fetchone()
            redactions = db.execute(
                """SELECT COUNT(*) AS count FROM hook_jobs
                   WHERE redaction_pending=1"""
            ).fetchone()
            activities = db.execute(
                """SELECT COUNT(*) AS count FROM hook_jobs
                   WHERE activity_status='pending'
                    AND status IN ('pending', 'retryable', 'running')"""
            ).fetchone()
            return {
                "schema": HOOK_GOVERNANCE_INGRESS_SCHEMA,
                "counts": {
                    str(row["status"]): int(row["count"])
                    for row in rows
                },
                "runnable_count": int(due["count"] if due else 0),
                "redactions_pending": int(
                    redactions["count"] if redactions else 0
                ),
                "activity_commits_pending": int(
                    activities["count"] if activities else 0
                ),
                "raw_payload_logged": False,
            }

    def prune_receipts(
        self,
        *,
        limit: int = 256,
        retention_seconds: int = DEFAULT_RECEIPT_RETENTION_SECONDS,
        now_epoch: int | None = None,
    ) -> dict[str, int]:
        """Bound both successful and redacted dead-letter receipts."""

        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_RECEIPT_PRUNE_ROWS
        ):
            raise ValueError("hook_governance_prune_limit_invalid")
        if (
            isinstance(retention_seconds, bool)
            or not isinstance(retention_seconds, int)
            or retention_seconds < 1
        ):
            raise ValueError("hook_governance_prune_retention_invalid")
        current = int(time.time()) if now_epoch is None else int(now_epoch)
        cutoff_epoch = current - retention_seconds
        with runtime_sqlite_transaction(self.db_path) as db:
            terminalized = self._terminalize_unclaimable_locked(
                db,
                current_epoch=current,
            )
        self.retry_pending_redactions()
        with runtime_sqlite_transaction(self.db_path) as db:
            rows = db.execute(
                """SELECT request_id, status FROM hook_jobs
                   WHERE redaction_pending=0 AND (
                       (status='completed' AND completed_at_epoch>0
                        AND completed_at_epoch<=?)
                       OR
                       (status='terminal_failed' AND terminal_at_epoch>0
                        AND terminal_at_epoch<=?)
                   )
                   ORDER BY CASE status
                       WHEN 'completed' THEN completed_at_epoch
                       ELSE terminal_at_epoch
                   END, request_id
                   LIMIT ?""",
                (cutoff_epoch, cutoff_epoch, limit),
            ).fetchall()
            completed_ids = [
                str(row["request_id"])
                for row in rows
                if str(row["status"]) == "completed"
            ]
            terminal_ids = [
                str(row["request_id"])
                for row in rows
                if str(row["status"]) == "terminal_failed"
            ]
            if rows:
                db.executemany(
                    """DELETE FROM hook_jobs
                       WHERE request_id=?
                       AND status IN ('completed', 'terminal_failed')""",
                    ((str(row["request_id"]),) for row in rows),
                )
        # This is also the periodic physical privacy boundary for successful
        # payload redactions that may still exist in historical WAL frames.
        secure_checkpoint_runtime_sqlite(self.db_path)
        return {
            "completed_receipts_deleted": len(completed_ids),
            "terminal_failed_receipts_deleted": len(terminal_ids),
            "jobs_terminalized": terminalized,
        }

    def get(self, request_id: str) -> dict[str, Any] | None:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                "SELECT * FROM hook_jobs WHERE request_id=?",
                (request_id,),
            ).fetchone()
            return _job_row(row) if row is not None else None


def _job_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "request_id": str(row["request_id"]),
        "payload_digest": str(row["payload_digest"]),
        "agent_name": str(row["agent_name"]),
        "native_hook_event": str(row["native_hook_event"]),
        "workspace_path": str(row["workspace_path"]),
        "observed_order": int(row["observed_order"]),
        "native_payload": json.loads(str(row["native_payload_json"])),
        "raw_payload_expires_at_epoch": int(
            row["raw_payload_expires_at_epoch"]
        ),
        "activity_status": str(row["activity_status"]),
        "activity_result": json.loads(str(row["activity_result_json"])),
        "activity_committed_at": str(row["activity_committed_at"]),
        "redaction_pending": bool(row["redaction_pending"]),
        "delivery_status": str(row["status"]),
        "attempt_count": int(row["attempt_count"]),
        "retry_after_epoch": int(row["retry_after_epoch"]),
        "lease_token": str(row["lease_token"]),
        "lease_expires_at_epoch": int(row["lease_expires_at_epoch"]),
        "last_error_type": str(row["last_error_type"]),
        "terminal_reason": str(row["terminal_reason"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "completed_at": str(row["completed_at"]),
        "terminal_at": str(row["terminal_at"]),
        "terminal_at_epoch": int(row["terminal_at_epoch"]),
    }


def hook_retry_delay_seconds(attempt_count: int) -> int:
    return min(300, max(1, 2 ** min(8, max(0, int(attempt_count) - 1))))


__all__ = [
    "DurableHookGovernanceIngress",
    "GovernanceHookJob",
    "DEFAULT_MAX_DELIVERY_ATTEMPTS",
    "DEFAULT_RAW_PAYLOAD_RETENTION_SECONDS",
    "DEFAULT_RECEIPT_RETENTION_SECONDS",
    "HOOK_GOVERNANCE_INGRESS_SCHEMA",
    "hook_retry_delay_seconds",
]
