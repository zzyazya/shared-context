from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterator

from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ..contracts.utils import make_id, now_iso, stable_id
from .event_authority import ProducerExecutionAuthority
from .lease_heartbeat import LeaseLostError


WINDOW_ACTIVITY_DB = "window_activity.db"
WINDOW_ACTIVITY_SCHEMA_VERSION = "window_activity.v9"
WINDOW_SILENCE_MAX_AGE_SECONDS = 24 * 60 * 60
WINDOW_INACTIVE_RETENTION_SECONDS = WINDOW_SILENCE_MAX_AGE_SECONDS
WINDOW_ACTIVE_OPERATION_LEASE_SECONDS = 2 * 60 * 60
UNRELIABLE_ACTIVITY_SUPPRESSION_SECONDS = 4 * 60 * 60
WINDOW_SILENCE_MAX_CLAIMS = 1000
WINDOW_SILENCE_MIN_SCAN = 1000
WINDOW_SILENCE_MAX_SCAN = 10000
WINDOW_SILENCE_SCAN_CURSOR_KEY = "silence_scan_cursor"

_OPERATION_START_EVENTS = frozenset(
    {
        "pretooluse",
        "beforeshellexecution",
        "beforemcpexecution",
        "subagentstart",
        "taskcreated",
        "userpromptsubmit",
        "beforesubmitprompt",
    }
)
_OPERATION_END_EVENTS = frozenset(
    {
        "posttooluse",
        "posttoolusefailure",
        "posttoolbatch",
        "aftershellexecution",
        "aftermcpexecution",
        "subagentstop",
        "subagentend",
        "taskcompleted",
        "permissiondenied",
    }
)
_OPERATION_TERMINAL_EVENTS = frozenset({"stop", "afteragentresponse"})
_OPERATION_CLOSE_EVENTS = frozenset({"sessionend"})
_SESSION_START_EVENTS = frozenset({"sessionstart"})


class WindowActivityTracker:
    """Route-neutral activity and fail-closed background admission.

    Window identity is independent of cwd.  A window can therefore be linked
    to multiple enabled workspaces.  An operation whose end cannot be proven
    is durably marked ``unknown``; elapsed time never turns it into idle.
    """

    def __init__(self, state: Any) -> None:
        self.state = state
        self.db_path = state.paths.runtime / WINDOW_ACTIVITY_DB
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return open_runtime_sqlite(self.db_path, foreign_keys=True)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with runtime_sqlite_transaction(self.db_path, foreign_keys=True) as db:
            yield db

    def _initialize(self) -> None:
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=(
                """CREATE TABLE IF NOT EXISTS runtime_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS window_activity (
                    window_id_hash TEXT PRIMARY KEY,
                    session_id_hash TEXT NOT NULL,
                    session_identity_reliable INTEGER NOT NULL,
                    agent_name TEXT NOT NULL,
                    identity_reliable INTEGER NOT NULL,
                    lifecycle_status TEXT NOT NULL,
                    operation_liveness TEXT NOT NULL,
                    operation_liveness_unknown_since_at TEXT NOT NULL,
                    closed_at TEXT NOT NULL,
                    last_activity_at TEXT NOT NULL,
                    last_activity_epoch INTEGER NOT NULL,
                    last_observed_order INTEGER NOT NULL,
                    active_operation_count INTEGER NOT NULL,
                    activity_generation INTEGER NOT NULL,
                    last_operation_transition TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )""",
                """CREATE INDEX IF NOT EXISTS window_activity_session
                    ON window_activity(agent_name, session_id_hash)""",
                """CREATE TABLE IF NOT EXISTS window_workspaces (
                    window_id_hash TEXT NOT NULL
                        REFERENCES window_activity(window_id_hash) ON DELETE CASCADE,
                    workspace_id TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    last_silence_period_id_hash TEXT NOT NULL DEFAULT '',
                    last_silence_emitted_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(window_id_hash, workspace_id)
                )""",
                """CREATE INDEX IF NOT EXISTS window_workspaces_workspace
                    ON window_workspaces(workspace_id, window_id_hash)""",
                """CREATE TABLE IF NOT EXISTS silence_claims (
                    claim_id TEXT PRIMARY KEY,
                    lease_token TEXT NOT NULL,
                    lease_owner TEXT NOT NULL,
                    window_id_hash TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    silence_period_id_hash TEXT NOT NULL,
                    activity_generation INTEGER NOT NULL,
                    repeat_index INTEGER NOT NULL,
                    silence_seconds INTEGER NOT NULL,
                    threshold_seconds INTEGER NOT NULL,
                    repeat_interval_seconds INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL,
                    lease_expires_at INTEGER NOT NULL,
                    retry_at INTEGER NOT NULL,
                    last_error TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(window_id_hash, workspace_id, silence_period_id_hash),
                    FOREIGN KEY(window_id_hash, workspace_id)
                        REFERENCES window_workspaces(window_id_hash, workspace_id)
                        ON DELETE CASCADE
                )""",
                """CREATE INDEX IF NOT EXISTS silence_claims_status
                    ON silence_claims(status, retry_at, lease_expires_at)""",
                """CREATE TABLE IF NOT EXISTS workspace_silence_dispatches (
                    workspace_id TEXT PRIMARY KEY,
                    generation INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    authority_id TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    lease_owner TEXT NOT NULL,
                    lease_expires_at INTEGER NOT NULL,
                    representative_claim_id TEXT NOT NULL,
                    representative_claim_lease_token TEXT NOT NULL,
                    window_id_hash TEXT NOT NULL,
                    activity_generation INTEGER NOT NULL,
                    silence_period_id_hash TEXT NOT NULL,
                    repeat_index INTEGER NOT NULL,
                    silence_seconds INTEGER NOT NULL,
                    threshold_seconds INTEGER NOT NULL,
                    repeat_interval_seconds INTEGER NOT NULL,
                    facts_digest TEXT NOT NULL,
                    success_coverage_until INTEGER NOT NULL,
                    last_success_at TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL,
                    last_error TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )""",
                """CREATE INDEX IF NOT EXISTS workspace_silence_dispatch_status
                    ON workspace_silence_dispatches(
                        status, lease_expires_at, success_coverage_until
                    )""",
                """CREATE TABLE IF NOT EXISTS workspace_activity_guards (
                    workspace_id TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    guard_kind TEXT NOT NULL,
                    unknown_since_at TEXT NOT NULL,
                    last_activity_at TEXT NOT NULL,
                    last_activity_epoch INTEGER NOT NULL,
                    last_observed_order INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    generation INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(workspace_id, agent_name, guard_kind)
                )""",
                """CREATE TABLE IF NOT EXISTS background_recovery_receipts (
                    recovery_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    recovery_kind TEXT NOT NULL,
                    target_kind TEXT NOT NULL,
                    target_key TEXT NOT NULL,
                    expected_generation INTEGER NOT NULL,
                    confirmed_by TEXT NOT NULL,
                    confirmation_reason TEXT NOT NULL,
                    confirmed_at TEXT NOT NULL,
                    affected_workspace_ids TEXT NOT NULL,
                    cancelled_claim_count INTEGER NOT NULL,
                    invalidated_dispatch_count INTEGER NOT NULL
                )""",
                """CREATE INDEX IF NOT EXISTS background_recovery_workspace
                    ON background_recovery_receipts(workspace_id, confirmed_at)""",
            ),
            meta_table="runtime_meta",
            schema_version=WINDOW_ACTIVITY_SCHEMA_VERSION,
            reset_required_error="window_activity_schema_reset_required",
            foreign_keys=True,
        )

    def record(self, workspace: Any, payload: dict[str, Any]) -> dict[str, Any]:
        explicit_reliability = payload.get("window_identity_reliable")
        window_id = str(payload.get("window_id_hash", "")).strip()
        reliable = bool(window_id) and (
            bool(explicit_reliability)
            if explicit_reliability is not None
            else True
        )
        observed_at = str(payload.get("observed_at") or now_iso())
        observed_epoch = _iso_epoch(observed_at) or int(time.time())
        observed_order = _observed_order(payload)
        agent_name = str(payload.get("agent_name", "unknown"))
        transition = operation_transition(
            str(payload.get("native_hook_event", ""))
        )
        if not reliable:
            return self._record_unreliable_guard(
                workspace_id=workspace.workspace_id,
                agent_name=agent_name,
                observed_at=observed_at,
                observed_epoch=observed_epoch,
                observed_order=observed_order,
                operation_may_be_active=transition == "start",
            )

        payload_session_id = str(payload.get("session_id_hash", ""))
        payload_session_reliable = bool(payload.get("session_identity_reliable"))
        updated_at = now_iso()
        with self._transaction() as db:
            current = db.execute(
                "SELECT * FROM window_activity WHERE window_id_hash=?",
                (window_id,),
            ).fetchone()
            if current is not None and observed_order <= int(
                current["last_observed_order"]
            ):
                if (
                    transition == "start"
                    and str(current["lifecycle_status"]) == "active"
                    and str(current["operation_liveness"]) == "idle"
                    and str(current["last_operation_transition"])
                    not in {"end", "terminal", "close", "session_start"}
                ):
                    db.execute(
                        """UPDATE window_activity
                        SET operation_liveness='unknown',
                            operation_liveness_unknown_since_at=?,
                            activity_generation=activity_generation+1,
                            last_operation_transition=
                                'stale_start_liveness_unknown',
                            updated_at=?
                        WHERE window_id_hash=?""",
                        (observed_at, now_iso(), window_id),
                    )
                    current = db.execute(
                        "SELECT * FROM window_activity WHERE window_id_hash=?",
                        (window_id,),
                    ).fetchone()
                return self._ignored_window_observation(
                    db,
                    current,
                    workspace_id=workspace.workspace_id,
                    observed_at=observed_at,
                    observed_order=observed_order,
                    reason="stale_observed_order",
                )
            session_id = payload_session_id or str(
                current["session_id_hash"] if current else ""
            )
            session_identity_reliable = payload_session_reliable or bool(
                current is not None
                and not payload_session_id
                and current["session_identity_reliable"]
            )
            authoritative_session_start = bool(
                transition == "session_start"
                and payload_session_reliable
                and payload_session_id
            )
            if (
                transition == "session_start"
                and current is not None
                and str(current["operation_liveness"]) == "unknown"
                and not authoritative_session_start
            ):
                return self._ignored_window_observation(
                    db,
                    current,
                    workspace_id=workspace.workspace_id,
                    observed_at=observed_at,
                    observed_order=observed_order,
                    reason="session_start_identity_not_proven",
                )
            superseded_window_ids: list[str] = []
            if authoritative_session_start:
                superseded_window_ids = [
                    str(row["window_id_hash"])
                    for row in db.execute(
                        """SELECT window_id_hash FROM window_activity
                        WHERE agent_name=? AND session_id_hash=?
                            AND session_identity_reliable=1
                            AND operation_liveness='unknown'
                            AND last_observed_order<?
                            AND window_id_hash<>?""",
                        (agent_name, session_id, observed_order, window_id),
                    ).fetchall()
                ]
                if superseded_window_ids:
                    placeholders = ",".join("?" for _ in superseded_window_ids)
                    db.execute(
                        f"""UPDATE window_activity
                        SET lifecycle_status='closed', operation_liveness='idle',
                            operation_liveness_unknown_since_at='',
                            active_operation_count=0, closed_at=?,
                            last_activity_at=?, last_activity_epoch=?,
                            last_observed_order=?,
                            activity_generation=activity_generation+1,
                            last_operation_transition='session_start_superseded_unknown',
                            updated_at=?
                        WHERE window_id_hash IN ({placeholders})""",
                        (
                            observed_at,
                            observed_at,
                            observed_epoch,
                            observed_order,
                            updated_at,
                            *superseded_window_ids,
                        ),
                    )

            active_count = max(
                0,
                int(current["active_operation_count"] if current else 0),
            )
            liveness = str(current["operation_liveness"] if current else "idle")
            unknown_since = str(
                current["operation_liveness_unknown_since_at"] if current else ""
            )
            stale_before_event = bool(
                current is not None
                and str(current["lifecycle_status"]) == "active"
                and active_count > 0
                and liveness == "active"
                and observed_epoch - int(current["last_activity_epoch"])
                > WINDOW_ACTIVE_OPERATION_LEASE_SECONDS
                and transition not in {"terminal", "close", "session_start"}
            )
            if stale_before_event:
                liveness = "unknown"
                unknown_since = observed_at

            if transition == "session_start" and authoritative_session_start:
                active_count = 0
                liveness = "idle"
                unknown_since = ""
            elif transition == "start":
                active_count += 1
                if liveness != "unknown":
                    liveness = "active"
            elif transition == "end":
                active_count = max(0, active_count - 1)
                if liveness != "unknown":
                    liveness = "active" if active_count else "idle"
            elif transition in {"terminal", "close"}:
                active_count = 0
                liveness = "idle"
                unknown_since = ""
            elif liveness not in {"active", "unknown"}:
                liveness = "idle"

            lifecycle_status = "closed" if transition == "close" else "active"
            closed_at = observed_at if lifecycle_status == "closed" else ""
            generation = int(current["activity_generation"] if current else 0) + 1
            stored_transition = (
                "operation_liveness_unknown"
                if liveness == "unknown"
                else transition
            )
            db.execute(
                """INSERT INTO window_activity(
                    window_id_hash, session_id_hash, session_identity_reliable,
                    agent_name,
                    identity_reliable, lifecycle_status, operation_liveness,
                    operation_liveness_unknown_since_at, closed_at,
                    last_activity_at, last_activity_epoch, last_observed_order,
                    active_operation_count, activity_generation,
                    last_operation_transition, updated_at
                ) VALUES(?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(window_id_hash) DO UPDATE SET
                    session_id_hash=excluded.session_id_hash,
                    session_identity_reliable=excluded.session_identity_reliable,
                    agent_name=excluded.agent_name,
                    identity_reliable=1,
                    lifecycle_status=excluded.lifecycle_status,
                    operation_liveness=excluded.operation_liveness,
                    operation_liveness_unknown_since_at=
                        excluded.operation_liveness_unknown_since_at,
                    closed_at=excluded.closed_at,
                    last_activity_at=excluded.last_activity_at,
                    last_activity_epoch=excluded.last_activity_epoch,
                    last_observed_order=excluded.last_observed_order,
                    active_operation_count=excluded.active_operation_count,
                    activity_generation=excluded.activity_generation,
                    last_operation_transition=excluded.last_operation_transition,
                    updated_at=excluded.updated_at""",
                (
                    window_id,
                    session_id,
                    int(session_identity_reliable),
                    agent_name,
                    lifecycle_status,
                    liveness,
                    unknown_since,
                    closed_at,
                    observed_at,
                    observed_epoch,
                    observed_order,
                    active_count,
                    generation,
                    stored_transition,
                    updated_at,
                ),
            )
            db.execute(
                """INSERT INTO window_workspaces(
                    window_id_hash, workspace_id, first_seen_at, last_seen_at
                ) VALUES(?, ?, ?, ?)
                ON CONFLICT(window_id_hash, workspace_id) DO UPDATE SET
                    last_seen_at=excluded.last_seen_at""",
                (window_id, workspace.workspace_id, observed_at, observed_at),
            )
            db.execute(
                """UPDATE window_workspaces
                SET last_silence_period_id_hash='', last_silence_emitted_at=''
                WHERE window_id_hash=?""",
                (window_id,),
            )

            affected_window_ids = [window_id, *superseded_window_ids]
            affected_placeholders = ",".join("?" for _ in affected_window_ids)
            db.execute(
                f"""UPDATE silence_claims
                SET status='cancelled', lease_expires_at=0, retry_at=0,
                    last_error='window_activity_observed', updated_at=?
                WHERE status IN ('claimed', 'dispatching', 'retryable')
                    AND workspace_id IN (
                        SELECT workspace_id FROM window_workspaces
                        WHERE window_id_hash IN ({affected_placeholders})
                    )""",
                (updated_at, *affected_window_ids),
            )
            db.execute(
                f"""UPDATE workspace_silence_dispatches
                SET status='invalidated', lease_token='',
                    lease_expires_at=0, success_coverage_until=0,
                    last_error='window_activity_observed', updated_at=?
                WHERE workspace_id IN (
                    SELECT workspace_id FROM window_workspaces
                    WHERE window_id_hash IN ({affected_placeholders})
                )""",
                (updated_at, *affected_window_ids),
            )
            workspace_ids = [
                str(row["workspace_id"])
                for row in db.execute(
                    """SELECT workspace_id FROM window_workspaces
                    WHERE window_id_hash=? ORDER BY workspace_id""",
                    (window_id,),
                ).fetchall()
            ]

        return {
            "tracked": True,
            "window_id_hash": window_id,
            "session_id_hash": session_id,
            "session_identity_reliable": session_identity_reliable,
            "workspace_ids": workspace_ids,
            "agent_name": agent_name,
            "last_activity_at": observed_at,
            "last_observed_order": observed_order,
            "active_operation_count": active_count,
            "operation_liveness": liveness,
            "operation_liveness_unknown_since_at": unknown_since,
            "activity_generation": generation,
            "last_operation_transition": stored_transition,
            "lifecycle_status": lifecycle_status,
            "window_identity_reliable": True,
            "raw_text_included": False,
        }

    def _ignored_window_observation(
        self,
        db: sqlite3.Connection,
        current: sqlite3.Row,
        *,
        workspace_id: str,
        observed_at: str,
        observed_order: int,
        reason: str,
    ) -> dict[str, Any]:
        window_id = str(current["window_id_hash"])
        db.execute(
            """INSERT INTO window_workspaces(
                window_id_hash, workspace_id, first_seen_at, last_seen_at
            ) VALUES(?, ?, ?, ?)
            ON CONFLICT(window_id_hash, workspace_id) DO NOTHING""",
            (window_id, workspace_id, observed_at, observed_at),
        )
        db.execute(
            """UPDATE silence_claims
            SET status='cancelled', lease_expires_at=0, retry_at=0,
                last_error='stale_window_observation', updated_at=?
            WHERE workspace_id=?
                AND status IN ('claimed', 'dispatching', 'retryable')""",
            (now_iso(), workspace_id),
        )
        db.execute(
            """UPDATE workspace_silence_dispatches
            SET status='invalidated', lease_token='', lease_expires_at=0,
                success_coverage_until=0,
                last_error='stale_window_observation', updated_at=?
            WHERE workspace_id=?""",
            (now_iso(), workspace_id),
        )
        workspace_ids = [
            str(row["workspace_id"])
            for row in db.execute(
                """SELECT workspace_id FROM window_workspaces
                WHERE window_id_hash=? ORDER BY workspace_id""",
                (window_id,),
            ).fetchall()
        ]
        return {
            "tracked": True,
            "observation_applied": False,
            "reason": reason,
            "window_id_hash": window_id,
            "session_id_hash": str(current["session_id_hash"]),
            "session_identity_reliable": bool(
                current["session_identity_reliable"]
            ),
            "workspace_ids": workspace_ids,
            "agent_name": str(current["agent_name"]),
            "last_activity_at": str(current["last_activity_at"]),
            "last_observed_order": int(current["last_observed_order"]),
            "ignored_observed_order": int(observed_order),
            "active_operation_count": int(current["active_operation_count"]),
            "operation_liveness": str(current["operation_liveness"]),
            "operation_liveness_unknown_since_at": str(
                current["operation_liveness_unknown_since_at"]
            ),
            "activity_generation": int(current["activity_generation"]),
            "last_operation_transition": str(
                current["last_operation_transition"]
            ),
            "lifecycle_status": str(current["lifecycle_status"]),
            "window_identity_reliable": True,
            "raw_text_included": False,
        }

    def _record_unreliable_guard(
        self,
        *,
        workspace_id: str,
        agent_name: str,
        observed_at: str,
        observed_epoch: int,
        observed_order: int,
        operation_may_be_active: bool,
    ) -> dict[str, Any]:
        guard_kind = (
            "operation_liveness_unknown"
            if operation_may_be_active
            else "recent_unreliable_activity"
        )
        expires_at = (
            0
            if operation_may_be_active
            else observed_epoch + UNRELIABLE_ACTIVITY_SUPPRESSION_SECONDS
        )
        updated_at = now_iso()
        with self._transaction() as db:
            self._expire_workspace_activity_guards(db, observed_epoch)
            current = db.execute(
                """SELECT * FROM workspace_activity_guards
                WHERE workspace_id=? AND agent_name=? AND guard_kind=?""",
                (workspace_id, agent_name, guard_kind),
            ).fetchone()
            if current is not None and observed_order <= int(
                current["last_observed_order"]
            ):
                return {
                    "tracked": False,
                    "observation_applied": False,
                    "reason": guard_kind,
                    "workspace_id": workspace_id,
                    "agent_name": agent_name,
                    "active_operation_count": 0,
                    "operation_liveness": (
                        "unknown"
                        if operation_may_be_active
                        else "recent_activity"
                    ),
                    "operation_liveness_unknown_since_at": str(
                        current["unknown_since_at"]
                    ),
                    "unknown_guard_generation": int(current["generation"]),
                    "last_observed_order": int(current["last_observed_order"]),
                    "ignored_observed_order": int(observed_order),
                    "raw_text_included": False,
                }
            generation = int(current["generation"] if current else 0) + 1
            unknown_since = str(current["unknown_since_at"] if current else observed_at)
            db.execute(
                """INSERT INTO workspace_activity_guards(
                    workspace_id, agent_name, guard_kind, unknown_since_at,
                    last_activity_at, last_activity_epoch, last_observed_order,
                    expires_at, generation, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id, agent_name, guard_kind) DO UPDATE SET
                    last_activity_at=excluded.last_activity_at,
                    last_activity_epoch=excluded.last_activity_epoch,
                    last_observed_order=excluded.last_observed_order,
                    expires_at=excluded.expires_at,
                    generation=excluded.generation,
                    updated_at=excluded.updated_at""",
                (
                    workspace_id,
                    agent_name,
                    guard_kind,
                    unknown_since,
                    observed_at,
                    observed_epoch,
                    observed_order,
                    expires_at,
                    generation,
                    updated_at,
                ),
            )
            db.execute(
                """UPDATE silence_claims
                SET status='cancelled', lease_expires_at=0, retry_at=0,
                    last_error=?, updated_at=?
                WHERE workspace_id=?
                    AND status IN ('claimed', 'dispatching', 'retryable')""",
                (guard_kind, updated_at, workspace_id),
            )
            db.execute(
                """UPDATE workspace_silence_dispatches
                SET status='invalidated', lease_token='', lease_expires_at=0,
                    success_coverage_until=0, last_error=?, updated_at=?
                WHERE workspace_id=?""",
                (guard_kind, updated_at, workspace_id),
            )
        return {
            "tracked": False,
            "reason": guard_kind,
            "workspace_id": workspace_id,
            "agent_name": agent_name,
            "active_operation_count": 0,
            "operation_liveness": (
                "unknown"
                if operation_may_be_active
                else "recent_activity"
            ),
            "operation_liveness_unknown_since_at": unknown_since,
            "unknown_guard_generation": generation,
            "last_observed_order": observed_order,
            "guard_expires_at": expires_at,
            "raw_text_included": False,
        }

    @staticmethod
    def _expire_workspace_activity_guards(
        db: sqlite3.Connection,
        now_epoch: int,
    ) -> int:
        cursor = db.execute(
            """DELETE FROM workspace_activity_guards
            WHERE expires_at>0 AND expires_at<=?""",
            (int(now_epoch),),
        )
        return int(cursor.rowcount)

    @staticmethod
    def _archive_expired_inactive_windows(
        db: sqlite3.Connection,
        now_epoch: int,
    ) -> int:
        """Bound state without ever inferring that active/unknown work ended."""

        cutoff = int(now_epoch) - WINDOW_INACTIVE_RETENTION_SECONDS
        db.execute(
            """UPDATE silence_claims
            SET status='cancelled', lease_expires_at=0, retry_at=0,
                last_error='window_silence_horizon_expired', updated_at=?
            WHERE status IN ('claimed', 'dispatching', 'retryable')
                AND window_id_hash IN (
                    SELECT window_id_hash FROM window_activity
                    WHERE last_activity_epoch<?
                        AND active_operation_count=0
                        AND (
                            lifecycle_status='closed'
                            OR operation_liveness='idle'
                        )
                        AND operation_liveness<>'unknown'
                )
                AND (
                    status='retryable' OR lease_expires_at<=?
                )""",
            (now_iso(), cutoff, int(now_epoch)),
        )
        db.execute(
            """UPDATE workspace_silence_dispatches
            SET status='invalidated', lease_token='', lease_expires_at=0,
                success_coverage_until=0,
                last_error='window_silence_horizon_expired', updated_at=?
            WHERE status='running' AND lease_expires_at<=?
                AND representative_claim_id IN (
                    SELECT claim_id FROM silence_claims
                    WHERE status='cancelled'
                        AND last_error='window_silence_horizon_expired'
                )""",
            (now_iso(), int(now_epoch)),
        )
        cursor = db.execute(
            """DELETE FROM window_activity
            WHERE last_activity_epoch<?
                AND active_operation_count=0
                AND (
                    lifecycle_status='closed'
                    OR operation_liveness='idle'
                )
                AND operation_liveness<>'unknown'
                AND NOT EXISTS (
                    SELECT 1 FROM silence_claims AS claim
                    WHERE claim.window_id_hash=window_activity.window_id_hash
                        AND claim.status IN (
                            'claimed', 'dispatching', 'retryable'
                        )
                )""",
            (cutoff,),
        )
        return int(cursor.rowcount)

    def claim_due_silences(
        self,
        *,
        threshold_seconds: int,
        repeat_interval_seconds: int,
        now_epoch: int,
        lease_owner: str,
        lease_seconds: int = 1800,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        claims: list[dict[str, Any]] = []
        now_text = now_iso()
        output_limit = max(1, min(WINDOW_SILENCE_MAX_CLAIMS, int(limit)))
        scan_limit = min(
            WINDOW_SILENCE_MAX_SCAN,
            max(WINDOW_SILENCE_MIN_SCAN, output_limit * 10),
        )
        with self._transaction() as db:
            self._mark_stale_operations_unknown(db, int(now_epoch))
            self._expire_workspace_activity_guards(db, int(now_epoch))
            self._archive_expired_inactive_windows(db, int(now_epoch))
            cursor_row = db.execute(
                "SELECT value FROM runtime_meta WHERE key=?",
                (WINDOW_SILENCE_SCAN_CURSOR_KEY,),
            ).fetchone()
            cursor_window, _, cursor_workspace = (
                str(cursor_row["value"]).partition("\t")
                if cursor_row is not None
                else ("", "", "")
            )
            rows = self._silence_candidates(
                db,
                threshold_seconds=int(threshold_seconds),
                now_epoch=int(now_epoch),
                cursor_window=cursor_window,
                cursor_workspace=cursor_workspace,
                scan_limit=scan_limit,
            )
            last_cursor: tuple[str, str] | None = None
            for window in rows:
                window_id = str(window["window_id_hash"])
                workspace_id = str(window["workspace_id"])
                last_cursor = (window_id, workspace_id)
                silence_seconds = max(
                    0,
                    int(now_epoch) - int(window["last_activity_epoch"]),
                )
                repeat_index = (
                    silence_seconds - int(threshold_seconds)
                ) // int(repeat_interval_seconds)
                period_id = stable_id(
                    "silence",
                    f"{window_id}:{window['last_activity_epoch']}:{repeat_index}",
                )
                if str(window["last_silence_period_id_hash"]) == period_id:
                    continue
                existing = db.execute(
                    """SELECT * FROM silence_claims
                    WHERE window_id_hash=? AND workspace_id=?
                        AND silence_period_id_hash=?""",
                    (window_id, workspace_id, period_id),
                ).fetchone()
                attempt_count = int(existing["attempt_count"] if existing else 0)
                if existing is not None:
                    status = str(existing["status"])
                    if status in {"completed", "cancelled"}:
                        continue
                    if status in {"claimed", "dispatching"} and int(
                        existing["lease_expires_at"]
                    ) > int(now_epoch):
                        continue
                    if status == "retryable" and int(existing["retry_at"]) > int(
                        now_epoch
                    ):
                        continue
                claim_id = (
                    str(existing["claim_id"])
                    if existing is not None
                    else stable_id(
                        "silence_claim",
                        f"{window_id}:{workspace_id}:{period_id}",
                    )
                )
                lease_token = make_id("silence_lease")
                attempt_count += 1
                db.execute(
                    """INSERT INTO silence_claims(
                        claim_id, lease_token, lease_owner, window_id_hash,
                        workspace_id, silence_period_id_hash,
                        activity_generation, repeat_index, silence_seconds,
                        threshold_seconds, repeat_interval_seconds, status,
                        attempt_count, lease_expires_at, retry_at,
                        last_error, created_at, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'claimed',
                        ?, ?, 0, '', ?, ?)
                    ON CONFLICT(window_id_hash, workspace_id,
                        silence_period_id_hash) DO UPDATE SET
                        lease_token=excluded.lease_token,
                        lease_owner=excluded.lease_owner,
                        activity_generation=excluded.activity_generation,
                        repeat_index=excluded.repeat_index,
                        silence_seconds=excluded.silence_seconds,
                        threshold_seconds=excluded.threshold_seconds,
                        repeat_interval_seconds=excluded.repeat_interval_seconds,
                        status='claimed',
                        attempt_count=excluded.attempt_count,
                        lease_expires_at=excluded.lease_expires_at,
                        retry_at=0, last_error='', updated_at=excluded.updated_at""",
                    (
                        claim_id,
                        lease_token,
                        lease_owner,
                        window_id,
                        workspace_id,
                        period_id,
                        int(window["activity_generation"]),
                        int(repeat_index),
                        int(silence_seconds),
                        int(threshold_seconds),
                        int(repeat_interval_seconds),
                        attempt_count,
                        int(now_epoch) + max(30, int(lease_seconds)),
                        now_text,
                        now_text,
                    ),
                )
                claims.append(
                    {
                        "claim_id": claim_id,
                        "lease_token": lease_token,
                        "lease_owner": lease_owner,
                        "window_id_hash": window_id,
                        "session_id_hash": str(window["session_id_hash"]),
                        "workspace_id": workspace_id,
                        "agent_name": str(window["agent_name"]),
                        "activity_generation": int(window["activity_generation"]),
                        "silence_period_id_hash": period_id,
                        "repeat_index": int(repeat_index),
                        "silence_seconds": int(silence_seconds),
                        "threshold_seconds": int(threshold_seconds),
                        "repeat_interval_seconds": int(repeat_interval_seconds),
                        "attempt_count": attempt_count,
                    }
                )
                if len(claims) >= output_limit:
                    break
            if last_cursor is not None:
                db.execute(
                    """INSERT INTO runtime_meta(key, value) VALUES(?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                    (
                        WINDOW_SILENCE_SCAN_CURSOR_KEY,
                        f"{last_cursor[0]}\t{last_cursor[1]}",
                    ),
                )
        return claims

    @staticmethod
    def _silence_candidates(
        db: sqlite3.Connection,
        *,
        threshold_seconds: int,
        now_epoch: int,
        cursor_window: str,
        cursor_workspace: str,
        scan_limit: int,
    ) -> list[sqlite3.Row]:
        base = """SELECT w.*, ww.workspace_id,
                ww.last_silence_period_id_hash, ww.last_silence_emitted_at
            FROM window_activity AS w
            JOIN window_workspaces AS ww USING(window_id_hash)
            WHERE w.identity_reliable=1 AND w.lifecycle_status='active'
                AND w.operation_liveness='idle'
                AND w.active_operation_count=0
                AND w.last_activity_epoch<=?
                AND w.last_activity_epoch>=?
                AND NOT EXISTS (
                    SELECT 1 FROM workspace_activity_guards AS guard
                    WHERE guard.workspace_id=ww.workspace_id
                )
                AND NOT EXISTS (
                    SELECT 1
                    FROM window_workspaces AS active_link
                    JOIN window_activity AS active_window USING(window_id_hash)
                    WHERE active_link.workspace_id=ww.workspace_id
                        AND active_window.lifecycle_status='active'
                        AND active_window.operation_liveness<>'idle'
                )"""
        time_params = (
            int(now_epoch) - int(threshold_seconds),
            int(now_epoch) - WINDOW_SILENCE_MAX_AGE_SECONDS,
        )
        order = " ORDER BY w.window_id_hash, ww.workspace_id LIMIT ?"
        if not cursor_window:
            return list(db.execute(base + order, (*time_params, scan_limit)).fetchall())
        after = """ AND (
                w.window_id_hash>? OR
                (w.window_id_hash=? AND ww.workspace_id>?)
            )"""
        rows = list(
            db.execute(
                base + after + order,
                (
                    *time_params,
                    cursor_window,
                    cursor_window,
                    cursor_workspace,
                    scan_limit,
                ),
            ).fetchall()
        )
        remaining = scan_limit - len(rows)
        if remaining <= 0:
            return rows
        before = """ AND (
                w.window_id_hash<? OR
                (w.window_id_hash=? AND ww.workspace_id<=?)
            )"""
        rows.extend(
            db.execute(
                base + before + order,
                (
                    *time_params,
                    cursor_window,
                    cursor_window,
                    cursor_workspace,
                    remaining,
                ),
            ).fetchall()
        )
        return rows

    def begin_dispatch(
        self,
        claim_id: str,
        lease_token: str,
        *,
        now_epoch: int,
        lease_seconds: int = 1800,
    ) -> dict[str, Any] | None:
        """Fence a silence claim immediately before Route dispatch."""

        with self._transaction() as db:
            self._mark_stale_operations_unknown(db, int(now_epoch))
            self._expire_workspace_activity_guards(db, int(now_epoch))
            row = db.execute(
                """SELECT c.*, w.session_id_hash, w.agent_name,
                    w.active_operation_count AS current_active_count,
                    w.operation_liveness AS current_operation_liveness,
                    w.activity_generation AS current_activity_generation,
                    w.lifecycle_status AS current_lifecycle_status,
                    (SELECT COUNT(*)
                        FROM workspace_activity_guards AS guard
                        WHERE guard.workspace_id=c.workspace_id
                    ) AS current_unknown_guard_count,
                    (SELECT COUNT(*)
                        FROM window_workspaces AS active_link
                        JOIN window_activity AS active_window USING(window_id_hash)
                        WHERE active_link.workspace_id=c.workspace_id
                            AND active_window.lifecycle_status='active'
                            AND active_window.operation_liveness<>'idle'
                    ) AS current_workspace_blocker_count
                FROM silence_claims AS c
                JOIN window_activity AS w USING(window_id_hash)
                WHERE c.claim_id=? AND c.lease_token=?""",
                (claim_id, lease_token),
            ).fetchone()
            if row is None or str(row["status"]) != "claimed":
                return None
            if int(row["lease_expires_at"]) < int(now_epoch):
                return None
            if (
                int(row["current_active_count"]) != 0
                or str(row["current_operation_liveness"]) != "idle"
                or str(row["current_lifecycle_status"]) != "active"
                or int(row["current_unknown_guard_count"]) != 0
                or int(row["current_workspace_blocker_count"]) != 0
                or int(row["current_activity_generation"])
                != int(row["activity_generation"])
            ):
                db.execute(
                    """UPDATE silence_claims
                    SET status='cancelled', lease_expires_at=0,
                        last_error='activity_or_liveness_changed_before_dispatch',
                        updated_at=?
                    WHERE claim_id=? AND lease_token=?""",
                    (now_iso(), claim_id, lease_token),
                )
                return None
            db.execute(
                """UPDATE silence_claims
                SET status='dispatching', lease_expires_at=?, updated_at=?
                WHERE claim_id=? AND lease_token=?""",
                (
                    int(now_epoch) + max(30, int(lease_seconds)),
                    now_iso(),
                    claim_id,
                    lease_token,
                ),
            )
            return {
                key: row[key]
                for key in row.keys()
                if not key.startswith("current_")
            }

    def begin_workspace_silence_dispatch(
        self,
        claim_id: str,
        claim_lease_token: str,
        *,
        lease_owner: str,
        now_epoch: int,
        lease_seconds: int = 1800,
    ) -> dict[str, Any]:
        """Acquire the one durable silence dispatch lease for a workspace.

        Per-window claims remain evidence and completion cursors.  This
        workspace lease is the execution authority, so separate Sidecars and
        separate windows cannot run the subscribed Routes concurrently.
        """

        now_value = int(now_epoch)
        lease_duration = max(60, int(lease_seconds))
        with self._transaction() as db:
            self._mark_stale_operations_unknown(db, now_value)
            self._expire_workspace_activity_guards(db, now_value)
            claim = self._silence_claim_authority_row(
                db,
                claim_id,
                claim_lease_token,
            )
            if not self._silence_claim_is_current(claim, expected_status="claimed"):
                if claim is not None:
                    db.execute(
                        """UPDATE silence_claims
                        SET status='cancelled', lease_expires_at=0,
                            retry_at=0,
                            last_error='activity_or_liveness_changed_before_dispatch',
                            updated_at=?
                        WHERE claim_id=? AND lease_token=?""",
                        (now_iso(), claim_id, claim_lease_token),
                    )
                return {"status": "cancelled", "claim_id": claim_id}
            if int(claim["lease_expires_at"]) < now_value:
                return {"status": "claim_lease_expired", "claim_id": claim_id}

            workspace_id = str(claim["workspace_id"])
            current = db.execute(
                """SELECT * FROM workspace_silence_dispatches
                WHERE workspace_id=?""",
                (workspace_id,),
            ).fetchone()
            if (
                current is not None
                and str(current["status"]) == "running"
                and int(current["lease_expires_at"]) > now_value
            ):
                retry_at = int(current["lease_expires_at"])
                db.execute(
                    """UPDATE silence_claims
                    SET status='retryable', lease_expires_at=0, retry_at=?,
                        last_error='workspace_silence_dispatch_running',
                        updated_at=?
                    WHERE claim_id=? AND lease_token=? AND status='claimed'""",
                    (retry_at, now_iso(), claim_id, claim_lease_token),
                )
                return {
                    "status": "coalesced_running",
                    "workspace_id": workspace_id,
                    "claim_id": claim_id,
                    "covered_by_authority_id": str(current["authority_id"]),
                    "retry_at": retry_at,
                }
            if (
                current is not None
                and str(current["status"]) == "succeeded"
                and int(current["success_coverage_until"]) > now_value
            ):
                self._complete_silence_claim_row(db, claim, now_text=now_iso())
                return {
                    "status": "covered_by_success",
                    "workspace_id": workspace_id,
                    "claim_id": claim_id,
                    "covered_by_authority_id": str(current["authority_id"]),
                    "success_coverage_until": int(
                        current["success_coverage_until"]
                    ),
                }

            generation = int(current["generation"] if current else 0) + 1
            attempt_count = int(current["attempt_count"] if current else 0) + 1
            authority_id = make_id("producer_authority")
            workspace_lease_token = make_id("workspace_silence_lease")
            facts_digest = _silence_authority_facts_digest(
                workspace_id=workspace_id,
                authority_id=authority_id,
                generation=generation,
                workspace_lease_token=workspace_lease_token,
                claim_id=claim_id,
                claim_lease_token=claim_lease_token,
                window_id_hash=str(claim["window_id_hash"]),
                activity_generation=int(claim["activity_generation"]),
                silence_period_id_hash=str(claim["silence_period_id_hash"]),
                repeat_index=int(claim["repeat_index"]),
                silence_seconds=int(claim["silence_seconds"]),
                threshold_seconds=int(claim["threshold_seconds"]),
                repeat_interval_seconds=int(claim["repeat_interval_seconds"]),
            )
            lease_expires_at = now_value + lease_duration
            db.execute(
                """UPDATE silence_claims
                SET status='dispatching', lease_expires_at=?, updated_at=?
                WHERE claim_id=? AND lease_token=? AND status='claimed'""",
                (
                    lease_expires_at,
                    now_iso(),
                    claim_id,
                    claim_lease_token,
                ),
            )
            db.execute(
                """INSERT INTO workspace_silence_dispatches(
                    workspace_id, generation, status, authority_id,
                    lease_token, lease_owner, lease_expires_at,
                    representative_claim_id,
                    representative_claim_lease_token, window_id_hash,
                    activity_generation, silence_period_id_hash,
                    repeat_index, silence_seconds, threshold_seconds,
                    repeat_interval_seconds, facts_digest,
                    success_coverage_until, last_success_at,
                    attempt_count, last_error, updated_at
                ) VALUES(?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, 0, ?, ?, '', ?)
                ON CONFLICT(workspace_id) DO UPDATE SET
                    generation=excluded.generation, status='running',
                    authority_id=excluded.authority_id,
                    lease_token=excluded.lease_token,
                    lease_owner=excluded.lease_owner,
                    lease_expires_at=excluded.lease_expires_at,
                    representative_claim_id=excluded.representative_claim_id,
                    representative_claim_lease_token=
                        excluded.representative_claim_lease_token,
                    window_id_hash=excluded.window_id_hash,
                    activity_generation=excluded.activity_generation,
                    silence_period_id_hash=excluded.silence_period_id_hash,
                    repeat_index=excluded.repeat_index,
                    silence_seconds=excluded.silence_seconds,
                    threshold_seconds=excluded.threshold_seconds,
                    repeat_interval_seconds=excluded.repeat_interval_seconds,
                    facts_digest=excluded.facts_digest,
                    success_coverage_until=0,
                    attempt_count=excluded.attempt_count,
                    last_error='', updated_at=excluded.updated_at""",
                (
                    workspace_id,
                    generation,
                    authority_id,
                    workspace_lease_token,
                    lease_owner,
                    lease_expires_at,
                    claim_id,
                    claim_lease_token,
                    str(claim["window_id_hash"]),
                    int(claim["activity_generation"]),
                    str(claim["silence_period_id_hash"]),
                    int(claim["repeat_index"]),
                    int(claim["silence_seconds"]),
                    int(claim["threshold_seconds"]),
                    int(claim["repeat_interval_seconds"]),
                    facts_digest,
                    str(current["last_success_at"] if current else ""),
                    attempt_count,
                    now_iso(),
                ),
            )
            authority = ProducerExecutionAuthority(
                event_name="agent_window_long_silence_observed",
                authority_owner="sidecar_window_activity_tracker",
                authority_kind="durable_producer_lease",
                workspace_id=workspace_id,
                authority_id=authority_id,
                generation=generation,
                lease_token=workspace_lease_token,
                facts={
                    "claim_id": claim_id,
                    "claim_lease_token_hash": stable_id(
                        "claim_lease_token",
                        claim_lease_token,
                    ),
                    "window_id_hash": str(claim["window_id_hash"]),
                    "activity_generation": int(claim["activity_generation"]),
                    "silence_period_id_hash": str(
                        claim["silence_period_id_hash"]
                    ),
                    "repeat_index": int(claim["repeat_index"]),
                    "silence_seconds": int(claim["silence_seconds"]),
                    "threshold_seconds": int(claim["threshold_seconds"]),
                    "repeat_interval_seconds": int(
                        claim["repeat_interval_seconds"]
                    ),
                    "facts_digest": facts_digest,
                },
            )
            return {
                "status": "claimed",
                "workspace_id": workspace_id,
                "claim_id": claim_id,
                "authority": authority,
                "authority_id": authority_id,
                "generation": generation,
                "lease_expires_at": lease_expires_at,
            }

    def assert_event_execution_authority(
        self,
        event: Any,
        workspace: Any,
        authority: ProducerExecutionAuthority,
        *,
        now_epoch: int | None = None,
    ) -> None:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._transaction() as db:
            self._mark_stale_operations_unknown(db, now_value)
            self._expire_workspace_activity_guards(db, now_value)
            row = self._workspace_authority_row(db, authority)
            if not self._workspace_authority_is_current(
                row,
                authority,
                now_epoch=now_value,
            ):
                raise LeaseLostError("producer_execution_authority_lost")
            payload = dict(getattr(event, "payload", {}) or {})
            expected_payload = {
                "workspace_id": authority.workspace_id,
                "window_id_hash": str(authority.facts["window_id_hash"]),
                "activity_generation": int(
                    authority.facts["activity_generation"]
                ),
                "silence_period_id_hash": str(
                    authority.facts["silence_period_id_hash"]
                ),
                "repeat_index": int(authority.facts["repeat_index"]),
                "silence_seconds": int(authority.facts["silence_seconds"]),
                "threshold_seconds": int(
                    authority.facts["threshold_seconds"]
                ),
                "repeat_interval_seconds": int(
                    authority.facts["repeat_interval_seconds"]
                ),
                "active_operation_count": 0,
            }
            if any(payload.get(key) != value for key, value in expected_payload.items()):
                raise LeaseLostError("producer_execution_authority_payload_mismatch")
            if str(getattr(workspace, "workspace_id", "")) != authority.workspace_id:
                raise LeaseLostError("producer_execution_authority_workspace_mismatch")

    def renew_workspace_silence_dispatch(
        self,
        authority: ProducerExecutionAuthority,
        *,
        now_epoch: int,
        lease_seconds: int = 1800,
    ) -> bool:
        now_value = int(now_epoch)
        with self._transaction() as db:
            self._mark_stale_operations_unknown(db, now_value)
            self._expire_workspace_activity_guards(db, now_value)
            row = self._workspace_authority_row(db, authority)
            if not self._workspace_authority_is_current(
                row,
                authority,
                now_epoch=now_value,
            ):
                return False
            lease_expires_at = now_value + max(60, int(lease_seconds))
            workspace_update = db.execute(
                """UPDATE workspace_silence_dispatches
                SET lease_expires_at=?, updated_at=?
                WHERE workspace_id=? AND generation=? AND status='running'
                    AND authority_id=? AND lease_token=?""",
                (
                    lease_expires_at,
                    now_iso(),
                    authority.workspace_id,
                    authority.generation,
                    authority.authority_id,
                    authority.lease_token,
                ),
            )
            claim_update = db.execute(
                """UPDATE silence_claims
                SET lease_expires_at=?, updated_at=?
                WHERE claim_id=? AND lease_token=? AND status='dispatching'""",
                (
                    lease_expires_at,
                    now_iso(),
                    str(row["representative_claim_id"]),
                    str(row["representative_claim_lease_token"]),
                ),
            )
            return workspace_update.rowcount == 1 and claim_update.rowcount == 1

    def finish_workspace_silence_dispatch(
        self,
        authority: ProducerExecutionAuthority,
        *,
        success: bool,
        now_epoch: int,
        error: str = "",
    ) -> dict[str, Any]:
        now_value = int(now_epoch)
        with self._transaction() as db:
            self._mark_stale_operations_unknown(db, now_value)
            self._expire_workspace_activity_guards(db, now_value)
            row = self._workspace_authority_row(db, authority)
            if not self._workspace_authority_is_current(
                row,
                authority,
                now_epoch=now_value,
            ):
                return {
                    "status": "cancelled_or_lease_lost",
                    "authority_id": authority.authority_id,
                }
            if success:
                completed_at = now_iso()
                completed_claim_ids: list[str] = []
                cancelled_claim_ids: list[str] = []
                claims = db.execute(
                    """SELECT c.*, w.lifecycle_status AS current_lifecycle_status,
                        w.operation_liveness AS current_operation_liveness,
                        w.active_operation_count AS current_active_count,
                        w.activity_generation AS current_activity_generation,
                        0 AS current_unknown_guard_count,
                        0 AS current_workspace_blocker_count
                    FROM silence_claims AS c
                    JOIN window_activity AS w USING(window_id_hash)
                    WHERE c.workspace_id=?
                        AND c.status IN (
                            'claimed', 'dispatching', 'retryable'
                        )""",
                    (authority.workspace_id,),
                ).fetchall()
                for claim in claims:
                    if self._silence_claim_is_current(claim):
                        self._complete_silence_claim_row(
                            db,
                            claim,
                            now_text=completed_at,
                        )
                        completed_claim_ids.append(str(claim["claim_id"]))
                    else:
                        db.execute(
                            """UPDATE silence_claims
                            SET status='cancelled', lease_expires_at=0,
                                retry_at=0,
                                last_error='activity_or_liveness_changed_during_dispatch',
                                updated_at=? WHERE claim_id=?""",
                            (completed_at, str(claim["claim_id"])),
                        )
                        cancelled_claim_ids.append(str(claim["claim_id"]))
                coverage_until = now_value + int(
                    row["repeat_interval_seconds"]
                )
                db.execute(
                    """UPDATE workspace_silence_dispatches
                    SET status='succeeded', lease_token='', lease_expires_at=0,
                        success_coverage_until=?, last_success_at=?,
                        last_error='', updated_at=?
                    WHERE workspace_id=? AND generation=?
                        AND authority_id=? AND lease_token=?""",
                    (
                        coverage_until,
                        completed_at,
                        completed_at,
                        authority.workspace_id,
                        authority.generation,
                        authority.authority_id,
                        authority.lease_token,
                    ),
                )
                return {
                    "status": "completed",
                    "authority_id": authority.authority_id,
                    "completed_claim_ids": completed_claim_ids,
                    "cancelled_claim_ids": cancelled_claim_ids,
                    "success_coverage_until": coverage_until,
                }

            representative_claim = db.execute(
                """SELECT * FROM silence_claims
                WHERE claim_id=? AND lease_token=?""",
                (
                    str(row["representative_claim_id"]),
                    str(row["representative_claim_lease_token"]),
                ),
            ).fetchone()
            retry_delay = min(
                3600,
                30
                * (
                    2
                    ** min(
                        max(
                            0,
                            int(
                                representative_claim["attempt_count"]
                                if representative_claim
                                else 1
                            )
                            - 1,
                        ),
                        7,
                    )
                ),
            )
            retry_at = now_value + retry_delay
            db.execute(
                """UPDATE silence_claims
                SET status='retryable', lease_expires_at=0, retry_at=?,
                    last_error=?, updated_at=?
                WHERE claim_id=? AND lease_token=? AND status='dispatching'""",
                (
                    retry_at,
                    str(error)[:500],
                    now_iso(),
                    str(row["representative_claim_id"]),
                    str(row["representative_claim_lease_token"]),
                ),
            )
            db.execute(
                """UPDATE workspace_silence_dispatches
                SET status='failed', lease_token='', lease_expires_at=0,
                    success_coverage_until=0, last_error=?, updated_at=?
                WHERE workspace_id=? AND generation=?
                    AND authority_id=? AND lease_token=?""",
                (
                    str(error)[:500],
                    now_iso(),
                    authority.workspace_id,
                    authority.generation,
                    authority.authority_id,
                    authority.lease_token,
                ),
            )
            return {
                "status": "retryable",
                "authority_id": authority.authority_id,
                "retry_at": retry_at,
            }

    def renew_dispatch(
        self,
        claim_id: str,
        lease_token: str,
        *,
        now_epoch: int,
        lease_seconds: int = 1800,
    ) -> bool:
        with self._transaction() as db:
            self._mark_stale_operations_unknown(db, int(now_epoch))
            self._expire_workspace_activity_guards(db, int(now_epoch))
            row = db.execute(
                """SELECT c.activity_generation, c.status,
                    w.activity_generation AS current_generation,
                    w.active_operation_count, w.operation_liveness,
                    w.lifecycle_status,
                    (SELECT COUNT(*)
                        FROM workspace_activity_guards AS guard
                        WHERE guard.workspace_id=c.workspace_id
                    ) AS unknown_guard_count,
                    (SELECT COUNT(*)
                        FROM window_workspaces AS active_link
                        JOIN window_activity AS active_window USING(window_id_hash)
                        WHERE active_link.workspace_id=c.workspace_id
                            AND active_window.lifecycle_status='active'
                            AND active_window.operation_liveness<>'idle'
                    ) AS workspace_blocker_count
                FROM silence_claims AS c
                JOIN window_activity AS w USING(window_id_hash)
                WHERE c.claim_id=? AND c.lease_token=?""",
                (claim_id, lease_token),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) != "dispatching"
                or str(row["lifecycle_status"]) != "active"
                or str(row["operation_liveness"]) != "idle"
                or int(row["active_operation_count"]) != 0
                or int(row["unknown_guard_count"]) != 0
                or int(row["workspace_blocker_count"]) != 0
                or int(row["activity_generation"])
                != int(row["current_generation"])
            ):
                return False
            db.execute(
                """UPDATE silence_claims SET lease_expires_at=?, updated_at=?
                WHERE claim_id=? AND lease_token=? AND status='dispatching'""",
                (
                    int(now_epoch) + max(60, int(lease_seconds)),
                    now_iso(),
                    claim_id,
                    lease_token,
                ),
            )
            return True

    def finish_dispatch(
        self,
        claim_id: str,
        lease_token: str,
        *,
        success: bool,
        now_epoch: int,
        error: str = "",
    ) -> dict[str, Any]:
        with self._transaction() as db:
            self._mark_stale_operations_unknown(db, int(now_epoch))
            self._expire_workspace_activity_guards(db, int(now_epoch))
            claim = db.execute(
                "SELECT * FROM silence_claims WHERE claim_id=? AND lease_token=?",
                (claim_id, lease_token),
            ).fetchone()
            if claim is None or str(claim["status"]) != "dispatching":
                return {"status": "cancelled_or_lease_lost", "claim_id": claim_id}
            window = db.execute(
                "SELECT * FROM window_activity WHERE window_id_hash=?",
                (str(claim["window_id_hash"]),),
            ).fetchone()
            workspace_blocked = db.execute(
                """SELECT
                    EXISTS(SELECT 1 FROM workspace_activity_guards
                        WHERE workspace_id=?)
                    OR EXISTS(
                        SELECT 1 FROM window_workspaces AS active_link
                        JOIN window_activity AS active_window USING(window_id_hash)
                        WHERE active_link.workspace_id=?
                            AND active_window.lifecycle_status='active'
                            AND active_window.operation_liveness<>'idle'
                    ) AS blocked""",
                (str(claim["workspace_id"]), str(claim["workspace_id"])),
            ).fetchone()
            if (
                window is None
                or int(window["active_operation_count"]) != 0
                or str(window["operation_liveness"]) != "idle"
                or int(window["activity_generation"])
                != int(claim["activity_generation"])
                or bool(workspace_blocked["blocked"] if workspace_blocked else True)
            ):
                db.execute(
                    """UPDATE silence_claims
                    SET status='cancelled', lease_expires_at=0,
                        last_error='activity_or_liveness_changed_during_dispatch',
                        updated_at=? WHERE claim_id=? AND lease_token=?""",
                    (now_iso(), claim_id, lease_token),
                )
                return {"status": "cancelled_by_activity", "claim_id": claim_id}
            if success:
                completed_at = now_iso()
                db.execute(
                    """UPDATE silence_claims
                    SET status='completed', lease_expires_at=0, retry_at=0,
                        last_error='', updated_at=?
                    WHERE claim_id=? AND lease_token=?""",
                    (completed_at, claim_id, lease_token),
                )
                db.execute(
                    """UPDATE window_workspaces
                    SET last_silence_period_id_hash=?,
                        last_silence_emitted_at=?, last_seen_at=last_seen_at
                    WHERE window_id_hash=? AND workspace_id=?
                        AND EXISTS(
                            SELECT 1 FROM window_activity
                            WHERE window_id_hash=? AND activity_generation=?
                                AND operation_liveness='idle'
                                AND active_operation_count=0
                        )""",
                    (
                        str(claim["silence_period_id_hash"]),
                        completed_at,
                        str(claim["window_id_hash"]),
                        str(claim["workspace_id"]),
                        str(claim["window_id_hash"]),
                        int(claim["activity_generation"]),
                    ),
                )
                return {"status": "completed", "claim_id": claim_id}
            retry_delay = min(
                3600,
                30 * (2 ** min(max(0, int(claim["attempt_count"]) - 1), 7)),
            )
            db.execute(
                """UPDATE silence_claims
                SET status='retryable', lease_expires_at=0, retry_at=?,
                    last_error=?, updated_at=?
                WHERE claim_id=? AND lease_token=?""",
                (
                    int(now_epoch) + retry_delay,
                    str(error)[:500],
                    now_iso(),
                    claim_id,
                    lease_token,
                ),
            )
            return {
                "status": "retryable",
                "claim_id": claim_id,
                "retry_at": int(now_epoch) + retry_delay,
            }

    @staticmethod
    def _silence_claim_authority_row(
        db: sqlite3.Connection,
        claim_id: str,
        claim_lease_token: str,
    ) -> sqlite3.Row | None:
        return db.execute(
            """SELECT c.*, w.session_id_hash, w.agent_name,
                w.lifecycle_status AS current_lifecycle_status,
                w.operation_liveness AS current_operation_liveness,
                w.active_operation_count AS current_active_count,
                w.activity_generation AS current_activity_generation,
                (SELECT COUNT(*)
                    FROM workspace_activity_guards AS guard
                    WHERE guard.workspace_id=c.workspace_id
                ) AS current_unknown_guard_count,
                (SELECT COUNT(*)
                    FROM window_workspaces AS active_link
                    JOIN window_activity AS active_window
                        USING(window_id_hash)
                    WHERE active_link.workspace_id=c.workspace_id
                        AND active_window.lifecycle_status='active'
                        AND active_window.operation_liveness<>'idle'
                ) AS current_workspace_blocker_count
            FROM silence_claims AS c
            JOIN window_activity AS w USING(window_id_hash)
            WHERE c.claim_id=? AND c.lease_token=?""",
            (claim_id, claim_lease_token),
        ).fetchone()

    @staticmethod
    def _silence_claim_is_current(
        row: sqlite3.Row | None,
        *,
        expected_status: str = "",
    ) -> bool:
        if row is None:
            return False
        return bool(
            (not expected_status or str(row["status"]) == expected_status)
            and str(row["current_lifecycle_status"]) == "active"
            and str(row["current_operation_liveness"]) == "idle"
            and int(row["current_active_count"]) == 0
            and int(row["current_activity_generation"])
            == int(row["activity_generation"])
            and int(row["current_unknown_guard_count"]) == 0
            and int(row["current_workspace_blocker_count"]) == 0
        )

    @staticmethod
    def _complete_silence_claim_row(
        db: sqlite3.Connection,
        claim: sqlite3.Row,
        *,
        now_text: str,
    ) -> None:
        db.execute(
            """UPDATE silence_claims
            SET status='completed', lease_expires_at=0, retry_at=0,
                last_error='', updated_at=?
            WHERE claim_id=?""",
            (now_text, str(claim["claim_id"])),
        )
        db.execute(
            """UPDATE window_workspaces
            SET last_silence_period_id_hash=?, last_silence_emitted_at=?
            WHERE window_id_hash=? AND workspace_id=?
                AND EXISTS(
                    SELECT 1 FROM window_activity
                    WHERE window_id_hash=? AND activity_generation=?
                        AND lifecycle_status='active'
                        AND operation_liveness='idle'
                        AND active_operation_count=0
                )""",
            (
                str(claim["silence_period_id_hash"]),
                now_text,
                str(claim["window_id_hash"]),
                str(claim["workspace_id"]),
                str(claim["window_id_hash"]),
                int(claim["activity_generation"]),
            ),
        )

    @staticmethod
    def _workspace_authority_row(
        db: sqlite3.Connection,
        authority: ProducerExecutionAuthority,
    ) -> sqlite3.Row | None:
        return db.execute(
            """SELECT d.*,
                c.status AS claim_status,
                c.lease_token AS claim_current_lease_token,
                c.window_id_hash AS claim_window_id_hash,
                c.workspace_id AS claim_workspace_id,
                c.activity_generation AS claim_activity_generation,
                c.silence_period_id_hash AS claim_silence_period_id_hash,
                c.repeat_index AS claim_repeat_index,
                c.silence_seconds AS claim_silence_seconds,
                c.threshold_seconds AS claim_threshold_seconds,
                c.repeat_interval_seconds AS claim_repeat_interval_seconds,
                w.lifecycle_status AS current_lifecycle_status,
                w.operation_liveness AS current_operation_liveness,
                w.active_operation_count AS current_active_count,
                w.activity_generation AS current_activity_generation,
                (SELECT COUNT(*) FROM workspace_activity_guards AS guard
                    WHERE guard.workspace_id=d.workspace_id
                ) AS current_unknown_guard_count,
                (SELECT COUNT(*)
                    FROM window_workspaces AS active_link
                    JOIN window_activity AS active_window
                        USING(window_id_hash)
                    WHERE active_link.workspace_id=d.workspace_id
                        AND active_window.lifecycle_status='active'
                        AND active_window.operation_liveness<>'idle'
                ) AS current_workspace_blocker_count
            FROM workspace_silence_dispatches AS d
            JOIN silence_claims AS c
                ON c.claim_id=d.representative_claim_id
            JOIN window_activity AS w
                ON w.window_id_hash=d.window_id_hash
            WHERE d.workspace_id=? AND d.generation=?
                AND d.authority_id=? AND d.lease_token=?""",
            (
                authority.workspace_id,
                int(authority.generation),
                authority.authority_id,
                authority.lease_token,
            ),
        ).fetchone()

    @staticmethod
    def _workspace_authority_is_current(
        row: sqlite3.Row | None,
        authority: ProducerExecutionAuthority,
        *,
        now_epoch: int,
    ) -> bool:
        if row is None:
            return False
        facts = dict(authority.facts)
        expected_digest = _silence_authority_facts_digest(
            workspace_id=authority.workspace_id,
            authority_id=authority.authority_id,
            generation=int(authority.generation),
            workspace_lease_token=authority.lease_token,
            claim_id=str(row["representative_claim_id"]),
            claim_lease_token=str(row["representative_claim_lease_token"]),
            window_id_hash=str(row["window_id_hash"]),
            activity_generation=int(row["activity_generation"]),
            silence_period_id_hash=str(row["silence_period_id_hash"]),
            repeat_index=int(row["repeat_index"]),
            silence_seconds=int(row["silence_seconds"]),
            threshold_seconds=int(row["threshold_seconds"]),
            repeat_interval_seconds=int(row["repeat_interval_seconds"]),
        )
        return bool(
            authority.event_name == "agent_window_long_silence_observed"
            and authority.authority_owner == "sidecar_window_activity_tracker"
            and authority.authority_kind == "durable_producer_lease"
            and str(row["status"]) == "running"
            and int(row["lease_expires_at"]) >= int(now_epoch)
            and str(row["facts_digest"]) == expected_digest
            and str(facts.get("facts_digest", "")) == expected_digest
            and str(facts.get("claim_id", ""))
            == str(row["representative_claim_id"])
            and str(facts.get("claim_lease_token_hash", ""))
            == stable_id(
                "claim_lease_token",
                str(row["representative_claim_lease_token"]),
            )
            and str(facts.get("window_id_hash", ""))
            == str(row["window_id_hash"])
            and int(facts.get("activity_generation", -1))
            == int(row["activity_generation"])
            and str(facts.get("silence_period_id_hash", ""))
            == str(row["silence_period_id_hash"])
            and int(facts.get("repeat_index", -1))
            == int(row["repeat_index"])
            and int(facts.get("silence_seconds", -1))
            == int(row["silence_seconds"])
            and int(facts.get("threshold_seconds", -1))
            == int(row["threshold_seconds"])
            and int(facts.get("repeat_interval_seconds", -1))
            == int(row["repeat_interval_seconds"])
            and str(row["claim_status"]) == "dispatching"
            and str(row["claim_current_lease_token"])
            == str(row["representative_claim_lease_token"])
            and str(row["claim_workspace_id"]) == authority.workspace_id
            and str(row["claim_window_id_hash"])
            == str(row["window_id_hash"])
            and int(row["claim_activity_generation"])
            == int(row["activity_generation"])
            and str(row["claim_silence_period_id_hash"])
            == str(row["silence_period_id_hash"])
            and int(row["claim_repeat_index"]) == int(row["repeat_index"])
            and int(row["claim_silence_seconds"])
            == int(row["silence_seconds"])
            and int(row["claim_threshold_seconds"])
            == int(row["threshold_seconds"])
            and int(row["claim_repeat_interval_seconds"])
            == int(row["repeat_interval_seconds"])
            and str(row["current_lifecycle_status"]) == "active"
            and str(row["current_operation_liveness"]) == "idle"
            and int(row["current_active_count"]) == 0
            and int(row["current_activity_generation"])
            == int(row["activity_generation"])
            and int(row["current_unknown_guard_count"]) == 0
            and int(row["current_workspace_blocker_count"]) == 0
        )

    def get_workspace_silence_dispatch(
        self,
        workspace_id: str,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT * FROM workspace_silence_dispatches
                WHERE workspace_id=?""",
                (workspace_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_window(self, window_id_hash: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM window_activity WHERE window_id_hash=?",
                (window_id_hash,),
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            workspace_rows = db.execute(
                """SELECT * FROM window_workspaces
                WHERE window_id_hash=? ORDER BY workspace_id""",
                (window_id_hash,),
            ).fetchall()
            result["workspace_ids"] = [
                str(item["workspace_id"]) for item in workspace_rows
            ]
            result["workspace_activity"] = [dict(item) for item in workspace_rows]
            return result

    def list_background_recovery_targets(
        self,
        workspace_id: str,
    ) -> dict[str, Any]:
        """List only opaque, exactly confirmable fail-closed targets."""

        workspace_key = str(workspace_id).strip()
        with self._transaction() as db:
            now_epoch = int(time.time())
            self._mark_stale_operations_unknown(db, now_epoch)
            self._expire_workspace_activity_guards(db, now_epoch)
            windows = db.execute(
                """SELECT w.window_id_hash, w.agent_name,
                    w.operation_liveness_unknown_since_at,
                    w.activity_generation
                FROM window_activity AS w
                JOIN window_workspaces AS ww USING(window_id_hash)
                WHERE ww.workspace_id=? AND w.identity_reliable=1
                    AND w.operation_liveness='unknown'
                ORDER BY w.window_id_hash""",
                (workspace_key,),
            ).fetchall()
            guards = db.execute(
                """SELECT agent_name, guard_kind, unknown_since_at, generation
                FROM workspace_activity_guards
                WHERE workspace_id=?
                    AND guard_kind='operation_liveness_unknown'
                    AND expires_at=0
                ORDER BY agent_name, guard_kind""",
                (workspace_key,),
            ).fetchall()
        return {
            "workspace_id": workspace_key,
            "reliable_unknown_windows": [
                {
                    "window_id_hash": str(row["window_id_hash"]),
                    "agent_name": str(row["agent_name"]),
                    "unknown_since_at": str(
                        row["operation_liveness_unknown_since_at"]
                    ),
                    "generation": int(row["activity_generation"]),
                }
                for row in windows
            ],
            "permanent_anonymous_unknown_guards": [
                {
                    "agent_name": str(row["agent_name"]),
                    "guard_kind": str(row["guard_kind"]),
                    "unknown_since_at": str(row["unknown_since_at"]),
                    "generation": int(row["generation"]),
                }
                for row in guards
            ],
            "opaque_identifiers_only": True,
            "raw_text_included": False,
        }

    def confirm_background_recovery(
        self,
        workspace_id: str,
        *,
        confirmed_by: str,
        reason: str,
        window_id_hash: str = "",
        agent_name: str = "",
        guard_kind: str = "",
        expected_generation: int = 0,
    ) -> dict[str, Any]:
        """Explicitly resolve one proven-stale fail-closed background guard.

        This API never converts known-active work to idle and never performs a
        TTL-based guess.  The caller must identify either one reliable unknown
        window or one exact permanent anonymous unknown guard.
        """

        workspace_key = str(workspace_id).strip()
        window_key = str(window_id_hash).strip()
        agent_key = str(agent_name).strip()
        guard_key = str(guard_kind).strip()
        confirmer = str(confirmed_by).strip()
        confirmation_reason = str(reason).strip()
        generation = int(expected_generation or 0)
        if (
            not workspace_key
            or not confirmer
            or not confirmation_reason
            or generation <= 0
        ):
            return {
                "status": "rejected",
                "reason": (
                    "expected_recovery_generation_required"
                    if generation <= 0
                    else "workspace_confirmer_and_reason_required"
                ),
            }
        targets_window = bool(window_key)
        targets_guard = bool(agent_key or guard_key)
        if targets_window == targets_guard:
            return {
                "status": "rejected",
                "reason": "exactly_one_recovery_target_required",
            }

        target_kind = (
            "reliable_unknown_window"
            if targets_window
            else "anonymous_unknown_guard"
        )
        target_key = window_key if targets_window else f"{agent_key}:{guard_key}"
        recovery_id = stable_id(
            "window-recovery",
            f"{workspace_key}:{target_kind}:{target_key}:{generation}",
        )
        confirmed_at = now_iso()
        with self._transaction() as db:
            prior = db.execute(
                """SELECT * FROM background_recovery_receipts
                WHERE recovery_id=?""",
                (recovery_id,),
            ).fetchone()
            if prior is not None:
                if (
                    str(prior["confirmed_by"]) != confirmer
                    or str(prior["confirmation_reason"])
                    != confirmation_reason
                ):
                    return {
                        "status": "rejected",
                        "reason": "background_recovery_replay_conflict",
                        "recovery_id": recovery_id,
                    }
                return recovery_receipt_result(prior, replayed=True)
            if targets_window:
                current = db.execute(
                    """SELECT w.* FROM window_activity AS w
                    JOIN window_workspaces AS ww USING(window_id_hash)
                    WHERE ww.workspace_id=? AND w.window_id_hash=?""",
                    (workspace_key, window_key),
                ).fetchone()
                if current is None:
                    return {
                        "status": "rejected",
                        "reason": "reliable_window_not_found_in_workspace",
                    }
                if not bool(current["identity_reliable"]):
                    return {
                        "status": "rejected",
                        "reason": "reliable_window_required",
                    }
                if str(current["operation_liveness"]) == "active":
                    return {
                        "status": "rejected",
                        "reason": "known_active_window_cannot_be_recovered",
                    }
                if str(current["operation_liveness"]) != "unknown":
                    return {
                        "status": "rejected",
                        "reason": "window_operation_liveness_not_unknown",
                    }
                if int(current["activity_generation"]) != generation:
                    return {
                        "status": "rejected",
                        "reason": "window_recovery_generation_conflict",
                    }
                affected_workspace_ids = [
                    str(row["workspace_id"])
                    for row in db.execute(
                        """SELECT workspace_id FROM window_workspaces
                        WHERE window_id_hash=? ORDER BY workspace_id""",
                        (window_key,),
                    ).fetchall()
                ]
                before = {
                    "window_id_hash": window_key,
                    "lifecycle_status": str(current["lifecycle_status"]),
                    "operation_liveness": str(current["operation_liveness"]),
                    "active_operation_count": int(
                        current["active_operation_count"]
                    ),
                    "activity_generation": int(current["activity_generation"]),
                    "operation_liveness_unknown_since_at": str(
                        current["operation_liveness_unknown_since_at"]
                    ),
                }
                updated = db.execute(
                    """UPDATE window_activity
                    SET lifecycle_status='closed', operation_liveness='idle',
                        operation_liveness_unknown_since_at='',
                        active_operation_count=0, closed_at=?,
                        activity_generation=activity_generation+1,
                        last_operation_transition=
                            'explicit_unknown_window_resolution',
                        updated_at=?
                    WHERE window_id_hash=? AND identity_reliable=1
                        AND operation_liveness='unknown'
                        AND activity_generation=?
                    """,
                    (confirmed_at, confirmed_at, window_key, generation),
                )
                if updated.rowcount != 1:
                    return {
                        "status": "rejected",
                        "reason": "window_recovery_compare_and_swap_lost",
                    }
                recovery_kind = "reliable_unknown_window_closed"
                target_facts = before
            else:
                if (
                    not agent_key
                    or guard_key != "operation_liveness_unknown"
                ):
                    return {
                        "status": "rejected",
                        "reason": "permanent_unknown_guard_identity_required",
                    }
                current = db.execute(
                    """SELECT * FROM workspace_activity_guards
                    WHERE workspace_id=? AND agent_name=? AND guard_kind=?""",
                    (workspace_key, agent_key, guard_key),
                ).fetchone()
                if current is None:
                    return {
                        "status": "rejected",
                        "reason": "permanent_unknown_guard_not_found",
                    }
                if int(current["expires_at"]) != 0:
                    return {
                        "status": "rejected",
                        "reason": "expiring_activity_guard_cannot_be_recovered",
                    }
                if int(current["generation"]) != generation:
                    return {
                        "status": "rejected",
                        "reason": "guard_recovery_generation_conflict",
                    }
                target_facts = {
                    "workspace_id": workspace_key,
                    "agent_name": agent_key,
                    "guard_kind": guard_key,
                    "unknown_since_at": str(current["unknown_since_at"]),
                    "last_activity_at": str(current["last_activity_at"]),
                    "last_observed_order": int(current["last_observed_order"]),
                    "generation": int(current["generation"]),
                    "expires_at": int(current["expires_at"]),
                }
                deleted = db.execute(
                    """DELETE FROM workspace_activity_guards
                    WHERE workspace_id=? AND agent_name=? AND guard_kind=?
                        AND expires_at=0 AND generation=?""",
                    (
                        workspace_key,
                        agent_key,
                        guard_key,
                        generation,
                    ),
                )
                if deleted.rowcount != 1:
                    return {
                        "status": "rejected",
                        "reason": "guard_recovery_compare_and_swap_lost",
                    }
                affected_workspace_ids = [workspace_key]
                recovery_kind = "permanent_anonymous_unknown_guard_removed"

            placeholders = ",".join("?" for _ in affected_workspace_ids)
            cancelled_claims = db.execute(
                f"""UPDATE silence_claims
                SET status='cancelled', lease_expires_at=0, retry_at=0,
                    last_error='explicit_background_recovery', updated_at=?
                WHERE workspace_id IN ({placeholders})
                    AND status IN ('claimed', 'dispatching', 'retryable')""",
                (confirmed_at, *affected_workspace_ids),
            ).rowcount
            invalidated_dispatches = db.execute(
                f"""UPDATE workspace_silence_dispatches
                SET status='invalidated', lease_token='', lease_expires_at=0,
                    success_coverage_until=0,
                    last_error='explicit_background_recovery', updated_at=?
                WHERE workspace_id IN ({placeholders})
                    AND (
                        status='running' OR success_coverage_until>0
                    )""",
                (confirmed_at, *affected_workspace_ids),
            ).rowcount
            db.execute(
                """INSERT INTO background_recovery_receipts(
                    recovery_id, workspace_id, recovery_kind, target_kind,
                    target_key, expected_generation, confirmed_by,
                    confirmation_reason, confirmed_at,
                    affected_workspace_ids, cancelled_claim_count,
                    invalidated_dispatch_count
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    recovery_id,
                    workspace_key,
                    recovery_kind,
                    target_kind,
                    target_key,
                    generation,
                    confirmer,
                    confirmation_reason,
                    confirmed_at,
                    "|".join(affected_workspace_ids),
                    int(cancelled_claims),
                    int(invalidated_dispatches),
                ),
            )
            return {
                "status": "recovered",
                "replayed": False,
                "recovery_id": recovery_id,
                "recovery_kind": recovery_kind,
                "workspace_id": workspace_key,
                "affected_workspace_ids": affected_workspace_ids,
                "target_facts_before": target_facts,
                "confirmed_by": confirmer,
                "confirmation_reason": confirmation_reason,
                "confirmed_at": confirmed_at,
                "cancelled_claim_count": int(cancelled_claims),
                "invalidated_workspace_dispatch_count": int(
                    invalidated_dispatches
                ),
                "known_active_was_not_modified": True,
            }

    def get_background_recovery_receipt(
        self,
        recovery_id: str,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT * FROM background_recovery_receipts
                WHERE recovery_id=?""",
                (str(recovery_id),),
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["affected_workspace_ids"] = split_workspace_ids(
                str(row["affected_workspace_ids"])
            )
            return result

    def background_admission(
        self,
        workspace_id: str,
        *,
        now_epoch: int | None = None,
        allow_recent_agent: str = "",
        allow_recent_through_observed_order: int = 0,
    ) -> dict[str, Any]:
        """Admit discovery only when every activity signal is quiet.

        A bounded anonymous activity guard is intentionally conservative for
        producing a new long-silence opportunity: without a reliable window
        identity the producer cannot prove that the observed window is quiet.
        Already-durable Route work uses :meth:`durable_work_admission`
        instead; recent activity alone must not strand a committed queue for
        four hours.
        """

        return self._workspace_admission(
            workspace_id,
            now_epoch=now_epoch,
            allow_recent_agent=allow_recent_agent,
            allow_recent_through_observed_order=(
                allow_recent_through_observed_order
            ),
            recent_unreliable_activity_blocks=True,
            admission_kind="background_discovery",
        )

    def durable_work_admission(
        self,
        workspace_id: str,
        *,
        now_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Admit already-durable work unless an operation may still run.

        ``recent_unreliable_activity`` proves only that an anonymous Hook was
        observed.  It is useful for deciding whether a *new* silence event may
        be produced, but it is not proof of an active operation and therefore
        cannot block work that already has a durable task and retry contract.
        Reliable active windows and every unknown-liveness state remain
        fail-closed.
        """

        return self._workspace_admission(
            workspace_id,
            now_epoch=now_epoch,
            recent_unreliable_activity_blocks=False,
            admission_kind="durable_route_work",
        )

    def _workspace_admission(
        self,
        workspace_id: str,
        *,
        now_epoch: int | None = None,
        allow_recent_agent: str = "",
        allow_recent_through_observed_order: int = 0,
        recent_unreliable_activity_blocks: bool,
        admission_kind: str,
    ) -> dict[str, Any]:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._transaction() as db:
            newly_unknown = self._mark_stale_operations_unknown(db, now_value)
            self._expire_workspace_activity_guards(db, now_value)
            active = db.execute(
                """SELECT COUNT(DISTINCT w.window_id_hash) AS count
                FROM window_activity AS w
                JOIN window_workspaces AS ww USING(window_id_hash)
                WHERE ww.workspace_id=? AND w.lifecycle_status='active'
                    AND w.operation_liveness='active'""",
                (workspace_id,),
            ).fetchone()
            unknown_windows = db.execute(
                """SELECT COUNT(DISTINCT w.window_id_hash) AS count
                FROM window_activity AS w
                JOIN window_workspaces AS ww USING(window_id_hash)
                WHERE ww.workspace_id=? AND w.lifecycle_status='active'
                    AND w.operation_liveness='unknown'""",
                (workspace_id,),
            ).fetchone()
            unknown_guards = db.execute(
                """SELECT COUNT(*) AS count
                FROM workspace_activity_guards
                WHERE workspace_id=?
                    AND guard_kind='operation_liveness_unknown'""",
                (workspace_id,),
            ).fetchone()
            recent_guards = db.execute(
                """SELECT COUNT(*) AS count
                FROM workspace_activity_guards
                WHERE workspace_id=?
                    AND guard_kind='recent_unreliable_activity'""",
                (workspace_id,),
            ).fetchone()
            if allow_recent_agent and allow_recent_through_observed_order > 0:
                recent_guards = db.execute(
                    """SELECT COUNT(*) AS count
                    FROM workspace_activity_guards
                    WHERE workspace_id=?
                        AND guard_kind='recent_unreliable_activity'
                        AND NOT (
                            agent_name=? AND last_observed_order<=?
                        )""",
                    (
                        workspace_id,
                        allow_recent_agent,
                        int(allow_recent_through_observed_order),
                    ),
                ).fetchone()
        active_count = int(active["count"] if active else 0)
        unknown_window_count = int(unknown_windows["count"] if unknown_windows else 0)
        unknown_guard_count = int(unknown_guards["count"] if unknown_guards else 0)
        recent_guard_count = int(recent_guards["count"] if recent_guards else 0)
        unknown_count = unknown_window_count + unknown_guard_count
        allowed = (
            active_count == 0
            and unknown_count == 0
            and (
                recent_guard_count == 0
                or not recent_unreliable_activity_blocks
            )
        )
        return {
            "allowed": allowed,
            "admission_kind": admission_kind,
            "workspace_id": workspace_id,
            "active_window_count": active_count,
            "operation_liveness_unknown_count": unknown_count,
            "unknown_window_count": unknown_window_count,
            "unknown_guard_count": unknown_guard_count,
            "recent_unreliable_activity_count": recent_guard_count,
            "recent_unreliable_activity_blocks": (
                recent_unreliable_activity_blocks
            ),
            "reason": (
                "window_operation_active"
                if active_count
                else "operation_liveness_unknown"
                if unknown_count
                else "recent_unreliable_activity"
                if recent_guard_count
                and recent_unreliable_activity_blocks
                else "background_admitted"
            ),
            "newly_unknown_stale_operation_count": newly_unknown,
        }

    @staticmethod
    def _mark_stale_operations_unknown(
        db: sqlite3.Connection,
        now_epoch: int,
    ) -> int:
        stale_rows = db.execute(
            """SELECT window_id_hash FROM window_activity
            WHERE lifecycle_status='active' AND operation_liveness='active'
                AND active_operation_count>0 AND last_activity_epoch<?""",
            (int(now_epoch) - WINDOW_ACTIVE_OPERATION_LEASE_SECONDS,),
        ).fetchall()
        if not stale_rows:
            return 0
        window_ids = [str(row["window_id_hash"]) for row in stale_rows]
        placeholders = ",".join("?" for _ in window_ids)
        unknown_at = now_iso()
        db.execute(
            f"""UPDATE window_activity
            SET operation_liveness='unknown',
                operation_liveness_unknown_since_at=?,
                activity_generation=activity_generation+1,
                last_operation_transition='operation_liveness_unknown',
                updated_at=?
            WHERE window_id_hash IN ({placeholders})""",
            (unknown_at, unknown_at, *window_ids),
        )
        db.execute(
            f"""UPDATE silence_claims
            SET status='cancelled', lease_expires_at=0, retry_at=0,
                last_error='operation_liveness_unknown', updated_at=?
            WHERE status IN ('claimed', 'dispatching', 'retryable')
                AND workspace_id IN (
                    SELECT workspace_id FROM window_workspaces
                    WHERE window_id_hash IN ({placeholders})
                )""",
            (unknown_at, *window_ids),
        )
        db.execute(
            f"""UPDATE workspace_silence_dispatches
            SET status='invalidated', lease_token='', lease_expires_at=0,
                success_coverage_until=0,
                last_error='operation_liveness_unknown', updated_at=?
            WHERE workspace_id IN (
                SELECT workspace_id FROM window_workspaces
                WHERE window_id_hash IN ({placeholders})
            )""",
            (unknown_at, *window_ids),
        )
        return len(window_ids)

    def get_claim(self, claim_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM silence_claims WHERE claim_id=?",
                (claim_id,),
            ).fetchone()
            return dict(row) if row is not None else None


def operation_transition(native_hook_event: str) -> str:
    key = "".join(
        character
        for character in str(native_hook_event).casefold()
        if character.isalnum()
    )
    if key in _SESSION_START_EVENTS:
        return "session_start"
    if key in _OPERATION_START_EVENTS:
        return "start"
    if key in _OPERATION_END_EVENTS:
        return "end"
    if key in _OPERATION_TERMINAL_EVENTS:
        return "terminal"
    if key in _OPERATION_CLOSE_EVENTS:
        return "close"
    return "activity"


def split_workspace_ids(value: str) -> list[str]:
    return [item for item in str(value).split("|") if item]


def recovery_receipt_result(
    row: sqlite3.Row,
    *,
    replayed: bool,
) -> dict[str, Any]:
    return {
        "status": "recovered",
        "replayed": replayed,
        "recovery_id": str(row["recovery_id"]),
        "recovery_kind": str(row["recovery_kind"]),
        "workspace_id": str(row["workspace_id"]),
        "affected_workspace_ids": split_workspace_ids(
            str(row["affected_workspace_ids"])
        ),
        "confirmed_by": str(row["confirmed_by"]),
        "confirmation_reason": str(row["confirmation_reason"]),
        "confirmed_at": str(row["confirmed_at"]),
        "cancelled_claim_count": int(row["cancelled_claim_count"]),
        "invalidated_workspace_dispatch_count": int(
            row["invalidated_dispatch_count"]
        ),
        "known_active_was_not_modified": True,
    }


def _iso_epoch(value: str) -> int:
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        return 0


def _observed_order(payload: dict[str, Any]) -> int:
    try:
        value = int(payload.get("observed_order", 0) or 0)
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else time.time_ns()


def _silence_authority_facts_digest(
    *,
    workspace_id: str,
    authority_id: str,
    generation: int,
    workspace_lease_token: str,
    claim_id: str,
    claim_lease_token: str,
    window_id_hash: str,
    activity_generation: int,
    silence_period_id_hash: str,
    repeat_index: int,
    silence_seconds: int,
    threshold_seconds: int,
    repeat_interval_seconds: int,
) -> str:
    return stable_id(
        "producer_authority_facts",
        "\x1f".join(
            [
                workspace_id,
                authority_id,
                str(generation),
                workspace_lease_token,
                claim_id,
                claim_lease_token,
                window_id_hash,
                str(activity_generation),
                silence_period_id_hash,
                str(repeat_index),
                str(silence_seconds),
                str(threshold_seconds),
                str(repeat_interval_seconds),
            ]
        ),
    )


__all__ = [
    "WINDOW_ACTIVITY_DB",
    "WINDOW_ACTIVITY_SCHEMA_VERSION",
    "WINDOW_SILENCE_MAX_AGE_SECONDS",
    "WINDOW_INACTIVE_RETENTION_SECONDS",
    "WINDOW_ACTIVE_OPERATION_LEASE_SECONDS",
    "WINDOW_SILENCE_MAX_CLAIMS",
    "WINDOW_SILENCE_MIN_SCAN",
    "WINDOW_SILENCE_MAX_SCAN",
    "WINDOW_SILENCE_SCAN_CURSOR_KEY",
    "WindowActivityTracker",
    "operation_transition",
]
