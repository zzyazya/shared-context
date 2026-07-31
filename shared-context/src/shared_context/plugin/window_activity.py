from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import threading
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
WINDOW_ACTIVITY_SCHEMA_VERSION = "window_activity.v11"
WINDOW_SILENCE_MAX_AGE_SECONDS = 24 * 60 * 60
WINDOW_INACTIVE_RETENTION_SECONDS = WINDOW_SILENCE_MAX_AGE_SECONDS
WINDOW_ACTIVE_OPERATION_LEASE_SECONDS = 2 * 60 * 60
UNRELIABLE_ACTIVITY_SUPPRESSION_SECONDS = 4 * 60 * 60
WINDOW_SILENCE_MAX_CLAIMS = 1000
WINDOW_SILENCE_MIN_SCAN = 1000
WINDOW_SILENCE_MAX_SCAN = 10000
WINDOW_SILENCE_SCAN_CURSOR_KEY = "silence_scan_cursor"
HOOK_ACTIVITY_RECEIPT_RETENTION_SECONDS = 8 * 24 * 60 * 60
MAX_HOOK_ACTIVITY_RECEIPT_PRUNE_ROWS = 10_000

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
        self._transaction_state = threading.local()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return open_runtime_sqlite(self.db_path, foreign_keys=True)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        active = getattr(self._transaction_state, "connection", None)
        if isinstance(active, sqlite3.Connection):
            yield active
            return
        with runtime_sqlite_transaction(self.db_path, foreign_keys=True) as db:
            self._transaction_state.connection = db
            try:
                yield db
            finally:
                self._transaction_state.connection = None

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
                    inbox_ref_id TEXT NOT NULL DEFAULT '',
                    inbox_high_watermark INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(window_id_hash, workspace_id)
                )""",
                """CREATE INDEX IF NOT EXISTS window_workspaces_workspace
                    ON window_workspaces(workspace_id, window_id_hash)""",
                """CREATE TABLE IF NOT EXISTS silence_claims (
                    claim_id TEXT PRIMARY KEY,
                    authority_id TEXT NOT NULL,
                    authority_generation INTEGER NOT NULL,
                    facts_digest TEXT NOT NULL,
                    window_episode_id TEXT NOT NULL,
                    inbox_ref_id TEXT NOT NULL,
                    inbox_high_watermark INTEGER NOT NULL,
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
                """CREATE TABLE IF NOT EXISTS hook_activity_receipts (
                    observation_id TEXT PRIMARY KEY,
                    payload_digest TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    created_at_epoch INTEGER NOT NULL
                )""",
                """CREATE INDEX IF NOT EXISTS hook_activity_receipts_created
                    ON hook_activity_receipts(created_at_epoch, observation_id)""",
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
                    cancelled_claim_count INTEGER NOT NULL
                )""",
                """CREATE INDEX IF NOT EXISTS background_recovery_workspace
                    ON background_recovery_receipts(workspace_id, confirmed_at)""",
            ),
            meta_table="runtime_meta",
            schema_version=WINDOW_ACTIVITY_SCHEMA_VERSION,
            reset_required_error="window_activity_schema_reset_required",
            foreign_keys=True,
        )

    @staticmethod
    def _hook_observation_authority(
        observation_id: str,
        payload_digest: str,
    ) -> tuple[str, str]:
        normalized_id = str(observation_id).strip()
        normalized_digest = str(payload_digest).strip()
        if not normalized_id:
            raise ValueError("hook_activity_observation_id_required")
        if (
            len(normalized_digest) != 71
            or not normalized_digest.lower().startswith("sha256:")
            or any(
            character not in "0123456789abcdef"
                for character in normalized_digest.lower()[7:]
            )
        ):
            raise ValueError("hook_activity_payload_digest_invalid")
        return normalized_id, normalized_digest.lower()

    @staticmethod
    def _replay_hook_observation_locked(
        db: sqlite3.Connection,
        observation_id: str,
        payload_digest: str,
    ) -> dict[str, Any] | None:
        row = db.execute(
            """SELECT payload_digest, result_json
               FROM hook_activity_receipts WHERE observation_id=?""",
            (observation_id,),
        ).fetchone()
        if row is None:
            return None
        if str(row["payload_digest"]) != payload_digest:
            raise ValueError("hook_activity_observation_payload_conflict")
        result = json.loads(str(row["result_json"]))
        if not isinstance(result, dict):
            raise RuntimeError("hook_activity_receipt_result_invalid")
        return {**result, "observation_replayed": True}

    @staticmethod
    def _insert_hook_observation_locked(
        db: sqlite3.Connection,
        observation_id: str,
        payload_digest: str,
        result: dict[str, Any],
    ) -> None:
        db.execute(
            """INSERT INTO hook_activity_receipts(
                observation_id, payload_digest, result_json, created_at,
                created_at_epoch
            ) VALUES(?, ?, ?, ?, ?)""",
            (
                observation_id,
                payload_digest,
                json.dumps(
                    result,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                now_iso(),
                int(time.time()),
            ),
        )

    def prune_hook_activity_receipts(
        self,
        *,
        limit: int = 256,
        retention_seconds: int = HOOK_ACTIVITY_RECEIPT_RETENTION_SECONDS,
        now_epoch: int | None = None,
        protected_observation_ids: tuple[str, ...] = (),
    ) -> dict[str, int]:
        """Bound replay receipts after the ingress delivery/restart horizon."""

        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_HOOK_ACTIVITY_RECEIPT_PRUNE_ROWS
        ):
            raise ValueError("hook_activity_receipt_prune_limit_invalid")
        if (
            isinstance(retention_seconds, bool)
            or not isinstance(retention_seconds, int)
            or retention_seconds < 24 * 60 * 60
        ):
            raise ValueError("hook_activity_receipt_retention_invalid")
        protected = tuple(
            dict.fromkeys(
                value
                for value in (
                    str(item).strip() for item in protected_observation_ids
                )
                if value
            )
        )
        cutoff = (
            int(time.time()) if now_epoch is None else int(now_epoch)
        ) - retention_seconds
        protected_sql = ""
        parameters: list[Any] = [cutoff]
        if protected:
            placeholders = ",".join("?" for _ in protected)
            protected_sql = f" AND observation_id NOT IN ({placeholders})"
            parameters.extend(protected)
        parameters.append(limit)
        with self._transaction() as db:
            rows = db.execute(
                f"""SELECT observation_id FROM hook_activity_receipts
                    WHERE created_at_epoch<=?{protected_sql}
                    ORDER BY created_at_epoch, observation_id LIMIT ?""",
                tuple(parameters),
            ).fetchall()
            if rows:
                db.executemany(
                    """DELETE FROM hook_activity_receipts
                       WHERE observation_id=?""",
                    ((str(row["observation_id"]),) for row in rows),
                )
        return {"hook_activity_receipts_deleted": len(rows)}

    def record_hook_noop(
        self,
        *,
        observation_id: str,
        payload_digest: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        """Linearize a definitive no-op even without identity/workspace facts."""

        observation_id, payload_digest = self._hook_observation_authority(
            observation_id,
            payload_digest,
        )
        safe_result = dict(result)
        with self._transaction() as db:
            replay = self._replay_hook_observation_locked(
                db,
                observation_id,
                payload_digest,
            )
            if replay is not None:
                return replay
            self._insert_hook_observation_locked(
                db,
                observation_id,
                payload_digest,
                safe_result,
            )
        return {**safe_result, "observation_replayed": False}

    def record_hook_observation(
        self,
        workspace: Any,
        payload: dict[str, Any],
        *,
        observation_id: str,
        payload_digest: str,
    ) -> dict[str, Any]:
        """Commit activity and its replay receipt in one SQLite transaction."""

        observation_id, payload_digest = self._hook_observation_authority(
            observation_id,
            payload_digest,
        )
        with self._transaction() as db:
            replay = self._replay_hook_observation_locked(
                db,
                observation_id,
                payload_digest,
            )
            if replay is not None:
                return replay
            result = self.record(workspace, payload)
            self._insert_hook_observation_locked(
                db,
                observation_id,
                payload_digest,
                result,
            )
        return {**result, "observation_replayed": False}

    def record(self, workspace: Any, payload: dict[str, Any]) -> dict[str, Any]:
        window_id = str(payload.get("window_id_hash", "")).strip()
        reliable = bool(window_id) and (
            payload.get("window_identity_reliable") is True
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
        payload_session_reliable = (
            payload.get("session_identity_reliable") is True
        )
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
                SET status='cancelled', authority_id='', facts_digest='',
                    lease_expires_at=0, retry_at=0,
                    last_error='window_activity_observed', updated_at=?
                WHERE status IN ('claimed', 'dispatching', 'retryable')
                    AND window_id_hash IN ({affected_placeholders})""",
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

    def record_inbox_checkpoint(
        self,
        workspace_id: str,
        window_id_hash: str,
        inbox_ref_id: str,
        inbox_high_watermark: int,
    ) -> dict[str, Any]:
        """Bind a monotonic local inbox cursor without creating activity."""

        workspace_key = str(workspace_id).strip()
        window_key = str(window_id_hash).strip()
        inbox_key = str(inbox_ref_id).strip()
        try:
            high_watermark = int(inbox_high_watermark)
        except (TypeError, ValueError):
            high_watermark = 0
        if (
            not workspace_key
            or not window_key
            or not inbox_key
            or high_watermark <= 0
        ):
            return {
                "status": "invalid_checkpoint",
                "updated": False,
                "workspace_id": workspace_key,
                "window_id_hash": window_key,
                "inbox_ref_id": inbox_key,
                "inbox_high_watermark": max(0, high_watermark),
                "activity_generation_changed": False,
            }
        with self._transaction() as db:
            current = db.execute(
                """SELECT ww.inbox_ref_id, ww.inbox_high_watermark,
                    w.identity_reliable, w.activity_generation
                FROM window_workspaces AS ww
                JOIN window_activity AS w USING(window_id_hash)
                WHERE ww.workspace_id=? AND ww.window_id_hash=?""",
                (workspace_key, window_key),
            ).fetchone()
            if current is None or not bool(current["identity_reliable"]):
                return {
                    "status": "reliable_window_workspace_link_required",
                    "updated": False,
                    "workspace_id": workspace_key,
                    "window_id_hash": window_key,
                    "inbox_ref_id": inbox_key,
                    "inbox_high_watermark": high_watermark,
                    "activity_generation_changed": False,
                }
            current_ref = str(current["inbox_ref_id"])
            current_high = int(current["inbox_high_watermark"])
            if current_ref and current_ref != inbox_key:
                return {
                    "status": "inbox_checkpoint_identity_conflict",
                    "updated": False,
                    "workspace_id": workspace_key,
                    "window_id_hash": window_key,
                    "inbox_ref_id": current_ref,
                    "inbox_high_watermark": current_high,
                    "activity_generation": int(
                        current["activity_generation"]
                    ),
                    "activity_generation_changed": False,
                }
            if high_watermark <= current_high:
                return {
                    "status": "unchanged",
                    "updated": False,
                    "workspace_id": workspace_key,
                    "window_id_hash": window_key,
                    "inbox_ref_id": current_ref or inbox_key,
                    "inbox_high_watermark": current_high,
                    "activity_generation": int(
                        current["activity_generation"]
                    ),
                    "activity_generation_changed": False,
                }
            updated = db.execute(
                """UPDATE window_workspaces
                SET inbox_ref_id=?, inbox_high_watermark=?
                WHERE workspace_id=? AND window_id_hash=?
                    AND inbox_high_watermark<?""",
                (
                    inbox_key,
                    high_watermark,
                    workspace_key,
                    window_key,
                    high_watermark,
                ),
            )
            if updated.rowcount != 1:
                raise RuntimeError("inbox_checkpoint_compare_and_swap_lost")
            return {
                "status": "updated",
                "updated": True,
                "workspace_id": workspace_key,
                "window_id_hash": window_key,
                "inbox_ref_id": inbox_key,
                "inbox_high_watermark": high_watermark,
                "activity_generation": int(current["activity_generation"]),
                "activity_generation_changed": False,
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
            SET status='cancelled', authority_id='', facts_digest='',
                lease_expires_at=0, retry_at=0,
                last_error='stale_window_observation', updated_at=?
            WHERE window_id_hash=?
                AND status IN ('claimed', 'dispatching', 'retryable')""",
            (now_iso(), window_id),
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
                SET status='cancelled', authority_id='', facts_digest='',
                    lease_expires_at=0, retry_at=0,
                    last_error=?, updated_at=?
                WHERE workspace_id=?
                    AND status IN ('claimed', 'dispatching', 'retryable')""",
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
        """Retain a terminal tombstone without guessing active work ended.

        Conversation slices may remain retryable beyond the 24-hour silence
        horizon.  Keeping the minimal window/workspace row lets their exact
        origin admission prove a terminal idle state instead of becoming an
        unresolvable ``origin_window_not_found`` loop.
        """

        cutoff = int(now_epoch) - WINDOW_INACTIVE_RETENTION_SECONDS
        db.execute(
            """UPDATE silence_claims
            SET status='cancelled', authority_id='', facts_digest='',
                lease_expires_at=0, retry_at=0,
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
        cursor = db.execute(
            """UPDATE window_activity
            SET lifecycle_status='archived'
            WHERE last_activity_epoch<?
                AND active_operation_count=0
                AND lifecycle_status<>'archived'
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
                inbox_ref_id = str(window["inbox_ref_id"])
                inbox_high_watermark = int(
                    window["inbox_high_watermark"]
                )
                window_episode_id = stable_id(
                    "window_episode",
                    "\x1f".join(
                        [
                            workspace_id,
                            window_id,
                            str(window["activity_generation"]),
                            period_id,
                            str(repeat_index),
                            inbox_ref_id,
                            str(inbox_high_watermark),
                        ]
                    ),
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
                        claim_id, authority_id, authority_generation,
                        facts_digest, window_episode_id, inbox_ref_id,
                        inbox_high_watermark, lease_token, lease_owner,
                        window_id_hash,
                        workspace_id, silence_period_id_hash,
                        activity_generation, repeat_index, silence_seconds,
                        threshold_seconds, repeat_interval_seconds, status,
                        attempt_count, lease_expires_at, retry_at,
                        last_error, created_at, updated_at
                    ) VALUES(?, '', ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?,
                        'claimed', ?, ?, 0, '', ?, ?)
                    ON CONFLICT(window_id_hash, workspace_id,
                        silence_period_id_hash) DO UPDATE SET
                        authority_id='',
                        authority_generation=excluded.authority_generation,
                        facts_digest='',
                        window_episode_id=excluded.window_episode_id,
                        inbox_ref_id=excluded.inbox_ref_id,
                        inbox_high_watermark=excluded.inbox_high_watermark,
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
                        attempt_count,
                        window_episode_id,
                        inbox_ref_id,
                        inbox_high_watermark,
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
                        "window_episode_id": window_episode_id,
                        "inbox_ref_id": inbox_ref_id,
                        "inbox_high_watermark": inbox_high_watermark,
                        "conversation_slice_available": bool(
                            inbox_ref_id and inbox_high_watermark > 0
                        ),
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
                ww.last_silence_period_id_hash, ww.last_silence_emitted_at,
                ww.inbox_ref_id, ww.inbox_high_watermark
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

    def begin_silence_dispatch(
        self,
        claim_id: str,
        claim_lease_token: str,
        *,
        lease_owner: str,
        now_epoch: int,
        lease_seconds: int = 1800,
    ) -> dict[str, Any]:
        """Turn one claimed window period into its producer authority."""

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
            if not self._silence_claim_is_current(
                claim,
                expected_status="claimed",
            ):
                if claim is not None:
                    db.execute(
                        """UPDATE silence_claims
                        SET status='cancelled', authority_id='',
                            facts_digest='', lease_expires_at=0, retry_at=0,
                            last_error=
                                'activity_or_liveness_changed_before_dispatch',
                            updated_at=?
                        WHERE claim_id=? AND lease_token=?""",
                        (now_iso(), claim_id, claim_lease_token),
                    )
                return {"status": "cancelled", "claim_id": claim_id}
            if int(claim["lease_expires_at"]) < now_value:
                return {
                    "status": "claim_lease_expired",
                    "claim_id": claim_id,
                }
            if str(claim["lease_owner"]) != str(lease_owner):
                return {
                    "status": "claim_owner_mismatch",
                    "claim_id": claim_id,
                }

            workspace_id = str(claim["workspace_id"])
            authority_id = make_id("producer_authority")
            generation = int(claim["authority_generation"])
            facts_digest = _silence_authority_facts_digest(
                workspace_id=workspace_id,
                authority_id=authority_id,
                generation=generation,
                authority_lease_token=claim_lease_token,
                claim_id=claim_id,
                window_id_hash=str(claim["window_id_hash"]),
                window_episode_id=str(claim["window_episode_id"]),
                inbox_ref_id=str(claim["inbox_ref_id"]),
                inbox_high_watermark=int(
                    claim["inbox_high_watermark"]
                ),
                activity_generation=int(claim["activity_generation"]),
                silence_period_id_hash=str(
                    claim["silence_period_id_hash"]
                ),
                repeat_index=int(claim["repeat_index"]),
                silence_seconds=int(claim["silence_seconds"]),
                threshold_seconds=int(claim["threshold_seconds"]),
                repeat_interval_seconds=int(
                    claim["repeat_interval_seconds"]
                ),
            )
            lease_expires_at = now_value + lease_duration
            updated = db.execute(
                """UPDATE silence_claims
                SET status='dispatching', authority_id=?, facts_digest=?,
                    lease_expires_at=?, updated_at=?
                WHERE claim_id=? AND lease_token=? AND status='claimed'
                    AND authority_generation=?""",
                (
                    authority_id,
                    facts_digest,
                    lease_expires_at,
                    now_iso(),
                    claim_id,
                    claim_lease_token,
                    generation,
                ),
            )
            if updated.rowcount != 1:
                return {
                    "status": "claim_lease_lost",
                    "claim_id": claim_id,
                }
            authority = ProducerExecutionAuthority(
                event_name="agent_window_long_silence_observed",
                authority_owner="sidecar_window_activity_tracker",
                authority_kind="durable_producer_lease",
                workspace_id=workspace_id,
                authority_id=authority_id,
                generation=generation,
                lease_token=claim_lease_token,
                facts={
                    "claim_id": claim_id,
                    "claim_lease_token_hash": stable_id(
                        "claim_lease_token",
                        claim_lease_token,
                    ),
                    "window_id_hash": str(claim["window_id_hash"]),
                    "window_episode_id": str(
                        claim["window_episode_id"]
                    ),
                    "inbox_ref_id": str(claim["inbox_ref_id"]),
                    "inbox_high_watermark": int(
                        claim["inbox_high_watermark"]
                    ),
                    "conversation_slice_available": bool(
                        str(claim["inbox_ref_id"])
                        and int(claim["inbox_high_watermark"]) > 0
                    ),
                    "activity_generation": int(
                        claim["activity_generation"]
                    ),
                    "silence_period_id_hash": str(
                        claim["silence_period_id_hash"]
                    ),
                    "repeat_index": int(claim["repeat_index"]),
                    "silence_seconds": int(claim["silence_seconds"]),
                    "threshold_seconds": int(
                        claim["threshold_seconds"]
                    ),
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
            row = self._silence_authority_row(db, authority)
            if not self._silence_authority_is_current(
                row,
                authority,
                now_epoch=now_value,
            ):
                raise LeaseLostError("producer_execution_authority_lost")
            payload = dict(getattr(event, "payload", {}) or {})
            expected_payload = {
                "workspace_id": authority.workspace_id,
                "window_id_hash": str(authority.facts["window_id_hash"]),
                "window_identity_reliable": True,
                "window_episode_id": str(
                    authority.facts["window_episode_id"]
                ),
                "inbox_ref_id": str(authority.facts["inbox_ref_id"]),
                "inbox_high_watermark": int(
                    authority.facts["inbox_high_watermark"]
                ),
                "conversation_slice_available": bool(
                    authority.facts["conversation_slice_available"]
                ),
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
            if any(
                payload.get(key) != value
                for key, value in expected_payload.items()
            ):
                raise LeaseLostError(
                    "producer_execution_authority_payload_mismatch"
                )
            if (
                str(getattr(workspace, "workspace_id", ""))
                != authority.workspace_id
            ):
                raise LeaseLostError(
                    "producer_execution_authority_workspace_mismatch"
                )

    def renew_silence_dispatch(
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
            row = self._silence_authority_row(db, authority)
            if not self._silence_authority_is_current(
                row,
                authority,
                now_epoch=now_value,
            ):
                return False
            lease_expires_at = now_value + max(60, int(lease_seconds))
            updated = db.execute(
                """UPDATE silence_claims
                SET lease_expires_at=?, updated_at=?
                WHERE claim_id=? AND authority_id=?
                    AND authority_generation=? AND lease_token=?
                    AND status='dispatching'""",
                (
                    lease_expires_at,
                    now_iso(),
                    str(authority.facts["claim_id"]),
                    authority.authority_id,
                    int(authority.generation),
                    authority.lease_token,
                ),
            )
            return updated.rowcount == 1

    def finish_silence_dispatch(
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
            row = self._silence_authority_row(db, authority)
            if not self._silence_authority_is_current(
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
                self._complete_silence_claim_row(
                    db,
                    row,
                    now_text=completed_at,
                )
                return {
                    "status": "completed",
                    "authority_id": authority.authority_id,
                    "claim_id": str(row["claim_id"]),
                    "completed_claim_ids": [str(row["claim_id"])],
                    "cancelled_claim_ids": [],
                }

            retry_delay = min(
                3600,
                30
                * (
                    2
                    ** min(
                        max(0, int(row["attempt_count"]) - 1),
                        7,
                    )
                ),
            )
            retry_at = now_value + retry_delay
            updated = db.execute(
                """UPDATE silence_claims
                SET status='retryable', authority_id='', facts_digest='',
                    lease_expires_at=0, retry_at=?, last_error=?, updated_at=?
                WHERE claim_id=? AND authority_id=?
                    AND authority_generation=? AND lease_token=?
                    AND status='dispatching'""",
                (
                    retry_at,
                    str(error)[:500],
                    now_iso(),
                    str(row["claim_id"]),
                    authority.authority_id,
                    int(authority.generation),
                    authority.lease_token,
                ),
            )
            if updated.rowcount != 1:
                return {
                    "status": "cancelled_or_lease_lost",
                    "authority_id": authority.authority_id,
                }
            return {
                "status": "retryable",
                "authority_id": authority.authority_id,
                "claim_id": str(row["claim_id"]),
                "retry_at": retry_at,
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
                ) AS current_unknown_guard_count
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
    def _silence_authority_row(
        db: sqlite3.Connection,
        authority: ProducerExecutionAuthority,
    ) -> sqlite3.Row | None:
        claim_id = str(authority.facts.get("claim_id", ""))
        if not claim_id:
            return None
        return db.execute(
            """SELECT c.*, w.session_id_hash, w.agent_name,
                w.lifecycle_status AS current_lifecycle_status,
                w.operation_liveness AS current_operation_liveness,
                w.active_operation_count AS current_active_count,
                w.activity_generation AS current_activity_generation,
                (SELECT COUNT(*)
                    FROM workspace_activity_guards AS guard
                    WHERE guard.workspace_id=c.workspace_id
                ) AS current_unknown_guard_count
            FROM silence_claims AS c
            JOIN window_activity AS w USING(window_id_hash)
            WHERE c.claim_id=? AND c.workspace_id=?
                AND c.authority_id=? AND c.authority_generation=?
                AND c.lease_token=?""",
            (
                claim_id,
                authority.workspace_id,
                authority.authority_id,
                int(authority.generation),
                authority.lease_token,
            ),
        ).fetchone()

    @staticmethod
    def _silence_authority_is_current(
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
            authority_lease_token=authority.lease_token,
            claim_id=str(row["claim_id"]),
            window_id_hash=str(row["window_id_hash"]),
            window_episode_id=str(row["window_episode_id"]),
            inbox_ref_id=str(row["inbox_ref_id"]),
            inbox_high_watermark=int(row["inbox_high_watermark"]),
            activity_generation=int(row["activity_generation"]),
            silence_period_id_hash=str(
                row["silence_period_id_hash"]
            ),
            repeat_index=int(row["repeat_index"]),
            silence_seconds=int(row["silence_seconds"]),
            threshold_seconds=int(row["threshold_seconds"]),
            repeat_interval_seconds=int(
                row["repeat_interval_seconds"]
            ),
        )
        return bool(
            authority.event_name
            == "agent_window_long_silence_observed"
            and authority.authority_owner
            == "sidecar_window_activity_tracker"
            and authority.authority_kind == "durable_producer_lease"
            and str(row["workspace_id"]) == authority.workspace_id
            and str(row["authority_id"]) == authority.authority_id
            and int(row["authority_generation"])
            == int(authority.generation)
            and str(row["status"]) == "dispatching"
            and int(row["lease_expires_at"]) >= int(now_epoch)
            and str(row["facts_digest"]) == expected_digest
            and str(facts.get("facts_digest", "")) == expected_digest
            and str(facts.get("claim_id", ""))
            == str(row["claim_id"])
            and str(facts.get("claim_lease_token_hash", ""))
            == stable_id("claim_lease_token", authority.lease_token)
            and str(facts.get("window_id_hash", ""))
            == str(row["window_id_hash"])
            and str(facts.get("window_episode_id", ""))
            == str(row["window_episode_id"])
            and str(facts.get("inbox_ref_id", ""))
            == str(row["inbox_ref_id"])
            and int(facts.get("inbox_high_watermark", -1))
            == int(row["inbox_high_watermark"])
            and bool(facts.get("conversation_slice_available", False))
            == bool(
                str(row["inbox_ref_id"])
                and int(row["inbox_high_watermark"]) > 0
            )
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
            and str(row["current_lifecycle_status"]) == "active"
            and str(row["current_operation_liveness"]) == "idle"
            and int(row["current_active_count"]) == 0
            and int(row["current_activity_generation"])
            == int(row["activity_generation"])
            and int(row["current_unknown_guard_count"]) == 0
        )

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

            if targets_window:
                cancelled_claims = db.execute(
                    """UPDATE silence_claims
                    SET status='cancelled', authority_id='', facts_digest='',
                        lease_expires_at=0, retry_at=0,
                        last_error='explicit_background_recovery',
                        updated_at=?
                    WHERE window_id_hash=?
                        AND status IN (
                            'claimed', 'dispatching', 'retryable'
                        )""",
                    (confirmed_at, window_key),
                ).rowcount
            else:
                cancelled_claims = db.execute(
                    """UPDATE silence_claims
                    SET status='cancelled', authority_id='', facts_digest='',
                        lease_expires_at=0, retry_at=0,
                        last_error='explicit_background_recovery',
                        updated_at=?
                    WHERE workspace_id=?
                        AND status IN (
                            'claimed', 'dispatching', 'retryable'
                        )""",
                    (confirmed_at, workspace_key),
                ).rowcount
            db.execute(
                """INSERT INTO background_recovery_receipts(
                    recovery_id, workspace_id, recovery_kind, target_kind,
                    target_key, expected_generation, confirmed_by,
                    confirmation_reason, confirmed_at,
                    affected_workspace_ids, cancelled_claim_count
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
        origin_window_id_hash: str = "",
    ) -> dict[str, Any]:
        """Admit already-durable work unless an operation may still run.

        ``recent_unreliable_activity`` proves only that an anonymous Hook was
        observed.  It is useful for deciding whether a *new* silence event may
        be produced, but it is not proof of an active operation and therefore
        cannot block work that already has a durable task and retry contract.
        When an exact reliable origin is supplied, sibling windows do not
        participate in its admission.  Omitting the origin deliberately keeps
        the conservative workspace-wide contract for Routes that have not
        adopted window episodes.
        """

        origin_window = str(origin_window_id_hash).strip()
        if origin_window:
            return self._origin_window_admission(
                workspace_id,
                origin_window,
                now_epoch=now_epoch,
            )

        return self._workspace_admission(
            workspace_id,
            now_epoch=now_epoch,
            recent_unreliable_activity_blocks=False,
            admission_kind="durable_route_work",
        )

    def durable_detached_work_admission(
        self,
        workspace_id: str,
        *,
        now_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Admit immutable detached work using only anonymous guards.

        Route 2/3 use this as their outer workspace gate, then exclude the
        exact reliable origins returned by :meth:`blocked_origin_window_ids`.
        A reliable sibling window therefore cannot freeze unrelated episodes,
        while an anonymous operation remains workspace-wide fail-closed.
        """

        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._transaction() as db:
            newly_unknown = self._mark_stale_operations_unknown(
                db,
                now_value,
            )
            self._expire_workspace_activity_guards(db, now_value)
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
        unknown_guard_count = int(
            unknown_guards["count"] if unknown_guards else 0
        )
        recent_guard_count = int(
            recent_guards["count"] if recent_guards else 0
        )
        return {
            "allowed": unknown_guard_count == 0,
            "admission_kind": "durable_detached_route_work",
            "workspace_id": workspace_id,
            "origin_window_id_hash": "",
            "active_window_count": 0,
            "operation_liveness_unknown_count": unknown_guard_count,
            "unknown_window_count": 0,
            "unknown_guard_count": unknown_guard_count,
            "recent_unreliable_activity_count": recent_guard_count,
            "recent_unreliable_activity_blocks": False,
            "reason": (
                "anonymous_operation_liveness_unknown"
                if unknown_guard_count
                else "background_admitted"
            ),
            "newly_unknown_stale_operation_count": newly_unknown,
        }

    def blocked_origin_window_ids(
        self,
        workspace_id: str,
        *,
        now_epoch: int | None = None,
    ) -> list[str]:
        """Return reliable active/unknown origins without mutating state."""

        del now_epoch
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT DISTINCT w.window_id_hash
                FROM window_activity AS w
                JOIN window_workspaces AS ww USING(window_id_hash)
                WHERE ww.workspace_id=? AND w.identity_reliable=1
                    AND w.lifecycle_status='active'
                    AND w.operation_liveness IN ('active', 'unknown')
                ORDER BY w.window_id_hash""",
                (workspace_id,),
            ).fetchall()
        return [str(row["window_id_hash"]) for row in rows]

    def _origin_window_admission(
        self,
        workspace_id: str,
        origin_window_id_hash: str,
        *,
        now_epoch: int | None,
    ) -> dict[str, Any]:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._transaction() as db:
            newly_unknown = self._mark_stale_operations_unknown(
                db,
                now_value,
            )
            self._expire_workspace_activity_guards(db, now_value)
            window = db.execute(
                """SELECT w.* FROM window_activity AS w
                JOIN window_workspaces AS ww USING(window_id_hash)
                WHERE ww.workspace_id=? AND w.window_id_hash=?
                    AND w.identity_reliable=1""",
                (workspace_id, origin_window_id_hash),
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
        unknown_guard_count = int(
            unknown_guards["count"] if unknown_guards else 0
        )
        recent_guard_count = int(
            recent_guards["count"] if recent_guards else 0
        )
        window_active = bool(
            window is not None
            and str(window["lifecycle_status"]) == "active"
            and str(window["operation_liveness"]) == "active"
        )
        window_unknown = bool(
            window is not None
            and str(window["lifecycle_status"]) == "active"
            and str(window["operation_liveness"]) == "unknown"
        )
        origin_missing = window is None
        allowed = bool(
            not origin_missing
            and not window_active
            and not window_unknown
            and unknown_guard_count == 0
        )
        return {
            "allowed": allowed,
            "admission_kind": "durable_window_episode_work",
            "workspace_id": workspace_id,
            "origin_window_id_hash": origin_window_id_hash,
            "active_window_count": int(window_active),
            "operation_liveness_unknown_count": (
                int(window_unknown) + unknown_guard_count
            ),
            "unknown_window_count": int(window_unknown),
            "unknown_guard_count": unknown_guard_count,
            "recent_unreliable_activity_count": recent_guard_count,
            "recent_unreliable_activity_blocks": False,
            "reason": (
                "origin_window_not_found"
                if origin_missing
                else "window_operation_active"
                if window_active
                else "operation_liveness_unknown"
                if window_unknown
                else "anonymous_operation_liveness_unknown"
                if unknown_guard_count
                else "background_admitted"
            ),
            "newly_unknown_stale_operation_count": newly_unknown,
        }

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
            SET status='cancelled', authority_id='', facts_digest='',
                lease_expires_at=0, retry_at=0,
                last_error='operation_liveness_unknown', updated_at=?
            WHERE status IN ('claimed', 'dispatching', 'retryable')
                AND window_id_hash IN ({placeholders})""",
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
    authority_lease_token: str,
    claim_id: str,
    window_id_hash: str,
    window_episode_id: str,
    inbox_ref_id: str,
    inbox_high_watermark: int,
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
                authority_lease_token,
                claim_id,
                window_id_hash,
                window_episode_id,
                inbox_ref_id,
                str(inbox_high_watermark),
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
    "HOOK_ACTIVITY_RECEIPT_RETENTION_SECONDS",
    "MAX_HOOK_ACTIVITY_RECEIPT_PRUNE_ROWS",
    "WindowActivityTracker",
    "operation_transition",
]
