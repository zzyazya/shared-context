from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import time
from typing import Callable, Iterator, Sequence

from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ..contracts.utils import make_id, now_iso, stable_id
from .lease_heartbeat import LeaseLostError, lease_heartbeat


ROUTE_SEMANTIC_LEASES_DB = "route_semantic_leases.db"
ROUTE_SEMANTIC_LEASES_SCHEMA_VERSION = "route_semantic_leases.v2"


class RouteSemanticLeaseBusy(RuntimeError):
    """Another Sidecar is already converging the same semantic object."""


@dataclass(frozen=True)
class RouteSemanticLeaseHandle:
    route_scope: str
    owner_user_id: str
    lease_owner: str
    lease_token: str
    semantic_key_hashes: tuple[str, ...]


class RouteSemanticLeaseStore:
    """Route-neutral durable keyed leases over opaque semantic identities.

    The store knows nothing about Design objects or User cards.  Routes choose
    their own keys; this layer only guarantees that a sorted key set is held by
    at most one worker across Sidecars while its provider call and CAS effect
    run.
    """

    def __init__(self, paths: object | Path) -> None:
        runtime = (
            Path(getattr(paths, "runtime"))
            if hasattr(paths, "runtime")
            else Path(paths)
        )
        runtime.mkdir(parents=True, exist_ok=True)
        self.db_path = runtime / ROUTE_SEMANTIC_LEASES_DB
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=(
                """CREATE TABLE IF NOT EXISTS runtime_meta(
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS semantic_leases(
                    route_scope TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    semantic_key_hash TEXT NOT NULL,
                    lease_owner TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    lease_expires_at_epoch INTEGER NOT NULL,
                    generation INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(
                        route_scope, owner_user_id, semantic_key_hash
                    )
                )""",
                """CREATE INDEX IF NOT EXISTS semantic_leases_expiry
                    ON semantic_leases(lease_expires_at_epoch)""",
            ),
            meta_table="runtime_meta",
            schema_version=ROUTE_SEMANTIC_LEASES_SCHEMA_VERSION,
            reset_required_error="route_semantic_leases_schema_reset_required",
            foreign_keys=False,
        )

    def _connect(self) -> sqlite3.Connection:
        return open_runtime_sqlite(self.db_path)

    @staticmethod
    def _key_hash(route_scope: str, value: str) -> str:
        return stable_id("semantic_key", f"{route_scope}:{value}")

    def claim(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        semantic_keys: Sequence[str],
        lease_owner: str,
        lease_seconds: int = 1800,
        now_epoch: int | None = None,
    ) -> RouteSemanticLeaseHandle | None:
        normalized = sorted({str(item).strip() for item in semantic_keys if str(item).strip()})
        if not route_scope or not owner_user_id or not normalized:
            raise ValueError("route_semantic_lease_identity_incomplete")
        key_hashes = tuple(self._key_hash(route_scope, item) for item in normalized)
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        expires_at = now_value + max(60, int(lease_seconds))
        lease_token = make_id("semantic_lease")
        timestamp = now_iso()
        with runtime_sqlite_transaction(self.db_path) as connection:
            placeholders = ",".join("?" for _ in key_hashes)
            rows = connection.execute(
                f"""SELECT semantic_key_hash, lease_expires_at_epoch
                FROM semantic_leases
                WHERE route_scope=? AND owner_user_id=?
                  AND semantic_key_hash IN ({placeholders})""",
                (route_scope, owner_user_id, *key_hashes),
            ).fetchall()
            if any(int(row["lease_expires_at_epoch"]) > now_value for row in rows):
                return None
            for key_hash in key_hashes:
                current = connection.execute(
                    """SELECT generation FROM semantic_leases
                    WHERE route_scope=? AND owner_user_id=?
                      AND semantic_key_hash=?""",
                    (route_scope, owner_user_id, key_hash),
                ).fetchone()
                generation = int(current["generation"] if current else 0) + 1
                connection.execute(
                    """INSERT INTO semantic_leases(
                        route_scope, owner_user_id, semantic_key_hash,
                        lease_owner, lease_token,
                        lease_expires_at_epoch, generation, created_at,
                        updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(
                        route_scope, owner_user_id, semantic_key_hash
                    ) DO UPDATE SET
                        lease_owner=excluded.lease_owner,
                        lease_token=excluded.lease_token,
                        lease_expires_at_epoch=excluded.lease_expires_at_epoch,
                        generation=excluded.generation,
                        updated_at=excluded.updated_at""",
                    (
                        route_scope,
                        owner_user_id,
                        key_hash,
                        lease_owner,
                        lease_token,
                        expires_at,
                        generation,
                        timestamp,
                        timestamp,
                    ),
                )
        return RouteSemanticLeaseHandle(
            route_scope=route_scope,
            owner_user_id=owner_user_id,
            lease_owner=lease_owner,
            lease_token=lease_token,
            semantic_key_hashes=key_hashes,
        )

    def renew(
        self,
        handle: RouteSemanticLeaseHandle,
        *,
        lease_seconds: int = 1800,
        now_epoch: int | None = None,
    ) -> bool:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        expires_at = now_value + max(60, int(lease_seconds))
        with runtime_sqlite_transaction(self.db_path) as connection:
            updated = connection.execute(
                f"""UPDATE semantic_leases
                SET lease_expires_at_epoch=?, updated_at=?
                WHERE route_scope=? AND owner_user_id=?
                  AND lease_token=? AND lease_owner=?
                  AND lease_expires_at_epoch>?
                  AND semantic_key_hash IN ({','.join('?' for _ in handle.semantic_key_hashes)})""",
                (
                    expires_at,
                    now_iso(),
                    handle.route_scope,
                    handle.owner_user_id,
                    handle.lease_token,
                    handle.lease_owner,
                    now_value,
                    *handle.semantic_key_hashes,
                ),
            )
        return int(updated.rowcount) == len(handle.semantic_key_hashes)

    def assert_owned(
        self,
        handle: RouteSemanticLeaseHandle,
        *,
        now_epoch: int | None = None,
    ) -> None:
        now_value = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._connect() as connection:
            row = connection.execute(
                f"""SELECT COUNT(*) AS count FROM semantic_leases
                WHERE route_scope=? AND owner_user_id=?
                  AND lease_token=? AND lease_owner=?
                  AND lease_expires_at_epoch>?
                  AND semantic_key_hash IN ({','.join('?' for _ in handle.semantic_key_hashes)})""",
                (
                    handle.route_scope,
                    handle.owner_user_id,
                    handle.lease_token,
                    handle.lease_owner,
                    now_value,
                    *handle.semantic_key_hashes,
                ),
            ).fetchone()
        if row is None or int(row["count"]) != len(handle.semantic_key_hashes):
            raise LeaseLostError("route_semantic_lease_lost")

    def release(self, handle: RouteSemanticLeaseHandle) -> bool:
        with runtime_sqlite_transaction(self.db_path) as connection:
            deleted = connection.execute(
                f"""DELETE FROM semantic_leases
                WHERE route_scope=? AND owner_user_id=?
                  AND lease_token=? AND lease_owner=?
                  AND semantic_key_hash IN ({','.join('?' for _ in handle.semantic_key_hashes)})""",
                (
                    handle.route_scope,
                    handle.owner_user_id,
                    handle.lease_token,
                    handle.lease_owner,
                    *handle.semantic_key_hashes,
                ),
            )
        return int(deleted.rowcount) == len(handle.semantic_key_hashes)

    @contextmanager
    def lease(
        self,
        *,
        route_scope: str,
        owner_user_id: str,
        semantic_keys: Sequence[str],
        lease_owner: str,
        execution_guard: Callable[[], None] | None = None,
        lease_seconds: int = 1800,
    ) -> Iterator[Callable[[], None]]:
        handle = self.claim(
            route_scope=route_scope,
            owner_user_id=owner_user_id,
            semantic_keys=semantic_keys,
            lease_owner=lease_owner,
            lease_seconds=lease_seconds,
        )
        if handle is None:
            raise RouteSemanticLeaseBusy("route_semantic_lease_busy")
        outer_guard = execution_guard or (lambda: None)
        renew = lambda: self.renew(handle, lease_seconds=lease_seconds)
        try:
            with lease_heartbeat(renew, interval_seconds=30.0) as heartbeat:

                def guard() -> None:
                    outer_guard()
                    heartbeat.assert_owned()
                    self.assert_owned(handle)

                guard()
                yield guard
                guard()
        finally:
            self.release(handle)


__all__ = [
    "RouteSemanticLeaseBusy",
    "RouteSemanticLeaseHandle",
    "RouteSemanticLeaseStore",
]
