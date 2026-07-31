from __future__ import annotations

from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterator, Mapping, Sequence

from ...contracts.paths import ContextPaths
from ...contracts.sqlite_runtime import (
    assert_exact_runtime_sqlite_schema,
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ...contracts.utils import now_iso, sha256_text, stable_id
from .models import (
    BackgroundSnapshot,
    FINAL_SUBSCRIPTIONS,
    PROGRESS_EFFECT_SCHEMA,
    PROGRESS_OUTBOX_SCHEMA,
)


LOCAL_PROGRESS_SCHEMA_VERSION = "public_project_work_progress_local.v1"
WINDOW_LONG_SILENCE_EVENT = "agent_window_long_silence_observed"
LOCAL_PROGRESS_TABLES = frozenset(
    {
        "attention_items",
        "document_sources",
        "local_tombstones",
        "llm_shards",
        "processing_units",
        "progress_outbox",
        "route_jobs",
        "schema_meta",
    }
)
LOCAL_PROGRESS_TABLE_COLUMNS = {
    "schema_meta": ("key", "value"),
    "attention_items": (
        "project_id",
        "user_id",
        "workspace_id",
        "work_package_id",
    ),
    "route_jobs": (
        "job_id",
        "owner_user_id",
        "workspace_id",
        "event_action",
        "event_source",
        "event_created_at",
        "payload_json",
        "status",
        "retry_after_epoch",
        "lease_token",
        "lease_expires_at_epoch",
        "terminal_at_epoch",
    ),
    "document_sources": (
        "project_id",
        "user_id",
        "workspace_id",
        "work_package_id",
        "relative_path",
        "observed_revision",
        "last_observed_hash",
        "last_processed_revision",
        "last_processed_hash",
        "authorization_baseline_required",
    ),
    "processing_units": (
        "processing_unit_id",
        "owner_user_id",
        "workspace_id",
        "project_id",
        "source_kind",
        "source_ref_id",
        "source_revision",
        "source_hash",
        "projection_digest",
        "receipts_json",
        "completed_at_epoch",
    ),
    "llm_shards": (
        "shard_id",
        "processing_unit_id",
        "owner_user_id",
        "workspace_id",
        "project_id",
        "projection_digest",
        "phase",
        "operation_id",
        "candidate_digest",
        "result_json",
        "created_at",
    ),
    "progress_outbox": (
        "outbox_id",
        "message_kind",
        "message_id",
        "project_id",
        "processing_unit_id",
        "owner_user_id",
        "workspace_id",
        "payload_hash",
        "payload_json",
        "authority_acl_version",
        "authority_lifecycle_epoch",
        "authority_catalog_revision",
        "authority_grant_revision",
        "status",
        "attempt_count",
        "retry_after_epoch",
        "lease_token",
        "lease_expires_at_epoch",
        "last_error",
        "terminal_status",
        "terminal_receipt_json",
        "terminal_at_epoch",
    ),
    "local_tombstones": (
        "project_id",
        "user_id",
        "workspace_id",
        "work_package_id",
        "reactivation_boundary_at",
        "is_reactivated",
    ),
}
OUTBOX_MESSAGE_KINDS = frozenset(
    {"catalog_proposal", "work_package_contribution"}
)
JOB_LEASE_SECONDS = 300
OUTBOX_LEASE_SECONDS = 300
TERMINAL_RETENTION_SECONDS = 7 * 24 * 60 * 60


class PublicProjectWorkProgressStorageError(RuntimeError):
    pass


class PublicProjectWorkProgressConflict(PublicProjectWorkProgressStorageError):
    pass


class PublicProjectWorkProgressStore:
    """Minimal final WAL authority for local Progress Route work."""

    def __init__(self, paths: ContextPaths | Path):
        self.paths = (
            paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        )
        self.runtime_root = self.paths.runtime / "public-project-work-progress"
        self.db_path = self.runtime_root / "control.sqlite3"
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        assert_exact_runtime_sqlite_schema(
            self.db_path,
            table_columns=LOCAL_PROGRESS_TABLE_COLUMNS,
            meta_table="schema_meta",
            schema_version=LOCAL_PROGRESS_SCHEMA_VERSION,
            reset_required_error=(
                "public_project_work_progress_schema_reset_required"
            ),
        )
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=SCHEMA_STATEMENTS,
            meta_table="schema_meta",
            schema_version=LOCAL_PROGRESS_SCHEMA_VERSION,
            reset_required_error=(
                "public_project_work_progress_schema_reset_required"
            ),
            foreign_keys=True,
        )
        if set(self.schema_tables()) != set(LOCAL_PROGRESS_TABLES):
            raise RuntimeError(
                "public_project_work_progress_schema_reset_required"
            )
        if self.schema_columns() != LOCAL_PROGRESS_TABLE_COLUMNS:
            raise RuntimeError(
                "public_project_work_progress_schema_reset_required"
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with runtime_sqlite_transaction(
            self.db_path,
            foreign_keys=True,
        ) as connection:
            yield connection

    def register_event_job(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        event_action: str,
        event_source: str,
        event_created_at: str,
        safe_payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        if event_action not in FINAL_SUBSCRIPTIONS:
            raise PublicProjectWorkProgressStorageError(
                "progress_route_job_action_invalid"
            )
        if event_action == WINDOW_LONG_SILENCE_EVENT:
            validate_window_route_job_payload(
                safe_payload,
                workspace_id=workspace_id,
                event_source=event_source,
            )
        payload_json = canonical_json(safe_payload)
        identity_payload: Mapping[str, Any] = safe_payload
        identity_created_at = event_created_at
        identity_event_source = event_source
        if event_action == WINDOW_LONG_SILENCE_EVENT:
            identity_payload = {
                "workspace_id": workspace_id,
                "window_id_hash": str(safe_payload["window_id_hash"]),
                "activity_generation": int(
                    safe_payload["activity_generation"]
                ),
                "inbox_ref_id": str(safe_payload["inbox_ref_id"]),
                "inbox_high_watermark": int(
                    safe_payload["inbox_high_watermark"]
                ),
            }
            # Producer retries and repeated silence observations at the same
            # frozen cursor are one Route opportunity.  The immutable window
            # boundary, not dispatch wall-clock time or repeat counters, owns
            # the durable identity.
            identity_created_at = ""
            identity_event_source = ""
        job_digest = sha256_text(
            canonical_json(
                {
                    "owner_user_id": owner_user_id,
                    "workspace_id": workspace_id,
                    "event_action": event_action,
                    "event_source": identity_event_source,
                    "event_created_at": identity_created_at,
                    "payload": identity_payload,
                }
            )
        )
        job_id = stable_id("progress-job", job_digest)
        with self.transaction() as db:
            self._prune_terminal_locked(db)
            inserted = db.execute(
                """INSERT OR IGNORE INTO route_jobs(
                       job_id, owner_user_id, workspace_id,
                       event_action, event_source, event_created_at,
                       payload_json, status, retry_after_epoch,
                       lease_token, lease_expires_at_epoch, terminal_at_epoch
                   ) VALUES(?,?,?,?,?,?,?,'pending',0,'',0,0)""",
                (
                    job_id,
                    owner_user_id,
                    workspace_id,
                    event_action,
                    event_source,
                    event_created_at,
                    payload_json,
                ),
            ).rowcount == 1
            row = db.execute(
                "SELECT * FROM route_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
        if row is None:
            raise PublicProjectWorkProgressStorageError(
                "progress_route_job_missing"
            )
        return {
            "registration_status": (
                "registered" if inserted else "already_registered"
            ),
            **public_job(row),
        }

    def claim_route_jobs(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        limit: int = 32,
        now_epoch: int | None = None,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        current = int(time.time()) if now_epoch is None else int(now_epoch)
        origin_filter, origin_parameters = route_job_origin_filter(
            origin_window_id_hash,
            excluded_origin_window_id_hashes,
        )
        claimed: list[dict[str, Any]] = []
        with self.transaction() as db:
            self._prune_terminal_locked(db, now_epoch=current)
            rows = db.execute(
                f"""SELECT * FROM route_jobs
                   WHERE owner_user_id=? AND workspace_id=? AND (
                       (status IN ('pending','retryable')
                        AND retry_after_epoch<=?)
                       OR (status='running' AND lease_expires_at_epoch<=?)
                   ){origin_filter}
                   ORDER BY event_created_at, job_id LIMIT ?""",
                (
                    owner_user_id,
                    workspace_id,
                    current,
                    current,
                    *origin_parameters,
                    max(1, min(int(limit), 100)),
                ),
            ).fetchall()
            for row in rows:
                lease_token = stable_id(
                    "progress-job-lease",
                    f"{row['job_id']}:{current}:{time.time_ns()}",
                )
                changed = db.execute(
                    """UPDATE route_jobs SET status='running',
                           lease_token=?, lease_expires_at_epoch=?
                       WHERE job_id=? AND (
                           (status IN ('pending','retryable')
                            AND retry_after_epoch<=?)
                           OR (status='running' AND lease_expires_at_epoch<=?)
                       )""",
                    (
                        lease_token,
                        current + JOB_LEASE_SECONDS,
                        row["job_id"],
                        current,
                        current,
                    ),
                ).rowcount
                if changed != 1:
                    continue
                claimed_row = db.execute(
                    "SELECT * FROM route_jobs WHERE job_id=?",
                    (row["job_id"],),
                ).fetchone()
                if claimed_row is not None:
                    claimed.append(public_job(claimed_row))
        return claimed

    def complete_route_job(
        self,
        job_id: str,
        lease_token: str,
        *,
        final_payload: Mapping[str, Any] | None = None,
    ) -> None:
        with self.transaction() as db:
            payload_json = (
                canonical_json(final_payload)
                if final_payload is not None
                else None
            )
            changed = db.execute(
                """UPDATE route_jobs SET status='completed',
                       retry_after_epoch=0, lease_token='',
                       lease_expires_at_epoch=0,
                       payload_json=COALESCE(?, payload_json),
                       terminal_at_epoch=?
                   WHERE job_id=? AND status='running' AND lease_token=?""",
                (payload_json, int(time.time()), job_id, lease_token),
            ).rowcount
            if changed != 1:
                raise PublicProjectWorkProgressConflict(
                    "progress_route_job_lease_lost"
                )

    def defer_route_job(
        self,
        job_id: str,
        lease_token: str,
        *,
        retry_after_epoch: int,
    ) -> None:
        with self.transaction() as db:
            changed = db.execute(
                """UPDATE route_jobs SET status='retryable',
                       retry_after_epoch=?, lease_token='',
                       lease_expires_at_epoch=0
                   WHERE job_id=? AND status='running' AND lease_token=?""",
                (
                    max(0, int(retry_after_epoch)),
                    job_id,
                    lease_token,
                ),
            ).rowcount
            if changed != 1:
                raise PublicProjectWorkProgressConflict(
                    "progress_route_job_lease_lost"
                )

    def continue_route_job(
        self,
        job_id: str,
        lease_token: str,
        *,
        payload: Mapping[str, Any],
        retry_after_epoch: int,
    ) -> None:
        with self.transaction() as db:
            changed = db.execute(
                """UPDATE route_jobs SET status='retryable',
                       payload_json=?, retry_after_epoch=?, lease_token='',
                       lease_expires_at_epoch=0
                   WHERE job_id=? AND status='running' AND lease_token=?""",
                (
                    canonical_json(payload),
                    max(0, int(retry_after_epoch)),
                    job_id,
                    lease_token,
                ),
            ).rowcount
            if changed != 1:
                raise PublicProjectWorkProgressConflict(
                    "progress_route_job_lease_lost"
                )

    def latest_document_reconcile_cursor(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        exclude_job_id: str,
    ) -> str:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                """SELECT payload_json FROM route_jobs
                   WHERE owner_user_id=? AND workspace_id=?
                     AND event_action IN (
                         'service_reconcile','workspace_opened','explicit_refresh'
                     )
                     AND job_id<>?
                   ORDER BY event_created_at DESC, job_id DESC LIMIT 32""",
                (owner_user_id, workspace_id, exclude_job_id),
            ).fetchall()
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            cursor = str(payload.get("document_reconcile_after", ""))
            if cursor:
                return cursor
        return ""

    def discard_due_jobs(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
    ) -> int:
        with self.transaction() as db:
            return int(
                db.execute(
                    """UPDATE route_jobs SET status='discarded',
                           retry_after_epoch=0, lease_token='',
                           lease_expires_at_epoch=0,
                           terminal_at_epoch=?
                       WHERE owner_user_id=? AND workspace_id=?
                         AND status IN ('pending','retryable','running')""",
                    (
                        int(time.time()),
                        owner_user_id,
                        workspace_id,
                    ),
                ).rowcount
            )

    def suspend_workspace_sources(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        boundary_at: str,
    ) -> dict[str, int]:
        with self.transaction() as db:
            rows = db.execute(
                """SELECT project_id, work_package_id FROM attention_items
                   WHERE user_id=? AND workspace_id=?""",
                (owner_user_id, workspace_id),
            ).fetchall()
            for row in rows:
                self._set_tombstone_locked(
                    db,
                    project_id=str(row["project_id"]),
                    user_id=owner_user_id,
                    workspace_id=workspace_id,
                    work_package_id=str(row["work_package_id"]),
                    boundary_at=boundary_at,
                    is_reactivated=False,
                )
            removed_attention = db.execute(
                """DELETE FROM attention_items
                   WHERE user_id=? AND workspace_id=?""",
                (owner_user_id, workspace_id),
            ).rowcount
            flagged_documents = db.execute(
                """UPDATE document_sources
                   SET authorization_baseline_required=1
                   WHERE user_id=? AND workspace_id=?""",
                (owner_user_id, workspace_id),
            ).rowcount
        return {
            "inactive_attention": int(removed_attention),
            "document_baselines": int(flagged_documents),
        }

    def defer_workspace_due_work(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        retry_after_epoch: int,
        reason: str,
        now_epoch: int | None = None,
    ) -> dict[str, int]:
        """Back off work that is due without changing its authority boundary."""

        current = int(time.time()) if now_epoch is None else int(now_epoch)
        retry_at = max(current + 1, int(retry_after_epoch))
        with self.transaction() as db:
            route_jobs = db.execute(
                """UPDATE route_jobs SET status='retryable',
                       retry_after_epoch=?, lease_token='',
                       lease_expires_at_epoch=0
                   WHERE owner_user_id=? AND workspace_id=? AND (
                       (status IN ('pending','retryable')
                        AND retry_after_epoch<=?)
                       OR (status='running' AND lease_expires_at_epoch<=?)
                   )""",
                (
                    retry_at,
                    owner_user_id,
                    workspace_id,
                    current,
                    current,
                ),
            ).rowcount
            outbox = db.execute(
                """UPDATE progress_outbox SET
                       status=CASE
                           WHEN status IN ('awaiting_receipt','running')
                           THEN 'awaiting_receipt'
                           ELSE 'retryable'
                       END,
                       retry_after_epoch=?, lease_token='',
                       lease_expires_at_epoch=0, last_error=?
                   WHERE owner_user_id=? AND workspace_id=? AND (
                       (status IN ('pending','retryable','awaiting_receipt')
                        AND retry_after_epoch<=?)
                       OR (status='running' AND lease_expires_at_epoch<=?)
                   )""",
                (
                    retry_at,
                    str(reason)[:500],
                    owner_user_id,
                    workspace_id,
                    current,
                    current,
                ),
            ).rowcount
        return {
            "route_jobs": int(route_jobs),
            "outbox": int(outbox),
            "retry_after_epoch": retry_at,
        }

    def apply_snapshot(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        snapshot: BackgroundSnapshot,
        new_hot_requires_boundary: bool = False,
        active_work_package_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if not snapshot.ready or snapshot.project is None:
            raise ValueError("progress_ready_snapshot_required")
        project = snapshot.project
        observed_at = now_iso()
        incoming = {
            item.work_package_id: item for item in snapshot.attention_items
        }
        active_ids = (
            {
                str(item)
                for item in active_work_package_ids
                if str(item) in incoming
            }
            if active_work_package_ids is not None
            else {
                item.work_package_id
                for item in snapshot.attention_items
                if item.is_hot
            }
        )
        with self.transaction() as db:
            for table in (
                "attention_items",
                "document_sources",
                "local_tombstones",
            ):
                db.execute(
                    f"""DELETE FROM {table}
                        WHERE user_id=? AND workspace_id=? AND project_id<>?""",
                    (owner_user_id, workspace_id, project.project_id),
                )
            existing_rows = db.execute(
                """SELECT work_package_id FROM attention_items
                   WHERE project_id=? AND user_id=? AND workspace_id=?""",
                (project.project_id, owner_user_id, workspace_id),
            ).fetchall()
            existing = {str(row["work_package_id"]) for row in existing_rows}
            tombstone_rows = db.execute(
                """SELECT * FROM local_tombstones
                   WHERE project_id=? AND user_id=? AND workspace_id=?""",
                (project.project_id, owner_user_id, workspace_id),
            ).fetchall()
            tombstones = {
                str(row["work_package_id"]): row for row in tombstone_rows
            }

            for work_package_id in existing:
                if work_package_id in incoming:
                    continue
                self._set_tombstone_locked(
                    db,
                    project_id=project.project_id,
                    user_id=owner_user_id,
                    workspace_id=workspace_id,
                    work_package_id=work_package_id,
                    boundary_at=observed_at,
                    is_reactivated=False,
                )
                db.execute(
                    """DELETE FROM attention_items
                       WHERE project_id=? AND user_id=? AND workspace_id=?
                         AND work_package_id=?""",
                    (
                        project.project_id,
                        owner_user_id,
                        workspace_id,
                        work_package_id,
                    ),
                )
                db.execute(
                    """DELETE FROM document_sources
                       WHERE project_id=? AND user_id=? AND workspace_id=?
                         AND work_package_id=?""",
                    (
                        project.project_id,
                        owner_user_id,
                        workspace_id,
                        work_package_id,
                    ),
                )

            for item in snapshot.attention_items:
                was_hot = item.work_package_id in existing
                tombstone = tombstones.get(item.work_package_id)
                is_active = item.work_package_id in active_ids
                if not is_active:
                    if was_hot or tombstone is not None or not item.is_hot:
                        self._set_tombstone_locked(
                            db,
                            project_id=project.project_id,
                            user_id=owner_user_id,
                            workspace_id=workspace_id,
                            work_package_id=item.work_package_id,
                            boundary_at=observed_at,
                            is_reactivated=False,
                        )
                    db.execute(
                        """DELETE FROM attention_items
                           WHERE project_id=? AND user_id=? AND workspace_id=?
                             AND work_package_id=?""",
                        (
                            project.project_id,
                            owner_user_id,
                            workspace_id,
                            item.work_package_id,
                        ),
                    )
                    db.execute(
                        """DELETE FROM document_sources
                           WHERE project_id=? AND user_id=? AND workspace_id=?
                             AND work_package_id=?""",
                        (
                            project.project_id,
                            owner_user_id,
                            workspace_id,
                            item.work_package_id,
                        ),
                    )
                    continue
                if (
                    is_active
                    and not was_hot
                    and (
                        (
                            tombstone is not None
                            and not bool(tombstone["is_reactivated"])
                        )
                        or (
                            tombstone is None
                            and (
                                bool(existing)
                                or bool(new_hot_requires_boundary)
                            )
                        )
                    )
                ):
                    self._set_tombstone_locked(
                        db,
                        project_id=project.project_id,
                        user_id=owner_user_id,
                        workspace_id=workspace_id,
                        work_package_id=item.work_package_id,
                        boundary_at=observed_at,
                        is_reactivated=True,
                    )
                    for relative_path in item.bound_document_paths:
                        db.execute(
                            """INSERT INTO document_sources(
                                   project_id, user_id, workspace_id,
                                   work_package_id, relative_path,
                                   observed_revision, last_observed_hash,
                                   last_processed_revision,
                                   last_processed_hash,
                                   authorization_baseline_required
                               ) VALUES(?,?,?,?,?,0,'',0,'',1)
                               ON CONFLICT(
                                   project_id, user_id, workspace_id,
                                   work_package_id, relative_path
                               ) DO UPDATE SET
                                   authorization_baseline_required=1""",
                            (
                                project.project_id,
                                owner_user_id,
                                workspace_id,
                                item.work_package_id,
                                relative_path,
                            ),
                        )
                db.execute(
                    """INSERT INTO attention_items(
                           project_id, user_id, workspace_id,
                           work_package_id
                       ) VALUES(?,?,?,?)
                       ON CONFLICT(
                           project_id, user_id, workspace_id, work_package_id
                       ) DO NOTHING""",
                    (
                        project.project_id,
                        owner_user_id,
                        workspace_id,
                        item.work_package_id,
                    ),
                )
                bound_paths = sorted(set(item.bound_document_paths))
                if bound_paths:
                    for relative_path in bound_paths:
                        db.execute(
                            """INSERT INTO document_sources(
                                   project_id, user_id, workspace_id,
                                   work_package_id, relative_path,
                                   observed_revision, last_observed_hash,
                                   last_processed_revision,
                                   last_processed_hash,
                                   authorization_baseline_required
                               ) VALUES(?,?,?,?,?,0,'',0,'',?)
                               ON CONFLICT(
                                   project_id, user_id, workspace_id,
                                   work_package_id, relative_path
                               ) DO NOTHING""",
                            (
                                project.project_id,
                                owner_user_id,
                                workspace_id,
                                item.work_package_id,
                                relative_path,
                                int(was_hot),
                            ),
                        )
                    placeholders = ",".join("?" for _path in bound_paths)
                    db.execute(
                        f"""DELETE FROM document_sources
                            WHERE project_id=? AND user_id=? AND workspace_id=?
                              AND work_package_id=?
                              AND relative_path NOT IN ({placeholders})""",
                        (
                            project.project_id,
                            owner_user_id,
                            workspace_id,
                            item.work_package_id,
                            *bound_paths,
                        ),
                    )
                else:
                    db.execute(
                        """DELETE FROM document_sources
                           WHERE project_id=? AND user_id=? AND workspace_id=?
                             AND work_package_id=?""",
                        (
                            project.project_id,
                            owner_user_id,
                            workspace_id,
                            item.work_package_id,
                        ),
                    )
            self._prune_terminal_locked(db)
        return {
            "status": "applied",
            "project_id": project.project_id,
            "catalog_revision": project.catalog_revision,
            "attention_items": len(snapshot.attention_items),
            "hot_attention_items": len(active_ids),
        }

    def reactivation_boundaries(
        self,
        *,
        project_id: str,
        owner_user_id: str,
        workspace_id: str,
        work_package_ids: Sequence[str],
    ) -> dict[str, str]:
        identities = sorted(
            {str(item).strip() for item in work_package_ids if str(item).strip()}
        )
        if not identities:
            return {}
        placeholders = ",".join("?" for _item in identities)
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                f"""SELECT work_package_id, reactivation_boundary_at
                    FROM local_tombstones
                    WHERE project_id=? AND user_id=? AND workspace_id=?
                      AND is_reactivated=1
                      AND work_package_id IN ({placeholders})""",
                (
                    project_id,
                    owner_user_id,
                    workspace_id,
                    *identities,
                ),
            ).fetchall()
        return {
            str(row["work_package_id"]): str(
                row["reactivation_boundary_at"]
            )
            for row in rows
        }

    def prune_caught_up_tombstones(
        self,
        *,
        project_id: str,
        owner_user_id: str,
        workspace_id: str,
        retain_work_package_ids: Sequence[str] = (),
    ) -> int:
        retained = {
            str(item) for item in retain_work_package_ids if str(item)
        }
        with self.transaction() as db:
            outbox_rows = db.execute(
                """SELECT message_kind, payload_json FROM progress_outbox
                   WHERE project_id=? AND owner_user_id=? AND workspace_id=?
                     AND status<>'terminal'""",
                (project_id, owner_user_id, workspace_id),
            ).fetchall()
            for row in outbox_rows:
                payload = json.loads(str(row["payload_json"]))
                if str(row["message_kind"]) == "catalog_proposal":
                    selector = payload.get(
                        "origin_work_package_selector", {}
                    )
                else:
                    selector = payload.get("target_selector", {})
                if isinstance(selector, Mapping):
                    work_package_id = str(
                        selector.get("work_package_id", "")
                    )
                    if work_package_id:
                        retained.add(work_package_id)
            if retained:
                placeholders = ",".join("?" for _item in retained)
                query = f"""DELETE FROM local_tombstones
                            WHERE project_id=? AND user_id=? AND workspace_id=?
                              AND is_reactivated=1
                              AND work_package_id NOT IN ({placeholders})"""
                parameters = (
                    project_id,
                    owner_user_id,
                    workspace_id,
                    *sorted(retained),
                )
            else:
                query = """DELETE FROM local_tombstones
                           WHERE project_id=? AND user_id=? AND workspace_id=?
                             AND is_reactivated=1"""
                parameters = (project_id, owner_user_id, workspace_id)
            return int(db.execute(query, parameters).rowcount)

    def document_binding_processed(
        self,
        *,
        project_id: str,
        owner_user_id: str,
        workspace_id: str,
        work_package_id: str,
        relative_path: str,
    ) -> bool:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                """SELECT observed_revision, last_observed_hash,
                          last_processed_revision, last_processed_hash,
                          authorization_baseline_required
                   FROM document_sources
                   WHERE project_id=? AND user_id=? AND workspace_id=?
                     AND work_package_id=? AND relative_path=?""",
                (
                    project_id,
                    owner_user_id,
                    workspace_id,
                    work_package_id,
                    relative_path,
                ),
            ).fetchone()
        return bool(
            row is not None
            and not bool(row["authorization_baseline_required"])
            and int(row["observed_revision"]) > 0
            and int(row["last_processed_revision"])
            == int(row["observed_revision"])
            and str(row["last_processed_hash"])
            == str(row["last_observed_hash"])
        )

    def require_document_reauthorization_baseline(
        self,
        *,
        project_id: str,
        owner_user_id: str,
        workspace_id: str,
        bindings: Sequence[tuple[str, str]],
    ) -> int:
        identities = sorted(
            {
                (str(work_package_id), str(relative_path))
                for work_package_id, relative_path in bindings
                if str(work_package_id) and str(relative_path)
            }
        )
        changed = 0
        with self.transaction() as db:
            for work_package_id, relative_path in identities:
                changed += int(
                    db.execute(
                        """INSERT INTO document_sources(
                               project_id, user_id, workspace_id,
                               work_package_id, relative_path,
                               observed_revision, last_observed_hash,
                               last_processed_revision, last_processed_hash,
                               authorization_baseline_required
                           ) VALUES(?,?,?,?,?,0,'',0,'',1)
                           ON CONFLICT(
                               project_id, user_id, workspace_id,
                               work_package_id, relative_path
                           ) DO UPDATE SET
                               authorization_baseline_required=1""",
                        (
                            project_id,
                            owner_user_id,
                            workspace_id,
                            work_package_id,
                            relative_path,
                        ),
                    ).rowcount
                )
        return changed

    def document_authorization_baseline_required(
        self,
        *,
        project_id: str,
        owner_user_id: str,
        workspace_id: str,
        work_package_id: str,
        relative_path: str,
    ) -> bool:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                """SELECT authorization_baseline_required
                   FROM document_sources
                   WHERE project_id=? AND user_id=? AND workspace_id=?
                     AND work_package_id=? AND relative_path=?""",
                (
                    project_id,
                    owner_user_id,
                    workspace_id,
                    work_package_id,
                    relative_path,
                ),
            ).fetchone()
        return bool(row and row["authorization_baseline_required"])

    def record_document_observation(
        self,
        *,
        project_id: str,
        owner_user_id: str,
        workspace_id: str,
        work_package_id: str,
        relative_path: str,
        content_hash: str,
    ) -> dict[str, Any]:
        with self.transaction() as db:
            current = db.execute(
                """SELECT observed_revision, last_observed_hash,
                          last_processed_revision, last_processed_hash,
                          authorization_baseline_required
                   FROM document_sources WHERE project_id=? AND user_id=?
                     AND workspace_id=? AND work_package_id=?
                     AND relative_path=?""",
                (
                    project_id,
                    owner_user_id,
                    workspace_id,
                    work_package_id,
                    relative_path,
                ),
            ).fetchone()
            changed = (
                current is None
                or str(current["last_observed_hash"]) != content_hash
            )
            revision = int(current["observed_revision"] if current else 0)
            if changed:
                revision += 1
            db.execute(
                """INSERT INTO document_sources(
                       project_id, user_id, workspace_id, work_package_id,
                       relative_path, observed_revision,
                       last_observed_hash, last_processed_revision,
                       last_processed_hash,
                       authorization_baseline_required
                   ) VALUES(?,?,?,?,?,?,?,0,'',0)
                   ON CONFLICT(
                       project_id, user_id, workspace_id,
                       work_package_id, relative_path
                   ) DO UPDATE SET
                       observed_revision=excluded.observed_revision,
                       last_observed_hash=excluded.last_observed_hash""",
                (
                    project_id,
                    owner_user_id,
                    workspace_id,
                    work_package_id,
                    relative_path,
                    revision,
                    content_hash,
                ),
            )
        return {
            "changed": changed,
            "observed_revision": revision,
            "content_hash": content_hash,
            "expected_last_processed_revision": int(
                current["last_processed_revision"] if current else 0
            ),
            "expected_last_processed_hash": str(
                current["last_processed_hash"] if current else ""
            ),
            "expected_authorization_baseline_required": bool(
                current["authorization_baseline_required"]
                if current
                else False
            ),
        }

    def document_needs_processing(
        self,
        *,
        project_id: str,
        owner_user_id: str,
        workspace_id: str,
        work_package_id: str,
        relative_path: str,
        content_hash: str,
    ) -> bool:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                """SELECT observed_revision, last_observed_hash,
                          last_processed_revision, last_processed_hash,
                          authorization_baseline_required
                   FROM document_sources WHERE project_id=? AND user_id=?
                     AND workspace_id=? AND work_package_id=?
                     AND relative_path=?""",
                (
                    project_id,
                    owner_user_id,
                    workspace_id,
                    work_package_id,
                    relative_path,
                ),
            ).fetchone()
        return bool(
            row is not None
            and str(row["last_observed_hash"]) == content_hash
            and (
                int(row["last_processed_revision"])
                != int(row["observed_revision"])
                or str(row["last_processed_hash"]) != content_hash
                or bool(row["authorization_baseline_required"])
            )
        )

    def mark_document_processed(
        self,
        *,
        project_id: str,
        owner_user_id: str,
        workspace_id: str,
        work_package_id: str,
        relative_path: str,
        revision: int,
        content_hash: str,
        expected_last_processed_revision: int,
        expected_last_processed_hash: str,
        expected_authorization_baseline_required: bool,
    ) -> None:
        with self.transaction() as db:
            self._mark_document_processed_locked(
                db,
                project_id=project_id,
                owner_user_id=owner_user_id,
                workspace_id=workspace_id,
                work_package_id=work_package_id,
                relative_path=relative_path,
                revision=revision,
                content_hash=content_hash,
                expected_last_processed_revision=(
                    expected_last_processed_revision
                ),
                expected_last_processed_hash=(
                    expected_last_processed_hash
                ),
                expected_authorization_baseline_required=(
                    expected_authorization_baseline_required
                ),
            )

    def load_llm_shard(
        self,
        *,
        shard_id: str,
        processing_unit_id: str,
        owner_user_id: str,
        workspace_id: str,
        project_id: str,
        projection_digest: str,
        phase: str,
        operation_id: str,
        candidate_digest: str,
    ) -> dict[str, Any] | None:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                "SELECT * FROM llm_shards WHERE shard_id=?",
                (shard_id,),
            ).fetchone()
        if row is None:
            return None
        expected = (
            processing_unit_id,
            owner_user_id,
            workspace_id,
            project_id,
            projection_digest,
            phase,
            operation_id,
            candidate_digest,
        )
        actual = tuple(
            str(row[field])
            for field in (
                "processing_unit_id",
                "owner_user_id",
                "workspace_id",
                "project_id",
                "projection_digest",
                "phase",
                "operation_id",
                "candidate_digest",
            )
        )
        if actual != expected:
            raise PublicProjectWorkProgressConflict(
                "progress_llm_shard_identity_conflict"
            )
        result = json.loads(str(row["result_json"]))
        if not isinstance(result, dict):
            raise PublicProjectWorkProgressConflict(
                "progress_llm_shard_result_invalid"
            )
        return result

    def record_llm_shard(
        self,
        *,
        shard_id: str,
        processing_unit_id: str,
        owner_user_id: str,
        workspace_id: str,
        project_id: str,
        projection_digest: str,
        phase: str,
        operation_id: str,
        candidate_digest: str,
        result: Mapping[str, Any],
    ) -> dict[str, Any]:
        if not shard_id or not processing_unit_id or not operation_id:
            raise ValueError("progress_llm_shard_identity_required")
        result_json = canonical_json(result)
        with self.transaction() as db:
            current = db.execute(
                "SELECT * FROM llm_shards WHERE shard_id=?",
                (shard_id,),
            ).fetchone()
            if current is None:
                db.execute(
                    """INSERT INTO llm_shards(
                           shard_id, processing_unit_id, owner_user_id,
                           workspace_id, project_id, projection_digest,
                           phase, operation_id, candidate_digest,
                           result_json, created_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        shard_id,
                        processing_unit_id,
                        owner_user_id,
                        workspace_id,
                        project_id,
                        projection_digest,
                        phase,
                        operation_id,
                        candidate_digest,
                        result_json,
                        now_iso(),
                    ),
                )
                return dict(result)
        replay = self.load_llm_shard(
            shard_id=shard_id,
            processing_unit_id=processing_unit_id,
            owner_user_id=owner_user_id,
            workspace_id=workspace_id,
            project_id=project_id,
            projection_digest=projection_digest,
            phase=phase,
            operation_id=operation_id,
            candidate_digest=candidate_digest,
        )
        if replay is None or canonical_json(replay) != result_json:
            raise PublicProjectWorkProgressConflict(
                "progress_llm_shard_result_conflict"
            )
        return replay

    def discard_llm_shard(
        self,
        *,
        shard_id: str,
        processing_unit_id: str,
        owner_user_id: str,
        workspace_id: str,
        project_id: str,
        projection_digest: str,
        phase: str,
        operation_id: str,
        candidate_digest: str,
    ) -> bool:
        """Discard only the exact cached shard that failed final validation."""

        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM llm_shards WHERE shard_id=?",
                (shard_id,),
            ).fetchone()
            if row is None:
                return False
            expected = (
                processing_unit_id,
                owner_user_id,
                workspace_id,
                project_id,
                projection_digest,
                phase,
                operation_id,
                candidate_digest,
            )
            actual = tuple(
                str(row[field])
                for field in (
                    "processing_unit_id",
                    "owner_user_id",
                    "workspace_id",
                    "project_id",
                    "projection_digest",
                    "phase",
                    "operation_id",
                    "candidate_digest",
                )
            )
            if actual != expected:
                raise PublicProjectWorkProgressConflict(
                    "progress_llm_shard_identity_conflict"
                )
            deleted = db.execute(
                "DELETE FROM llm_shards WHERE shard_id=?",
                (shard_id,),
            ).rowcount
        return deleted == 1

    def record_processing_effects(
        self,
        *,
        processing_unit_id: str,
        owner_user_id: str,
        workspace_id: str,
        project_id: str,
        source_kind: str,
        source_ref_id: str,
        source_revision: str,
        source_hash: str,
        projection_digest: str,
        outbox_messages: Sequence[Mapping[str, Any]] = (),
        document_cursors: Sequence[Mapping[str, Any]] = (),
        no_op_reason: str = "",
    ) -> list[dict[str, Any]]:
        if not processing_unit_id or not projection_digest:
            raise ValueError("progress_processing_identity_required")
        prepared = [
            self._prepare_outbox_message(
                processing_unit_id=processing_unit_id,
                owner_user_id=owner_user_id,
                workspace_id=workspace_id,
                project_id=project_id,
                message=item,
            )
            for item in outbox_messages
        ]
        if len({item["outbox_id"] for item in prepared}) != len(prepared):
            raise ValueError("progress_outbox_message_duplicate")
        receipts = [item["receipt"] for item in prepared]
        if not receipts:
            reason = str(no_op_reason).strip()
            if not reason:
                raise ValueError("progress_processing_no_op_reason_required")
            receipts = [
                {
                    "receipt_schema": PROGRESS_EFFECT_SCHEMA,
                    "processing_unit_id": processing_unit_id,
                    "effect_kind": "durable_no_op",
                    "reason": reason[:500],
                }
            ]
        receipts = sorted(receipts, key=canonical_json)
        receipts_json = canonical_json(receipts)
        completed_at_epoch = int(time.time())
        with self.transaction() as db:
            current = db.execute(
                "SELECT * FROM processing_units WHERE processing_unit_id=?",
                (processing_unit_id,),
            ).fetchone()
            if current is not None:
                self._require_processing_identity(
                    current,
                    owner_user_id=owner_user_id,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    source_kind=source_kind,
                    source_ref_id=source_ref_id,
                    source_revision=source_revision,
                    source_hash=source_hash,
                    projection_digest=projection_digest,
                )
                db.execute(
                    "DELETE FROM llm_shards WHERE processing_unit_id=?",
                    (processing_unit_id,),
                )
                return list(json.loads(str(current["receipts_json"])))
            db.execute(
                """INSERT INTO processing_units(
                       processing_unit_id, owner_user_id, workspace_id,
                       project_id, source_kind, source_ref_id,
                       source_revision, source_hash, projection_digest,
                       receipts_json, completed_at_epoch
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    processing_unit_id,
                    owner_user_id,
                    workspace_id,
                    project_id,
                    source_kind,
                    source_ref_id,
                    source_revision,
                    source_hash,
                    projection_digest,
                    receipts_json,
                    completed_at_epoch,
                ),
            )
            for item in prepared:
                db.execute(
                    """INSERT INTO progress_outbox(
                           outbox_id, message_kind, message_id, project_id,
                           processing_unit_id, owner_user_id, workspace_id,
                           payload_hash, payload_json,
                           authority_acl_version,
                           authority_lifecycle_epoch,
                           authority_catalog_revision,
                           authority_grant_revision, status, attempt_count,
                           retry_after_epoch, lease_token,
                           lease_expires_at_epoch, last_error,
                           terminal_status, terminal_receipt_json,
                           terminal_at_epoch
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',0,0,'',0,
                                '','','{}',0)""",
                    item["row"],
                )
            for cursor in document_cursors:
                if set(cursor) != {
                    "work_package_id",
                    "relative_path",
                    "revision",
                    "content_hash",
                    "expected_last_processed_revision",
                    "expected_last_processed_hash",
                    "expected_authorization_baseline_required",
                }:
                    raise ValueError("progress_document_cursor_fields_invalid")
                self._mark_document_processed_locked(
                    db,
                    project_id=project_id,
                    owner_user_id=owner_user_id,
                    workspace_id=workspace_id,
                    work_package_id=str(cursor["work_package_id"]),
                    relative_path=str(cursor["relative_path"]),
                    revision=int(cursor["revision"]),
                    content_hash=str(cursor["content_hash"]),
                    expected_last_processed_revision=int(
                        cursor["expected_last_processed_revision"]
                    ),
                    expected_last_processed_hash=str(
                        cursor["expected_last_processed_hash"]
                    ),
                    expected_authorization_baseline_required=bool(
                        cursor[
                            "expected_authorization_baseline_required"
                        ]
                    ),
                )
            db.execute(
                "DELETE FROM llm_shards WHERE processing_unit_id=?",
                (processing_unit_id,),
            )
            self._prune_terminal_locked(db, now_epoch=completed_at_epoch)
        return receipts

    def completed_processing_receipts(
        self,
        *,
        processing_unit_id: str,
        owner_user_id: str,
        workspace_id: str,
        project_id: str,
        source_kind: str,
        source_ref_id: str,
        source_revision: str,
        source_hash: str,
        projection_digest: str,
    ) -> list[dict[str, Any]] | None:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                "SELECT * FROM processing_units WHERE processing_unit_id=?",
                (processing_unit_id,),
            ).fetchone()
        if row is None:
            return None
        self._require_processing_identity(
            row,
            owner_user_id=owner_user_id,
            workspace_id=workspace_id,
            project_id=project_id,
            source_kind=source_kind,
            source_ref_id=source_ref_id,
            source_revision=source_revision,
            source_hash=source_hash,
            projection_digest=projection_digest,
        )
        return list(json.loads(str(row["receipts_json"])))

    def claim_due_outbox(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        limit: int = 32,
        now_epoch: int | None = None,
    ) -> list[dict[str, Any]]:
        current = int(time.time()) if now_epoch is None else int(now_epoch)
        claimed: list[dict[str, Any]] = []
        with self.transaction() as db:
            self._prune_terminal_locked(db, now_epoch=current)
            rows = db.execute(
                """SELECT * FROM progress_outbox
                   WHERE owner_user_id=? AND workspace_id=? AND (
                       (status IN ('pending','retryable','awaiting_receipt')
                        AND retry_after_epoch<=?)
                       OR (status='running' AND lease_expires_at_epoch<=?)
                   )
                   ORDER BY processing_unit_id, outbox_id LIMIT ?""",
                (
                    owner_user_id,
                    workspace_id,
                    current,
                    current,
                    max(1, min(int(limit), 100)),
                ),
            ).fetchall()
            for row in rows:
                lease_token = stable_id(
                    "progress-outbox-lease",
                    f"{row['outbox_id']}:{current}:{time.time_ns()}",
                )
                changed = db.execute(
                    """UPDATE progress_outbox SET status='running',
                           attempt_count=attempt_count+1, lease_token=?,
                           lease_expires_at_epoch=?, last_error=''
                       WHERE outbox_id=? AND (
                           (status IN ('pending','retryable','awaiting_receipt')
                            AND retry_after_epoch<=?)
                           OR (status='running' AND lease_expires_at_epoch<=?)
                       )""",
                    (
                        lease_token,
                        current + OUTBOX_LEASE_SECONDS,
                        row["outbox_id"],
                        current,
                        current,
                    ),
                ).rowcount
                if changed != 1:
                    continue
                claimed_row = db.execute(
                    "SELECT * FROM progress_outbox WHERE outbox_id=?",
                    (row["outbox_id"],),
                ).fetchone()
                if claimed_row is not None:
                    claimed.append(public_outbox(claimed_row))
        return claimed

    def mark_outbox_awaiting_receipt(
        self,
        *,
        outbox_id: str,
        lease_token: str,
        retry_after_epoch: int,
    ) -> None:
        with self.transaction() as db:
            changed = db.execute(
                """UPDATE progress_outbox SET status='awaiting_receipt',
                       retry_after_epoch=?, lease_token='',
                       lease_expires_at_epoch=0, last_error=''
                   WHERE outbox_id=? AND status='running' AND lease_token=?""",
                (
                    max(0, int(retry_after_epoch)),
                    outbox_id,
                    lease_token,
                ),
            ).rowcount
            if changed != 1:
                raise PublicProjectWorkProgressConflict(
                    "progress_outbox_lease_lost"
                )

    def defer_outbox(
        self,
        *,
        outbox_id: str,
        lease_token: str,
        reason: str,
        retry_after_epoch: int,
    ) -> None:
        with self.transaction() as db:
            changed = db.execute(
                """UPDATE progress_outbox SET status='retryable',
                       retry_after_epoch=?, lease_token='',
                       lease_expires_at_epoch=0, last_error=?
                   WHERE outbox_id=? AND status='running' AND lease_token=?""",
                (
                    max(0, int(retry_after_epoch)),
                    str(reason)[:500],
                    outbox_id,
                    lease_token,
                ),
            ).rowcount
            if changed != 1:
                raise PublicProjectWorkProgressConflict(
                    "progress_outbox_lease_lost"
                )

    def suspend_outbox(
        self,
        *,
        outbox_id: str,
        lease_token: str,
        reason: str,
    ) -> None:
        with self.transaction() as db:
            changed = db.execute(
                """UPDATE progress_outbox SET status='suspended',
                       retry_after_epoch=0, lease_token='',
                       lease_expires_at_epoch=0, last_error=?
                   WHERE outbox_id=? AND status='running' AND lease_token=?""",
                (str(reason)[:500], outbox_id, lease_token),
            ).rowcount
            if changed != 1:
                raise PublicProjectWorkProgressConflict(
                    "progress_outbox_lease_lost"
                )

    def suspend_workspace_outbox(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        reason: str,
    ) -> int:
        with self.transaction() as db:
            return int(
                db.execute(
                    """UPDATE progress_outbox SET status='suspended',
                           retry_after_epoch=0, lease_token='',
                           lease_expires_at_epoch=0, last_error=?
                       WHERE owner_user_id=? AND workspace_id=?
                         AND status IN (
                             'pending','retryable','awaiting_receipt','running'
                         )""",
                    (str(reason)[:500], owner_user_id, workspace_id),
                ).rowcount
            )

    def suspended_outbox(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
    ) -> list[dict[str, Any]]:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                """SELECT * FROM progress_outbox
                   WHERE owner_user_id=? AND workspace_id=?
                     AND status='suspended'
                   ORDER BY processing_unit_id, outbox_id""",
                (owner_user_id, workspace_id),
            ).fetchall()
        return [public_outbox(row) for row in rows]

    def terminalize_workspace_outbox(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        reason: str,
    ) -> int:
        receipt = {
            "status": "conflict",
            "reason": str(reason)[:500],
            "local_authority_rejection": True,
        }
        with self.transaction() as db:
            return int(
                db.execute(
                    """UPDATE progress_outbox SET status='terminal',
                           retry_after_epoch=0, lease_token='',
                           lease_expires_at_epoch=0, last_error='',
                           terminal_status='conflict',
                           terminal_receipt_json=?, terminal_at_epoch=?
                       WHERE owner_user_id=? AND workspace_id=?
                         AND status IN (
                             'pending','retryable','awaiting_receipt',
                             'running','suspended'
                         )""",
                    (
                        canonical_json(receipt),
                        int(time.time()),
                        owner_user_id,
                        workspace_id,
                    ),
                ).rowcount
            )

    def clear_workspace_authority_state(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
    ) -> int:
        removed = 0
        with self.transaction() as db:
            for table in (
                "attention_items",
                "document_sources",
                "local_tombstones",
            ):
                removed += int(
                    db.execute(
                        f"""DELETE FROM {table}
                            WHERE user_id=? AND workspace_id=?""",
                        (owner_user_id, workspace_id),
                    ).rowcount
                )
        return removed

    def rebind_suspended_outbox(
        self,
        *,
        outbox_id: str,
    ) -> bool:
        with self.transaction() as db:
            return bool(
                db.execute(
                    """UPDATE progress_outbox SET status='pending',
                           retry_after_epoch=0, last_error=''
                       WHERE outbox_id=? AND status='suspended'""",
                    (outbox_id,),
                ).rowcount
            )

    def terminalize_suspended_outbox(
        self,
        *,
        outbox_id: str,
        reason: str,
    ) -> bool:
        receipt = {
            "status": "conflict",
            "reason": str(reason)[:500],
            "local_authority_rejection": True,
        }
        with self.transaction() as db:
            return bool(
                db.execute(
                    """UPDATE progress_outbox SET status='terminal',
                           retry_after_epoch=0, lease_token='',
                           lease_expires_at_epoch=0, last_error='',
                           terminal_status='conflict',
                           terminal_receipt_json=?, terminal_at_epoch=?
                       WHERE outbox_id=? AND status='suspended'""",
                    (
                        canonical_json(receipt),
                        int(time.time()),
                        outbox_id,
                    ),
                ).rowcount
            )

    def mark_outbox_terminal(
        self,
        *,
        outbox_id: str,
        lease_token: str,
        terminal_status: str,
        receipt: Mapping[str, Any],
    ) -> None:
        if terminal_status not in {
            "accepted",
            "rejected",
            "conflict",
        }:
            raise ValueError("progress_terminal_status_invalid")
        receipt_json = canonical_json(receipt)
        terminal_at_epoch = int(time.time())
        with self.transaction() as db:
            changed = db.execute(
                """UPDATE progress_outbox SET status='terminal',
                       retry_after_epoch=0, lease_token='',
                       lease_expires_at_epoch=0, last_error='',
                       terminal_status=?, terminal_receipt_json=?,
                       terminal_at_epoch=?
                   WHERE outbox_id=? AND status='running' AND lease_token=?""",
                (
                    terminal_status,
                    receipt_json,
                    terminal_at_epoch,
                    outbox_id,
                    lease_token,
                ),
            ).rowcount
            if changed != 1:
                raise PublicProjectWorkProgressConflict(
                    "progress_outbox_lease_lost"
                )

    def due_summary(
        self,
        owner_user_id: str,
        workspace_id: str,
        *,
        now_epoch: int | None = None,
        origin_window_id_hash: str | None = None,
        excluded_origin_window_id_hashes: Sequence[str] = (),
    ) -> dict[str, dict[str, int]]:
        current = int(time.time()) if now_epoch is None else int(now_epoch)
        origin_filter, origin_parameters = route_job_origin_filter(
            origin_window_id_hash,
            excluded_origin_window_id_hashes,
        )
        with closing(open_runtime_sqlite(self.db_path)) as db:
            jobs = db.execute(
                f"""SELECT
                       SUM(CASE
                           WHEN (status IN ('pending','retryable')
                                 AND retry_after_epoch<=?)
                             OR (status='running'
                                 AND lease_expires_at_epoch<=?)
                           THEN 1 ELSE 0
                       END) AS count,
                       MIN(CASE
                           WHEN status='running' THEN lease_expires_at_epoch
                           ELSE retry_after_epoch
                       END) AS next_due_at_epoch
                   FROM route_jobs
                   WHERE owner_user_id=? AND workspace_id=?
                     AND status IN ('pending','retryable','running')
                     {origin_filter}""",
                (
                    current,
                    current,
                    owner_user_id,
                    workspace_id,
                    *origin_parameters,
                ),
            ).fetchone()
            outbox = db.execute(
                """SELECT
                       SUM(CASE
                           WHEN (status IN (
                                     'pending','retryable','awaiting_receipt'
                                 ) AND retry_after_epoch<=?)
                             OR (status='running'
                                 AND lease_expires_at_epoch<=?)
                           THEN 1 ELSE 0
                       END) AS count,
                       MIN(CASE
                           WHEN status='running' THEN lease_expires_at_epoch
                           ELSE retry_after_epoch
                       END) AS next_due_at_epoch
                   FROM progress_outbox
                   WHERE owner_user_id=? AND workspace_id=?
                     AND status IN (
                         'pending','retryable','awaiting_receipt','running'
                     )""",
                (current, current, owner_user_id, workspace_id),
            ).fetchone()
        return {
            "route_jobs": {
                "count": int(jobs["count"] if jobs and jobs["count"] else 0),
                "next_due_at_epoch": int(
                    jobs["next_due_at_epoch"]
                    if jobs and jobs["next_due_at_epoch"] is not None
                    else 0
                ),
            },
            "outbox": {
                "count": int(
                    outbox["count"] if outbox and outbox["count"] else 0
                ),
                "next_due_at_epoch": int(
                    outbox["next_due_at_epoch"]
                    if outbox and outbox["next_due_at_epoch"] is not None
                    else 0
                ),
            },
        }

    def schema_tables(self) -> list[str]:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name NOT LIKE 'sqlite_%'
                   ORDER BY name"""
            ).fetchall()
        return [str(row["name"]) for row in rows]

    def schema_columns(self) -> dict[str, tuple[str, ...]]:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            return {
                table: tuple(
                    str(row["name"])
                    for row in db.execute(
                        f'PRAGMA table_info("{table}")'
                    ).fetchall()
                )
                for table in sorted(LOCAL_PROGRESS_TABLES)
            }

    def health(self) -> dict[str, Any]:
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            journal_mode = str(
                db.execute("PRAGMA journal_mode").fetchone()[0]
            ).casefold()
            foreign_keys = int(
                db.execute("PRAGMA foreign_keys").fetchone()[0]
            )
            schema = db.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()
        return {
            "status": "ok",
            "storage_plane": "local_durable_wal",
            "database": "runtime/public-project-work-progress/control.sqlite3",
            "schema_version": str(schema["value"] if schema else ""),
            "journal_mode": journal_mode,
            "foreign_keys": bool(foreign_keys),
            "tables": self.schema_tables(),
        }

    def _prepare_outbox_message(
        self,
        *,
        processing_unit_id: str,
        owner_user_id: str,
        workspace_id: str,
        project_id: str,
        message: Mapping[str, Any],
    ) -> dict[str, Any]:
        message_kind = str(message.get("message_kind", "")).strip()
        if message_kind not in OUTBOX_MESSAGE_KINDS:
            raise ValueError("progress_outbox_message_kind_invalid")
        payload = message.get("payload")
        if not isinstance(payload, Mapping):
            raise ValueError("progress_outbox_payload_required")
        payload_value = dict(payload)
        message_id_field = (
            "proposal_id"
            if message_kind == "catalog_proposal"
            else "observation_id"
        )
        message_id = str(payload_value.get(message_id_field, "")).strip()
        payload_hash = str(payload_value.get("payload_hash", "")).strip()
        if not message_id or not payload_hash:
            raise ValueError("progress_outbox_identity_required")
        if str(payload_value.get("project_id", project_id)) != project_id:
            raise ValueError("progress_outbox_project_mismatch")
        authority_values: list[int] = []
        for field in (
            "authority_acl_version",
            "authority_lifecycle_epoch",
            "authority_catalog_revision",
            "authority_grant_revision",
        ):
            value = message.get(field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"progress_outbox_{field}_invalid")
            authority_values.append(value)
        outbox_id = stable_id(
            "progress-outbox",
            f"{message_kind}:{message_id}:{payload_hash}",
        )
        receipt = {
            "receipt_schema": PROGRESS_EFFECT_SCHEMA,
            "processing_unit_id": processing_unit_id,
            "effect_kind": "durable_outbox",
            "outbox_id": outbox_id,
            "message_kind": message_kind,
            "message_id": message_id,
            "payload_hash": payload_hash,
        }
        return {
            "outbox_id": outbox_id,
            "receipt": receipt,
            "row": (
                outbox_id,
                message_kind,
                message_id,
                project_id,
                processing_unit_id,
                owner_user_id,
                workspace_id,
                payload_hash,
                canonical_json(payload_value),
                *authority_values,
            ),
        }

    def _require_processing_identity(
        self,
        row: sqlite3.Row,
        *,
        owner_user_id: str,
        workspace_id: str,
        project_id: str,
        source_kind: str,
        source_ref_id: str,
        source_revision: str,
        source_hash: str,
        projection_digest: str,
    ) -> None:
        expected = (
            owner_user_id,
            workspace_id,
            project_id,
            source_kind,
            source_ref_id,
            source_revision,
            source_hash,
            projection_digest,
        )
        actual = tuple(
            str(row[field])
            for field in (
                "owner_user_id",
                "workspace_id",
                "project_id",
                "source_kind",
                "source_ref_id",
                "source_revision",
                "source_hash",
                "projection_digest",
            )
        )
        if actual != expected:
            raise PublicProjectWorkProgressConflict(
                "progress_processing_unit_identity_conflict"
            )

    def _set_tombstone_locked(
        self,
        db: sqlite3.Connection,
        *,
        project_id: str,
        user_id: str,
        workspace_id: str,
        work_package_id: str,
        boundary_at: str,
        is_reactivated: bool,
    ) -> None:
        db.execute(
            """INSERT INTO local_tombstones(
                   project_id, user_id, workspace_id, work_package_id,
                   reactivation_boundary_at, is_reactivated
               ) VALUES(?,?,?,?,?,?)
               ON CONFLICT(
                   project_id, user_id, workspace_id, work_package_id
               ) DO UPDATE SET
                   reactivation_boundary_at=excluded.reactivation_boundary_at,
                   is_reactivated=excluded.is_reactivated""",
            (
                project_id,
                user_id,
                workspace_id,
                work_package_id,
                boundary_at,
                int(is_reactivated),
            ),
        )

    @staticmethod
    def _mark_document_processed_locked(
        db: sqlite3.Connection,
        *,
        project_id: str,
        owner_user_id: str,
        workspace_id: str,
        work_package_id: str,
        relative_path: str,
        revision: int,
        content_hash: str,
        expected_last_processed_revision: int,
        expected_last_processed_hash: str,
        expected_authorization_baseline_required: bool,
    ) -> None:
        changed = db.execute(
            """UPDATE document_sources
               SET last_processed_revision=?, last_processed_hash=?,
                   authorization_baseline_required=0
               WHERE project_id=? AND user_id=? AND workspace_id=?
                 AND work_package_id=? AND relative_path=?
                 AND observed_revision=? AND last_observed_hash=?
                 AND last_processed_revision=?
                 AND last_processed_hash=?
                 AND authorization_baseline_required=?""",
            (
                revision,
                content_hash,
                project_id,
                owner_user_id,
                workspace_id,
                work_package_id,
                relative_path,
                revision,
                content_hash,
                int(expected_last_processed_revision),
                expected_last_processed_hash,
                int(expected_authorization_baseline_required),
            ),
        ).rowcount
        if changed != 1:
            raise PublicProjectWorkProgressConflict(
                "progress_document_revision_conflict"
            )

    def _prune_terminal_locked(
        self,
        db: sqlite3.Connection,
        *,
        now_epoch: int | None = None,
    ) -> None:
        current = int(time.time()) if now_epoch is None else int(now_epoch)
        cutoff = current - TERMINAL_RETENTION_SECONDS
        db.execute(
            """DELETE FROM route_jobs
               WHERE status IN ('completed','discarded')
                 AND terminal_at_epoch>0 AND terminal_at_epoch<?""",
            (cutoff,),
        )
        db.execute(
            """DELETE FROM progress_outbox
               WHERE status='terminal' AND terminal_at_epoch>0
                 AND terminal_at_epoch<?""",
            (cutoff,),
        )
        db.execute(
            """DELETE FROM processing_units
               WHERE completed_at_epoch<? AND NOT EXISTS(
                   SELECT 1 FROM progress_outbox outbox
                   WHERE outbox.processing_unit_id=
                         processing_units.processing_unit_id
               )""",
            (cutoff,),
        )


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def validate_window_route_job_payload(
    payload: Mapping[str, Any],
    *,
    workspace_id: str,
    event_source: str,
) -> None:
    window_id_hash = str(payload.get("window_id_hash", "")).strip()
    window_episode_id = str(payload.get("window_episode_id", "")).strip()
    generation = payload.get("activity_generation")
    high_watermark = payload.get("inbox_high_watermark")
    slice_available = payload.get("conversation_slice_available")
    inbox_ref_id = str(payload.get("inbox_ref_id", "")).strip()
    active_operation_count = payload.get("active_operation_count")
    silence_seconds = payload.get("silence_seconds")
    threshold_seconds = payload.get("threshold_seconds")
    repeat_interval_seconds = payload.get("repeat_interval_seconds")
    repeat_index = payload.get("repeat_index")
    if (
        event_source != "sidecar_window_activity_tracker"
        or payload.get("schema_version")
        != "agent_window_long_silence_observed.v4"
        or payload.get("raw_text_included") is not False
        or str(payload.get("workspace_id", "")) != workspace_id
        or payload.get("window_identity_reliable") is not True
        or not window_id_hash
        or not window_episode_id
        or not str(payload.get("silence_period_id_hash", "")).strip()
        or isinstance(active_operation_count, bool)
        or not isinstance(active_operation_count, int)
        or active_operation_count != 0
        or isinstance(generation, bool)
        or not isinstance(generation, int)
        or generation < 1
        or isinstance(high_watermark, bool)
        or not isinstance(high_watermark, int)
        or high_watermark < 0
        or not isinstance(slice_available, bool)
        or isinstance(silence_seconds, bool)
        or not isinstance(silence_seconds, int)
        or isinstance(threshold_seconds, bool)
        or not isinstance(threshold_seconds, int)
        or isinstance(repeat_interval_seconds, bool)
        or not isinstance(repeat_interval_seconds, int)
        or isinstance(repeat_index, bool)
        or not isinstance(repeat_index, int)
        or threshold_seconds < 1
        or silence_seconds < threshold_seconds
        or repeat_interval_seconds < 1
        or repeat_index < 0
    ):
        raise ValueError("progress_window_route_job_boundary_invalid")
    if slice_available:
        if not inbox_ref_id or high_watermark < 1:
            raise ValueError("progress_window_route_job_slice_invalid")
    elif inbox_ref_id or high_watermark != 0:
        raise ValueError("progress_window_route_job_no_slice_invalid")


def normalize_route_job_origin_selectors(
    origin_window_id_hash: str | None,
    excluded_origin_window_id_hashes: Sequence[str],
) -> tuple[str, tuple[str, ...]]:
    exact = str(origin_window_id_hash or "").strip()
    if origin_window_id_hash is not None and not exact:
        raise ValueError("origin_window_id_hash_invalid")
    if isinstance(excluded_origin_window_id_hashes, (str, bytes)):
        raise ValueError("excluded_origin_window_id_hashes_invalid")
    excluded = tuple(
        dict.fromkeys(
            str(item).strip() for item in excluded_origin_window_id_hashes
        )
    )
    if (
        any(not item for item in excluded)
        or len(excluded) > 128
        or (exact and exact in excluded)
    ):
        raise ValueError("excluded_origin_window_id_hashes_invalid")
    return exact, excluded


def route_job_origin_filter(
    origin_window_id_hash: str | None,
    excluded_origin_window_id_hashes: Sequence[str],
) -> tuple[str, tuple[Any, ...]]:
    exact, excluded = normalize_route_job_origin_selectors(
        origin_window_id_hash,
        excluded_origin_window_id_hashes,
    )
    origin_expression = (
        "CASE WHEN event_action='agent_window_long_silence_observed' "
        "AND CAST(COALESCE(json_extract(payload_json, "
        "'$.activity_generation'), 0) AS INTEGER)>0 "
        "THEN COALESCE(json_extract(payload_json, '$.window_id_hash'), '') "
        "ELSE '' END"
    )
    clauses: list[str] = []
    parameters: list[Any] = []
    if exact:
        clauses.append(f"({origin_expression})=?")
        parameters.append(exact)
    if excluded:
        placeholders = ",".join("?" for _ in excluded)
        clauses.append(
            f"({origin_expression}) NOT IN ({placeholders})"
        )
        parameters.extend(excluded)
    return (
        (" AND " + " AND ".join(clauses)) if clauses else "",
        tuple(parameters),
    )


def public_job(row: sqlite3.Row) -> dict[str, Any]:
    payload = json.loads(str(row["payload_json"]))
    activity_generation = (
        int(payload.get("activity_generation", 0) or 0)
        if str(row["event_action"]) == WINDOW_LONG_SILENCE_EVENT
        else 0
    )
    origin_window_id_hash = (
        str(payload.get("window_id_hash", "")).strip()
        if activity_generation > 0
        else ""
    )
    return {
        "job_id": str(row["job_id"]),
        "owner_user_id": str(row["owner_user_id"]),
        "workspace_id": str(row["workspace_id"]),
        "event_action": str(row["event_action"]),
        "event_source": str(row["event_source"]),
        "event_created_at": str(row["event_created_at"]),
        "payload": payload,
        "origin_window_id_hash": origin_window_id_hash,
        "activity_generation": activity_generation,
        "status": str(row["status"]),
        "retry_after_epoch": int(row["retry_after_epoch"]),
        "lease_token": str(row["lease_token"]),
        "lease_expires_at_epoch": int(row["lease_expires_at_epoch"]),
    }


def public_outbox(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "outbox_schema": PROGRESS_OUTBOX_SCHEMA,
        "outbox_id": str(row["outbox_id"]),
        "message_kind": str(row["message_kind"]),
        "message_id": str(row["message_id"]),
        "project_id": str(row["project_id"]),
        "processing_unit_id": str(row["processing_unit_id"]),
        "payload_hash": str(row["payload_hash"]),
        "payload": json.loads(str(row["payload_json"])),
        "authority_acl_version": int(row["authority_acl_version"]),
        "authority_lifecycle_epoch": int(
            row["authority_lifecycle_epoch"]
        ),
        "authority_catalog_revision": int(
            row["authority_catalog_revision"]
        ),
        "authority_grant_revision": int(row["authority_grant_revision"]),
        "status": str(row["status"]),
        "attempt_count": int(row["attempt_count"]),
        "lease_token": str(row["lease_token"]),
        "lease_expires_at_epoch": int(row["lease_expires_at_epoch"]),
        "last_error": str(row["last_error"]),
        "terminal_status": str(row["terminal_status"]),
        "terminal_receipt": json.loads(str(row["terminal_receipt_json"])),
    }


SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS schema_meta(
           key TEXT PRIMARY KEY,
           value TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS attention_items(
           project_id TEXT NOT NULL,
           user_id TEXT NOT NULL,
           workspace_id TEXT NOT NULL,
           work_package_id TEXT NOT NULL,
           PRIMARY KEY(
               project_id, user_id, workspace_id, work_package_id
           )
       )""",
    """CREATE TABLE IF NOT EXISTS route_jobs(
           job_id TEXT PRIMARY KEY,
           owner_user_id TEXT NOT NULL,
           workspace_id TEXT NOT NULL,
           event_action TEXT NOT NULL,
           event_source TEXT NOT NULL,
           event_created_at TEXT NOT NULL,
           payload_json TEXT NOT NULL,
           status TEXT NOT NULL,
           retry_after_epoch INTEGER NOT NULL,
           lease_token TEXT NOT NULL,
           lease_expires_at_epoch INTEGER NOT NULL,
           terminal_at_epoch INTEGER NOT NULL
       )""",
    """CREATE INDEX IF NOT EXISTS idx_progress_jobs_due
       ON route_jobs(
           owner_user_id, workspace_id, status,
           retry_after_epoch, event_created_at
       )""",
    """CREATE TABLE IF NOT EXISTS document_sources(
           project_id TEXT NOT NULL,
           user_id TEXT NOT NULL,
           workspace_id TEXT NOT NULL,
           work_package_id TEXT NOT NULL,
           relative_path TEXT NOT NULL,
           observed_revision INTEGER NOT NULL,
           last_observed_hash TEXT NOT NULL,
           last_processed_revision INTEGER NOT NULL,
           last_processed_hash TEXT NOT NULL,
           authorization_baseline_required INTEGER NOT NULL,
           PRIMARY KEY(
               project_id, user_id, workspace_id,
               work_package_id, relative_path
           )
       )""",
    """CREATE TABLE IF NOT EXISTS processing_units(
           processing_unit_id TEXT PRIMARY KEY,
           owner_user_id TEXT NOT NULL,
           workspace_id TEXT NOT NULL,
           project_id TEXT NOT NULL,
           source_kind TEXT NOT NULL,
           source_ref_id TEXT NOT NULL,
           source_revision TEXT NOT NULL,
           source_hash TEXT NOT NULL,
           projection_digest TEXT NOT NULL,
           receipts_json TEXT NOT NULL,
           completed_at_epoch INTEGER NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS llm_shards(
           shard_id TEXT PRIMARY KEY,
           processing_unit_id TEXT NOT NULL,
           owner_user_id TEXT NOT NULL,
           workspace_id TEXT NOT NULL,
           project_id TEXT NOT NULL,
           projection_digest TEXT NOT NULL,
           phase TEXT NOT NULL,
           operation_id TEXT NOT NULL,
           candidate_digest TEXT NOT NULL,
           result_json TEXT NOT NULL,
           created_at TEXT NOT NULL,
           UNIQUE(processing_unit_id, phase, candidate_digest)
       )""",
    """CREATE INDEX IF NOT EXISTS idx_progress_llm_shards_unit
       ON llm_shards(processing_unit_id, phase)""",
    """CREATE TABLE IF NOT EXISTS progress_outbox(
           outbox_id TEXT PRIMARY KEY,
           message_kind TEXT NOT NULL,
           message_id TEXT NOT NULL,
           project_id TEXT NOT NULL,
           processing_unit_id TEXT NOT NULL,
           owner_user_id TEXT NOT NULL,
           workspace_id TEXT NOT NULL,
           payload_hash TEXT NOT NULL,
           payload_json TEXT NOT NULL,
           authority_acl_version INTEGER NOT NULL,
           authority_lifecycle_epoch INTEGER NOT NULL,
           authority_catalog_revision INTEGER NOT NULL,
           authority_grant_revision INTEGER NOT NULL,
           status TEXT NOT NULL,
           attempt_count INTEGER NOT NULL,
           retry_after_epoch INTEGER NOT NULL,
           lease_token TEXT NOT NULL,
           lease_expires_at_epoch INTEGER NOT NULL,
           last_error TEXT NOT NULL,
           terminal_status TEXT NOT NULL,
           terminal_receipt_json TEXT NOT NULL,
           terminal_at_epoch INTEGER NOT NULL,
           UNIQUE(message_kind, message_id, payload_hash),
           FOREIGN KEY(processing_unit_id)
               REFERENCES processing_units(processing_unit_id)
               ON DELETE CASCADE
       )""",
    """CREATE INDEX IF NOT EXISTS idx_progress_outbox_due
       ON progress_outbox(
           owner_user_id, workspace_id, status,
           retry_after_epoch, processing_unit_id
       )""",
    """CREATE TABLE IF NOT EXISTS local_tombstones(
           project_id TEXT NOT NULL,
           user_id TEXT NOT NULL,
           workspace_id TEXT NOT NULL,
           work_package_id TEXT NOT NULL,
           reactivation_boundary_at TEXT NOT NULL,
           is_reactivated INTEGER NOT NULL,
           PRIMARY KEY(
               project_id, user_id, workspace_id, work_package_id
           )
       )""",
)


__all__ = [
    "LOCAL_PROGRESS_SCHEMA_VERSION",
    "LOCAL_PROGRESS_TABLES",
    "OUTBOX_MESSAGE_KINDS",
    "PublicProjectWorkProgressConflict",
    "PublicProjectWorkProgressStorageError",
    "PublicProjectWorkProgressStore",
    "canonical_json",
]
