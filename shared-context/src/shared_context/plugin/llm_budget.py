from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterator, Mapping

from ..contracts.sqlite_runtime import initialize_runtime_sqlite, runtime_sqlite_transaction
from ..contracts.utils import make_id, now_iso, stable_id


LLM_BUDGET_SCHEMA_VERSION = "endpoint_llm_budget.v3"
DEFAULT_ENDPOINT_DAILY_CALLS = 128
DEFAULT_WORKSPACE_DAILY_CALLS = 48
DEFAULT_ENDPOINT_EXPLICIT_RESERVED_CALLS = 16
DEFAULT_WORKSPACE_EXPLICIT_RESERVED_CALLS = 8
DEFAULT_BACKGROUND_EVENT_SECONDS = 300.0
DEFAULT_EXPLICIT_EVENT_SECONDS = 60.0
DEFAULT_ENDPOINT_LLM_CONCURRENCY = 4


def _endpoint_llm_concurrency() -> int:
    try:
        value = int(
            os.environ.get(
                "SHARED_CONTEXT_ENDPOINT_LLM_CONCURRENCY",
                str(DEFAULT_ENDPOINT_LLM_CONCURRENCY),
            )
        )
    except ValueError:
        value = DEFAULT_ENDPOINT_LLM_CONCURRENCY
    return max(1, min(16, value))


_ENDPOINT_LLM_CONCURRENCY = _endpoint_llm_concurrency()
_ENDPOINT_LLM_SLOTS = threading.BoundedSemaphore(
    _ENDPOINT_LLM_CONCURRENCY
)


class LLMQuotaExceeded(RuntimeError):
    """A configured call quota rejected otherwise runnable LLM work."""


class LLMDeadlineExceeded(RuntimeError):
    """The current execution window no longer has enough time to run LLM work."""


class LLMStartWindowInsufficient(RuntimeError):
    """The provider was not started because its safe completion window is absent."""


class LocalLLMBudgetLedger:
    """Durable endpoint-wide call ceiling shared by every local Route."""

    def __init__(
        self,
        root: Path,
        *,
        enabled: bool = False,
        endpoint_daily_calls: int | None = None,
        workspace_daily_calls: int | None = None,
        endpoint_explicit_reserved_calls: int | None = None,
        workspace_explicit_reserved_calls: int | None = None,
        configuration_provider: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        self.db_path = Path(root) / "runtime" / "llm_budget.db"
        self.enabled = bool(enabled)
        self.configuration_provider = configuration_provider
        self.endpoint_daily_calls = positive_limit(
            endpoint_daily_calls,
            "SHARED_CONTEXT_ENDPOINT_LLM_CALLS_PER_DAY",
            DEFAULT_ENDPOINT_DAILY_CALLS,
        )
        self.workspace_daily_calls = min(
            self.endpoint_daily_calls,
            positive_limit(
                workspace_daily_calls,
                "SHARED_CONTEXT_WORKSPACE_LLM_CALLS_PER_DAY",
                DEFAULT_WORKSPACE_DAILY_CALLS,
            ),
        )
        self.endpoint_explicit_reserved_calls = bounded_reserve(
            endpoint_explicit_reserved_calls,
            "SHARED_CONTEXT_ENDPOINT_EXPLICIT_LLM_CALLS_RESERVED_PER_DAY",
            DEFAULT_ENDPOINT_EXPLICIT_RESERVED_CALLS,
            self.endpoint_daily_calls,
        )
        self.workspace_explicit_reserved_calls = bounded_reserve(
            workspace_explicit_reserved_calls,
            "SHARED_CONTEXT_WORKSPACE_EXPLICIT_LLM_CALLS_RESERVED_PER_DAY",
            DEFAULT_WORKSPACE_EXPLICIT_RESERVED_CALLS,
            self.workspace_daily_calls,
        )
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=(
                """CREATE TABLE IF NOT EXISTS llm_budget_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS llm_call_charges (
                    charge_id TEXT PRIMARY KEY,
                    budget_day TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    route_scope TEXT NOT NULL,
                    event_action TEXT NOT NULL,
                    task TEXT NOT NULL,
                    operation_id TEXT NOT NULL,
                    charged_at TEXT NOT NULL
                )""",
                """CREATE INDEX IF NOT EXISTS llm_charges_day
                    ON llm_call_charges(budget_day, charged_at)""",
                """CREATE INDEX IF NOT EXISTS llm_charges_workspace_day
                    ON llm_call_charges(budget_day, workspace_id, charged_at)""",
                """CREATE TABLE IF NOT EXISTS maintenance_fair_cursors (
                    cursor_key TEXT PRIMARY KEY,
                    last_item_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS llm_budget_configuration (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    endpoint_daily_calls INTEGER NOT NULL,
                    workspace_daily_calls INTEGER NOT NULL,
                    endpoint_explicit_reserved_calls INTEGER NOT NULL,
                    workspace_explicit_reserved_calls INTEGER NOT NULL
                )""",
            ),
            meta_table="llm_budget_meta",
            schema_version=LLM_BUDGET_SCHEMA_VERSION,
            reset_required_error="endpoint_llm_budget_schema_reset_required",
        )
        configuration = (
            self.endpoint_daily_calls,
            self.workspace_daily_calls,
            self.endpoint_explicit_reserved_calls,
            self.workspace_explicit_reserved_calls,
        )
        with runtime_sqlite_transaction(self.db_path) as db:
            current = db.execute(
                "SELECT * FROM llm_budget_configuration WHERE singleton=1"
            ).fetchone()
            if current is None:
                db.execute(
                    """INSERT INTO llm_budget_configuration(
                        singleton, endpoint_daily_calls, workspace_daily_calls,
                        endpoint_explicit_reserved_calls,
                        workspace_explicit_reserved_calls
                    ) VALUES(1, ?, ?, ?, ?)""",
                    configuration,
                )
            elif configuration != (
                int(current["endpoint_daily_calls"]),
                int(current["workspace_daily_calls"]),
                int(current["endpoint_explicit_reserved_calls"]),
                int(current["workspace_explicit_reserved_calls"]),
            ):
                db.execute(
                    """UPDATE llm_budget_configuration SET
                        endpoint_daily_calls=?, workspace_daily_calls=?,
                        endpoint_explicit_reserved_calls=?,
                        workspace_explicit_reserved_calls=?
                    WHERE singleton=1""",
                    configuration,
                )

    def configuration(self) -> dict[str, Any]:
        if self.configuration_provider is not None:
            provided = dict(self.configuration_provider())
            self.enabled = bool(provided.get("enabled", False))
            self.endpoint_daily_calls = positive_limit(
                provided.get("endpoint_daily_calls"),
                "SHARED_CONTEXT_ENDPOINT_LLM_CALLS_PER_DAY",
                DEFAULT_ENDPOINT_DAILY_CALLS,
            )
            self.workspace_daily_calls = min(
                self.endpoint_daily_calls,
                positive_limit(
                    provided.get("workspace_daily_calls"),
                    "SHARED_CONTEXT_WORKSPACE_LLM_CALLS_PER_DAY",
                    DEFAULT_WORKSPACE_DAILY_CALLS,
                ),
            )
            self.endpoint_explicit_reserved_calls = bounded_reserve(
                provided.get("endpoint_explicit_reserved_calls"),
                "SHARED_CONTEXT_ENDPOINT_EXPLICIT_LLM_CALLS_RESERVED_PER_DAY",
                DEFAULT_ENDPOINT_EXPLICIT_RESERVED_CALLS,
                self.endpoint_daily_calls,
            )
            self.workspace_explicit_reserved_calls = bounded_reserve(
                provided.get("workspace_explicit_reserved_calls"),
                "SHARED_CONTEXT_WORKSPACE_EXPLICIT_LLM_CALLS_RESERVED_PER_DAY",
                DEFAULT_WORKSPACE_EXPLICIT_RESERVED_CALLS,
                self.workspace_daily_calls,
            )
            with runtime_sqlite_transaction(self.db_path) as db:
                db.execute(
                    """UPDATE llm_budget_configuration SET
                        endpoint_daily_calls=?, workspace_daily_calls=?,
                        endpoint_explicit_reserved_calls=?,
                        workspace_explicit_reserved_calls=?
                    WHERE singleton=1""",
                    (
                        self.endpoint_daily_calls,
                        self.workspace_daily_calls,
                        self.endpoint_explicit_reserved_calls,
                        self.workspace_explicit_reserved_calls,
                    ),
                )
        return {
            "enabled": self.enabled,
            "mode": "limited" if self.enabled else "unlimited",
            "provider_concurrency": _ENDPOINT_LLM_CONCURRENCY,
            "endpoint_daily_calls": self.endpoint_daily_calls,
            "workspace_daily_calls": self.workspace_daily_calls,
            "endpoint_explicit_reserved_calls": (
                self.endpoint_explicit_reserved_calls
            ),
            "workspace_explicit_reserved_calls": (
                self.workspace_explicit_reserved_calls
            ),
        }

    def charge(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        route_scope: str,
        event_action: str,
        task: str,
        operation_id: str = "",
        budget_day: str | None = None,
    ) -> dict[str, Any]:
        configuration = self.configuration()
        day = budget_day or datetime.now(timezone.utc).date().isoformat()
        stable_operation_id = str(operation_id).strip()
        charge_id = (
            stable_id(
                "llm-charge",
                ":".join(
                    (
                        day,
                        owner_user_id,
                        workspace_id,
                        route_scope,
                        event_action,
                        task,
                        stable_operation_id,
                    )
                ),
            )
            if stable_operation_id
            else make_id("llm_charge")
        )
        with runtime_sqlite_transaction(self.db_path) as db:
            existing = db.execute(
                "SELECT charge_id FROM llm_call_charges WHERE charge_id=?",
                (charge_id,),
            ).fetchone()
            if existing is not None:
                return {"status": "already_charged", "charge_id": charge_id}
            endpoint_count = 0
            workspace_count = 0
            if configuration["enabled"]:
                endpoint_count = int(
                    db.execute(
                        "SELECT COUNT(*) FROM llm_call_charges WHERE budget_day=?",
                        (day,),
                    ).fetchone()[0]
                )
                explicit_call = event_action == "explicit_refresh"
                if (
                    not explicit_call
                    and self.endpoint_explicit_reserved_calls > 0
                    and endpoint_count
                    >= self.endpoint_daily_calls
                    - self.endpoint_explicit_reserved_calls
                ):
                    raise LLMQuotaExceeded(
                        "endpoint_background_llm_call_quota_exhausted"
                    )
                if endpoint_count >= self.endpoint_daily_calls:
                    raise LLMQuotaExceeded("endpoint_daily_llm_call_quota_exhausted")
                workspace_count = int(
                    db.execute(
                        """SELECT COUNT(*) FROM llm_call_charges
                        WHERE budget_day=? AND workspace_id=?""",
                        (day, workspace_id),
                    ).fetchone()[0]
                )
                if (
                    not explicit_call
                    and self.workspace_explicit_reserved_calls > 0
                    and workspace_count
                    >= self.workspace_daily_calls
                    - self.workspace_explicit_reserved_calls
                ):
                    raise LLMQuotaExceeded(
                        "workspace_background_llm_call_quota_exhausted"
                    )
                if workspace_count >= self.workspace_daily_calls:
                    raise LLMQuotaExceeded("workspace_daily_llm_call_quota_exhausted")
            db.execute(
                """INSERT INTO llm_call_charges(
                    charge_id, budget_day, owner_user_id, workspace_id,
                    route_scope, event_action, task, operation_id, charged_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    charge_id,
                    day,
                    owner_user_id,
                    workspace_id,
                    route_scope,
                    event_action,
                    task,
                    stable_operation_id,
                    now_iso(),
                ),
            )
            return {
                "status": "charged",
                "charge_id": charge_id,
                "budget_enabled": bool(configuration["enabled"]),
                "endpoint_remaining": (
                    self.endpoint_daily_calls - endpoint_count - 1
                    if configuration["enabled"]
                    else None
                ),
                "workspace_remaining": (
                    self.workspace_daily_calls - workspace_count - 1
                    if configuration["enabled"]
                    else None
                ),
            }

    def rotate_workspaces(
        self,
        cursor_key: str,
        workspace_ids: list[str],
    ) -> list[str]:
        return self.rotate_fair_items(cursor_key, workspace_ids)

    def rotate_fair_items(
        self,
        cursor_key: str,
        item_ids: list[str],
    ) -> list[str]:
        """Rotate a stable item set after the last durably attempted item.

        Separate cursor keys make workspace and workspace-internal Route
        fairness independent without another scheduler database.
        """

        ordered = sorted({str(item) for item in item_ids if str(item)})
        if len(ordered) < 2:
            return ordered
        with runtime_sqlite_transaction(self.db_path) as db:
            row = db.execute(
                "SELECT last_item_id FROM maintenance_fair_cursors WHERE cursor_key=?",
                (cursor_key,),
            ).fetchone()
        if row is None or str(row["last_item_id"]) not in ordered:
            return ordered
        start = ordered.index(str(row["last_item_id"])) + 1
        return ordered[start:] + ordered[:start]

    def advance_workspace_cursor(self, cursor_key: str, workspace_id: str) -> None:
        self.advance_fair_cursor(cursor_key, workspace_id)

    def advance_fair_cursor(self, cursor_key: str, item_id: str) -> None:
        with runtime_sqlite_transaction(self.db_path) as db:
            db.execute(
                """INSERT INTO maintenance_fair_cursors(
                    cursor_key, last_item_id, updated_at
                ) VALUES(?, ?, ?)
                ON CONFLICT(cursor_key) DO UPDATE SET
                    last_item_id=excluded.last_item_id,
                    updated_at=excluded.updated_at""",
                (cursor_key, item_id, now_iso()),
            )


@dataclass(frozen=True)
class LLMBudgetScope:
    ledger: LocalLLMBudgetLedger
    owner_user_id: str
    workspace_id: str
    route_scope: str = ""
    event_action: str = ""
    deadline_monotonic: float | None = None
    provider_limiter: "LLMProviderLimiter | None" = None
    run_state: "LLMBudgetRunState" = field(
        default_factory=lambda: LLMBudgetRunState()
    )


@dataclass
class LLMBudgetRunState:
    deferral_reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class LLMProviderLimiter:
    """A Route-local share of the endpoint provider concurrency."""

    limit: int
    slots: threading.BoundedSemaphore


_ACTIVE_LLM_BUDGET: ContextVar[LLMBudgetScope | None] = ContextVar(
    "shared_context_active_llm_budget",
    default=None,
)
_ACTIVE_LLM_PROVIDER_SLOT_DEPTH: ContextVar[int] = ContextVar(
    "shared_context_active_llm_provider_slot_depth",
    default=0,
)


@contextmanager
def llm_budget_scope(
    ledger: LocalLLMBudgetLedger,
    *,
    owner_user_id: str,
    workspace_id: str,
    route_scope: str = "",
    event_action: str = "",
    deadline_monotonic: float | None = None,
    provider_concurrency_limit: int = 0,
) -> Iterator[LLMBudgetScope]:
    normalized_provider_limit = max(
        1,
        min(
            _ENDPOINT_LLM_CONCURRENCY,
            int(provider_concurrency_limit or 0),
        ),
    )
    provider_limiter = (
        LLMProviderLimiter(
            limit=normalized_provider_limit,
            slots=threading.BoundedSemaphore(normalized_provider_limit),
        )
        if int(provider_concurrency_limit or 0) > 0
        else None
    )
    current = _ACTIVE_LLM_BUDGET.get()
    if current is not None and current.ledger is ledger:
        deadline = earlier_deadline(current.deadline_monotonic, deadline_monotonic)
        value = replace(
            current,
            owner_user_id=owner_user_id or current.owner_user_id,
            workspace_id=workspace_id or current.workspace_id,
            route_scope=route_scope or current.route_scope,
            event_action=event_action or current.event_action,
            deadline_monotonic=deadline,
            provider_limiter=provider_limiter or current.provider_limiter,
        )
    else:
        value = LLMBudgetScope(
            ledger=ledger,
            owner_user_id=owner_user_id,
            workspace_id=workspace_id,
            route_scope=route_scope,
            event_action=event_action,
            deadline_monotonic=deadline_monotonic,
            provider_limiter=provider_limiter,
        )
    token = _ACTIVE_LLM_BUDGET.set(value)
    try:
        yield value
    finally:
        _ACTIVE_LLM_BUDGET.reset(token)


@contextmanager
def llm_route_scope(route_scope: str) -> Iterator[LLMBudgetScope | None]:
    current = _ACTIVE_LLM_BUDGET.get()
    if current is None:
        yield None
        return
    token = _ACTIVE_LLM_BUDGET.set(
        replace(current, route_scope=str(route_scope) or current.route_scope)
    )
    try:
        yield _ACTIVE_LLM_BUDGET.get()
    finally:
        _ACTIVE_LLM_BUDGET.reset(token)


def charge_active_llm_call(task: str, operation_id: str = "") -> dict[str, Any] | None:
    scope = _ACTIVE_LLM_BUDGET.get()
    if scope is None:
        return None
    assert_llm_time_remaining(scope)
    try:
        return scope.ledger.charge(
            owner_user_id=scope.owner_user_id,
            workspace_id=scope.workspace_id,
            route_scope=scope.route_scope,
            event_action=scope.event_action,
            task=task,
            operation_id=operation_id,
        )
    except LLMQuotaExceeded as exc:
        mark_llm_deferral(scope, str(exc))
        raise


def active_llm_timeout(requested_seconds: float) -> float:
    scope = _ACTIVE_LLM_BUDGET.get()
    requested = max(0.1, float(requested_seconds))
    if scope is None or scope.deadline_monotonic is None:
        return requested
    remaining = scope.deadline_monotonic - time.monotonic()
    if remaining <= 0:
        reason = "maintenance_llm_deadline_exceeded"
        mark_llm_deferral(scope, reason)
        raise LLMDeadlineExceeded(reason)
    return max(0.1, min(requested, remaining))


def assert_llm_start_window(
    minimum_seconds: float,
    scope: LLMBudgetScope | None = None,
) -> None:
    """Refuse to start a provider call that cannot finish and commit safely."""

    value = scope or _ACTIVE_LLM_BUDGET.get()
    required = max(0.1, float(minimum_seconds))
    if value is None or value.deadline_monotonic is None:
        return
    remaining = value.deadline_monotonic - time.monotonic()
    # A small tolerance avoids rejecting the first call solely because a
    # freshly-created route scope has spent a few milliseconds entering the
    # provider wrapper.
    if remaining + 0.25 >= required:
        return
    reason = "maintenance_llm_start_window_insufficient"
    mark_llm_deferral(value, reason)
    raise LLMStartWindowInsufficient(reason)


def assert_llm_time_remaining(scope: LLMBudgetScope | None = None) -> None:
    value = scope or _ACTIVE_LLM_BUDGET.get()
    if (
        value is not None
        and value.deadline_monotonic is not None
        and time.monotonic() >= value.deadline_monotonic
    ):
        reason = "maintenance_llm_deadline_exceeded"
        mark_llm_deferral(value, reason)
        raise LLMDeadlineExceeded(reason)


@contextmanager
def llm_provider_slot(
    minimum_completion_seconds: float = 0.0,
) -> Iterator[None]:
    """Bound endpoint-wide provider concurrency without starting too late.

    Route executors and their internal LLM batches may run concurrently, but
    they all pass this one endpoint gate immediately before invoking a real or
    injected provider.  Waiting for a slot may not consume the completion
    runway reserved by the active maintenance scope.
    """

    scope = _ACTIVE_LLM_BUDGET.get()
    current_depth = _ACTIVE_LLM_PROVIDER_SLOT_DEPTH.get()
    if current_depth > 0:
        token = _ACTIVE_LLM_PROVIDER_SLOT_DEPTH.set(current_depth + 1)
        try:
            assert_llm_time_remaining(scope)
            yield
        finally:
            _ACTIVE_LLM_PROVIDER_SLOT_DEPTH.reset(token)
        return
    minimum = max(0.0, float(minimum_completion_seconds))
    route_acquired = False
    endpoint_acquired = False
    route_limiter = scope.provider_limiter if scope is not None else None
    if route_limiter is not None:
        route_acquired = acquire_provider_semaphore(
            route_limiter.slots,
            scope=scope,
            minimum_completion_seconds=minimum,
            deferred_reason="maintenance_llm_route_concurrency_deferred",
        )
    try:
        endpoint_acquired = acquire_provider_semaphore(
            _ENDPOINT_LLM_SLOTS,
            scope=scope,
            minimum_completion_seconds=minimum,
            deferred_reason="maintenance_llm_provider_concurrency_deferred",
        )
    except BaseException:
        if route_acquired and route_limiter is not None:
            route_limiter.slots.release()
        raise
    depth_token = _ACTIVE_LLM_PROVIDER_SLOT_DEPTH.set(1)
    try:
        assert_llm_time_remaining(scope)
        yield
    finally:
        _ACTIVE_LLM_PROVIDER_SLOT_DEPTH.reset(depth_token)
        if endpoint_acquired:
            _ENDPOINT_LLM_SLOTS.release()
        if route_acquired and route_limiter is not None:
            route_limiter.slots.release()


def acquire_provider_semaphore(
    semaphore: threading.BoundedSemaphore,
    *,
    scope: LLMBudgetScope | None,
    minimum_completion_seconds: float,
    deferred_reason: str,
) -> bool:
    """Acquire one provider gate without spending its completion runway."""

    if scope is None or scope.deadline_monotonic is None:
        semaphore.acquire()
        return True
    latest_start = scope.deadline_monotonic - minimum_completion_seconds
    wait_seconds = latest_start - time.monotonic()
    if wait_seconds <= 0:
        reason = "maintenance_llm_start_window_insufficient"
        mark_llm_deferral(scope, reason)
        raise LLMStartWindowInsufficient(reason)
    acquired = semaphore.acquire(timeout=wait_seconds)
    if acquired:
        return True
    mark_llm_deferral(scope, deferred_reason)
    raise LLMStartWindowInsufficient(deferred_reason)


def endpoint_llm_concurrency() -> int:
    """Expose the effective endpoint capacity to the common Route scheduler."""

    return _ENDPOINT_LLM_CONCURRENCY


def mark_llm_deferral(
    scope: LLMBudgetScope | None,
    reason: str,
) -> None:
    if scope is not None and reason not in scope.run_state.deferral_reasons:
        scope.run_state.deferral_reasons.append(reason)


def pop_active_llm_deferral() -> str:
    scope = _ACTIVE_LLM_BUDGET.get()
    if scope is None or not scope.run_state.deferral_reasons:
        return ""
    reasons = list(scope.run_state.deferral_reasons)
    scope.run_state.deferral_reasons.clear()
    for prefix in ("endpoint_", "maintenance_"):
        for reason in reasons:
            if reason.startswith(prefix):
                return reason
    return reasons[0]


def active_llm_deadline_monotonic() -> float | None:
    scope = _ACTIVE_LLM_BUDGET.get()
    return scope.deadline_monotonic if scope is not None else None


def earlier_deadline(first: float | None, second: float | None) -> float | None:
    values = [item for item in (first, second) if item is not None]
    return min(values) if values else None


def positive_limit(explicit: int | None, env_name: str, fallback: int) -> int:
    if explicit is not None:
        return max(1, int(explicit))
    try:
        return max(1, int(os.environ.get(env_name, str(fallback))))
    except ValueError:
        return fallback


def bounded_reserve(
    explicit: int | None,
    env_name: str,
    fallback: int,
    total: int,
) -> int:
    try:
        value = (
            int(explicit)
            if explicit is not None
            else int(os.environ.get(env_name, str(fallback)))
        )
    except ValueError:
        value = fallback
    return max(0, min(max(0, int(total) - 1), value))


def event_llm_time_budget_seconds(event_action: str) -> float:
    explicit = str(event_action) == "explicit_refresh"
    env_name = (
        "SHARED_CONTEXT_EXPLICIT_LLM_SECONDS_PER_EVENT"
        if explicit
        else "SHARED_CONTEXT_BACKGROUND_LLM_SECONDS_PER_EVENT"
    )
    fallback = (
        DEFAULT_EXPLICIT_EVENT_SECONDS
        if explicit
        else DEFAULT_BACKGROUND_EVENT_SECONDS
    )
    try:
        value = float(os.environ.get(env_name, str(fallback)))
    except ValueError:
        value = fallback
    return max(1.0, min(3600.0, value))


__all__ = [
    "DEFAULT_ENDPOINT_DAILY_CALLS",
    "DEFAULT_ENDPOINT_EXPLICIT_RESERVED_CALLS",
    "DEFAULT_WORKSPACE_DAILY_CALLS",
    "DEFAULT_WORKSPACE_EXPLICIT_RESERVED_CALLS",
    "DEFAULT_BACKGROUND_EVENT_SECONDS",
    "DEFAULT_EXPLICIT_EVENT_SECONDS",
    "DEFAULT_ENDPOINT_LLM_CONCURRENCY",
    "LLMDeadlineExceeded",
    "LLMStartWindowInsufficient",
    "LLMQuotaExceeded",
    "LocalLLMBudgetLedger",
    "active_llm_timeout",
    "active_llm_deadline_monotonic",
    "assert_llm_time_remaining",
    "assert_llm_start_window",
    "charge_active_llm_call",
    "endpoint_llm_concurrency",
    "event_llm_time_budget_seconds",
    "llm_budget_scope",
    "llm_provider_slot",
    "llm_route_scope",
    "pop_active_llm_deferral",
]
