from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, ContextManager, Mapping, Protocol, Sequence

from shared_context.contracts.utils import sha256_text

from ..domain._validation import (
    AssistDomainError,
    bounded_token,
    ensure_json_value,
    nonnegative_int,
    opaque_id,
    positive_int,
    require_exact_fields,
    require_mapping,
    sha256_digest,
)
from ..domain.ledger import LedgerEntry, timestamp
from ..domain.receipts import MutationSummary, TaskReceipt
from ..domain.task_aggregate import AssistTaskAggregate


ASSIST_REQUEST_RECEIPT_SCHEMA = "assist_request_receipt.v1"
STORE_OPERATIONS = frozenset(
    {
        "turn_start",
        "plan",
        "replan",
        "verify",
        "control_attention",
        "hook_event",
        "session_end",
        "stop",
        "maintenance",
        "start_generation",
    }
)


class AssistTaskStoreError(RuntimeError):
    pass


class AssistTaskNotFound(AssistTaskStoreError):
    pass


class AssistTaskConflict(AssistTaskStoreError):
    pass


class AssistRevisionConflict(AssistTaskConflict):
    def __init__(
        self,
        *,
        task_id: str,
        task_generation: int,
        expected_revision: int,
        current_revision: int,
    ) -> None:
        super().__init__("assist_task_revision_conflict")
        self.task_id = task_id
        self.task_generation = task_generation
        self.expected_revision = expected_revision
        self.current_revision = current_revision


class AssistIdempotencyConflict(AssistTaskConflict):
    def __init__(self, request_id: str) -> None:
        super().__init__("assist_request_id_payload_conflict")
        self.request_id = request_id


@dataclass(frozen=True)
class MutationRequest:
    request_id: str
    operation: str
    task_id: str
    task_generation: int
    expected_task_revision: int
    idempotency_payload: Mapping[str, Any]
    observed_order: int = 0

    def __post_init__(self) -> None:
        opaque_id(self.request_id, "request_id")
        if self.operation not in STORE_OPERATIONS:
            raise AssistDomainError("assist_store_operation_invalid")
        opaque_id(self.task_id, "task_id")
        positive_int(self.task_generation, "task_generation")
        nonnegative_int(self.expected_task_revision, "expected_task_revision")
        observed_order = nonnegative_int(self.observed_order, "observed_order")
        if observed_order > (1 << 63) - 1:
            raise AssistDomainError("assist_observed_order_out_of_range")
        object.__setattr__(
            self,
            "idempotency_payload",
            ensure_json_value(
                require_mapping(self.idempotency_payload, "idempotency_payload"),
                "idempotency_payload",
                max_bytes=256_000,
            ),
        )

    @property
    def payload_hash(self) -> str:
        return _idempotency_payload_hash(self.idempotency_payload)


@dataclass(frozen=True)
class DecisionRequest:
    """One externally retryable decision that does not mutate an Aggregate."""

    request_id: str
    operation: str
    idempotency_payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        opaque_id(self.request_id, "request_id")
        if self.operation not in STORE_OPERATIONS:
            raise AssistDomainError("assist_store_operation_invalid")
        object.__setattr__(
            self,
            "idempotency_payload",
            ensure_json_value(
                require_mapping(self.idempotency_payload, "idempotency_payload"),
                "idempotency_payload",
                max_bytes=256_000,
            ),
        )

    @property
    def payload_hash(self) -> str:
        return _idempotency_payload_hash(self.idempotency_payload)


@dataclass(frozen=True)
class RequestReceipt:
    """The single replay authority for both mutations and stable decisions.

    Aggregate-less Hook decisions deliberately live in the same authority as
    aggregate-backed request receipts. A request id therefore cannot race
    between a no-op and a later state transition in a second table.
    """

    request_id: str
    payload_hash: str
    operation: str
    task_id: str
    task_generation: int
    expected_task_revision: int
    committed_task_revision: int
    summary: MutationSummary
    aggregate_snapshot: AssistTaskAggregate | None
    created_at: str

    def __post_init__(self) -> None:
        opaque_id(self.request_id, "request_id")
        sha256_digest(self.payload_hash, "payload_hash")
        if self.operation not in STORE_OPERATIONS:
            raise AssistDomainError("assist_store_operation_invalid")
        if self.task_id:
            opaque_id(self.task_id, "task_id")
        nonnegative_int(self.task_generation, "task_generation")
        nonnegative_int(self.expected_task_revision, "expected_task_revision")
        nonnegative_int(self.committed_task_revision, "committed_task_revision")
        if not isinstance(self.summary, MutationSummary):
            raise AssistDomainError("mutation_summary_invalid")
        if self.aggregate_snapshot is None:
            if (
                self.task_id
                or self.task_generation
                or self.expected_task_revision
                or self.committed_task_revision
            ):
                raise AssistDomainError("request_decision_aggregate_identity_forbidden")
            timestamp(self.created_at, "created_at")
            return
        if not isinstance(self.aggregate_snapshot, AssistTaskAggregate):
            raise AssistDomainError("request_receipt_aggregate_snapshot_invalid")
        aggregate = self.aggregate_snapshot
        if (
            aggregate.task_id != self.task_id
            or aggregate.task_generation != self.task_generation
            or aggregate.task_revision != self.committed_task_revision
        ):
            raise AssistDomainError("request_receipt_aggregate_mismatch")
        timestamp(self.created_at, "created_at")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": ASSIST_REQUEST_RECEIPT_SCHEMA,
            "request_id": self.request_id,
            "payload_hash": self.payload_hash,
            "operation": self.operation,
            "task_id": self.task_id,
            "task_generation": self.task_generation,
            "expected_task_revision": self.expected_task_revision,
            "committed_task_revision": self.committed_task_revision,
            "summary": self.summary.to_dict(),
            "aggregate_snapshot": (
                self.aggregate_snapshot.to_dict()
                if self.aggregate_snapshot is not None
                else None
            ),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "RequestReceipt":
        data = require_mapping(value, "request_receipt")
        require_exact_fields(
            data,
            {
                "schema",
                "request_id",
                "payload_hash",
                "operation",
                "task_id",
                "task_generation",
                "expected_task_revision",
                "committed_task_revision",
                "summary",
                "aggregate_snapshot",
                "created_at",
            },
            "request_receipt",
        )
        if data["schema"] != ASSIST_REQUEST_RECEIPT_SCHEMA:
            raise AssistDomainError("request_receipt_schema_invalid")
        raw_snapshot = data["aggregate_snapshot"]
        return cls(
            request_id=opaque_id(data["request_id"], "request_id"),
            payload_hash=sha256_digest(data["payload_hash"], "payload_hash"),
            operation=bounded_token(data["operation"], "operation"),
            task_id=(
                opaque_id(data["task_id"], "task_id")
                if str(data["task_id"] or "")
                else ""
            ),
            task_generation=nonnegative_int(
                data["task_generation"], "task_generation"
            ),
            expected_task_revision=nonnegative_int(
                data["expected_task_revision"], "expected_task_revision"
            ),
            committed_task_revision=nonnegative_int(
                data["committed_task_revision"], "committed_task_revision"
            ),
            summary=MutationSummary.from_dict(
                require_mapping(data["summary"], "mutation_summary")
            ),
            aggregate_snapshot=(
                AssistTaskAggregate.from_dict(
                    require_mapping(raw_snapshot, "aggregate_snapshot")
                )
                if raw_snapshot is not None
                else None
            ),
            created_at=timestamp(data["created_at"], "created_at"),
        )


@dataclass(frozen=True)
class CommitResult:
    aggregate: AssistTaskAggregate | None
    receipt: RequestReceipt
    replayed: bool


class TaskAggregateStore(Protocol):
    def checkpoint_guard(
        self,
        task_id: str,
        *,
        timeout_seconds: float,
    ) -> ContextManager[None]: ...

    def create(
        self,
        generation_base: AssistTaskAggregate,
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
        *,
        ledger_entries: Sequence[LedgerEntry],
        task_receipts: Sequence[TaskReceipt],
        summary: MutationSummary,
    ) -> CommitResult: ...

    def commit(
        self,
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
        *,
        ledger_entries: Sequence[LedgerEntry] = (),
        task_receipts: Sequence[TaskReceipt] = (),
        summary: MutationSummary,
    ) -> CommitResult: ...

    def record_observation(
        self,
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
        *,
        summary: MutationSummary,
    ) -> CommitResult: ...

    def record_decision(
        self,
        request: DecisionRequest,
        *,
        summary: MutationSummary,
        created_at: str,
    ) -> RequestReceipt: ...

    def start_generation(
        self,
        generation_base: AssistTaskAggregate,
        aggregate: AssistTaskAggregate,
        request: MutationRequest,
        *,
        ledger_entries: Sequence[LedgerEntry],
        task_receipts: Sequence[TaskReceipt],
        summary: MutationSummary,
    ) -> CommitResult: ...

    def load(
        self, task_id: str, task_generation: int
    ) -> AssistTaskAggregate | None: ...

    def load_latest(self, task_id: str) -> AssistTaskAggregate | None: ...

    def next_task_generation(self, task_id: str) -> int: ...

    def resolve_host_task_alias(
        self,
        *,
        agent_name: str,
        host_task_ref: str,
        workspace_path_fingerprint: str,
    ) -> str | None: ...

    def bind_host_task_alias(
        self,
        *,
        agent_name: str,
        host_task_ref: str,
        workspace_path_fingerprint: str,
        task_id: str,
        now: str,
    ) -> None: ...

    def list_stale_active(
        self,
        *,
        before_epoch: int,
        limit: int,
    ) -> tuple[AssistTaskAggregate, ...]: ...

    def prune_terminal(
        self,
        *,
        now_epoch: int | None = None,
        recovery_window_seconds: int,
        limit: int,
    ) -> int: ...

    def get_idempotency_receipt(
        self, request_id: str
    ) -> RequestReceipt | None: ...

    def list_ledger(
        self,
        task_id: str,
        task_generation: int,
        *,
        after_sequence: int = 0,
        limit: int = 512,
    ) -> tuple[LedgerEntry, ...]: ...

    def list_task_receipts(
        self,
        task_id: str,
        task_generation: int,
        *,
        receipt_kind: str = "",
    ) -> tuple[TaskReceipt, ...]: ...


__all__ = [
    "ASSIST_REQUEST_RECEIPT_SCHEMA",
    "AssistIdempotencyConflict",
    "AssistRevisionConflict",
    "AssistTaskConflict",
    "AssistTaskNotFound",
    "AssistTaskStoreError",
    "CommitResult",
    "DecisionRequest",
    "MutationRequest",
    "RequestReceipt",
    "TaskAggregateStore",
]


def _idempotency_payload_hash(payload: Mapping[str, Any]) -> str:
    normalized = ensure_json_value(
        require_mapping(payload, "idempotency_payload"),
        "idempotency_payload",
        max_bytes=256_000,
    )
    return sha256_text(
        json.dumps(
            normalized,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
