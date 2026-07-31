from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from ....contracts.sqlite_runtime import open_runtime_sqlite
from ....contracts.utils import now_iso
from .contracts import canonical_json


COMPOSITION_STORE_SCHEMA = "assist_catalog_composition_store.v3"
DEFAULT_RETENTION_SECONDS = 30 * 24 * 60 * 60
MAX_PRUNE_ROWS = 1_000


class CompositionStoreError(RuntimeError):
    pass


class CompositionStoreConflict(CompositionStoreError):
    pass


@dataclass(frozen=True)
class CompositionReplayCandidate:
    """An idempotency match that still requires live authority preflight."""

    request_id: str
    payload_hash: str
    principal_fingerprint: str
    workspace_id: str
    project_id: str
    composition_session_id: str
    composition_revision: int
    source_handles: tuple[dict[str, Any], ...]
    catalog_pointer: dict[str, Any]
    result: dict[str, Any]


@dataclass(frozen=True)
class CompositionCommitResult:
    result: dict[str, Any]
    replay_candidate: CompositionReplayCandidate | None = None


class CompositionSessionStore:
    """Durable CAS authority for local, non-authoritative compositions."""

    def __init__(
        self,
        db_path: Path,
        *,
        retention_seconds: int = DEFAULT_RETENTION_SECONDS,
        clock: Callable[[], str] = now_iso,
    ) -> None:
        if (
            isinstance(retention_seconds, bool)
            or not isinstance(retention_seconds, int)
            or retention_seconds < 1
        ):
            raise ValueError("composition_retention_seconds_invalid")
        self.db_path = Path(db_path)
        self.retention_seconds = retention_seconds
        self._clock = clock
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def find_replay_candidate(
        self,
        request_id: str,
        payload_hash: str,
        *,
        principal_fingerprint: str,
    ) -> CompositionReplayCandidate | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM composition_request_receipts WHERE request_id=?",
                (request_id,),
            ).fetchone()
        return self._candidate_from_row(
            row,
            request_id=request_id,
            payload_hash=payload_hash,
            principal_fingerprint=principal_fingerprint,
        )

    def load(
        self,
        session_id: str,
        *,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
    ) -> dict[str, Any]:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM composition_sessions WHERE composition_session_id=?",
                (session_id,),
            ).fetchone()
        if row is None:
            raise CompositionStoreConflict("composition_session_not_found")
        if str(row["principal_fingerprint"]) != principal_fingerprint:
            raise CompositionStoreConflict("composition_session_principal_mismatch")
        if str(row["workspace_id"]) != workspace_id:
            raise CompositionStoreConflict("composition_session_workspace_mismatch")
        if str(row["project_id"]) != project_id:
            raise CompositionStoreConflict("composition_session_project_mismatch")
        session = json.loads(str(row["session_json"]))
        if (
            str(session.get("composition_session_id", "")) != session_id
            or int(session.get("composition_revision", -1)) != int(row["revision"])
            or str(session.get("status", "")) != str(row["status"])
        ):
            raise CompositionStoreError("composition_session_storage_corrupt")
        return session

    def create(
        self,
        *,
        request_id: str,
        payload_hash: str,
        session: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> CompositionCommitResult:
        session_id = str(session["composition_session_id"])
        if int(session["composition_revision"]) != 1:
            raise CompositionStoreError("composition_initial_revision_invalid")
        created_at = str(session["created_at"])
        updated_at = str(session["updated_at"])
        created_at_epoch = _timestamp_epoch(created_at)
        updated_at_epoch = _timestamp_epoch(updated_at)
        with self._transaction() as db:
            replay = self._find_replay_candidate_locked(
                db,
                request_id,
                payload_hash,
                principal_fingerprint=str(session["principal_fingerprint"]),
            )
            if replay is not None:
                return CompositionCommitResult(
                    result=dict(replay.result),
                    replay_candidate=replay,
                )
            if db.execute(
                "SELECT 1 FROM composition_sessions WHERE composition_session_id=?",
                (session_id,),
            ).fetchone() is not None:
                raise CompositionStoreConflict("composition_session_id_conflict")
            db.execute(
                """
                INSERT INTO composition_sessions(
                    composition_session_id, revision, principal_fingerprint,
                    workspace_id, project_id, status, session_json, created_at,
                    updated_at, created_at_epoch, updated_at_epoch
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    session_id,
                    1,
                    str(session["principal_fingerprint"]),
                    str(session["workspace_id"]),
                    str(session["project_id"]),
                    str(session["status"]),
                    canonical_json(session),
                    created_at,
                    updated_at,
                    created_at_epoch,
                    updated_at_epoch,
                ),
            )
            self._record_receipt_locked(
                db,
                request_id=request_id,
                payload_hash=payload_hash,
                principal_fingerprint=str(session["principal_fingerprint"]),
                workspace_id=str(session["workspace_id"]),
                project_id=str(session["project_id"]),
                session_id=session_id,
                composition_revision=1,
                source_handles=session["source_handles"],
                catalog_pointer=session["catalog_pointer"],
                result=result,
                created_at=updated_at,
            )
        return CompositionCommitResult(result=dict(result))

    def compare_and_swap(
        self,
        *,
        request_id: str,
        payload_hash: str,
        expected_revision: int,
        session: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> CompositionCommitResult:
        session_id = str(session["composition_session_id"])
        next_revision = int(session["composition_revision"])
        if next_revision != expected_revision + 1:
            raise CompositionStoreError("composition_next_revision_invalid")
        updated_at = str(session["updated_at"])
        updated_at_epoch = _timestamp_epoch(updated_at)
        with self._transaction() as db:
            replay = self._find_replay_candidate_locked(
                db,
                request_id,
                payload_hash,
                principal_fingerprint=str(session["principal_fingerprint"]),
            )
            if replay is not None:
                return CompositionCommitResult(
                    result=dict(replay.result),
                    replay_candidate=replay,
                )
            row = db.execute(
                """
                SELECT revision, status, principal_fingerprint, workspace_id,
                       project_id
                  FROM composition_sessions
                 WHERE composition_session_id=?
                """,
                (session_id,),
            ).fetchone()
            if row is None:
                raise CompositionStoreConflict("composition_session_not_found")
            if int(row["revision"]) != expected_revision:
                raise CompositionStoreConflict(
                    "composition_revision_stale:"
                    + str(int(row["revision"]))
                )
            if (
                str(row["principal_fingerprint"])
                != str(session["principal_fingerprint"])
                or str(row["workspace_id"]) != str(session["workspace_id"])
                or str(row["project_id"]) != str(session["project_id"])
            ):
                raise CompositionStoreConflict(
                    "composition_session_authority_mismatch"
                )
            if str(row["status"]) in {"discarded", "closed"}:
                raise CompositionStoreConflict("composition_session_closed")
            changed = db.execute(
                """
                UPDATE composition_sessions
                   SET revision=?, status=?, session_json=?, updated_at=?,
                       updated_at_epoch=?
                 WHERE composition_session_id=? AND revision=?
                """,
                (
                    next_revision,
                    str(session["status"]),
                    canonical_json(session),
                    updated_at,
                    updated_at_epoch,
                    session_id,
                    expected_revision,
                ),
            ).rowcount
            if changed != 1:
                raise CompositionStoreConflict("composition_revision_stale")
            self._record_receipt_locked(
                db,
                request_id=request_id,
                payload_hash=payload_hash,
                principal_fingerprint=str(session["principal_fingerprint"]),
                workspace_id=str(session["workspace_id"]),
                project_id=str(session["project_id"]),
                session_id=session_id,
                composition_revision=next_revision,
                source_handles=session["source_handles"],
                catalog_pointer=session["catalog_pointer"],
                result=result,
                created_at=updated_at,
            )
        return CompositionCommitResult(result=dict(result))

    def prune(self, *, max_rows: int = 256) -> dict[str, int]:
        """Delete expired replay receipts and old closed sessions transactionally.

        Open sessions are deliberately retained regardless of age so pruning can
        never invalidate a live refine/discard CAS chain.  Repeated bounded calls
        converge without holding the SQLite writer lock for an unbounded sweep.
        """

        if (
            isinstance(max_rows, bool)
            or not isinstance(max_rows, int)
            or max_rows < 1
            or max_rows > MAX_PRUNE_ROWS
        ):
            raise ValueError("composition_prune_max_rows_invalid")
        cutoff_epoch = _timestamp_epoch(self._clock()) - self.retention_seconds
        receipt_count = 0
        session_count = 0
        with self._transaction() as db:
            receipt_ids = [
                str(row["request_id"])
                for row in db.execute(
                    """
                    SELECT request_id
                      FROM composition_request_receipts
                     WHERE created_at_epoch <= ?
                     ORDER BY created_at_epoch, request_id
                     LIMIT ?
                    """,
                    (cutoff_epoch, max_rows),
                ).fetchall()
            ]
            if receipt_ids:
                db.executemany(
                    "DELETE FROM composition_request_receipts WHERE request_id=?",
                    ((request_id,) for request_id in receipt_ids),
                )
                receipt_count = len(receipt_ids)

            remaining = max_rows - receipt_count
            if remaining:
                session_ids = [
                    str(row["composition_session_id"])
                    for row in db.execute(
                        """
                        SELECT composition_session_id
                          FROM composition_sessions
                         WHERE status IN ('closed', 'discarded')
                           AND updated_at_epoch <= ?
                         ORDER BY updated_at_epoch, composition_session_id
                         LIMIT ?
                        """,
                        (cutoff_epoch, remaining),
                    ).fetchall()
                ]
                if session_ids:
                    db.executemany(
                        """
                        DELETE FROM composition_sessions
                         WHERE composition_session_id=?
                        """,
                        ((session_id,) for session_id in session_ids),
                    )
                    session_count = len(session_ids)
        return {
            "request_receipts_deleted": receipt_count,
            "sessions_deleted": session_count,
        }

    def _initialize(self) -> None:
        with closing(self._connect()) as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS composition_schema_meta(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    schema_version TEXT NOT NULL
                )
                """
            )
            row = db.execute(
                "SELECT schema_version FROM composition_schema_meta WHERE singleton=1"
            ).fetchone()
            if (
                row is not None
                and str(row["schema_version"]) != COMPOSITION_STORE_SCHEMA
            ):
                raise CompositionStoreError(
                    "composition_store_schema_reset_required"
                )
            if row is None:
                db.execute(
                    """
                    INSERT INTO composition_schema_meta(singleton, schema_version)
                    VALUES(1, ?)
                    """,
                    (COMPOSITION_STORE_SCHEMA,),
                )
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS composition_sessions(
                    composition_session_id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    principal_fingerprint TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    session_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    created_at_epoch INTEGER NOT NULL,
                    updated_at_epoch INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS composition_request_receipts(
                    request_id TEXT PRIMARY KEY,
                    payload_hash TEXT NOT NULL,
                    principal_fingerprint TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    composition_session_id TEXT NOT NULL,
                    composition_revision INTEGER NOT NULL,
                    source_handles_json TEXT NOT NULL,
                    catalog_pointer_json TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    created_at_epoch INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_composition_sessions_owner
                    ON composition_sessions(
                        principal_fingerprint, workspace_id, project_id, status
                    );
                CREATE INDEX IF NOT EXISTS idx_composition_sessions_prune
                    ON composition_sessions(status, updated_at_epoch);
                CREATE INDEX IF NOT EXISTS idx_composition_receipts_prune
                    ON composition_request_receipts(created_at_epoch);
                """
            )
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        return open_runtime_sqlite(self.db_path, foreign_keys=True)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except Exception:
                db.rollback()
                raise
            else:
                db.commit()

    @staticmethod
    def _find_replay_candidate_locked(
        db: sqlite3.Connection,
        request_id: str,
        payload_hash: str,
        *,
        principal_fingerprint: str,
    ) -> CompositionReplayCandidate | None:
        row = db.execute(
            "SELECT * FROM composition_request_receipts WHERE request_id=?",
            (request_id,),
        ).fetchone()
        return CompositionSessionStore._candidate_from_row(
            row,
            request_id=request_id,
            payload_hash=payload_hash,
            principal_fingerprint=principal_fingerprint,
        )

    @staticmethod
    def _candidate_from_row(
        row: sqlite3.Row | None,
        *,
        request_id: str,
        payload_hash: str,
        principal_fingerprint: str,
    ) -> CompositionReplayCandidate | None:
        if row is None:
            return None
        if str(row["payload_hash"]) != payload_hash:
            raise CompositionStoreConflict(
                "composition_request_id_payload_conflict"
            )
        if str(row["principal_fingerprint"]) != principal_fingerprint:
            raise CompositionStoreConflict(
                "composition_request_principal_mismatch"
            )
        try:
            result = json.loads(str(row["result_json"]))
            source_handles = json.loads(str(row["source_handles_json"]))
            catalog_pointer = json.loads(str(row["catalog_pointer_json"]))
            session_id = str(row["composition_session_id"])
            revision = int(row["composition_revision"])
            if (
                not isinstance(result, dict)
                or not isinstance(source_handles, list)
                or any(not isinstance(item, dict) for item in source_handles)
                or not isinstance(catalog_pointer, dict)
                or str(result.get("composition_session_id", "")) != session_id
                or int(result.get("composition_revision", -1)) != revision
            ):
                raise ValueError("receipt_shape_invalid")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CompositionStoreError(
                "composition_request_receipt_storage_corrupt"
            ) from exc
        return CompositionReplayCandidate(
            request_id=request_id,
            payload_hash=payload_hash,
            principal_fingerprint=principal_fingerprint,
            workspace_id=str(row["workspace_id"]),
            project_id=str(row["project_id"]),
            composition_session_id=session_id,
            composition_revision=revision,
            source_handles=tuple(dict(item) for item in source_handles),
            catalog_pointer=dict(catalog_pointer),
            result=dict(result),
        )

    @staticmethod
    def _record_receipt_locked(
        db: sqlite3.Connection,
        *,
        request_id: str,
        payload_hash: str,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
        session_id: str,
        composition_revision: int,
        source_handles: Any,
        catalog_pointer: Any,
        result: Mapping[str, Any],
        created_at: str,
    ) -> None:
        db.execute(
            """
            INSERT INTO composition_request_receipts(
                request_id, payload_hash, principal_fingerprint,
                workspace_id, project_id, composition_session_id,
                composition_revision, source_handles_json,
                catalog_pointer_json, result_json, created_at,
                created_at_epoch
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                request_id,
                payload_hash,
                principal_fingerprint,
                workspace_id,
                project_id,
                session_id,
                composition_revision,
                canonical_json(source_handles),
                canonical_json(catalog_pointer),
                canonical_json(result),
                created_at,
                _timestamp_epoch(created_at),
            ),
        )


def _timestamp_epoch(value: str) -> int:
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise CompositionStoreError("composition_timestamp_invalid") from exc
    if parsed.tzinfo is None:
        raise CompositionStoreError("composition_timestamp_timezone_required")
    return int(parsed.timestamp())


__all__ = [
    "COMPOSITION_STORE_SCHEMA",
    "CompositionCommitResult",
    "CompositionReplayCandidate",
    "CompositionSessionStore",
    "CompositionStoreConflict",
    "CompositionStoreError",
]
