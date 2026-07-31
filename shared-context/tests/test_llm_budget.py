from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
import sqlite3
import threading
import time

import pytest

from shared_context.plugin.llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
    LocalLLMBudgetLedger,
    active_llm_timeout,
    assert_llm_start_window,
    charge_active_llm_call,
    llm_budget_scope,
    llm_provider_slot,
)
from shared_context.contracts.models import (
    ContextEvent,
    Identity,
    LocalPolicies,
    WorkspaceRecord,
)
from shared_context.plugin.events import ContextEventDispatcher
from shared_context.plugin.lease_heartbeat import LeaseLostError
from shared_context.plugin.route_registry import RouteRegistry
from shared_context.plugin.sidecar import (
    LocalSidecar,
    route_durable_minimum_start_seconds,
    route_result_has_deferred_work,
    route_durable_time_slice_seconds,
)
from shared_context.cli import build_parser, dispatch


def test_endpoint_daily_budget_is_atomic_across_workers(tmp_path: Path) -> None:
    ledger = LocalLLMBudgetLedger(
        tmp_path,
        enabled=True,
        endpoint_daily_calls=5,
        workspace_daily_calls=5,
        endpoint_explicit_reserved_calls=0,
        workspace_explicit_reserved_calls=0,
    )

    def attempt(index: int) -> str:
        try:
            return str(
                ledger.charge(
                    owner_user_id="gz1270",
                    workspace_id=f"workspace-{index % 2}",
                    route_scope="design_thinking",
                    event_action="service_reconcile",
                    task="admission",
                )["status"]
            )
        except LLMQuotaExceeded as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(attempt, range(20)))

    assert outcomes.count("charged") == 5
    assert outcomes.count("endpoint_daily_llm_call_quota_exhausted") == 15


def test_structured_deferred_payload_requires_real_items() -> None:
    assert route_result_has_deferred_work(None) is False
    assert route_result_has_deferred_work([]) is False
    assert route_result_has_deferred_work(
        {"projections": [], "artifact_tasks": []}
    ) is False
    assert route_result_has_deferred_work(
        {"projections": [{"reason": "provider"}], "artifact_tasks": []}
    ) is True


def test_workspace_budget_and_operation_replay_are_durable(tmp_path: Path) -> None:
    ledger = LocalLLMBudgetLedger(
        tmp_path,
        enabled=True,
        endpoint_daily_calls=10,
        workspace_daily_calls=2,
        endpoint_explicit_reserved_calls=0,
        workspace_explicit_reserved_calls=0,
    )
    common = {
        "owner_user_id": "gz1270",
        "workspace_id": "workspace-a",
        "route_scope": "user_distillation",
        "event_action": "service_reconcile",
        "task": "admission",
    }

    first = ledger.charge(**common, operation_id="operation-a")
    replay = ledger.charge(**common, operation_id="operation-a")
    second = ledger.charge(**common, operation_id="operation-b")

    assert first["status"] == "charged"
    assert replay["status"] == "already_charged"
    assert second["status"] == "charged"
    with pytest.raises(LLMQuotaExceeded, match="workspace_daily"):
        ledger.charge(**common, operation_id="operation-c")


def test_background_cannot_consume_explicit_refresh_reserve(tmp_path: Path) -> None:
    ledger = LocalLLMBudgetLedger(
        tmp_path,
        enabled=True,
        endpoint_daily_calls=3,
        workspace_daily_calls=3,
        endpoint_explicit_reserved_calls=1,
        workspace_explicit_reserved_calls=1,
    )
    common = {
        "owner_user_id": "gz1270",
        "workspace_id": "workspace-a",
        "route_scope": "design_thinking",
        "task": "admission",
    }

    ledger.charge(**common, event_action="service_reconcile")
    ledger.charge(**common, event_action="service_reconcile")
    with pytest.raises(LLMQuotaExceeded, match="background_llm"):
        ledger.charge(**common, event_action="service_reconcile")

    explicit = ledger.charge(**common, event_action="explicit_refresh")
    assert explicit["status"] == "charged"


def test_active_scope_charges_and_clamps_timeout_to_maintenance_deadline(
    tmp_path: Path,
) -> None:
    ledger = LocalLLMBudgetLedger(
        tmp_path,
        enabled=True,
        endpoint_daily_calls=3,
        workspace_daily_calls=3,
    )
    deadline = time.monotonic() + 0.5

    with llm_budget_scope(
        ledger,
        owner_user_id="gz1270",
        workspace_id="workspace-a",
        route_scope="project_context_assets",
        event_action="service_reconcile",
        deadline_monotonic=deadline,
    ):
        charged = charge_active_llm_call("enrich", "operation-a")
        assert charged is not None and charged["status"] == "charged"
        assert 0.1 <= active_llm_timeout(30.0) <= 0.5


def test_expired_active_scope_rejects_before_charging(tmp_path: Path) -> None:
    ledger = LocalLLMBudgetLedger(tmp_path)
    with llm_budget_scope(
        ledger,
        owner_user_id="gz1270",
        workspace_id="workspace-a",
        deadline_monotonic=time.monotonic() - 1,
    ):
        with pytest.raises(LLMDeadlineExceeded, match="deadline"):
            charge_active_llm_call("enrich")


def test_provider_start_window_rejects_before_charging(tmp_path: Path) -> None:
    ledger = LocalLLMBudgetLedger(tmp_path)
    with llm_budget_scope(
        ledger,
        owner_user_id="gz1270",
        workspace_id="workspace-a",
        route_scope="design_thinking",
        event_action="service_reconcile",
        deadline_monotonic=time.monotonic() + 30,
    ):
        with pytest.raises(
            LLMStartWindowInsufficient,
            match="start_window_insufficient",
        ):
            assert_llm_start_window(125)

    with sqlite3.connect(ledger.db_path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM llm_call_charges"
        ).fetchone()[0] == 0


def test_maintenance_workspace_rotation_is_durable(tmp_path: Path) -> None:
    ledger = LocalLLMBudgetLedger(tmp_path)

    assert ledger.rotate_workspaces("service", ["c", "a", "b"]) == [
        "a",
        "b",
        "c",
    ]
    ledger.advance_workspace_cursor("service", "b")

    restarted = LocalLLMBudgetLedger(tmp_path)
    assert restarted.rotate_workspaces("service", ["c", "a", "b"]) == [
        "c",
        "a",
        "b",
    ]


def test_durable_route_dispatch_has_activity_fence_deadline_and_fair_resume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    for workspace_id in ("a", "b"):
        root = tmp_path / workspace_id
        root.mkdir()
        sidecar.state.enable_workspace(root, workspace_id=workspace_id)
    attempted: list[str] = []
    slow_once = True

    class DurableRoute:
        route_scope = "durable_test"
        subscriptions = frozenset()

        def accepts(self, _event):
            return False

        def drain_due_work(
            self,
            _identity,
            workspace,
            _policies,
            *,
            execution_guard,
        ):
            nonlocal slow_once
            execution_guard()
            attempted.append(workspace.workspace_id)
            if slow_once:
                slow_once = False
                time.sleep(0.08)
            return {
                "status": "ok",
                "processed_count": 1,
                "deferred_count": 0,
                "failed_count": 0,
                "discovery_ran": False,
                "event_marker_written": False,
            }

    sidecar.route_registry = RouteRegistry([DurableRoute()])
    first = sidecar._drain_due_route_work(
        identity,
        maintenance_deadline=time.monotonic() + 0.05,
    )

    assert attempted == ["a"]
    assert first["status"] == "partial"
    assert first["deadline_deferred_workspace_ids"] == ["b"]
    assert first["event_admission_used"] is False
    assert first["discovery_ran"] is False
    assert first["event_marker_written"] is False

    attempted.clear()
    second = sidecar._drain_due_route_work(
        identity,
        maintenance_deadline=time.monotonic() + 2,
    )
    assert second["status"] == "ok"
    assert attempted == ["b", "a"]

    attempted.clear()
    monkeypatch.setattr(
        sidecar.window_activity,
        "durable_work_admission",
        lambda workspace_id: {
            "allowed": False,
            "workspace_id": workspace_id,
            "reason": "window_operation_active",
        },
    )
    fenced = sidecar._drain_due_route_work(
        identity,
        maintenance_deadline=time.monotonic() + 2,
    )
    assert attempted == []
    assert len(fenced["skipped_workspaces"]) == 2


def test_window_partitioned_route_runs_sibling_work_while_legacy_route_stays_fenced(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = sidecar.state.enable_workspace(
        root,
        workspace_id="workspace-a",
    )
    sidecar.window_activity.record(
        workspace,
        {
            "window_id_hash": "window-active",
            "window_identity_reliable": True,
            "session_id_hash": "session-active",
            "session_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_order": 1,
        },
    )
    sidecar.window_activity.record(
        workspace,
        {
            "window_id_hash": "window-silent",
            "window_identity_reliable": True,
            "session_id_hash": "session-silent",
            "session_identity_reliable": True,
            "agent_name": "cursor",
            "native_hook_event": "Stop",
            "observed_order": 2,
        },
    )
    observed: dict[str, object] = {}

    class WindowAwareRoute:
        route_scope = "design_thinking"
        subscriptions = frozenset()
        durable_concurrency_safe = True
        durable_window_partition_aware = True

        def accepts(self, _event):
            return False

        def drain_due_work(
            self,
            _identity,
            _workspace,
            _policies,
            *,
            execution_guard,
            excluded_origin_window_id_hashes,
        ):
            observed["aware_ran"] = True
            observed["excluded"] = tuple(
                excluded_origin_window_id_hashes
            )
            execution_guard()
            execution_guard(origin_window_id_hash="window-silent")
            try:
                execution_guard(origin_window_id_hash="window-active")
            except LeaseLostError:
                observed["active_fenced"] = True
            return {"status": "ok", "processed_count": 1}

    class LegacyRoute:
        route_scope = "public_project_work_progress"
        subscriptions = frozenset()
        durable_concurrency_safe = True

        def accepts(self, _event):
            return False

        def drain_due_work(
            self,
            _identity,
            _workspace,
            _policies,
            *,
            execution_guard,
        ):
            observed["legacy_ran"] = True
            execution_guard()
            return {"status": "ok", "processed_count": 1}

    sidecar.route_registry = RouteRegistry(
        [WindowAwareRoute(), LegacyRoute()]
    )

    result = sidecar._drain_due_route_work(
        identity,
        maintenance_deadline=time.monotonic() + 2,
    )

    assert observed == {
        "aware_ran": True,
        "excluded": ("window-active",),
        "active_fenced": True,
    }
    assert [
        item["route_scope"] for item in result["route_results"]
    ] == ["design_thinking"]
    assert any(
        item.get("route_scope") == "public_project_work_progress"
        and item["reason"] == "window_operation_active"
        for item in result["skipped_workspaces"]
    )


def test_durable_route_can_declare_a_bounded_independent_time_slice() -> None:
    class DefaultRoute:
        pass

    class UserRoute:
        durable_time_slice_seconds = 150.0
        durable_minimum_start_seconds = 125.0

    class OversizedRoute:
        durable_time_slice_seconds = 900.0

    assert route_durable_time_slice_seconds(DefaultRoute()) == 30.0
    assert route_durable_time_slice_seconds(UserRoute()) == 150.0
    assert route_durable_time_slice_seconds(OversizedRoute()) == 300.0
    assert route_durable_minimum_start_seconds(DefaultRoute()) == 0.0
    assert route_durable_minimum_start_seconds(UserRoute()) == 125.0
    assert route_durable_minimum_start_seconds(OversizedRoute()) == 0.0


def test_long_route_waits_for_full_llm_runway_without_blocking_short_route(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    root = tmp_path / "workspace"
    root.mkdir()
    sidecar.state.enable_workspace(root, workspace_id="workspace-a")

    class Clock:
        value = 1_000.0

        def monotonic(self) -> float:
            return self.value

    clock = Clock()
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.monotonic",
        clock.monotonic,
    )
    monkeypatch.setattr(
        "shared_context.plugin.llm_budget.time.monotonic",
        clock.monotonic,
    )
    attempted: list[str] = []

    class Route:
        subscriptions = frozenset()

        def __init__(
            self,
            route_scope: str,
            *,
            time_slice: float = 30.0,
            minimum_start: float = 0.0,
        ) -> None:
            self.route_scope = route_scope
            self.durable_time_slice_seconds = time_slice
            self.durable_minimum_start_seconds = minimum_start

        def accepts(self, _event):
            return False

        def drain_due_work(
            self,
            _identity,
            _workspace,
            _policies,
            *,
            execution_guard,
        ):
            execution_guard()
            attempted.append(self.route_scope)
            return {"status": "ok", "processed_count": 1}

    sidecar.route_registry = RouteRegistry(
        [
            Route(
                "a_long",
                time_slice=150.0,
                minimum_start=150.0,
            ),
            Route("b_short"),
        ]
    )

    result = sidecar._drain_due_route_work(
        identity,
        maintenance_deadline=clock.monotonic() + 60.0,
    )

    assert attempted == ["b_short"]
    assert result["deadline_deferred_routes"] == [
        {
            "workspace_id": "workspace-a",
            "route_scope": "a_long",
            "reason": "insufficient_route_start_window",
            "required_seconds": "150.0",
            "remaining_seconds": "60.0",
        }
    ]
    assert result["route_results"][0]["route_scope"] == "b_short"
    assert result["continuous_drain_recommended"] is True


def test_durable_route_cursor_persists_within_workspace_after_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    root = tmp_path / "workspace"
    root.mkdir()
    sidecar.state.enable_workspace(root, workspace_id="workspace-a")

    class Clock:
        value = 1_000.0

        def monotonic(self) -> float:
            return self.value

        def advance(self, seconds: float) -> None:
            self.value += seconds

    clock = Clock()
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.monotonic",
        clock.monotonic,
    )
    monkeypatch.setattr(
        "shared_context.plugin.llm_budget.time.monotonic",
        clock.monotonic,
    )
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.DURABLE_ROUTE_TIME_SLICE_SECONDS",
        5.0,
    )
    attempted: list[str] = []

    class Route:
        subscriptions = frozenset()

        def __init__(self, route_scope: str, *, slow: bool = False):
            self.route_scope = route_scope
            self.slow = slow

        def accepts(self, _event):
            return False

        def drain_due_work(
            self,
            _identity,
            _workspace,
            _policies,
            *,
            execution_guard,
        ):
            execution_guard()
            attempted.append(self.route_scope)
            if self.slow:
                clock.advance(6.0)
                execution_guard()
            return {"status": "ok", "processed_count": 1}

    routes = [
        Route("design_thinking", slow=True),
        Route("user_distillation"),
    ]
    sidecar.route_registry = RouteRegistry(routes)
    first = sidecar._drain_due_route_work(
        identity,
        maintenance_deadline=clock.monotonic() + 5.0,
    )

    assert attempted == ["design_thinking"]
    assert first["deadline_deferred_routes"] == [
        {
            "workspace_id": "workspace-a",
            "route_scope": "user_distillation",
        }
    ]
    assert first["route_results"][0]["failure_class"] == "deadline"
    assert first["continuous_drain_recommended"] is True

    # Re-open the ledger from the same local runtime: the Route cursor is not
    # process memory and User starts before the Route that consumed the prior
    # pass deadline.
    restarted = LocalSidecar(tmp_path / "home", tmp_path / "team")
    restarted.route_registry = RouteRegistry(routes)
    attempted.clear()
    second = restarted._drain_due_route_work(
        identity,
        maintenance_deadline=clock.monotonic() + 20.0,
    )

    assert second["route_order_by_workspace"]["workspace-a"] == [
        "user_distillation",
        "design_thinking",
    ]
    assert attempted[0] == "user_distillation"
    assert second["workspace_route_cursor_persisted"] is True


def test_concurrency_safe_durable_routes_overlap_with_stable_result_order(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    root = tmp_path / "workspace"
    root.mkdir()
    sidecar.state.enable_workspace(root, workspace_id="workspace-a")
    barrier = threading.Barrier(2, timeout=5)
    lock = threading.Lock()
    active = 0
    maximum_active = 0

    class Route:
        subscriptions = frozenset()
        durable_concurrency_safe = True

        def __init__(self, route_scope: str) -> None:
            self.route_scope = route_scope

        def accepts(self, _event):
            return False

        def drain_due_work(
            self,
            _identity,
            _workspace,
            _policies,
            *,
            execution_guard,
        ):
            nonlocal active, maximum_active
            execution_guard()
            with lock:
                active += 1
                maximum_active = max(maximum_active, active)
            try:
                barrier.wait()
                time.sleep(0.03)
                return {"status": "ok", "processed_count": 1}
            finally:
                with lock:
                    active -= 1

    sidecar.route_registry = RouteRegistry(
        [Route("design_thinking"), Route("user_distillation")]
    )
    result = sidecar._drain_due_route_work(
        identity,
        maintenance_deadline=time.monotonic() + 2,
    )

    assert result["status"] == "ok"
    assert maximum_active == 2
    assert [
        item["route_scope"] for item in result["route_results"]
    ] == result["route_order_by_workspace"]["workspace-a"]


def test_endpoint_provider_slots_cap_nested_route_concurrency() -> None:
    barrier = threading.Barrier(8, timeout=5)
    lock = threading.Lock()
    active = 0
    maximum_active = 0

    def invoke_provider() -> None:
        nonlocal active, maximum_active
        barrier.wait()
        with llm_provider_slot():
            with lock:
                active += 1
                maximum_active = max(maximum_active, active)
            try:
                time.sleep(0.03)
            finally:
                with lock:
                    active -= 1

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(lambda _index: invoke_provider(), range(8)))

    assert maximum_active == 4


def test_concurrent_routes_receive_independent_provider_shares(
    tmp_path: Path,
) -> None:
    ledger = LocalLLMBudgetLedger(tmp_path)
    start = threading.Barrier(8, timeout=5)
    lock = threading.Lock()
    active_by_route = {"design_thinking": 0, "user_distillation": 0}
    maximum_by_route = {"design_thinking": 0, "user_distillation": 0}
    maximum_global = 0

    def run_route(route_scope: str) -> None:
        with llm_budget_scope(
            ledger,
            owner_user_id="gz1270",
            workspace_id="workspace-a",
            route_scope=route_scope,
            provider_concurrency_limit=2,
        ):
            def invoke_provider() -> None:
                nonlocal maximum_global
                start.wait()
                with llm_provider_slot():
                    with lock:
                        active_by_route[route_scope] += 1
                        maximum_by_route[route_scope] = max(
                            maximum_by_route[route_scope],
                            active_by_route[route_scope],
                        )
                        maximum_global = max(
                            maximum_global,
                            sum(active_by_route.values()),
                        )
                    try:
                        time.sleep(0.03)
                    finally:
                        with lock:
                            active_by_route[route_scope] -= 1

            with ThreadPoolExecutor(max_workers=4) as executor:
                futures = []
                for _index in range(4):
                    context = copy_context()
                    futures.append(executor.submit(context.run, invoke_provider))
                for future in futures:
                    future.result()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(run_route, "design_thinking"),
            executor.submit(run_route, "user_distillation"),
        ]
        for future in futures:
            future.result()

    assert maximum_by_route == {
        "design_thinking": 2,
        "user_distillation": 2,
    }
    assert maximum_global == 4


def test_all_concurrency_safe_routes_receive_first_wave_runway(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    root = tmp_path / "workspace"
    root.mkdir()
    sidecar.state.enable_workspace(root, workspace_id="workspace-a")
    first_wave = threading.Barrier(3, timeout=5)
    lock = threading.Lock()

    class Clock:
        value = 1_000.0
        advanced = False

        def monotonic(self) -> float:
            with lock:
                return self.value

        def advance_once(self, seconds: float) -> None:
            with lock:
                if self.advanced:
                    return
                self.value += seconds
                self.advanced = True

    clock = Clock()
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.monotonic",
        clock.monotonic,
    )
    monkeypatch.setattr(
        "shared_context.plugin.llm_budget.time.monotonic",
        clock.monotonic,
    )
    attempted: list[str] = []

    class Route:
        subscriptions = frozenset()
        durable_concurrency_safe = True
        durable_time_slice_seconds = 150.0
        durable_minimum_start_seconds = 100.0

        def __init__(self, route_scope: str) -> None:
            self.route_scope = route_scope

        def accepts(self, _event):
            return False

        def drain_due_work(
            self,
            _identity,
            _workspace,
            _policies,
            *,
            execution_guard,
        ):
            execution_guard()
            assert_llm_start_window(100.0)
            attempted.append(self.route_scope)
            first_wave.wait()
            if self.route_scope == "design_thinking":
                clock.advance_once(60.0)
            return {"status": "ok", "processed_count": 1}

    sidecar.route_registry = RouteRegistry(
        [
            Route("design_thinking"),
            Route("project_context_assets"),
            Route("user_distillation"),
        ]
    )
    result = sidecar._drain_due_route_work(
        identity,
        maintenance_deadline=1_500.0,
    )

    assert set(attempted) == {
        "design_thinking",
        "project_context_assets",
        "user_distillation",
    }
    assert [
        item["status"] for item in result["route_results"]
    ] == ["ok", "ok", "ok"]
    assert result["deadline_deferred_routes"] == []
    assert [
        item["provider_concurrency_limit"]
        for item in result["route_results"]
    ] == [2, 1, 1]


def test_event_routes_receive_fair_time_slices(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_EXPLICIT_LLM_SECONDS_PER_EVENT", "900")
    ledger = LocalLLMBudgetLedger(tmp_path)

    class Clock:
        value = 1_000.0

        def monotonic(self) -> float:
            return self.value

        def advance(self, seconds: float) -> None:
            self.value += seconds

    clock = Clock()
    monkeypatch.setattr(
        "shared_context.plugin.events.time.monotonic",
        clock.monotonic,
    )
    monkeypatch.setattr(
        "shared_context.plugin.llm_budget.time.monotonic",
        clock.monotonic,
    )
    calls: list[str] = []

    class ExpensiveRoute:
        route_scope = "design_thinking"
        subscriptions = frozenset({"explicit_refresh"})
        durable_time_slice_seconds = 240.0

        def accepts(self, _event):
            return True

        def run_event(self, *_args, execution_guard, **_kwargs):
            execution_guard()
            calls.append(self.route_scope)
            clock.advance(active_llm_timeout(800.0))
            return {"status": "ok", "route_scope": self.route_scope}

    class FollowingRoute(ExpensiveRoute):
        route_scope = "user_distillation"

        def run_event(self, *_args, execution_guard, **_kwargs):
            execution_guard()
            assert_llm_start_window(185.0)
            calls.append(self.route_scope)
            return {"status": "ok", "route_scope": self.route_scope}

    result = ContextEventDispatcher(
        RouteRegistry([ExpensiveRoute(), FollowingRoute()]),
        llm_budget=ledger,
    ).dispatch(
        ContextEvent("gz1270", "explicit_refresh", "test"),
        Identity("gz1270", "device-a"),
        WorkspaceRecord("workspace-a", str(tmp_path), "workspace"),
        LocalPolicies(),
    )

    assert calls == ["design_thinking", "user_distillation"]
    assert result["status"] == "ok"
    assert result["routes_executed"] == 2


def test_background_pass_reserves_event_discovery_after_durable_routes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(
        "SHARED_CONTEXT_BACKGROUND_LLM_SECONDS_PER_EVENT",
        "100",
    )
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270")

    class Clock:
        value = 2_000.0

        def monotonic(self) -> float:
            return self.value

    clock = Clock()
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.monotonic",
        clock.monotonic,
    )
    calls: list[str] = []
    durable_deadlines: list[float] = []

    def consume_durable_reservation(_identity, *, maintenance_deadline):
        calls.append("durable")
        durable_deadlines.append(maintenance_deadline)
        clock.value = maintenance_deadline
        return {"status": "ok", "route_results": []}

    def emit_silence(_identity):
        calls.append("silence_event")
        return []

    def reconcile(**_kwargs):
        calls.append("service_reconcile_event")
        return {"status": "ok", "results": []}

    monkeypatch.setattr(
        sidecar,
        "_drain_due_route_work",
        consume_durable_reservation,
    )
    monkeypatch.setattr(sidecar, "_emit_long_silence_events", emit_silence)
    monkeypatch.setattr(sidecar, "run_context_triggers", reconcile)

    result = sidecar.run_background_maintenance_once()

    assert calls == [
        "durable",
        "silence_event",
        "service_reconcile_event",
    ]
    assert durable_deadlines == [2_080.0]
    assert result["maintenance_time_budget"] == {
        "total_seconds": 100.0,
        "durable_route_deadline_offset_seconds": 80.0,
        "downstream_event_reserve_seconds": 20.0,
        "service_reconcile_reserve_seconds": 10.0,
        "durable_route_time_slice_seconds": 30.0,
    }


def test_dispatcher_binds_endpoint_budget_and_route_scope(tmp_path: Path) -> None:
    ledger = LocalLLMBudgetLedger(
        tmp_path,
        enabled=True,
        endpoint_daily_calls=1,
        workspace_daily_calls=1,
        endpoint_explicit_reserved_calls=0,
        workspace_explicit_reserved_calls=0,
    )

    class BudgetRoute:
        route_scope = "budget_route"
        subscriptions = frozenset({"workspace_opened"})

        def accepts(self, _event):
            return True

        def run_event(self, *_args, execution_guard, **_kwargs):
            execution_guard()
            charge_active_llm_call("first")
            with pytest.raises(
                LLMQuotaExceeded,
                match="endpoint_daily_llm_call_quota_exhausted",
            ):
                charge_active_llm_call("second")
            return {"status": "ok", "route_scope": self.route_scope}

    dispatcher = ContextEventDispatcher(
        RouteRegistry([BudgetRoute()]),
        llm_budget=ledger,
    )
    result = dispatcher.dispatch(
        ContextEvent("gz1270", "workspace_opened", "test"),
        Identity("gz1270", "device-a"),
        WorkspaceRecord("workspace-a", str(tmp_path), "workspace"),
        LocalPolicies(),
    )

    assert result["status"] == "ok"
    assert result["routes_executed"] == 1


def test_all_workspace_maintenance_has_total_deadline_and_fair_resume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_BACKGROUND_LLM_SECONDS_PER_EVENT", "1")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270")
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    sidecar.state.enable_workspace(first_root, workspace_id="a")
    sidecar.state.enable_workspace(second_root, workspace_id="b")
    attempted: list[str] = []

    def slow_first(workspace, **_kwargs):
        attempted.append(workspace.workspace_id)
        time.sleep(1.05)
        return {"status": "skipped", "workspace_id": workspace.workspace_id}

    monkeypatch.setattr(sidecar, "_run_context_trigger_for_workspace", slow_first)
    first = sidecar.run_context_triggers(
        trigger_name="service_reconcile",
        all_workspaces=True,
    )

    assert attempted == ["a"]
    assert first["deadline_deferred_workspace_ids"] == ["b"]
    assert first["llm_deadline_exceeded_reason"] == (
        "maintenance_llm_deadline_exceeded"
    )

    attempted.clear()

    def fast(workspace, **_kwargs):
        attempted.append(workspace.workspace_id)
        return {"status": "skipped", "workspace_id": workspace.workspace_id}

    monkeypatch.setattr(sidecar, "_run_context_trigger_for_workspace", fast)
    second = sidecar.run_context_triggers(
        trigger_name="service_reconcile",
        all_workspaces=True,
    )

    assert second["workspaces_deadline_deferred"] == 0
    assert attempted == ["b", "a"]


def test_explicit_refresh_cannot_expand_to_all_workspaces(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270")

    result = sidecar.run_context_triggers(
        trigger_name="explicit_refresh",
        all_workspaces=True,
        force=True,
    )

    assert result == {
        "status": "invalid_request",
        "reason": "all_workspaces_only_supports_service_reconcile",
        "trigger_name": "explicit_refresh",
    }


def test_endpoint_budget_exhaustion_stops_pass_and_advances_fair_cursor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_LLM_BUDGET_ENABLED", "true")
    monkeypatch.setenv("SHARED_CONTEXT_ENDPOINT_LLM_CALLS_PER_DAY", "3")
    monkeypatch.setenv("SHARED_CONTEXT_WORKSPACE_LLM_CALLS_PER_DAY", "3")
    monkeypatch.setenv(
        "SHARED_CONTEXT_ENDPOINT_EXPLICIT_LLM_CALLS_RESERVED_PER_DAY",
        "1",
    )
    monkeypatch.setenv(
        "SHARED_CONTEXT_WORKSPACE_EXPLICIT_LLM_CALLS_RESERVED_PER_DAY",
        "0",
    )
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270")
    for workspace_id in ("a", "b", "c", "d", "e"):
        root = tmp_path / workspace_id
        root.mkdir()
        sidecar.state.enable_workspace(root, workspace_id=workspace_id)
    attempted: list[str] = []

    def consume(workspace, **_kwargs):
        attempted.append(workspace.workspace_id)
        charge_active_llm_call("maintenance-test")
        return {"status": "ok", "workspace_id": workspace.workspace_id}

    monkeypatch.setattr(sidecar, "_run_context_trigger_for_workspace", consume)
    first = sidecar.run_context_triggers(
        trigger_name="service_reconcile",
        all_workspaces=True,
    )

    assert attempted == ["a", "b", "c"]
    assert first["llm_quota_exhausted_reason"] == (
        "endpoint_background_llm_call_quota_exhausted"
    )
    assert first["quota_deferred_workspace_ids"] == ["d", "e"]

    attempted.clear()
    second = sidecar.run_context_triggers(
        trigger_name="service_reconcile",
        all_workspaces=True,
    )
    assert attempted == ["d"]
    assert second["quota_deferred_workspace_ids"] == ["e", "a", "b", "c"]


def test_shared_budget_database_accepts_runtime_configuration_change(
    tmp_path: Path,
) -> None:
    LocalLLMBudgetLedger(
        tmp_path,
        endpoint_daily_calls=10,
        workspace_daily_calls=5,
        endpoint_explicit_reserved_calls=2,
        workspace_explicit_reserved_calls=1,
    )
    changed = LocalLLMBudgetLedger(
        tmp_path,
        enabled=True,
        endpoint_daily_calls=11,
        workspace_daily_calls=5,
        endpoint_explicit_reserved_calls=2,
        workspace_explicit_reserved_calls=1,
    )
    assert changed.configuration()["endpoint_daily_calls"] == 11


def test_unlimited_mode_keeps_auditing_without_rejecting_calls(
    tmp_path: Path,
) -> None:
    ledger = LocalLLMBudgetLedger(
        tmp_path,
        enabled=False,
        endpoint_daily_calls=1,
        workspace_daily_calls=1,
    )
    outcomes = [
        ledger.charge(
            owner_user_id="gz1270",
            workspace_id="workspace-a",
            route_scope="user_distillation",
            event_action="service_reconcile",
            task="admission",
            operation_id=f"unlimited-{index}",
        )
        for index in range(20)
    ]
    assert all(item["status"] == "charged" for item in outcomes)
    assert all(item["budget_enabled"] is False for item in outcomes)
    assert all(item["endpoint_remaining"] is None for item in outcomes)


def test_cli_switches_live_budget_between_limited_and_unlimited(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    parser = build_parser()
    limited = dispatch(
        parser.parse_args(
            [
                "config",
                "llm-budget",
                "limit",
                "--endpoint-daily-calls",
                "2",
                "--workspace-daily-calls",
                "2",
                "--endpoint-explicit-reserved-calls",
                "0",
                "--workspace-explicit-reserved-calls",
                "0",
            ]
        ),
        sidecar,
    )
    assert limited["llm_budget"]["mode"] == "limited"
    common = {
        "owner_user_id": "gz1270",
        "workspace_id": "workspace-a",
        "route_scope": "user_distillation",
        "event_action": "service_reconcile",
        "task": "admission",
    }
    sidecar.llm_budget.charge(**common, operation_id="limited-a")
    sidecar.llm_budget.charge(**common, operation_id="limited-b")
    with pytest.raises(LLMQuotaExceeded, match="endpoint_daily"):
        sidecar.llm_budget.charge(**common, operation_id="limited-c")

    unlimited = dispatch(
        parser.parse_args(["config", "llm-budget", "unlimited"]),
        sidecar,
    )
    assert unlimited["llm_budget"]["mode"] == "unlimited"
    assert unlimited["applies_immediately"] is True
    resumed = sidecar.llm_budget.charge(**common, operation_id="unlimited-c")
    assert resumed["status"] == "charged"
    assert resumed["budget_enabled"] is False
