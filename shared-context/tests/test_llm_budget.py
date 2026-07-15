from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import time

import pytest

from shared_context.plugin.llm_budget import (
    LLMBudgetExceeded,
    LocalLLMBudgetLedger,
    active_llm_timeout,
    charge_active_llm_call,
    llm_budget_scope,
)
from shared_context.contracts.models import (
    ContextEvent,
    Identity,
    LocalPolicies,
    WorkspaceRecord,
)
from shared_context.plugin.events import ContextEventDispatcher
from shared_context.plugin.route_registry import RouteRegistry
from shared_context.plugin.sidecar import LocalSidecar


def test_endpoint_daily_budget_is_atomic_across_workers(tmp_path: Path) -> None:
    ledger = LocalLLMBudgetLedger(
        tmp_path,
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
        except LLMBudgetExceeded as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(attempt, range(20)))

    assert outcomes.count("charged") == 5
    assert outcomes.count("endpoint_daily_llm_call_budget_exhausted") == 15


def test_workspace_budget_and_operation_replay_are_durable(tmp_path: Path) -> None:
    ledger = LocalLLMBudgetLedger(
        tmp_path,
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
    with pytest.raises(LLMBudgetExceeded, match="workspace_daily"):
        ledger.charge(**common, operation_id="operation-c")


def test_background_cannot_consume_explicit_refresh_reserve(tmp_path: Path) -> None:
    ledger = LocalLLMBudgetLedger(
        tmp_path,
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
    with pytest.raises(LLMBudgetExceeded, match="background_llm"):
        ledger.charge(**common, event_action="service_reconcile")

    explicit = ledger.charge(**common, event_action="explicit_refresh")
    assert explicit["status"] == "charged"


def test_active_scope_charges_and_clamps_timeout_to_maintenance_deadline(
    tmp_path: Path,
) -> None:
    ledger = LocalLLMBudgetLedger(
        tmp_path,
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
        with pytest.raises(LLMBudgetExceeded, match="time_budget"):
            charge_active_llm_call("enrich")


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


def test_dispatcher_binds_endpoint_budget_and_route_scope(tmp_path: Path) -> None:
    ledger = LocalLLMBudgetLedger(
        tmp_path,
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
                LLMBudgetExceeded,
                match="endpoint_daily_llm_call_budget_exhausted",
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
    assert first["budget_deferred_workspace_ids"] == ["b"]

    attempted.clear()

    def fast(workspace, **_kwargs):
        attempted.append(workspace.workspace_id)
        return {"status": "skipped", "workspace_id": workspace.workspace_id}

    monkeypatch.setattr(sidecar, "_run_context_trigger_for_workspace", fast)
    second = sidecar.run_context_triggers(
        trigger_name="service_reconcile",
        all_workspaces=True,
    )

    assert second["workspaces_budget_deferred"] == 0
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
    assert first["llm_budget_exhausted_reason"] == (
        "endpoint_background_llm_call_budget_exhausted"
    )
    assert first["budget_deferred_workspace_ids"] == ["d", "e"]

    attempted.clear()
    second = sidecar.run_context_triggers(
        trigger_name="service_reconcile",
        all_workspaces=True,
    )
    assert attempted == ["d"]
    assert second["budget_deferred_workspace_ids"] == ["e", "a", "b", "c"]


def test_shared_budget_database_rejects_process_configuration_mismatch(
    tmp_path: Path,
) -> None:
    LocalLLMBudgetLedger(
        tmp_path,
        endpoint_daily_calls=10,
        workspace_daily_calls=5,
        endpoint_explicit_reserved_calls=2,
        workspace_explicit_reserved_calls=1,
    )
    with pytest.raises(
        RuntimeError,
        match="endpoint_llm_budget_configuration_mismatch",
    ):
        LocalLLMBudgetLedger(
            tmp_path,
            endpoint_daily_calls=11,
            workspace_daily_calls=5,
            endpoint_explicit_reserved_calls=2,
            workspace_explicit_reserved_calls=1,
        )
