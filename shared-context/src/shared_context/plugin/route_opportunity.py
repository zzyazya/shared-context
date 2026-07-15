from __future__ import annotations

from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterator

from ..contracts.utils import make_id, now_iso
from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)


ROUTE_OPPORTUNITY_SCHEMA_VERSION = "route_opportunity.v1"


class DurableRouteOpportunityGate:
    """Cross-process lease and dirty-generation gate for Route opportunities."""

    def __init__(self, root: Path) -> None:
        self.db_path = Path(root) / "runtime" / "route_opportunities.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return open_runtime_sqlite(self.db_path)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with runtime_sqlite_transaction(self.db_path) as db:
            yield db

    def _initialize(self) -> None:
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=(
                """CREATE TABLE IF NOT EXISTS gate_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS route_opportunities (
                    route_scope TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    refresh_action TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    claimed_generation INTEGER NOT NULL,
                    dirty_generation INTEGER NOT NULL,
                    dirty_forced INTEGER NOT NULL,
                    dirty_source_event TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    lease_owner TEXT NOT NULL,
                    lease_expires_at INTEGER NOT NULL,
                    last_completed_epoch INTEGER NOT NULL,
                    last_completed_at TEXT NOT NULL,
                    last_source_event TEXT NOT NULL,
                    last_error TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(route_scope, workspace_id, refresh_action)
                )""",
            ),
            meta_table="gate_meta",
            schema_version=ROUTE_OPPORTUNITY_SCHEMA_VERSION,
            reset_required_error="route_opportunity_schema_reset_required",
        )

    def claim(
        self,
        *,
        route_scope: str,
        workspace_id: str,
        refresh_action: str,
        source_event: str,
        forced: bool,
        coalesce_seconds: int,
        lease_seconds: int,
        now_epoch: int | None = None,
    ) -> dict[str, Any]:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        owner = f"pid:{os.getpid()}"
        with self._transaction() as db:
            row = db.execute(
                """
                SELECT * FROM route_opportunities
                WHERE route_scope=? AND workspace_id=? AND refresh_action=?
                """,
                (route_scope, workspace_id, refresh_action),
            ).fetchone()
            generation = int(row["generation"] if row else 0) + 1
            running_active = bool(
                row is not None
                and str(row["status"]) == "running"
                and int(row["lease_expires_at"]) > now_value
            )
            pending_recovery = row is not None and str(row["status"]) == "pending"
            expired_recovery = bool(
                row is not None
                and str(row["status"]) == "running"
                and int(row["lease_expires_at"]) <= now_value
            )
            if running_active:
                dirty_source_event, dirty_forced = _higher_priority_opportunity(
                    str(row["dirty_source_event"]),
                    bool(row["dirty_forced"]),
                    source_event,
                    bool(forced),
                )
                db.execute(
                    """
                    UPDATE route_opportunities
                    SET generation=?, dirty_generation=?, dirty_forced=?,
                        dirty_source_event=?, updated_at=?
                    WHERE route_scope=? AND workspace_id=? AND refresh_action=?
                    """,
                    (
                        generation,
                        generation,
                        int(dirty_forced),
                        dirty_source_event,
                        now_iso(),
                        route_scope,
                        workspace_id,
                        refresh_action,
                    ),
                )
                return {
                    "status": "coalesced_running",
                    "generation": generation,
                    "running_generation": int(row["claimed_generation"]),
                    "forced_preserved": dirty_forced,
                    "effective_source_event": dirty_source_event,
                }
            durable_recovery = pending_recovery or expired_recovery
            effective_source_event = source_event
            effective_forced = bool(forced)
            if durable_recovery:
                persisted_source_event = (
                    str(row["dirty_source_event"])
                    if pending_recovery
                    else str(row["last_source_event"])
                )
                persisted_forced = (
                    bool(row["dirty_forced"])
                    if pending_recovery
                    else _source_is_intrinsically_forced(persisted_source_event)
                )
                if expired_recovery and str(row["dirty_source_event"]):
                    persisted_source_event, persisted_forced = (
                        _higher_priority_opportunity(
                            persisted_source_event,
                            persisted_forced,
                            str(row["dirty_source_event"]),
                            bool(row["dirty_forced"]),
                        )
                    )
                effective_source_event, effective_forced = _higher_priority_opportunity(
                    persisted_source_event,
                    persisted_forced,
                    source_event,
                    bool(forced),
                )
            last_completed_epoch = int(row["last_completed_epoch"] if row else 0)
            if (
                not durable_recovery
                and not forced
                and last_completed_epoch > 0
                and now_value - last_completed_epoch < max(0, int(coalesce_seconds))
            ):
                db.execute(
                    """
                    UPDATE route_opportunities
                    SET generation=?, status='idle', last_source_event=?, updated_at=?
                    WHERE route_scope=? AND workspace_id=? AND refresh_action=?
                    """,
                    (
                        generation,
                        source_event,
                        now_iso(),
                        route_scope,
                        workspace_id,
                        refresh_action,
                    ),
                )
                return {
                    "status": "coalesced_recent",
                    "generation": generation,
                    "last_completed_epoch": last_completed_epoch,
                    "retry_after_seconds": max(
                        0,
                        int(coalesce_seconds) - (now_value - last_completed_epoch),
                    ),
                }
            lease_token = make_id("route_lease")
            values = (
                route_scope,
                workspace_id,
                refresh_action,
                generation,
                "running",
                generation,
                generation,
                0,
                "",
                lease_token,
                owner,
                now_value + max(60, int(lease_seconds)),
                last_completed_epoch,
                str(row["last_completed_at"] if row else ""),
                effective_source_event,
                "",
                now_iso(),
            )
            db.execute(
                """
                INSERT INTO route_opportunities(
                    route_scope, workspace_id, refresh_action, generation, status,
                    claimed_generation, dirty_generation, dirty_forced,
                    dirty_source_event, lease_token, lease_owner, lease_expires_at,
                    last_completed_epoch, last_completed_at, last_source_event,
                    last_error, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(route_scope, workspace_id, refresh_action) DO UPDATE SET
                    generation=excluded.generation,
                    status='running',
                    claimed_generation=excluded.claimed_generation,
                    dirty_generation=excluded.dirty_generation,
                    dirty_forced=0,
                    dirty_source_event='',
                    lease_token=excluded.lease_token,
                    lease_owner=excluded.lease_owner,
                    lease_expires_at=excluded.lease_expires_at,
                    last_source_event=excluded.last_source_event,
                    last_error='',
                    updated_at=excluded.updated_at
                """,
                values,
            )
            return {
                "status": "claimed",
                "generation": generation,
                "lease_token": lease_token,
                "lease_owner": owner,
                "forced": effective_forced,
                "effective_forced": effective_forced,
                "effective_source_event": effective_source_event,
                "recovered_pending": pending_recovery,
                "recovered_expired": expired_recovery,
            }

    def complete(
        self,
        *,
        route_scope: str,
        workspace_id: str,
        refresh_action: str,
        lease_token: str,
        success: bool,
        error: str = "",
        retryable_failure: bool = True,
        now_epoch: int | None = None,
    ) -> dict[str, Any]:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._transaction() as db:
            row = db.execute(
                """
                SELECT * FROM route_opportunities
                WHERE route_scope=? AND workspace_id=? AND refresh_action=?
                """,
                (route_scope, workspace_id, refresh_action),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) != "running"
                or str(row["lease_token"]) != lease_token
            ):
                return {"status": "lease_lost"}
            rerun_required = int(row["dirty_generation"]) > int(
                row["claimed_generation"]
            )
            rerun_forced = bool(row["dirty_forced"])
            rerun_source_event = str(row["dirty_source_event"] or row["last_source_event"])
            if not success and not rerun_required:
                rerun_source_event = str(row["last_source_event"])
                rerun_forced = _source_is_intrinsically_forced(rerun_source_event)
            completed_at = now_iso() if success else str(row["last_completed_at"])
            completed_epoch = now_value if success else int(row["last_completed_epoch"])
            pending_required = rerun_required or (
                not success and bool(retryable_failure)
            )
            immediate_rerun_required = rerun_required and success
            next_status = "pending" if pending_required else "idle"
            db.execute(
                """
                UPDATE route_opportunities
                SET status=?, lease_token='', lease_owner='', lease_expires_at=0,
                    last_completed_epoch=?, last_completed_at=?, last_error=?,
                    dirty_forced=?, dirty_source_event=?, updated_at=?
                WHERE route_scope=? AND workspace_id=? AND refresh_action=?
                    AND lease_token=?
                """,
                (
                    next_status,
                    completed_epoch,
                    completed_at,
                    "" if success else str(error)[:500],
                    int(rerun_forced) if pending_required else 0,
                    rerun_source_event if pending_required else "",
                    now_iso(),
                    route_scope,
                    workspace_id,
                    refresh_action,
                    lease_token,
                ),
            )
            return {
                "status": "completed" if success else "failed",
                "rerun_required": immediate_rerun_required,
                "pending_retry": pending_required and not immediate_rerun_required,
                "rerun_forced": rerun_forced,
                "rerun_source_event": rerun_source_event,
                "dirty_generation": int(row["dirty_generation"]),
            }

    def renew(
        self,
        *,
        route_scope: str,
        workspace_id: str,
        refresh_action: str,
        lease_token: str,
        lease_seconds: int,
        now_epoch: int | None = None,
    ) -> bool:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._transaction() as db:
            row = db.execute(
                """
                SELECT status, lease_token FROM route_opportunities
                WHERE route_scope=? AND workspace_id=? AND refresh_action=?
                """,
                (route_scope, workspace_id, refresh_action),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) != "running"
                or str(row["lease_token"]) != lease_token
            ):
                return False
            db.execute(
                """
                UPDATE route_opportunities
                SET lease_expires_at=?, updated_at=?
                WHERE route_scope=? AND workspace_id=? AND refresh_action=?
                    AND lease_token=? AND status='running'
                """,
                (
                    now_value + max(60, int(lease_seconds)),
                    now_iso(),
                    route_scope,
                    workspace_id,
                    refresh_action,
                    lease_token,
                ),
            )
            return True

    def get(
        self,
        route_scope: str,
        workspace_id: str,
        refresh_action: str,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                """
                SELECT * FROM route_opportunities
                WHERE route_scope=? AND workspace_id=? AND refresh_action=?
                """,
                (route_scope, workspace_id, refresh_action),
            ).fetchone()
            return dict(row) if row is not None else None


def route_opportunity_coalesce_seconds() -> int:
    return _bounded_env_int(
        "SHARED_CONTEXT_ROUTE_OPPORTUNITY_COALESCE_SECONDS",
        default=300,
        minimum=0,
        maximum=3600,
    )


def route_opportunity_lease_seconds() -> int:
    return _bounded_env_int(
        "SHARED_CONTEXT_ROUTE_OPPORTUNITY_LEASE_SECONDS",
        default=1800,
        minimum=60,
        maximum=7200,
    )


def _bounded_env_int(
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _opportunity_priority(source_event: str, forced: bool) -> int:
    source = str(source_event).strip()
    if source == "explicit_refresh":
        return 400
    if source in {"workspace_enabled", "index_workspace"}:
        return 300
    if forced:
        return 200
    return 100


def _source_is_intrinsically_forced(source_event: str) -> bool:
    return str(source_event).strip() in {
        "explicit_refresh",
        "workspace_enabled",
        "index_workspace",
    }


def _higher_priority_opportunity(
    current_source_event: str,
    current_forced: bool,
    incoming_source_event: str,
    incoming_forced: bool,
) -> tuple[str, bool]:
    current_source = str(current_source_event).strip()
    incoming_source = str(incoming_source_event).strip()
    if not current_source:
        return incoming_source, bool(incoming_forced)
    if _opportunity_priority(incoming_source, incoming_forced) > _opportunity_priority(
        current_source, current_forced
    ):
        return incoming_source, bool(incoming_forced)
    return current_source, bool(current_forced)


__all__ = [
    "DurableRouteOpportunityGate",
    "ROUTE_OPPORTUNITY_SCHEMA_VERSION",
    "route_opportunity_coalesce_seconds",
    "route_opportunity_lease_seconds",
]
