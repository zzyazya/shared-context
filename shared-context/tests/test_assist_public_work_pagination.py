from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import time
from typing import Any

import pytest

from shared_context.central.public_project_work import (
    PublicProjectWorkContractError,
    _load_or_create_assist_secret,
)
from shared_context.contracts.utils import sha256_text
from shared_context.contracts.http_client import current_request_budget
from shared_context.plugin.assist_runtime.application.assist_orchestrator import (
    AssistOrchestrator,
)
from shared_context.plugin.assist_runtime.application.consumption_kernel import (
    BoundedExecutor,
    ConsumptionKernel,
)
from shared_context.plugin.assist_runtime.domain.application_cursor import (
    PublicWorkContinuation,
)
from shared_context.plugin.assist_runtime.ports.consumption import (
    ProgressDeltaResponse,
)

from test_assist_progress_conditional_query import PROJECT_ID, _service
from test_assist_runtime_application import (
    ProgressStub,
    _apply_kernel_decision,
    _declaration,
    _empty_aggregate,
    _ports,
    _public_work_aggregate,
    _token,
)


def _work_item(index: int, *, revision: int = 1) -> dict[str, Any]:
    return {
        "object_kind": "work_package",
        "feature_id": "feature-page",
        "work_package_id": f"wp_{index}",
        "status": "done",
        "freshness": "fresh",
        "compact": {
            "title": f"Work package {index}",
            "summary": f"Authoritative work package {index}.",
            "verification_state": "passed",
            "review_state": "current",
            "conflict_fields": [],
        },
        "exact_selector": {
            "project_id": "project_1",
            "work_package_id": f"wp_{index}",
            "catalog_revision": revision,
        },
    }


def _continuation(token: Any, offset: int) -> PublicWorkContinuation:
    return PublicWorkContinuation(
        snapshot_digest=token.visible_object_digest,
        next_offset=offset,
        consumed_prefix_digest=sha256_text(f"prefix:{offset}"),
        page_size=3,
        seal=sha256_text(f"seal:{offset}"),
    )


def _page(
    *,
    token: Any,
    items: tuple[dict[str, Any], ...],
    offset: int,
    total: int,
    next_offset: int | None,
) -> ProgressDeltaResponse:
    return ProgressDeltaResponse(
        status="changed",
        work_view_token=token,
        context={
            "project": {"project_id": "project_1", "role": "member"},
            "allowed_next_actions": ["implement", "verify"],
        },
        relevant_items=items,
        coverage_complete=True,
        page_offset=offset,
        total_items=total,
        next_continuation=(
            _continuation(token, next_offset)
            if next_offset is not None
            else None
        ),
    )


def _barrier(token: Any) -> ProgressDeltaResponse:
    return ProgressDeltaResponse(
        status="not_modified",
        work_view_token=token,
        context={"status": "not_modified"},
        relevant_items=(),
        coverage_complete=True,
        next_continuation=None,
        continuation_reset=False,
    )


def test_assist_secret_recovers_half_write_without_cross_process_empty_read(
    tmp_path: Path,
) -> None:
    secret_path = tmp_path / "assist-continuation.key"
    secret_path.write_bytes(b"")

    with ThreadPoolExecutor(max_workers=8) as pool:
        values = list(
            pool.map(
                lambda _index: _load_or_create_assist_secret(secret_path),
                range(16),
            )
        )

    assert len(set(values)) == 1
    assert len(values[0]) == 32
    assert secret_path.read_bytes() == values[0]


def test_central_focus_snapshot_pages_without_swallowing_authoritative_tail(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    service, principal = _service(tmp_path)
    base = service.context(principal, PROJECT_ID, query="", limit=1)
    generation = int(base["query_view_generation"])
    catalog_revision = int(base["catalog_revision"])

    def item(
        kind: str,
        *,
        workstream_id: str = "stream-page",
        feature_id: str = "",
        work_package_id: str = "",
    ) -> dict[str, Any]:
        return {
            "object_kind": kind,
            "workstream_id": workstream_id,
            "feature_id": feature_id,
            "work_package_id": work_package_id,
            "dependencies": [],
            "compact": {"title": work_package_id or feature_id or workstream_id},
            "exact_selector": {
                "project_id": PROJECT_ID,
                "object_kind": kind,
                "workstream_id": workstream_id,
                "feature_id": feature_id,
                "work_package_id": work_package_id,
                "catalog_revision": catalog_revision,
                "query_view_generation": generation,
            },
        }

    snapshot = [
        item("workstream"),
        item("feature", feature_id="feature-page"),
        *[
            item(
                "work_package",
                feature_id="feature-page",
                work_package_id=f"wp-page-{index}",
            )
            for index in range(1, 4)
        ],
    ]

    def context(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        filters = kwargs.get("filters") or {}
        values = snapshot
        if filters.get("feature_id"):
            values = [
                value
                for value in snapshot
                if value.get("feature_id") == filters["feature_id"]
            ]
        return {**base, "relevant_work_items": [dict(value) for value in values]}

    monkeypatch.setattr(service, "context", context)
    focus = {
        "workstream_ids": ["stream-page"],
        "feature_ids": [],
        "work_package_ids": [],
    }
    first = service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="",
        limit=8,
        page_size=3,
        focus=focus,
        known_work_view_token=None,
        continuation=None,
    )

    assert first["coverage"]["complete"] is True
    assert first["coverage"]["total_items"] == 5
    assert len(first["relevant_work_items"]) == 3
    continuation = first["coverage"]["next_continuation"]
    assert continuation["next_offset"] == 3

    second = service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="",
        limit=8,
        page_size=3,
        focus=focus,
        known_work_view_token=first["work_view_token"],
        continuation=continuation,
    )

    assert second["work_view_token"] == first["work_view_token"]
    assert second["coverage"]["page_offset"] == 3
    assert second["coverage"]["next_continuation"] is None
    assert len(second["relevant_work_items"]) == 2

    tampered = {**continuation, "next_offset": 4}
    with pytest.raises(
        PublicProjectWorkContractError,
        match="continuation_seal_invalid",
    ):
        service.query_assist_delta(
            principal,
            PROJECT_ID,
            query="",
            limit=8,
            page_size=3,
            focus=focus,
            known_work_view_token=first["work_view_token"],
            continuation=tampered,
        )

    snapshot.append(
        item(
            "work_package",
            feature_id="feature-page",
            work_package_id="wp-page-4",
        )
    )
    reset = service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="",
        limit=8,
        page_size=3,
        focus=focus,
        known_work_view_token=first["work_view_token"],
        continuation=continuation,
    )
    assert reset["coverage"]["continuation_reset"] is True
    assert reset["coverage"]["page_offset"] == 0


def test_route4_pages_are_exact_read_in_bounded_replans_then_activate() -> None:
    token = _token(2)
    progress = ProgressStub()
    progress.responses.extend(
        (
            _page(
                token=token,
                items=tuple(_work_item(index) for index in range(1, 4)),
                offset=0,
                total=5,
                next_offset=3,
            ),
            _page(
                token=token,
                items=tuple(_work_item(index) for index in range(4, 6)),
                offset=3,
                total=5,
                next_offset=None,
            ),
        )
    )
    kernel = ConsumptionKernel(_ports(progress=progress))
    aggregate = _empty_aggregate()

    first_declaration = _declaration(
        request_id="req_public_page_1",
        context_needs=("work_progress",),
    )
    first = kernel.evaluate(first_declaration, aggregate)
    assert progress.read_calls == 3
    assert progress.query_requests[0].limit == 8
    assert progress.query_requests[0].page_size == 3
    assert first.cursors[-1].state == "dirty"
    assert first.cursors[-1].payload.continuation is not None
    assert AssistOrchestrator._next_pending_checkpoint(
        first_declaration, first
    ) == "replan"
    orchestrator = AssistOrchestrator(object(), kernel)  # type: ignore[arg-type]
    notification, attention = orchestrator.notification_policy.decide(
        first,
        aggregate.attention_policy,
        observed_at="2026-07-29T10:00:30+08:00",
    )
    pending = aggregate.evolve(
        updated_at="2026-07-29T10:00:30+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
        attention_policy=attention,
        pending_checkpoint="replan",
    )
    result = orchestrator._checkpoint_result(
        first_declaration,
        pending,
        first,
        notification,
        decision_id="decision_public_page_1",
    )
    assert result["next_checkpoint_directive"]["checkpoint_type"] == "replan"
    assert result["next_checkpoint_directive"]["directive_nonce"] == result[
        "assist_ticket"
    ]["directive_nonce"]
    assert "立即" in result["next_checkpoint_directive"]["agent_instruction"]

    continued = aggregate.evolve(
        updated_at="2026-07-29T10:01:00+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
    )
    second = kernel.evaluate(
        _declaration(
            request_id="req_public_page_2",
            task_id=continued.task_id,
            checkpoint_type="replan",
            context_needs=("work_progress",),
        ),
        continued,
    )

    assert progress.read_calls == 5
    assert progress.query_requests[1].known_work_view_token == token
    assert progress.query_requests[1].continuation == _continuation(token, 3)
    assert second.cursors[-1].state == "active"
    assert second.cursors[-1].payload.continuation is None
    assert len(second.cursors[-1].payload.work_item_binding_ids) == 5
    assert AssistOrchestrator._next_pending_checkpoint(
        _declaration(request_id="pending_page_2", checkpoint_type="replan"),
        second,
    ) == "verify"


def test_route4_verify_reloads_unchanged_snapshot_and_checks_every_gate() -> None:
    token = _token(2)
    progress = ProgressStub()
    progress.responses.extend(
        (
            _page(
                token=token,
                items=tuple(_work_item(index) for index in range(1, 4)),
                offset=0,
                total=5,
                next_offset=3,
            ),
            _page(
                token=token,
                items=tuple(_work_item(index) for index in range(4, 6)),
                offset=3,
                total=5,
                next_offset=None,
            ),
            _barrier(token),
        )
    )
    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_public_verify_pages",
            task_id="task_public_resume",
            checkpoint_type="verify",
            completion_claims=("All five work packages are complete.",),
        ),
        _public_work_aggregate(cursor_state="active"),
    )

    assert progress.query_requests[0].known_work_view_token is None
    assert progress.query_requests[0].continuation is None
    assert progress.query_requests[1].known_work_view_token == token
    assert progress.query_requests[2].known_work_view_token == token
    assert progress.query_requests[2].continuation is None
    assert progress.read_calls == 5
    assert decision.verification_outcome.status == "passed"
    assert decision.cursors[-1].state == "active"


def test_route4_final_barrier_change_discards_new_gate_and_dirties_state() -> None:
    initial_token = _token(2)
    changed_token = _token(3)
    progress = ProgressStub()
    progress.responses.extend(
        (
            _page(
                token=initial_token,
                items=(_work_item(1, revision=2),),
                offset=0,
                total=1,
                next_offset=None,
            ),
            _page(
                token=changed_token,
                items=(_work_item(1, revision=3),),
                offset=0,
                total=1,
                next_offset=None,
            ),
        )
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_public_verify_barrier_changed",
            task_id="task_public_resume",
            checkpoint_type="verify",
            completion_claims=("Implementation is complete.",),
        ),
        _public_work_aggregate(cursor_state="active"),
    )

    assert decision.verification_outcome.status != "passed"
    assert (
        "public_work.verification_snapshot_changed_after_exact_read"
        in decision.verification_outcome.reasons
    )
    assert all(item.state != "valid" for item in decision.new_bindings)
    assert "completion_gate" not in decision.lease.covered_context_types
    assert decision.cursors[-1].state == "dirty"
    assert decision.cursors[-1].payload.known_work_view_token is None
    assert decision.cursors[-1].payload.work_item_binding_ids == ()
    assert decision.cursors[-1].payload.continuation is None
    assert progress.query_requests[-1].known_work_view_token == initial_token
    assert progress.query_requests[-1].continuation is None


def test_route4_delta_compact_cannot_replace_empty_exact_authority() -> None:
    token = _token(2)
    progress = ProgressStub()
    progress.exact_responses.append({"status": "ok"})
    progress.responses.append(
        _page(
            token=token,
            items=(_work_item(1, revision=2),),
            offset=0,
            total=1,
            next_offset=None,
        )
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_public_verify_empty_exact",
            task_id="task_public_resume",
            checkpoint_type="verify",
            completion_claims=("Implementation is complete.",),
        ),
        _public_work_aggregate(cursor_state="active"),
    )

    assert decision.verification_outcome.status != "passed"
    assert "public_work.evidence_missing" in (
        decision.verification_outcome.reasons
    )
    assert "completion_gate" not in decision.lease.covered_context_types
    assert all(item.state != "valid" for item in decision.new_bindings)
    assert decision.cursors[-1].state == "dirty"
    assert decision.cursors[-1].payload.known_work_view_token is None
    assert progress.read_calls == 1
    assert len(progress.query_requests) == 1


def test_route4_blocked_work_view_explains_dependency_and_verification() -> None:
    token = _token(2)
    progress = ProgressStub()
    blocked = _work_item(1, revision=2)
    blocked.update(
        {
            "status": "blocked",
            "dependencies": ["wp_2"],
            "compact": {
                "title": "Blocked package",
                "summary": "No current contribution.",
                "verification_state": "missing",
                "delivery_state": {
                    "blocked_reason_types": ["dependency"],
                    "blocking_dependency_ids": ["wp_2"],
                },
            },
        }
    )
    dependency = _work_item(2, revision=2)
    dependency.update(
        {
            "status": "planning",
            "compact": {
                "title": "Dependency package",
                "summary": "Dependency is still being planned.",
                "verification_state": "missing",
            },
        }
    )
    progress.responses.append(
        _page(
            token=token,
            items=(blocked, dependency),
            offset=0,
            total=2,
            next_offset=None,
        )
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_public_blocked_explanation",
            context_needs=("work_progress",),
            work_focus=(
                {"object_kind": "work_package", "object_id": "wp_1"},
            ),
        ),
        _empty_aggregate(),
    )

    payload = decision.envelopes[0].payload
    blocked_view = next(item for item in payload.items if item.title == "Blocked package")
    assert "状态：blocked" in blocked_view.summary
    assert "依赖未闭合：Dependency package（wp_2）[planning]" in (
        blocked_view.summary
    )
    assert "正式 Verification：missing" in blocked_view.summary
    assert "目标/摘要：No current contribution." in blocked_view.summary


def test_route4_repeated_gate_verification_reuses_binding_history() -> None:
    token = _token(2)
    progress = ProgressStub()
    progress.responses.extend(
        (
            _page(
                token=token,
                items=(_work_item(1, revision=2),),
                offset=0,
                total=1,
                next_offset=None,
            ),
            _barrier(token),
            _page(
                token=token,
                items=(_work_item(1, revision=2),),
                offset=0,
                total=1,
                next_offset=None,
            ),
            _barrier(token),
        )
    )
    kernel = ConsumptionKernel(_ports(progress=progress))
    aggregate = _empty_aggregate("task_public_binding_reuse")
    focus = ({"object_kind": "work_package", "object_id": "wp_1"},)

    first = kernel.evaluate(
        _declaration(
            request_id="req_public_binding_reuse_first",
            task_id=aggregate.task_id,
            checkpoint_type="verify",
            work_focus=focus,
            completion_claims=("Implementation is complete.",),
        ),
        aggregate,
    )
    active = _apply_kernel_decision(aggregate, first)
    second = kernel.evaluate(
        _declaration(
            request_id="req_public_binding_reuse_second",
            task_id=aggregate.task_id,
            checkpoint_type="verify",
            work_focus=focus,
            completion_claims=("Implementation is complete.",),
        ),
        active,
    )

    first_ids = {
        item.fragment_locator: item.binding_id
        for item in first.lease.bindings
        if item.state == "valid"
    }
    second_ids = {
        item.fragment_locator: item.binding_id
        for item in second.lease.bindings
        if item.state == "valid"
    }
    assert set(first_ids) == {
        "public_work:exact_summary",
        "public_work:completion_gate",
    }
    assert second_ids == first_ids
    assert len(second.lease.bindings) == len(first.lease.bindings) == 2
    assert progress.read_calls == 2


def test_route4_blocked_exact_gate_invalidates_previously_passed_gate() -> None:
    token = _token(2)
    progress = ProgressStub()
    progress.responses.extend(
        (
            _page(
                token=token,
                items=(_work_item(1, revision=2),),
                offset=0,
                total=1,
                next_offset=None,
            ),
            _barrier(token),
            _page(
                token=token,
                items=(_work_item(1, revision=2),),
                offset=0,
                total=1,
                next_offset=None,
            ),
            _barrier(token),
        )
    )
    progress.exact_responses.extend(
        (
            {
                "status": "ok",
                "content": "Gate passed.",
                "work_package_status": "done",
                "verification_status": "passed",
            },
            {
                "status": "ok",
                "content": "Gate failed.",
                "work_package_status": "verification_failed",
                "verification_status": "failed",
            },
        )
    )
    kernel = ConsumptionKernel(_ports(progress=progress))
    aggregate = _empty_aggregate("task_public_gate_revoked")
    focus = ({"object_kind": "work_package", "object_id": "wp_1"},)

    passed = kernel.evaluate(
        _declaration(
            request_id="req_public_gate_passed",
            task_id=aggregate.task_id,
            checkpoint_type="verify",
            work_focus=focus,
            completion_claims=("Implementation is complete.",),
        ),
        aggregate,
    )
    active = _apply_kernel_decision(aggregate, passed)
    blocked = kernel.evaluate(
        _declaration(
            request_id="req_public_gate_blocked",
            task_id=aggregate.task_id,
            checkpoint_type="verify",
            work_focus=focus,
            completion_claims=("Implementation is complete.",),
        ),
        active,
    )

    gate_history = tuple(
        item
        for item in blocked.lease.bindings
        if item.fragment_locator == "public_work:completion_gate"
    )
    assert passed.verification_outcome.status == "passed"
    assert blocked.verification_outcome.status == "blocked"
    assert len(gate_history) == 1
    assert gate_history[0].state == "invalid"
    assert "completion_gate" not in blocked.lease.covered_context_types
    assert len(blocked.lease.bindings) == len(passed.lease.bindings) == 2


@pytest.mark.parametrize("historical_state", ("invalid", "closed"))
def test_route4_inactive_history_does_not_require_completion_gate(
    historical_state: str,
) -> None:
    historical = _public_work_aggregate(
        cursor_state="active"
    ).context_lease.bindings[0].transition(historical_state)
    aggregate = _empty_aggregate("task_public_inactive_history")
    aggregate = aggregate.evolve(
        updated_at="2026-07-29T10:01:00+08:00",
        context_lease=aggregate.context_lease.replace_bindings((historical,)),
        application_cursors=(),
    )
    progress = ProgressStub()

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id=f"req_public_history_{historical_state}",
            task_id=aggregate.task_id,
            checkpoint_type="verify",
            completion_claims=("Implementation is complete.",),
        ),
        aggregate,
    )

    assert "checkpoint.completion_gate_missing" not in (
        decision.verification_outcome.reasons
    )
    assert progress.query_requests == []


def test_route4_not_modified_never_substitutes_for_exact_gate_revalidation() -> None:
    progress = ProgressStub()
    progress.responses.append(
        ProgressDeltaResponse(
            status="not_modified",
            work_view_token=_token(1),
            context={"status": "not_modified"},
            relevant_items=(),
        )
    )
    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_public_verify_not_modified",
            task_id="task_public_resume",
            checkpoint_type="verify",
            completion_claims=("Implementation is complete.",),
        ),
        _public_work_aggregate(cursor_state="active"),
    )

    assert decision.verification_outcome.status != "passed"
    assert (
        "public_work.completion_gate_exact_revalidation_required"
        in decision.verification_outcome.reasons
    )
    assert progress.read_calls == 0


def test_route4_sixteen_gate_revalidation_obeys_one_absolute_budget() -> None:
    token = _token(3)

    class SlowProgress(ProgressStub):
        def read_exact(self, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            self.read_calls += 1
            budget = current_request_budget()
            assert budget is not None
            time.sleep(0.03)
            budget.raise_if_exhausted()
            return {"status": "ok", "content": "Verified gate."}

    progress = SlowProgress()
    for offset in range(0, 16, 3):
        page_end = min(16, offset + 3)
        progress.responses.append(
            _page(
                token=token,
                items=tuple(
                    _work_item(index)
                    for index in range(offset + 1, page_end + 1)
                ),
                offset=offset,
                total=16,
                next_offset=(page_end if page_end < 16 else None),
            )
        )
    executor = BoundedExecutor(max_workers=1, max_pending=0)
    try:
        started = time.monotonic()
        decision = ConsumptionKernel(
            _ports(progress=progress),
            read_executor=executor,
            soft_timeout_seconds=0.04,
            hard_timeout_seconds=0.08,
        ).evaluate(
            _declaration(
                request_id="req_public_verify_budget",
                task_id="task_public_resume",
                checkpoint_type="verify",
                completion_claims=("All sixteen gates pass.",),
            ),
            _public_work_aggregate(cursor_state="active"),
        )
        elapsed = time.monotonic() - started

        assert elapsed < 0.2
        assert len(progress.query_requests) == 6
        assert progress.read_calls < 16
        assert decision.verification_outcome.status != "passed"
        assert {
            "channel": "checkpoint_budget",
            "status": "hard_timeout",
        } in decision.query_statuses
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
