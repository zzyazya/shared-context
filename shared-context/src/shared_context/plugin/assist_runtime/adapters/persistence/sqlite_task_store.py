from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterator, Mapping, Sequence

from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.storage import process_file_lock
from shared_context.contracts.sqlite_runtime import (
    assert_exact_runtime_sqlite_schema,
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
    secure_checkpoint_runtime_sqlite,
)
from shared_context.contracts.utils import sha256_text

from ...domain._validation import (
    AssistDomainError,
    opaque_id,
    positive_int,
    sha256_digest,
)
from ...domain.attention_policy import TaskAttentionPolicy
from ...domain.ledger import LedgerEntry
from ...domain.receipts import (
    MutationSummary,
    TaskReceipt,
    task_receipt_from_dict,
)
from ...domain.task_aggregate import AssistTaskAggregate
from ...ports.task_store import (
    AssistIdempotencyConflict,
    AssistRevisionConflict,
    AssistTaskConflict,
    AssistTaskNotFound,
    CommitResult,
    DecisionRequest,
    MutationRequest,
    RequestReceipt,
)


ASSIST_RUNTIME_SCHEMA_VERSION = "assist_runtime_local.v13"
ASSIST_RUNTIME_TABLES = frozenset(
    {
        "schema_meta",
        "assist_tasks",
        "task_lifecycle_fences",
        "host_task_bindings",
        "context_ledger",
        "task_receipts",
        "request_receipts",
    }
)
ASSIST_RUNTIME_TABLE_COLUMNS = {
    "schema_meta": ("key", "value"),
    "assist_tasks": (
        "task_id",
        "task_generation",
        "task_revision",
        "status",
        "aggregate_json",
        "created_at",
        "updated_at",
        "updated_at_epoch",
    ),
    "task_lifecycle_fences": (
        "task_id",
        "last_generation",
        "last_observed_order",
    ),
    "host_task_bindings": (
        "agent_name",
        "host_task_ref",
        "workspace_path_fingerprint",
        "task_id",
        "created_at",
        "updated_at",
    ),
    "context_ledger": (
        "task_id",
        "task_generation",
        "ledger_sequence",
        "entry_id",
        "aggregate_revision",
        "request_id",
        "evidence_binding_id",
        "evidence_claim_ref",
        "entry_json",
        "delivered_at",
    ),
    "task_receipts": (
        "receipt_id",
        "receipt_kind",
        "task_id",
        "task_generation",
        "aggregate_revision",
        "receipt_json",
        "pinned",
        "expires_at_epoch",
        "created_at",
    ),
    "request_receipts": (
        "request_id",
        "payload_hash",
        "operation",
        "task_id",
        "task_generation",
        "expected_task_revision",
        "committed_task_revision",
        "receipt_json",
        "created_at",
        "created_at_epoch",
    ),
}
DEFAULT_RECOVERY_WINDOW_SECONDS = 7 * 24 * 60 * 60
MAX_AGGREGATE_BYTES = 2_000_000
MAX_REQUEST_RECEIPT_BYTES = 2_400_000
CHECKPOINT_GUARD_STRIPES = 256


class SQLiteAssistTaskStore:
    """Final durable authority for task-local assist state.

    Every mutation is one ``BEGIN IMMEDIATE`` transaction containing the
    aggregate CAS, ledger rows, task receipts, and the sole replay receipt.
    Aggregate-less Hook decisions use that same receipt table, so a request id
    cannot race between an earlier no-op and a later mutation.  There
    is deliberately no legacy schema reader and no in-memory authority path.
    """

    def __init__(self, paths: ContextPaths | Path):
        self.paths = (
            paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        )
        self.runtime_root = self.paths.runtime / "assist-runtime"
        self.db_path = self.runtime_root / "control.sqlite3"
        self.checkpoint_guard_root = self.runtime_root / "checkpoint-guards"
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        assert_exact_runtime_sqlite_schema(
            self.db_path,
            table_columns=ASSIST_RUNTIME_TABLE_COLUMNS,
            meta_table="schema_meta",
            schema_version=ASSIST_RUNTIME_SCHEMA_VERSION,
            reset_required_error="assist_runtime_schema_reset_required",
        )
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=SCHEMA_STATEMENTS,
            meta_table="schema_meta",
            schema_version=ASSIST_RUNTIME_SCHEMA_VERSION,
            reset_required_error="assist_runtime_schema_reset_required",
            foreign_keys=True,
        )
        if set(self.schema_tables()) != set(ASSIST_RUNTIME_TABLES):
            raise RuntimeError("assist_runtime_schema_reset_required")
        if self.schema_columns() != ASSIST_RUNTIME_TABLE_COLUMNS:
            raise RuntimeError("assist_runtime_schema_reset_required")

    def _checkpoint_guard_path(self, task_id: str) -> Path:
        selected_task_id = opaque_id(task_id, "task_id")
        digest = sha256_text(
            f"assist-checkpoint-guard:{selected_task_id}"
        ).split(":", 1)[-1]
        stripe = int(digest[:8], 16) % CHECKPOINT_GUARD_STRIPES
        return self.checkpoint_guard_root / f"stripe-{stripe:03d}.lock"

    @contextmanager
    def checkpoint_guard(
        self,
        task_id: str,
        *,
        timeout_seconds: float,
    ) -> Iterator[None]:
        """Serialize one task's pre-CAS checkpoint work across processes.

        A fixed stripe set bounds lock-path cardinality.  The protected code
        must re-read replay and aggregate revision after acquisition; this
        guard is deliberately not a replacement for the SQLite commit CAS.
        """

        timeout = float(timeout_seconds)
        if not math.isfinite(timeout) or timeout < 0.0:
            raise ValueError("assist_checkpoint_guard_timeout_invalid")
        with process_file_lock(
            self._checkpoint_guard_path(task_id),
            timeout=timeout,
        ):
            yield

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with runtime_sqlite_transaction(
            self.db_path,
            foreign_keys=True,
        ) as connection:
            yield connection

    def create(
        self,
        generation_base: AssistTaskAggregate,
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
        *,
        ledger_entries: Sequence[LedgerEntry],
        task_receipts: Sequence[TaskReceipt],
        summary: MutationSummary,
    ) -> CommitResult:
        entries = tuple(ledger_entries)
        receipts = tuple(task_receipts)
        self._validate_create(
            generation_base,
            aggregate,
            request,
            entries,
            receipts,
            summary,
        )
        with self.transaction() as db:
            replay = self._replay_locked(db, request)
            if replay is not None:
                return replay
            existing = self._load_locked(
                db, aggregate.task_id, aggregate.task_generation
            )
            if existing is not None:
                raise AssistTaskConflict("assist_task_already_exists")
            self._advance_generation_high_watermark_locked(
                db,
                task_id=aggregate.task_id,
                task_generation=aggregate.task_generation,
            )
            self._advance_observed_order_locked(db, request)
            self._insert_aggregate_locked(db, aggregate)
            self._insert_commit_children_locked(db, entries, receipts)
            receipt = self._insert_request_receipt_locked(
                db,
                aggregate=aggregate,
                request=request,
                summary=summary,
            )
        return CommitResult(aggregate=aggregate, receipt=receipt, replayed=False)

    def commit(
        self,
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
        *,
        ledger_entries: Sequence[LedgerEntry] = (),
        task_receipts: Sequence[TaskReceipt] = (),
        summary: MutationSummary,
    ) -> CommitResult:
        if request.expected_task_revision < 1:
            raise AssistDomainError("assist_commit_expected_revision_required")
        self._validate_request_aggregate_identity(aggregate, request)
        entries = tuple(ledger_entries)
        receipts = tuple(task_receipts)
        with self.transaction() as db:
            replay = self._replay_locked(db, request)
            if replay is not None:
                return replay
            current = self._load_locked(
                db, request.task_id, request.task_generation
            )
            if current is None:
                raise AssistTaskNotFound("assist_task_not_found")
            if current.task_revision != request.expected_task_revision:
                raise AssistRevisionConflict(
                    task_id=request.task_id,
                    task_generation=request.task_generation,
                    expected_revision=request.expected_task_revision,
                    current_revision=current.task_revision,
                )
            current.validate_successor(aggregate)
            self._validate_commit_children(
                current=current,
                aggregate=aggregate,
                request=request,
                ledger_entries=entries,
                task_receipts=receipts,
                summary=summary,
            )
            self._advance_observed_order_locked(db, request)
            changed = db.execute(
                """UPDATE assist_tasks
                   SET task_revision=?, status=?, aggregate_json=?,
                       updated_at=?, updated_at_epoch=?
                   WHERE task_id=? AND task_generation=?
                     AND task_revision=?""",
                (
                    aggregate.task_revision,
                    aggregate.status,
                    _aggregate_json(aggregate),
                    aggregate.updated_at,
                    _epoch(aggregate.updated_at),
                    aggregate.task_id,
                    aggregate.task_generation,
                    request.expected_task_revision,
                ),
            ).rowcount
            if changed != 1:
                row = db.execute(
                    """SELECT task_revision FROM assist_tasks
                       WHERE task_id=? AND task_generation=?""",
                    (aggregate.task_id, aggregate.task_generation),
                ).fetchone()
                raise AssistRevisionConflict(
                    task_id=aggregate.task_id,
                    task_generation=aggregate.task_generation,
                    expected_revision=request.expected_task_revision,
                    current_revision=int(row["task_revision"]) if row else 0,
                )
            self._insert_commit_children_locked(db, entries, receipts)
            request_receipt = self._insert_request_receipt_locked(
                db,
                aggregate=aggregate,
                request=request,
                summary=summary,
            )
        return CommitResult(
            aggregate=aggregate,
            receipt=request_receipt,
            replayed=False,
        )

    def record_observation(
        self,
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
        *,
        summary: MutationSummary,
    ) -> CommitResult:
        """Persist an idempotent Hook result without advancing revision.

        A clean turn-start or an irrelevant observable event is still an
        externally retried request.  Recording its exact result prevents a
        delayed retry from being re-evaluated against newer Bindings and
        changing an earlier no-op into a dirty transition.
        """

        if request.expected_task_revision < 1:
            raise AssistDomainError(
                "assist_observation_expected_revision_required"
            )
        self._validate_request_aggregate_identity(aggregate, request)
        self._validate_summary(summary, aggregate, (), ())
        with self.transaction() as db:
            replay = self._replay_locked(db, request)
            if replay is not None:
                return replay
            current = self._load_locked(
                db, request.task_id, request.task_generation
            )
            if current is None:
                raise AssistTaskNotFound("assist_task_not_found")
            if current.task_revision != request.expected_task_revision:
                raise AssistRevisionConflict(
                    task_id=request.task_id,
                    task_generation=request.task_generation,
                    expected_revision=request.expected_task_revision,
                    current_revision=current.task_revision,
                )
            if current != aggregate:
                raise AssistTaskConflict("assist_observation_snapshot_mismatch")
            self._advance_observed_order_locked(db, request)
            receipt = self._insert_request_receipt_locked(
                db,
                aggregate=current,
                request=request,
                summary=summary,
            )
        return CommitResult(
            aggregate=current,
            receipt=receipt,
            replayed=False,
        )

    def record_decision(
        self,
        request: DecisionRequest,
        *,
        summary: MutationSummary,
        created_at: str,
    ) -> RequestReceipt:
        """Persist one exact Hook decision without requiring an Aggregate.

        This uses the same primary-key authority as mutation commits.  The
        first transaction to claim ``request_id`` linearizes the externally
        visible result; every concurrent or delayed retry replays it.
        """

        if not isinstance(request, DecisionRequest):
            raise AssistDomainError("assist_decision_request_invalid")
        if not isinstance(summary, MutationSummary):
            raise AssistDomainError("mutation_summary_invalid")
        _epoch(created_at)
        with self.transaction() as db:
            replay = self._replay_decision_locked(db, request)
            if replay is not None:
                return replay
            receipt = RequestReceipt(
                request_id=request.request_id,
                payload_hash=request.payload_hash,
                operation=request.operation,
                task_id="",
                task_generation=0,
                expected_task_revision=0,
                committed_task_revision=0,
                summary=summary,
                aggregate_snapshot=None,
                created_at=created_at,
            )
            self._store_request_receipt_locked(db, receipt)
            return receipt

    def start_generation(
        self,
        generation_base: AssistTaskAggregate,
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
        *,
        ledger_entries: Sequence[LedgerEntry],
        task_receipts: Sequence[TaskReceipt],
        summary: MutationSummary,
    ) -> CommitResult:
        entries = tuple(ledger_entries)
        receipts = tuple(task_receipts)
        if (
            request.operation not in {"start_generation", "plan"}
            or generation_base.task_generation < 2
            or generation_base.task_revision != 1
            or generation_base.ledger_watermark != 0
            or generation_base.context_lease.bindings
            or generation_base.mode_instances
            or generation_base.application_cursors
            or generation_base.attention_policy != TaskAttentionPolicy.default()
            or request.expected_task_revision < 1
        ):
            raise AssistDomainError("assist_start_generation_state_invalid")
        if request.operation == "start_generation":
            if aggregate != generation_base or entries or receipts:
                raise AssistDomainError(
                    "assist_start_generation_checkpoint_state_invalid"
                )
            self._validate_summary(summary, aggregate, (), ())
        else:
            generation_base.validate_successor(aggregate)
            self._validate_commit_children(
                current=generation_base,
                aggregate=aggregate,
                request=request,
                ledger_entries=entries,
                task_receipts=receipts,
                summary=summary,
            )
        self._validate_request_aggregate_identity(generation_base, request)
        self._validate_request_aggregate_identity(aggregate, request)
        with self.transaction() as db:
            replay = self._replay_locked(db, request)
            if replay is not None:
                return replay
            previous = self._load_latest_locked(db, generation_base.task_id)
            if previous is None:
                raise AssistTaskNotFound("assist_previous_generation_not_found")
            if previous.task_generation != generation_base.task_generation - 1:
                raise AssistRevisionConflict(
                    task_id=previous.task_id,
                    task_generation=previous.task_generation,
                    expected_revision=request.expected_task_revision,
                    current_revision=previous.task_revision,
                )
            if previous.task_revision != request.expected_task_revision:
                raise AssistRevisionConflict(
                    task_id=previous.task_id,
                    task_generation=previous.task_generation,
                    expected_revision=request.expected_task_revision,
                    current_revision=previous.task_revision,
                )
            if (
                previous.agent_name != generation_base.agent_name
                or previous.session_ref != generation_base.session_ref
                or previous.window_ref != generation_base.window_ref
                or previous.workspace_id != generation_base.workspace_id
                or previous.workspace_path_fingerprint
                != generation_base.workspace_path_fingerprint
                or (
                    previous.project_id
                    and previous.project_id != generation_base.project_id
                )
            ):
                raise AssistDomainError("assist_generation_identity_changed")
            if previous.status != "closed":
                closed_previous = previous.close(
                    updated_at=generation_base.created_at
                )
                changed = db.execute(
                    """UPDATE assist_tasks
                       SET task_revision=?, status=?, aggregate_json=?,
                           updated_at=?, updated_at_epoch=?
                       WHERE task_id=? AND task_generation=?
                         AND task_revision=?""",
                    (
                        closed_previous.task_revision,
                        closed_previous.status,
                        _aggregate_json(closed_previous),
                        closed_previous.updated_at,
                        _epoch(closed_previous.updated_at),
                        previous.task_id,
                        previous.task_generation,
                        previous.task_revision,
                    ),
                ).rowcount
                if changed != 1:
                    raise AssistRevisionConflict(
                        task_id=previous.task_id,
                        task_generation=previous.task_generation,
                        expected_revision=previous.task_revision,
                        current_revision=0,
                    )
            self._advance_generation_high_watermark_locked(
                db,
                task_id=aggregate.task_id,
                task_generation=aggregate.task_generation,
            )
            self._advance_observed_order_locked(db, request)
            self._insert_aggregate_locked(db, aggregate)
            self._insert_commit_children_locked(db, entries, receipts)
            receipt = self._insert_request_receipt_locked(
                db,
                aggregate=aggregate,
                request=request,
                summary=summary,
            )
        return CommitResult(aggregate=aggregate, receipt=receipt, replayed=False)

    def load(
        self, task_id: str, task_generation: int
    ) -> AssistTaskAggregate | None:
        opaque_id(task_id, "task_id")
        positive_int(task_generation, "task_generation")
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            return self._load_locked(db, task_id, task_generation)

    def load_latest(self, task_id: str) -> AssistTaskAggregate | None:
        opaque_id(task_id, "task_id")
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            return self._load_latest_locked(db, task_id)

    def next_task_generation(self, task_id: str) -> int:
        selected_task_id = opaque_id(task_id, "task_id")
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            row = db.execute(
                """SELECT last_generation
                   FROM task_lifecycle_fences
                   WHERE task_id=?""",
                (selected_task_id,),
            ).fetchone()
        return 1 if row is None else int(row["last_generation"]) + 1

    def resolve_host_task_alias(
        self,
        *,
        agent_name: str,
        host_task_ref: str,
        workspace_path_fingerprint: str,
    ) -> str | None:
        agent, alias, workspace_fingerprint = self._validate_host_binding_identity(
            agent_name=agent_name,
            host_task_ref=host_task_ref,
            workspace_path_fingerprint=workspace_path_fingerprint,
        )
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            row = db.execute(
                """SELECT workspace_path_fingerprint, task_id
                   FROM host_task_bindings
                   WHERE agent_name=? AND host_task_ref=?""",
                (agent, alias),
            ).fetchone()
            if row is None:
                return None
            if str(row["workspace_path_fingerprint"]) != workspace_fingerprint:
                raise AssistTaskConflict("assist_host_task_workspace_rebind_forbidden")
            task_id = str(row["task_id"])
            aggregate = self._load_latest_locked(db, task_id)
            if aggregate is None:
                raise AssistTaskConflict("assist_host_task_binding_dangling")
            if (
                aggregate.agent_name != agent
                or aggregate.workspace_path_fingerprint != workspace_fingerprint
            ):
                raise AssistTaskConflict("assist_host_task_binding_scope_conflict")
            return task_id

    def bind_host_task_alias(
        self,
        *,
        agent_name: str,
        host_task_ref: str,
        workspace_path_fingerprint: str,
        task_id: str,
        now: str,
    ) -> None:
        agent, alias, workspace_fingerprint = self._validate_host_binding_identity(
            agent_name=agent_name,
            host_task_ref=host_task_ref,
            workspace_path_fingerprint=workspace_path_fingerprint,
        )
        selected_task_id = opaque_id(task_id, "task_id")
        _epoch(now)
        with self.transaction() as db:
            aggregate = self._load_latest_locked(db, selected_task_id)
            if aggregate is None:
                raise AssistTaskNotFound("assist_host_task_binding_task_not_found")
            if (
                aggregate.agent_name != agent
                or aggregate.workspace_path_fingerprint != workspace_fingerprint
            ):
                raise AssistTaskConflict("assist_host_task_binding_scope_conflict")
            existing = db.execute(
                """SELECT workspace_path_fingerprint, task_id
                   FROM host_task_bindings
                   WHERE agent_name=? AND host_task_ref=?""",
                (agent, alias),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["workspace_path_fingerprint"])
                    != workspace_fingerprint
                    or str(existing["task_id"]) != selected_task_id
                ):
                    raise AssistTaskConflict("assist_host_task_alias_rebind_forbidden")
                db.execute(
                    """UPDATE host_task_bindings SET updated_at=?
                       WHERE agent_name=? AND host_task_ref=?""",
                    (now, agent, alias),
                )
                return
            task_binding = db.execute(
                """SELECT agent_name, host_task_ref
                   FROM host_task_bindings WHERE task_id=?""",
                (selected_task_id,),
            ).fetchone()
            if task_binding is not None:
                raise AssistTaskConflict("assist_task_already_bound_to_host_alias")
            db.execute(
                """INSERT INTO host_task_bindings(
                       agent_name, host_task_ref, workspace_path_fingerprint,
                       task_id, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?)""",
                (
                    agent,
                    alias,
                    workspace_fingerprint,
                    selected_task_id,
                    now,
                    now,
                ),
            )

    def list_stale_active(
        self,
        *,
        before_epoch: int,
        limit: int,
    ) -> tuple[AssistTaskAggregate, ...]:
        if isinstance(before_epoch, bool) or int(before_epoch) < 0:
            raise ValueError("assist_stale_active_cutoff_invalid")
        if isinstance(limit, bool) or not 1 <= int(limit) <= 256:
            raise ValueError("assist_maintenance_limit_invalid")
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            rows = db.execute(
                """SELECT aggregate_json FROM assist_tasks
                   WHERE status='active' AND updated_at_epoch<?
                   ORDER BY updated_at_epoch, task_id, task_generation
                   LIMIT ?""",
                (int(before_epoch), int(limit)),
            ).fetchall()
        return tuple(
            AssistTaskAggregate.from_dict(json.loads(str(row["aggregate_json"])))
            for row in rows
        )

    def get_idempotency_receipt(
        self, request_id: str
    ) -> RequestReceipt | None:
        opaque_id(request_id, "request_id")
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            row = db.execute(
                "SELECT receipt_json FROM request_receipts WHERE request_id=?",
                (request_id,),
            ).fetchone()
        return (
            RequestReceipt.from_dict(json.loads(str(row["receipt_json"])))
            if row is not None
            else None
        )

    def list_ledger(
        self,
        task_id: str,
        task_generation: int,
        *,
        after_sequence: int = 0,
        limit: int = 512,
    ) -> tuple[LedgerEntry, ...]:
        opaque_id(task_id, "task_id")
        positive_int(task_generation, "task_generation")
        if isinstance(after_sequence, bool) or after_sequence < 0:
            raise ValueError("assist_ledger_after_sequence_invalid")
        if isinstance(limit, bool) or not 1 <= limit <= 2048:
            raise ValueError("assist_ledger_limit_invalid")
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            rows = db.execute(
                """SELECT entry_json FROM context_ledger
                   WHERE task_id=? AND task_generation=?
                     AND ledger_sequence>?
                   ORDER BY ledger_sequence ASC LIMIT ?""",
                (task_id, task_generation, after_sequence, limit),
            ).fetchall()
        return tuple(
            LedgerEntry.from_dict(json.loads(str(row["entry_json"])))
            for row in rows
        )

    def list_task_receipts(
        self,
        task_id: str,
        task_generation: int,
        *,
        receipt_kind: str = "",
    ) -> tuple[TaskReceipt, ...]:
        opaque_id(task_id, "task_id")
        positive_int(task_generation, "task_generation")
        if receipt_kind and receipt_kind not in {"usage", "resume"}:
            raise ValueError("assist_task_receipt_kind_invalid")
        query = (
            """SELECT receipt_json FROM task_receipts
               WHERE task_id=? AND task_generation=?"""
        )
        parameters: tuple[Any, ...] = (task_id, task_generation)
        if receipt_kind:
            query += " AND receipt_kind=?"
            parameters += (receipt_kind,)
        query += " ORDER BY aggregate_revision, receipt_id"
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            rows = db.execute(query, parameters).fetchall()
        return tuple(
            task_receipt_from_dict(json.loads(str(row["receipt_json"])))
            for row in rows
        )

    def prune_terminal(
        self,
        *,
        now_epoch: int | None = None,
        recovery_window_seconds: int = DEFAULT_RECOVERY_WINDOW_SECONDS,
        limit: int = 128,
    ) -> int:
        current = int(time.time()) if now_epoch is None else int(now_epoch)
        if recovery_window_seconds < 1:
            raise ValueError("assist_recovery_window_invalid")
        if isinstance(limit, bool) or not 1 <= int(limit) <= 256:
            raise ValueError("assist_maintenance_limit_invalid")
        cutoff = current - int(recovery_window_seconds)
        with self.transaction() as db:
            selected = db.execute(
                """SELECT task_id, task_generation FROM assist_tasks
                   WHERE status IN ('closed','resumable')
                     AND updated_at_epoch<?
                     AND NOT EXISTS(
                         SELECT 1 FROM task_receipts receipt
                         WHERE receipt.task_id=assist_tasks.task_id
                           AND receipt.task_generation=
                               assist_tasks.task_generation
                           AND (
                               receipt.pinned=1
                               OR receipt.expires_at_epoch>=?
                           )
                     )
                   ORDER BY updated_at_epoch, task_id, task_generation
                   LIMIT ?""",
                (cutoff, current, int(limit)),
            ).fetchall()
            deleted = 0
            for row in selected:
                deleted += db.execute(
                    """DELETE FROM assist_tasks
                       WHERE task_id=? AND task_generation=?
                         AND status IN ('closed','resumable')""",
                    (str(row["task_id"]), int(row["task_generation"])),
                ).rowcount
            if deleted:
                db.execute(
                    """DELETE FROM host_task_bindings
                       WHERE NOT EXISTS(
                           SELECT 1 FROM assist_tasks
                           WHERE assist_tasks.task_id=host_task_bindings.task_id
                        )"""
                )
            expired_decisions = [
                str(row["request_id"])
                for row in db.execute(
                    """SELECT request_id FROM request_receipts
                       WHERE task_id IS NULL AND created_at_epoch<?
                       ORDER BY created_at_epoch, request_id LIMIT ?""",
                    (cutoff, int(limit)),
                ).fetchall()
            ]
            if expired_decisions:
                db.executemany(
                    """DELETE FROM request_receipts
                       WHERE request_id=? AND task_id IS NULL""",
                    ((request_id,) for request_id in expired_decisions),
                )
        if deleted or expired_decisions:
            secure_checkpoint_runtime_sqlite(self.db_path)
        return int(deleted)

    @staticmethod
    def _validate_host_binding_identity(
        *,
        agent_name: str,
        host_task_ref: str,
        workspace_path_fingerprint: str,
    ) -> tuple[str, str, str]:
        agent = str(agent_name or "").strip()
        if not agent or len(agent) > 128:
            raise AssistDomainError("assist_host_binding_agent_invalid")
        alias = opaque_id(host_task_ref, "host_task_ref")
        workspace_fingerprint = sha256_digest(
            workspace_path_fingerprint,
            "host_binding_workspace_path_fingerprint",
        )
        return agent, alias, workspace_fingerprint

    def schema_tables(self) -> tuple[str, ...]:
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            rows = db.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name NOT LIKE 'sqlite_%'
                   ORDER BY name"""
            ).fetchall()
        return tuple(str(row["name"]) for row in rows)

    def schema_columns(self) -> dict[str, tuple[str, ...]]:
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            return {
                table: tuple(
                    str(row["name"])
                    for row in db.execute(f"PRAGMA table_info({table})").fetchall()
                )
                for table in sorted(ASSIST_RUNTIME_TABLES)
            }

    def health(self) -> dict[str, Any]:
        with closing(open_runtime_sqlite(self.db_path, foreign_keys=True)) as db:
            journal_mode = str(db.execute("PRAGMA journal_mode").fetchone()[0])
            quick_check = str(db.execute("PRAGMA quick_check").fetchone()[0])
            schema = db.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()
        return {
            "status": "ok" if quick_check == "ok" else "corrupt",
            "storage_plane": "local_durable_wal",
            "database": "runtime/assist-runtime/control.sqlite3",
            "schema_version": str(schema["value"] if schema else ""),
            "journal_mode": journal_mode,
            "foreign_keys": True,
            "tables": self.schema_tables(),
        }

    def _validate_create(
        self,
        generation_base: AssistTaskAggregate,
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
        ledger_entries: tuple[LedgerEntry, ...],
        task_receipts: tuple[TaskReceipt, ...],
        summary: MutationSummary,
    ) -> None:
        if (
            generation_base.task_revision != 1
            or generation_base.ledger_watermark != 0
        ):
            raise AssistDomainError("assist_initial_aggregate_state_invalid")
        if request.expected_task_revision != 0:
            raise AssistDomainError("assist_create_expected_revision_must_be_zero")
        if request.operation not in {"turn_start", "plan"}:
            raise AssistDomainError("assist_create_operation_invalid")
        self._validate_request_aggregate_identity(generation_base, request)
        self._validate_request_aggregate_identity(aggregate, request)
        if request.operation == "turn_start":
            if aggregate != generation_base or ledger_entries or task_receipts:
                raise AssistDomainError("assist_create_checkpoint_state_invalid")
            self._validate_summary(summary, aggregate, (), ())
            return
        generation_base.validate_successor(aggregate)
        self._validate_commit_children(
            current=generation_base,
            aggregate=aggregate,
            request=request,
            ledger_entries=ledger_entries,
            task_receipts=task_receipts,
            summary=summary,
        )

    @staticmethod
    def _advance_generation_high_watermark_locked(
        db: sqlite3.Connection,
        *,
        task_id: str,
        task_generation: int,
    ) -> None:
        row = db.execute(
            """SELECT last_generation
               FROM task_lifecycle_fences
               WHERE task_id=?""",
            (task_id,),
        ).fetchone()
        last_generation = int(row["last_generation"]) if row is not None else 0
        if task_generation != last_generation + 1:
            raise AssistTaskConflict("assist_task_generation_not_monotonic")
        if row is None:
            db.execute(
                """INSERT INTO task_lifecycle_fences(
                       task_id, last_generation, last_observed_order
                   ) VALUES(?,?,0)""",
                (task_id, task_generation),
            )
            return
        changed = db.execute(
            """UPDATE task_lifecycle_fences
               SET last_generation=?
               WHERE task_id=? AND last_generation=?""",
            (task_generation, task_id, last_generation),
        ).rowcount
        if changed != 1:
            raise AssistTaskConflict("assist_task_generation_not_monotonic")

    @staticmethod
    def _advance_observed_order_locked(
        db: sqlite3.Connection,
        request: MutationRequest,
    ) -> None:
        if request.observed_order == 0:
            return
        row = db.execute(
            """SELECT last_observed_order
               FROM task_lifecycle_fences
               WHERE task_id=?""",
            (request.task_id,),
        ).fetchone()
        if row is None:
            raise AssistTaskConflict("assist_task_lifecycle_fence_missing")
        last_observed_order = int(row["last_observed_order"])
        if request.observed_order <= last_observed_order:
            raise AssistTaskConflict("assist_hook_observed_order_stale")
        changed = db.execute(
            """UPDATE task_lifecycle_fences
               SET last_observed_order=?
               WHERE task_id=? AND last_observed_order=?""",
            (request.observed_order, request.task_id, last_observed_order),
        ).rowcount
        if changed != 1:
            raise AssistTaskConflict("assist_hook_observed_order_stale")

    @staticmethod
    def _validate_request_aggregate_identity(
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
    ) -> None:
        if (
            request.task_id != aggregate.task_id
            or request.task_generation != aggregate.task_generation
        ):
            raise AssistDomainError("assist_request_aggregate_identity_mismatch")

    def _validate_commit_children(
        self,
        *,
        current: AssistTaskAggregate,
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
        ledger_entries: tuple[LedgerEntry, ...],
        task_receipts: tuple[TaskReceipt, ...],
        summary: MutationSummary,
    ) -> None:
        expected_sequences = tuple(
            range(
                current.ledger_watermark + 1,
                current.ledger_watermark + len(ledger_entries) + 1,
            )
        )
        if tuple(item.ledger_sequence for item in ledger_entries) != expected_sequences:
            raise AssistDomainError("assist_ledger_sequence_not_contiguous")
        if aggregate.ledger_watermark != current.ledger_watermark + len(
            ledger_entries
        ):
            raise AssistDomainError("assist_aggregate_ledger_watermark_mismatch")
        binding_ids = {
            item.binding_id for item in aggregate.context_lease.bindings
        }
        for entry in ledger_entries:
            if (
                entry.task_id != aggregate.task_id
                or entry.task_generation != aggregate.task_generation
                or entry.aggregate_revision != aggregate.task_revision
                or entry.request_id != request.request_id
                or entry.evidence_binding_id not in binding_ids
            ):
                raise AssistDomainError("assist_ledger_entry_commit_mismatch")
        if len({item.entry_id for item in ledger_entries}) != len(ledger_entries):
            raise AssistDomainError("assist_ledger_entry_duplicate")
        for receipt in task_receipts:
            if (
                receipt.task_id != aggregate.task_id
                or receipt.task_generation != aggregate.task_generation
                or receipt.aggregate_revision != aggregate.task_revision
            ):
                raise AssistDomainError("assist_task_receipt_commit_mismatch")
        if len({item.receipt_id for item in task_receipts}) != len(task_receipts):
            raise AssistDomainError("assist_task_receipt_duplicate")
        self._validate_summary(summary, aggregate, ledger_entries, task_receipts)

    @staticmethod
    def _validate_summary(
        summary: MutationSummary,
        aggregate: AssistTaskAggregate,
        ledger_entries: Sequence[LedgerEntry],
        task_receipts: Sequence[TaskReceipt],
    ) -> None:
        if not isinstance(summary, MutationSummary):
            raise AssistDomainError("mutation_summary_invalid")
        binding_ids = {item.binding_id for item in aggregate.context_lease.bindings}
        mode_ids = {item.mode_instance_id for item in aggregate.mode_instances}
        cursor_ids = {item.cursor_id for item in aggregate.application_cursors}
        if not set(summary.binding_ids).issubset(binding_ids):
            raise AssistDomainError("mutation_summary_binding_unknown")
        if not set(summary.mode_instance_ids).issubset(mode_ids):
            raise AssistDomainError("mutation_summary_mode_unknown")
        if not set(summary.application_cursor_ids).issubset(cursor_ids):
            raise AssistDomainError("mutation_summary_cursor_unknown")
        if tuple(summary.ledger_entry_ids) != tuple(
            item.entry_id for item in ledger_entries
        ):
            raise AssistDomainError("mutation_summary_ledger_mismatch")
        if tuple(summary.task_receipt_ids) != tuple(
            item.receipt_id for item in task_receipts
        ):
            raise AssistDomainError("mutation_summary_task_receipt_mismatch")

    @staticmethod
    def _insert_commit_children_locked(
        db: sqlite3.Connection,
        ledger_entries: Sequence[LedgerEntry],
        task_receipts: Sequence[TaskReceipt],
    ) -> None:
        for entry in ledger_entries:
            db.execute(
                """INSERT INTO context_ledger(
                       task_id, task_generation, ledger_sequence,
                       entry_id, aggregate_revision, request_id,
                       evidence_binding_id, evidence_claim_ref,
                       entry_json, delivered_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    entry.task_id,
                    entry.task_generation,
                    entry.ledger_sequence,
                    entry.entry_id,
                    entry.aggregate_revision,
                    entry.request_id,
                    entry.evidence_binding_id,
                    entry.evidence_claim_ref,
                    canonical_json(entry.to_dict()),
                    entry.delivered_at,
                ),
            )
        for receipt in task_receipts:
            db.execute(
                """INSERT INTO task_receipts(
                       receipt_id, receipt_kind, task_id,
                       task_generation, aggregate_revision,
                       receipt_json, pinned, expires_at_epoch, created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    receipt.receipt_id,
                    receipt.receipt_kind,
                    receipt.task_id,
                    receipt.task_generation,
                    receipt.aggregate_revision,
                    canonical_json(receipt.to_dict()),
                    int(bool(getattr(receipt, "pinned", False))),
                    (
                        _epoch(str(getattr(receipt, "expires_at")))
                        if getattr(receipt, "expires_at", "")
                        else 0
                    ),
                    receipt.created_at,
                ),
            )

    def _replay_locked(
        self,
        db: sqlite3.Connection,
        request: MutationRequest,
    ) -> CommitResult | None:
        receipt = self._load_request_receipt_locked(db, request.request_id)
        if receipt is None:
            return None
        if (
            receipt.payload_hash != request.payload_hash
            or receipt.operation != request.operation
        ):
            raise AssistIdempotencyConflict(request.request_id)
        if receipt.aggregate_snapshot is not None and (
            receipt.task_id != request.task_id
            or receipt.task_generation != request.task_generation
            or receipt.expected_task_revision != request.expected_task_revision
        ):
            raise AssistIdempotencyConflict(request.request_id)
        return CommitResult(
            aggregate=receipt.aggregate_snapshot,
            receipt=receipt,
            replayed=True,
        )

    def _replay_decision_locked(
        self,
        db: sqlite3.Connection,
        request: DecisionRequest,
    ) -> RequestReceipt | None:
        receipt = self._load_request_receipt_locked(db, request.request_id)
        if receipt is None:
            return None
        if (
            receipt.payload_hash != request.payload_hash
            or receipt.operation != request.operation
        ):
            raise AssistIdempotencyConflict(request.request_id)
        return receipt

    @staticmethod
    def _load_request_receipt_locked(
        db: sqlite3.Connection,
        request_id: str,
    ) -> RequestReceipt | None:
        row = db.execute(
            """SELECT receipt_json FROM request_receipts
               WHERE request_id=?""",
            (request_id,),
        ).fetchone()
        return (
            RequestReceipt.from_dict(json.loads(str(row["receipt_json"])))
            if row is not None
            else None
        )

    @staticmethod
    def _load_locked(
        db: sqlite3.Connection,
        task_id: str,
        task_generation: int,
    ) -> AssistTaskAggregate | None:
        row = db.execute(
            """SELECT aggregate_json FROM assist_tasks
               WHERE task_id=? AND task_generation=?""",
            (task_id, task_generation),
        ).fetchone()
        return (
            AssistTaskAggregate.from_dict(json.loads(str(row["aggregate_json"])))
            if row is not None
            else None
        )

    @staticmethod
    def _load_latest_locked(
        db: sqlite3.Connection,
        task_id: str,
    ) -> AssistTaskAggregate | None:
        row = db.execute(
            """SELECT aggregate_json FROM assist_tasks
               WHERE task_id=? ORDER BY task_generation DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        return (
            AssistTaskAggregate.from_dict(json.loads(str(row["aggregate_json"])))
            if row is not None
            else None
        )

    @staticmethod
    def _insert_aggregate_locked(
        db: sqlite3.Connection,
        aggregate: AssistTaskAggregate,
    ) -> None:
        db.execute(
            """INSERT INTO assist_tasks(
                   task_id, task_generation, task_revision, status,
                   aggregate_json,
                   created_at, updated_at, updated_at_epoch
               ) VALUES(?,?,?,?,?,?,?,?)""",
            (
                aggregate.task_id,
                aggregate.task_generation,
                aggregate.task_revision,
                aggregate.status,
                _aggregate_json(aggregate),
                aggregate.created_at,
                aggregate.updated_at,
                _epoch(aggregate.updated_at),
            ),
        )

    @staticmethod
    def _insert_request_receipt_locked(
        db: sqlite3.Connection,
        *,
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
        summary: MutationSummary,
    ) -> RequestReceipt:
        receipt = RequestReceipt(
            request_id=request.request_id,
            payload_hash=request.payload_hash,
            operation=request.operation,
            task_id=aggregate.task_id,
            task_generation=aggregate.task_generation,
            expected_task_revision=request.expected_task_revision,
            committed_task_revision=aggregate.task_revision,
            summary=summary,
            aggregate_snapshot=aggregate,
            created_at=aggregate.updated_at,
        )
        SQLiteAssistTaskStore._store_request_receipt_locked(db, receipt)
        return receipt

    @staticmethod
    def _store_request_receipt_locked(
        db: sqlite3.Connection,
        receipt: RequestReceipt,
    ) -> None:
        receipt_json = canonical_json(receipt.to_dict())
        if len(receipt_json.encode("utf-8")) > MAX_REQUEST_RECEIPT_BYTES:
            raise AssistDomainError("assist_request_receipt_too_large")
        db.execute(
            """INSERT INTO request_receipts(
                   request_id, payload_hash, operation, task_id,
                   task_generation, expected_task_revision,
                   committed_task_revision, receipt_json, created_at,
                   created_at_epoch
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                receipt.request_id,
                receipt.payload_hash,
                receipt.operation,
                receipt.task_id or None,
                receipt.task_generation if receipt.task_id else None,
                receipt.expected_task_revision,
                receipt.committed_task_revision,
                receipt_json,
                receipt.created_at,
                _epoch(receipt.created_at),
            ),
        )


def canonical_json(value: Mapping[str, Any]) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _aggregate_json(aggregate: AssistTaskAggregate) -> str:
    value = canonical_json(aggregate.to_dict())
    if len(value.encode("utf-8")) > MAX_AGGREGATE_BYTES:
        raise AssistDomainError("assist_task_aggregate_too_large")
    return value


def _epoch(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS schema_meta(
           key TEXT PRIMARY KEY,
           value TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS assist_tasks(
           task_id TEXT NOT NULL,
           task_generation INTEGER NOT NULL,
           task_revision INTEGER NOT NULL,
           status TEXT NOT NULL,
           aggregate_json TEXT NOT NULL,
           created_at TEXT NOT NULL,
           updated_at TEXT NOT NULL,
           updated_at_epoch INTEGER NOT NULL,
           PRIMARY KEY(task_id, task_generation)
       )""",
    """CREATE INDEX IF NOT EXISTS idx_assist_tasks_status_updated
       ON assist_tasks(status, updated_at_epoch)""",
    """CREATE TABLE IF NOT EXISTS task_lifecycle_fences(
           task_id TEXT PRIMARY KEY,
           last_generation INTEGER NOT NULL CHECK(last_generation>=1),
           last_observed_order INTEGER NOT NULL CHECK(last_observed_order>=0)
       )""",
    """CREATE TABLE IF NOT EXISTS host_task_bindings(
           agent_name TEXT NOT NULL,
           host_task_ref TEXT NOT NULL,
           workspace_path_fingerprint TEXT NOT NULL,
           task_id TEXT NOT NULL UNIQUE,
           created_at TEXT NOT NULL,
           updated_at TEXT NOT NULL,
           PRIMARY KEY(agent_name, host_task_ref)
       )""",
    """CREATE TABLE IF NOT EXISTS context_ledger(
           task_id TEXT NOT NULL,
           task_generation INTEGER NOT NULL,
           ledger_sequence INTEGER NOT NULL,
           entry_id TEXT NOT NULL UNIQUE,
           aggregate_revision INTEGER NOT NULL,
           request_id TEXT NOT NULL,
           evidence_binding_id TEXT NOT NULL,
           evidence_claim_ref TEXT NOT NULL,
           entry_json TEXT NOT NULL,
           delivered_at TEXT NOT NULL,
           PRIMARY KEY(task_id, task_generation, ledger_sequence),
           FOREIGN KEY(task_id, task_generation)
               REFERENCES assist_tasks(task_id, task_generation)
               ON DELETE CASCADE
       )""",
    """CREATE INDEX IF NOT EXISTS idx_assist_ledger_claim
       ON context_ledger(task_id, task_generation, evidence_claim_ref)""",
    """CREATE TABLE IF NOT EXISTS task_receipts(
           receipt_id TEXT PRIMARY KEY,
           receipt_kind TEXT NOT NULL,
           task_id TEXT NOT NULL,
           task_generation INTEGER NOT NULL,
           aggregate_revision INTEGER NOT NULL,
           receipt_json TEXT NOT NULL,
           pinned INTEGER NOT NULL,
           expires_at_epoch INTEGER NOT NULL,
           created_at TEXT NOT NULL,
           FOREIGN KEY(task_id, task_generation)
               REFERENCES assist_tasks(task_id, task_generation)
               ON DELETE CASCADE
       )""",
    """CREATE INDEX IF NOT EXISTS idx_assist_task_receipts
       ON task_receipts(task_id, task_generation, receipt_kind,
                        aggregate_revision)""",
    """CREATE TABLE IF NOT EXISTS request_receipts(
           request_id TEXT PRIMARY KEY,
           payload_hash TEXT NOT NULL,
           operation TEXT NOT NULL,
           task_id TEXT,
           task_generation INTEGER,
           expected_task_revision INTEGER NOT NULL,
           committed_task_revision INTEGER NOT NULL,
           receipt_json TEXT NOT NULL,
           created_at TEXT NOT NULL,
           created_at_epoch INTEGER NOT NULL,
           FOREIGN KEY(task_id, task_generation)
                REFERENCES assist_tasks(task_id, task_generation)
                ON DELETE CASCADE
       )""",
    """CREATE INDEX IF NOT EXISTS idx_assist_request_task
       ON request_receipts(task_id, task_generation,
                             committed_task_revision)""",
    """CREATE INDEX IF NOT EXISTS idx_assist_request_decision_retention
       ON request_receipts(task_id, created_at_epoch)""",
)


__all__ = [
    "ASSIST_RUNTIME_SCHEMA_VERSION",
    "ASSIST_RUNTIME_TABLE_COLUMNS",
    "ASSIST_RUNTIME_TABLES",
    "DEFAULT_RECOVERY_WINDOW_SECONDS",
    "MAX_AGGREGATE_BYTES",
    "MAX_REQUEST_RECEIPT_BYTES",
    "SQLiteAssistTaskStore",
]
