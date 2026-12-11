from __future__ import annotations

from concurrent.futures import CancelledError, Future
from dataclasses import replace
from pathlib import Path
from threading import Event
import time
from typing import Any

import pytest

from shared_context.contracts import http_client
from shared_context.contracts.query import validate_search_query
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.assist_runtime.application.consumption_kernel import (
    BoundedExecutor,
    ConsumptionKernel,
    ExecutorCapacityExceeded,
)
from shared_context.plugin.assist_runtime.application.contracts import (
    CheckpointDeclaration,
)
from shared_context.plugin.assist_runtime.domain import AssistTaskAggregate
from shared_context.plugin.assist_runtime.ports.consumption import RecallResponse, UsagePorts
from shared_context.plugin.assist_runtime.profiles.consumption_profiles import (
    ConsumptionProfileRegistry,
    DESIGN_DECISION_PROFILE,
    PROJECT_CONTEXT_PROFILE,
)
from shared_context.plugin.assist_runtime.route_adapters.base import (
    AdapterResult,
    BaseRouteAdapter,
    MatchResult,
)


class _NeverCalledPort:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"unexpected_port_access:{name}")


def _ports() -> UsagePorts:
    port = _NeverCalledPort()
    return UsagePorts(
        recall=port,
        design_subjects=port,
        exact_read=port,
        handbook=port,
        progress=port,
    )


def _declaration() -> CheckpointDeclaration:
    return CheckpointDeclaration.from_dict(
        {
            "schema": "assist_checkpoint.v6",
            "request_id": "req_budget",
            "checkpoint_type": "plan",
            "task_id": "task_budget",
            "task_generation": 1,
            "expected_task_revision": 1,
            "directive_nonce": "nonce_budget",
            "workspace_ref": {
                "workspace_id": "workspace_budget",
                "project_id": "project_budget",
                "workspace_path": "D:/project",
            },
            "task_understanding": {
                "goal": "Exercise the authority read budget",
                "task_phase": "plan",
                "files": [],
                "modules": [],
                "features": [],
                "users": [],
            },
            "planned_actions": ["Read bounded authority context"],
            "uncertainties": [],
            "known_evidence": [],
            "reported_conflicts": [],
            "context_needs": [],
            "semantic_admission": {
                "trigger_source": "hook_directive",
                "context_dependencies": ["shared_resources"],
                "explicit_context_vetoes": [],
            },
            "consumption_request": {
                "capabilities": ["apply"],
                "output_target": "implementation_plan",
                "output_use": "implementation",
                "result_extent": "bounded",
                "mode_commands": [],
                "work_focus_selectors": [],
                "team_method_focus": {
                    "schema": "assist_team_method_focus.v3",
                    "focus_mode": "none",
                    "identity_value": "",
                    "retrieval_query": "",
                },
                "subject_mode": "none",
                "required_subjects": [],
            },
            "conversation_coverage": {
                "window_ref": "window_budget",
                "compaction_generation": 0,
                "memory_status": "active",
            },
            "limits": {
                "max_candidates": 8,
                "max_context_tokens": 1000,
            },
            "completion_claims": [],
        }
    )


def _aggregate() -> AssistTaskAggregate:
    return AssistTaskAggregate.new(
        task_id="task_budget",
        agent_name="codex",
        session_ref="session_budget",
        window_ref="window_budget",
        workspace_id="workspace_budget",
        workspace_path_fingerprint=sha256_text(str(Path("D:/project").resolve())),
        project_id="project_budget",
        task_phase="plan",
        now="2026-07-30T10:00:00+08:00",
    )


def test_kernel_recall_query_is_valid_by_public_contract_under_both_limits() -> None:
    declaration = _declaration()
    declaration = replace(
        declaration,
        task_understanding=replace(
            declaration.task_understanding,
            goal="Implement bounded shared context recall",
            features=tuple(f"feature_term_{index}" for index in range(40)),
            modules=("module_after_feature_budget",),
            files=("src/file_after_module_budget.py",),
        ),
        context_needs=tuple(f"context_need_{index}" for index in range(40)),
        uncertainties=("uncertainty_after_context_budget",),
    )

    query = ConsumptionKernel._recall_query(declaration)
    contract = validate_search_query(query, allow_empty=False)

    assert contract.value == query
    assert len(query) <= 2_000
    assert query.startswith(
        "feature_term_0；module_after_feature_budget；"
        "Implement bounded shared context recall"
    )
    assert "feature_term_1" in query
    assert "uncertainty_after_context_budget" in query

    character_limited = replace(
        declaration,
        task_understanding=replace(
            declaration.task_understanding,
            goal="边界" * 2_000,
            features=(),
            modules=(),
            files=(),
        ),
        context_needs=(),
        uncertainties=(),
    )
    long_query = ConsumptionKernel._recall_query(character_limited)
    assert len(long_query) == 2_000
    assert validate_search_query(long_query, allow_empty=False).value == long_query


def test_kernel_recall_prioritizes_identity_and_deduplicates_semantic_hints() -> None:
    declaration = replace(
        _declaration(),
        task_understanding=replace(
            _declaration().task_understanding,
            goal="判断团队为什么放弃旧方向",
            features=("项目上下文资产治理",),
            modules=("共享上下文资产发现与治理",),
            files=("routes/route-1-project-context-assets.md",),
        ),
        context_needs=(
            "design_history",
            "核对路径发现机制的历史取舍",
            "project_rules",
            "shared_resources",
        ),
        uncertainties=("是否应该恢复旧做法",),
    )

    query = ConsumptionKernel._recall_query(declaration)

    assert query.startswith(
        "项目上下文资产治理；共享上下文资产发现与治理；"
        "design_history；project_rules；判断团队为什么放弃旧方向"
    )
    assert "核对路径发现机制的历史取舍" in query
    assert "routes/route-1-project-context-assets.md" in query
    assert query.count("design_history") == 1
    assert query.count("project_rules") == 1
    assert "shared_resources" not in query


class _NoReadAdapter(BaseRouteAdapter):
    query_kind = "none"

    def __init__(self, profile: Any) -> None:
        self.profile = profile
        self.consume_calls = 0

    def match(self, declaration: Any, aggregate: Any) -> MatchResult:
        del declaration, aggregate
        return MatchResult(True, ("budget_test",))

    def consume(self, value: Any) -> AdapterResult:
        del value
        self.consume_calls += 1
        return AdapterResult(query_status="ok")


class _SlowAdapter(_NoReadAdapter):
    def __init__(self, profile: Any, delay_seconds: float) -> None:
        super().__init__(profile)
        self.delay_seconds = delay_seconds

    def consume(self, value: Any) -> AdapterResult:
        del value
        self.consume_calls += 1
        time.sleep(self.delay_seconds)
        return AdapterResult(query_status="ok")


class _RecordingExecutor(BoundedExecutor):
    def __init__(self, *, max_workers: int, max_pending: int) -> None:
        super().__init__(max_workers=max_workers, max_pending=max_pending)
        self.submitted: list[Future[Any]] = []

    def submit(self, function: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
        future = super().submit(function, *args, **kwargs)
        self.submitted.append(future)
        return future


def test_bounded_executor_counts_running_and_queued_work() -> None:
    started = Event()
    release = Event()
    executor = BoundedExecutor(max_workers=1, max_pending=1)

    def blocking_read() -> str:
        started.set()
        assert release.wait(2.0)
        return "running"

    first = executor.submit(blocking_read)
    try:
        assert started.wait(1.0)
        second = executor.submit(lambda: "queued")

        with pytest.raises(
            ExecutorCapacityExceeded,
            match="assist_authority_read_capacity_exhausted",
        ):
            executor.submit(lambda: "overflow")

        assert executor.snapshot() == {
            "capacity": 2,
            "in_flight": 2,
            "peak_in_flight": 2,
        }
        release.set()
        assert first.result(timeout=1.0) == "running"
        assert second.result(timeout=1.0) == "queued"
        assert executor.snapshot()["in_flight"] == 0
    finally:
        release.set()
        executor.shutdown(wait=True, cancel_futures=True)


def test_timeout_cancellation_removes_queued_authority_read() -> None:
    started = Event()
    release = Event()
    executor = BoundedExecutor(max_workers=1, max_pending=1)

    def blocking_read() -> str:
        started.set()
        assert release.wait(2.0)
        return "running"

    first = executor.submit(blocking_read)
    try:
        assert started.wait(1.0)
        queued = executor.submit(lambda: "must_not_run")

        ConsumptionKernel._cancel_unfinished((first, queued))

        assert not first.cancelled()
        assert queued.cancelled()
        with pytest.raises(CancelledError):
            queued.result()
        release.set()
        assert first.result(timeout=1.0) == "running"
        assert executor.submit(lambda: "replacement").result(timeout=1.0) == (
            "replacement"
        )
    finally:
        release.set()
        executor.shutdown(wait=True, cancel_futures=True)


def test_kernel_capacity_exhaustion_degrades_immediately_to_partial() -> None:
    started = Event()
    release = Event()
    executor = BoundedExecutor(max_workers=1, max_pending=0)
    adapter = _NoReadAdapter(PROJECT_CONTEXT_PROFILE)

    def occupy_capacity() -> None:
        started.set()
        assert release.wait(2.0)

    blocker = executor.submit(occupy_capacity)
    try:
        assert started.wait(1.0)
        before = time.monotonic()
        decision = ConsumptionKernel(
            _ports(),
            profiles=ConsumptionProfileRegistry((PROJECT_CONTEXT_PROFILE,)),
            adapters=(adapter,),
            read_executor=executor,
        ).evaluate(_declaration(), _aggregate())
        elapsed = time.monotonic() - before

        assert elapsed < 0.1
        assert adapter.consume_calls == 0
        assert decision.envelopes == ()
        assert decision.intervention.intervention == "no_op"
        assert {
            "route_scope": PROJECT_CONTEXT_PROFILE.route_scope,
            "reason": "authority_read_capacity_exhausted",
        } in decision.skipped
    finally:
        release.set()
        blocker.result(timeout=1.0)
        executor.shutdown(wait=True, cancel_futures=True)


def test_kernel_hard_timeout_cancels_adapter_still_queued() -> None:
    executor = _RecordingExecutor(max_workers=1, max_pending=1)
    first = _SlowAdapter(PROJECT_CONTEXT_PROFILE, 0.15)
    second = _NoReadAdapter(DESIGN_DECISION_PROFILE)
    try:
        before = time.monotonic()
        decision = ConsumptionKernel(
            _ports(),
            profiles=ConsumptionProfileRegistry(
                (PROJECT_CONTEXT_PROFILE, DESIGN_DECISION_PROFILE)
            ),
            adapters=(first, second),
            read_executor=executor,
            soft_timeout_seconds=0.01,
            hard_timeout_seconds=0.04,
        ).evaluate(_declaration(), _aggregate())
        elapsed = time.monotonic() - before

        assert elapsed < 0.12
        assert len(executor.submitted) == 2
        assert not executor.submitted[0].cancelled()
        assert executor.submitted[1].cancelled()
        assert second.consume_calls == 0
        assert any(
            item["channel"] == "checkpoint_budget"
            and item["status"] == "hard_timeout"
            for item in decision.query_statuses
        )
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


def test_one_adapter_timeout_preserves_an_already_completed_route_result() -> None:
    executor = BoundedExecutor(max_workers=2, max_pending=0)
    slow = _SlowAdapter(PROJECT_CONTEXT_PROFILE, 0.15)
    completed = _NoReadAdapter(DESIGN_DECISION_PROFILE)
    try:
        decision = ConsumptionKernel(
            _ports(),
            profiles=ConsumptionProfileRegistry(
                (PROJECT_CONTEXT_PROFILE, DESIGN_DECISION_PROFILE)
            ),
            adapters=(slow, completed),
            read_executor=executor,
            soft_timeout_seconds=0.01,
            hard_timeout_seconds=0.04,
        ).evaluate(_declaration(), _aggregate())

        assert completed.consume_calls == 1
        assert {
            "route_scope": PROJECT_CONTEXT_PROFILE.route_scope,
            "reason": "checkpoint_hard_timeout",
        } in decision.skipped
        assert all(
            item.get("route_scope") != DESIGN_DECISION_PROFILE.route_scope
            for item in decision.skipped
        )
        assert any(
            item["channel"] == "none" and item["status"] == "ok"
            for item in decision.query_statuses
        )
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


class _JSONResponse:
    def __init__(self) -> None:
        self._chunks = iter((b'{"ok":true}', b""))

    def __enter__(self) -> "_JSONResponse":
        return self

    def __exit__(self, *args: Any) -> None:
        del args

    def read1(self, size: int) -> bytes:
        del size
        return next(self._chunks)


class _SequentialHTTPAdapter(_NoReadAdapter):
    def consume(self, value: Any) -> AdapterResult:
        del value
        self.consume_calls += 1
        assert http_client.get_json("http://127.0.0.1/first") == {"ok": True}
        assert http_client.get_json("http://127.0.0.1/second") == {"ok": True}
        return AdapterResult(query_status="ok")


def test_adapter_serial_http_reads_share_kernel_absolute_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_timeouts: list[float] = []
    observed_budgets: list[http_client.RequestBudget | None] = []

    def fake_urlopen(request: Any, *, timeout: float) -> _JSONResponse:
        del request
        observed_timeouts.append(timeout)
        observed_budgets.append(http_client.current_request_budget())
        time.sleep(0.03)
        return _JSONResponse()

    monkeypatch.setattr(http_client, "urlopen", fake_urlopen)
    executor = BoundedExecutor(max_workers=1, max_pending=0)
    adapter = _SequentialHTTPAdapter(PROJECT_CONTEXT_PROFILE)
    try:
        decision = ConsumptionKernel(
            _ports(),
            profiles=ConsumptionProfileRegistry((PROJECT_CONTEXT_PROFILE,)),
            adapters=(adapter,),
            read_executor=executor,
            soft_timeout_seconds=0.15,
            hard_timeout_seconds=0.25,
        ).evaluate(_declaration(), _aggregate())

        assert decision.skipped == ()
        assert adapter.consume_calls == 1
        assert len(observed_timeouts) == 2
        assert 0 < observed_timeouts[0] <= 0.25
        assert 0 < observed_timeouts[1] < observed_timeouts[0]
        assert observed_budgets[0] is not None
        assert observed_budgets[0] is observed_budgets[1]
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


class _RecallAdapter(_NoReadAdapter):
    query_kind = "resource_recall"


class _DelayedRecall:
    def __init__(self, delay_seconds: float) -> None:
        self.delay_seconds = delay_seconds

    def recall(self, _request: Any) -> RecallResponse:
        time.sleep(self.delay_seconds)
        return RecallResponse("ok", (), "current")


@pytest.mark.parametrize("watch_delta", [False, True])
def test_explanation_and_recheck_have_separate_bounded_recall_budget(watch_delta: bool) -> None:
    payload = _declaration().to_dict()
    payload["semantic_admission"]["context_dependencies"] = ["project_rules"]
    payload["consumption_request"]["output_use"] = "explanation"
    payload["consumption_request"]["capabilities"] = (
        ["explain", "watch_delta"] if watch_delta else ["explain"]
    )
    if watch_delta:
        payload["checkpoint_type"] = "replan"
    declaration = CheckpointDeclaration.from_dict(payload)
    ports = replace(_ports(), recall=_DelayedRecall(0.06))
    executor = BoundedExecutor(max_workers=1, max_pending=1)
    try:
        decision = ConsumptionKernel(
            ports,
            profiles=ConsumptionProfileRegistry((PROJECT_CONTEXT_PROFILE,)),
            adapters=(_RecallAdapter(PROJECT_CONTEXT_PROFILE),),
            read_executor=executor,
            soft_timeout_seconds=0.01,
            hard_timeout_seconds=0.04,
            explanation_soft_timeout_seconds=0.2,
            explanation_hard_timeout_seconds=0.3,
        ).evaluate(declaration, _aggregate())
        assert any(
            item["channel"] == "resource_recall" and item["status"] == "ok"
            for item in decision.query_statuses
        )
        assert not any("timeout" in item["reason"] for item in decision.skipped)
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


def test_implementation_keeps_short_budget_when_explanation_budget_is_configured() -> None:
    executor = BoundedExecutor(max_workers=1, max_pending=1)
    try:
        decision = ConsumptionKernel(
            replace(_ports(), recall=_DelayedRecall(0.06)),
            profiles=ConsumptionProfileRegistry((PROJECT_CONTEXT_PROFILE,)),
            adapters=(_RecallAdapter(PROJECT_CONTEXT_PROFILE),),
            read_executor=executor,
            soft_timeout_seconds=0.01,
            hard_timeout_seconds=0.04,
            explanation_soft_timeout_seconds=0.2,
            explanation_hard_timeout_seconds=0.3,
        ).evaluate(_declaration(), _aggregate())
        assert any(item["reason"] == "resource_recall_timeout" for item in decision.skipped)
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


@pytest.mark.parametrize("hard_timeout", [False, True])
def test_explanation_exact_consumption_uses_total_budget_after_recall(
    hard_timeout: bool,
) -> None:
    payload = _declaration().to_dict()
    payload["semantic_admission"]["context_dependencies"] = ["project_rules"]
    payload["consumption_request"]["output_use"] = "explanation"
    payload["consumption_request"]["capabilities"] = ["explain"]
    declaration = CheckpointDeclaration.from_dict(payload)

    class DelayedConsumption(_RecallAdapter):
        def consume(self, value: Any) -> AdapterResult:
            time.sleep(0.1)
            return super().consume(value)

    executor = BoundedExecutor(max_workers=1, max_pending=1)
    try:
        decision = ConsumptionKernel(
            replace(_ports(), recall=_DelayedRecall(0)),
            profiles=ConsumptionProfileRegistry((PROJECT_CONTEXT_PROFILE,)),
            adapters=(DelayedConsumption(PROJECT_CONTEXT_PROFILE),),
            read_executor=executor,
            explanation_soft_timeout_seconds=0.03,
            explanation_hard_timeout_seconds=0.06 if hard_timeout else 0.3,
        ).evaluate(declaration, _aggregate())
        assert any(
            item["channel"] == "checkpoint_budget"
            and item["status"] == ("hard_timeout" if hard_timeout else "ok")
            for item in decision.query_statuses
        )
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


@pytest.mark.parametrize(
    ("soft", "hard"), [(0, 1), (2, 1), (float("nan"), 1), (1, float("inf"))]
)
def test_explanation_timeout_budget_must_be_positive_finite_and_ordered(
    soft: float, hard: float
) -> None:
    with pytest.raises(ValueError, match="assist_explanation_timeout_budget_invalid"):
        ConsumptionKernel(
            _ports(),
            explanation_soft_timeout_seconds=soft,
            explanation_hard_timeout_seconds=hard,
        )
