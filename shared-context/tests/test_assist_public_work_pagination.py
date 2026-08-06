from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import time
from typing import Any

import pytest

from shared_context.central.public_project_work import (
    PublicProjectWorkContractError,
    _load_or_create_assist_secret,
)
from shared_context.contracts.assist_public_work import (
    PUBLIC_WORK_EMPTY_PREFIX_DIGEST,
    public_work_consumed_prefix_digest,
    public_work_focus_digest,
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
from shared_context.plugin.assist_runtime.route_adapters.public_work import (
    PublicWorkAdapter,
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
            "latest_progress": f"Work package {index} is implemented.",
            "current_blocker": "",
            "next_action": "",
            "verification_state": "passed",
            "review_state": "current",
            "conflict_fields": [],
            "delivery_state": {
                "formal_status": "done",
                "implementation_status": "reported_complete",
                "implementation_reported_complete": True,
                "completion_claim_provenance": "member_reported",
                "verification_status": "passed",
                "catalog_stage_id": "verification",
                "observed_stage_ids": ["implementation", "verification"],
                "blocked_reason_types": [],
                "blocking_dependency_ids": [],
                "has_progress_observation": True,
                "has_reported_blocker": False,
                "declared_dependencies": [],
                "blocking_dependencies": [],
            },
        },
        "exact_selector": {
            "project_id": "project_1",
            "work_package_id": f"wp_{index}",
            "catalog_revision": revision,
        },
    }


def test_work_brief_summary_never_forwards_exact_internal_prose() -> None:
    summary = PublicWorkAdapter._compact_summary(
        {
            "compact": {
                "summary": "定义稳定对象模型与生命周期。",
            }
        },
        {
            "schema": "work_package_delivery_facts.v1",
            "latest_progress": "",
            "current_blocker": "正式验证仍缺失。",
            "next_action": "先完成模型评审。",
        },
    )

    assert summary == (
        "正式验证仍缺失。 · 先完成模型评审。 · 定义稳定对象模型与生命周期。"
    )


def _continuation(
    token: Any,
    offset: int,
    *,
    total: int,
    max_total_items: int = 256,
    result_extent: str = "exhaustive",
) -> PublicWorkContinuation:
    return PublicWorkContinuation(
        snapshot_digest=token.visible_object_digest,
        next_offset=offset,
        consumed_prefix_digest=sha256_text(f"prefix:{offset}"),
        page_size=3,
        total_items=total,
        max_total_items=max_total_items,
        result_extent=result_extent,
        seal=sha256_text(f"seal:{offset}"),
    )


def _page(
    *,
    token: Any,
    items: tuple[dict[str, Any], ...],
    offset: int,
    total: int,
    next_offset: int | None,
    result_extent: str = "exhaustive",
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
        consumed_prefix_digest=sha256_text(
            f"prefix:{offset + len(items)}"
        ),
        next_continuation=(
            _continuation(
                token,
                next_offset,
                total=total,
                result_extent=result_extent,
            )
            if next_offset is not None
            else None
        ),
    )


def _token_for_request(
    token: Any,
    request: Any,
    *,
    coverage_complete: bool = True,
) -> Any:
    return replace(
        token,
        focus_digest=public_work_focus_digest(
            query=request.query,
            max_total_items=request.max_total_items,
            result_extent=request.result_extent,
            focus={
                "workstream_ids": request.focus_workstream_ids,
                "feature_ids": request.focus_feature_ids,
                "work_package_ids": request.focus_work_package_ids,
            },
            coverage_complete=coverage_complete,
            analysis_kind=request.analysis_kind,
        ),
    )


def _query_summary(*, matched_total: int = 2) -> dict[str, Any]:
    notable = {
        "work_package_id": "wp_rich",
        "title": "Rich work package",
        "latest_progress": "Implementation is complete.",
        "current_blocker": "",
        "next_action": "Run formal verification.",
        "updated_at": "2026-08-04T10:00:00+08:00",
    }
    return {
        "matched_total": matched_total,
        "target_resolution": {
            "mode": "ranked_matches",
            "is_unique": False,
            "resolved_object": {},
        },
        "object_kind_counts": {"feature": 1, "work_package": 1},
        "formal_status_counts": {"in_progress": 1, "planning": 1},
        "work_package_formal_status_counts": {"in_progress": 1},
        "work_package_progress_counts": {
            "matched": 1,
            "no_progress_observed": 0,
            "implementation_in_progress": 0,
            "implementation_reported_complete": 1,
            "verification_pending_after_completion_claim": 1,
            "reported_blocker": 0,
            "waiting_on_dependency": 0,
            "formal_done": 0,
            "verification_failed": 0,
        },
        "latest_matched_work_update_at": "2026-08-04T10:00:00+08:00",
        "feature_count": 1,
        "feature_summaries": [
            {
                "feature_id": "feature-rich",
                "title": "Rich feature",
                "goal_and_boundary": "Deliver the rich feature.",
                "formal_status": "planning",
                "business_lifecycle": "active",
                "freshness": "fresh",
                "updated_at": "2026-08-04T10:00:00+08:00",
                "matched_object_count": 2,
                "matched_work_package_count": 1,
                "work_package_count": 1,
                "work_package_progress_counts": {
                    "no_progress_observed": 0,
                    "implementation_in_progress": 0,
                    "implementation_reported_complete": 1,
                    "verification_pending_after_completion_claim": 1,
                    "reported_blocker": 0,
                    "waiting_on_dependency": 0,
                    "formal_done": 0,
                    "verification_failed": 0,
                },
                "latest_work_update_at": "2026-08-04T10:00:00+08:00",
                "notable_work_packages": {
                    "implementation_reported_complete": [notable],
                    "implementation_in_progress": [],
                    "reported_blocker": [],
                    "waiting_on_dependency": [],
                    "verification_failed": [],
                },
                "notable_work_packages_truncated": {
                    "implementation_reported_complete": False,
                    "implementation_in_progress": False,
                    "reported_blocker": False,
                    "waiting_on_dependency": False,
                    "verification_failed": False,
                },
            }
        ],
        "feature_summaries_truncated": False,
        "workstream_count": 1,
        "workstream_summaries": [
            {
                "workstream_id": "stream-rich",
                "title": "Rich workstream",
                "matched_object_count": 2,
                "feature_count": 1,
                "work_package_count": 1,
                "formal_done_work_package_count": 0,
                "implementation_reported_complete_count": 1,
                "verification_pending_after_completion_claim_count": 1,
            }
        ],
        "workstream_summaries_truncated": False,
        "complete_for_query_view_generation": True,
        "source_projection_pending": False,
        "observation_coverage": {
            "covers": "central_accepted_route4_facts",
            "observed_through": "2026-08-04T10:00:00+08:00",
            "current_active_windows_fully_observed": "unknown",
            "limitations": [
                "current_or_active_window_facts_not_yet_submitted_are_not_visible"
            ],
        },
    }


def _mixed_query_summary() -> dict[str, Any]:
    def reference(
        work_package_id: str,
        title: str,
        *,
        latest_progress: str = "",
        current_blocker: str = "",
        next_action: str = "",
    ) -> dict[str, str]:
        return {
            "work_package_id": work_package_id,
            "title": title,
            "latest_progress": latest_progress,
            "current_blocker": current_blocker,
            "next_action": next_action,
            "updated_at": "2026-08-04T10:00:00+08:00",
        }

    completed = reference(
        "wp_complete",
        "Completed but unverified",
        latest_progress="Implementation is reported complete.",
        next_action="Run formal verification.",
    )
    completed_and_blocked = reference(
        "wp_complete_blocked",
        "Completed with a reported blocker",
        latest_progress="Implementation is reported complete.",
        current_blocker="A maintainer decision is required.",
        next_action="Resolve the decision and verify.",
    )
    in_progress = reference(
        "wp_in_progress",
        "Implementation in progress",
        latest_progress="The implementation is underway.",
        next_action="Finish the implementation.",
    )
    reported_blocker = completed_and_blocked
    waiting_items = [
        reference(
            f"wp_waiting_{index}",
            f"Waiting on dependency {index}",
            next_action=f"Wait for dependency {index} to finish.",
        )
        for index in range(1, 4)
    ]
    verification_failed = reference(
        "wp_verification_failed",
        "Verification failed",
        latest_progress="Verification found a regression.",
        next_action="Fix the regression and rerun verification.",
    )

    summary = _query_summary(matched_total=7)
    summary["object_kind_counts"] = {"work_package": 7}
    summary["formal_status_counts"] = {
        "in_progress": 3,
        "blocked": 4,
    }
    summary["work_package_formal_status_counts"] = dict(
        summary["formal_status_counts"]
    )
    summary["work_package_progress_counts"] = {
        "matched": 7,
        "no_progress_observed": 3,
        "implementation_in_progress": 1,
        "implementation_reported_complete": 2,
        "verification_pending_after_completion_claim": 2,
        "reported_blocker": 1,
        "waiting_on_dependency": 3,
        "formal_done": 0,
        "verification_failed": 1,
    }
    feature = summary["feature_summaries"][0]
    feature["matched_object_count"] = 7
    feature["matched_work_package_count"] = 7
    feature["work_package_count"] = 7
    feature["work_package_progress_counts"] = {
        field: count
        for field, count in summary["work_package_progress_counts"].items()
        if field != "matched"
    }
    feature["notable_work_packages"] = {
        "implementation_reported_complete": [
            completed,
            completed_and_blocked,
        ],
        "implementation_in_progress": [in_progress],
        "reported_blocker": [reported_blocker],
        "waiting_on_dependency": waiting_items,
        "verification_failed": [verification_failed],
    }
    feature["notable_work_packages_truncated"] = {
        category: False for category in feature["notable_work_packages"]
    }
    summary["workstream_summaries"][0].update(
        {
            "matched_object_count": 7,
            "work_package_count": 7,
            "implementation_reported_complete_count": 2,
            "verification_pending_after_completion_claim_count": 2,
        }
    )
    return summary


def _rich_work_package() -> dict[str, Any]:
    return {
        "object_kind": "work_package",
        "feature_id": "feature-rich",
        "work_package_id": "wp_rich",
        "status": "in_progress",
        "compact": {
            "title": "Rich work package",
            "summary": "Implement the rich work package.",
            "latest_progress": "Implementation is complete.",
            "current_blocker": "",
            "next_action": "Run formal verification.",
            "verification_state": "missing",
            "delivery_state": {
                "formal_status": "in_progress",
                "implementation_status": "reported_complete",
                "implementation_reported_complete": True,
                "completion_claim_provenance": "agent_reported_unverified",
                "verification_status": "missing",
                "catalog_stage_id": "implementation",
                "observed_stage_ids": ["implementation"],
                "blocked_reason_types": [],
                "blocking_dependency_ids": [],
                "has_progress_observation": True,
                "has_reported_blocker": False,
                "declared_dependencies": [
                    {"work_package_id": "wp_dependency", "title": "Foundation"}
                ],
                "blocking_dependencies": [],
            },
        },
        "exact_selector": {
            "project_id": "project_1",
            "work_package_id": "wp_rich",
            "catalog_revision": 2,
        },
    }


def _rich_feature() -> dict[str, Any]:
    reference = {"work_package_id": "wp_rich", "title": "Rich work package"}
    return {
        "object_kind": "feature",
        "feature_id": "feature-rich",
        "status": "planning",
        "compact": {
            "title": "Rich feature",
            "summary": "Deliver the rich feature.",
            "verification_state": "missing",
            "delivery_summary": {
                "formal_status": "planning",
                "work_package_status_counts": {"in_progress": 1},
                "implementation_reported_complete_count": 1,
                "verification_pending_after_completion_claim_count": 1,
                "reported_blocker_count": 0,
                "dependency_blocker_count": 0,
                "implementation_reported_complete_items": [reference],
                "verification_pending_after_completion_claim_items": [reference],
                "reported_blocker_items": [],
                "waiting_on_dependency_items": [],
            },
        },
        "exact_selector": {
            "project_id": "project_1",
            "feature_id": "feature-rich",
            "catalog_revision": 2,
        },
    }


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
        max_total_items=8,
        result_extent="bounded",
        page_size=3,
        focus=focus,
        known_work_view_token=None,
        baseline_mode="establish",
        continuation=None,
    )

    assert first["coverage"]["complete"] is True
    assert first["coverage"]["total_items"] == 5
    assert len(first["relevant_work_items"]) == 3
    continuation = first["coverage"]["next_continuation"]
    first_prefix = public_work_consumed_prefix_digest(
        PUBLIC_WORK_EMPTY_PREFIX_DIGEST,
        0,
        first["relevant_work_items"],
    )
    assert first["schema_version"] == (
        "assist_public_project_work_delta_response.v5"
    )
    assert first["coverage"]["consumed_prefix_digest"] == first_prefix
    assert continuation["schema"] == "public_work_continuation.v2"
    assert continuation["next_offset"] == 3
    assert continuation["result_extent"] == "bounded"
    assert continuation["consumed_prefix_digest"] == first_prefix

    second = service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="",
        max_total_items=8,
        result_extent="bounded",
        page_size=3,
        focus=focus,
        known_work_view_token=first["work_view_token"],
        baseline_mode="recheck",
        continuation=continuation,
    )

    assert second["work_view_token"] == first["work_view_token"]
    assert second["coverage"]["page_offset"] == 3
    assert second["coverage"]["next_continuation"] is None
    assert len(second["relevant_work_items"]) == 2
    assert second["coverage"]["consumed_prefix_digest"] == (
        public_work_consumed_prefix_digest(
            first_prefix,
            3,
            second["relevant_work_items"],
        )
    )

    tampered = {**continuation, "next_offset": 4}
    with pytest.raises(
        PublicProjectWorkContractError,
        match="continuation_seal_invalid",
    ):
        service.query_assist_delta(
            principal,
            PROJECT_ID,
            query="",
            max_total_items=8,
            result_extent="bounded",
            page_size=3,
            focus=focus,
            known_work_view_token=first["work_view_token"],
            baseline_mode="recheck",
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
        max_total_items=8,
        result_extent="bounded",
        page_size=3,
        focus=focus,
        known_work_view_token=first["work_view_token"],
        baseline_mode="recheck",
        continuation=continuation,
    )
    assert reset["coverage"]["continuation_reset"] is True
    assert reset["coverage"]["page_offset"] == 0
    assert reset["coverage"]["consumed_prefix_digest"] == (
        public_work_consumed_prefix_digest(
            PUBLIC_WORK_EMPTY_PREFIX_DIGEST,
            0,
            reset["relevant_work_items"],
        )
    )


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
        output_target="列出全部工作包并形成完整工作目录",
        result_extent="exhaustive",
    )
    first = kernel.evaluate(first_declaration, aggregate)
    assert progress.read_calls == 3
    assert progress.query_requests[0].max_total_items == 256
    assert progress.query_requests[0].result_extent == "exhaustive"
    assert progress.query_requests[0].page_size == 3
    assert progress.query_requests[0].analysis_kind == "none"
    assert first.cursors[-1].state == "dirty"
    assert first.cursors[-1].payload.traversal is not None
    assert first.cursors[-1].payload.traversal.state == "reading"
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
        ledger=(),
        prior_mode_instances=aggregate.mode_instances,
    )
    assert result["next_checkpoint_directive"]["checkpoint_type"] == "replan"
    assert result["next_checkpoint_directive"]["directive_nonce"] == result[
        "assist_ticket"
    ]["directive_nonce"]
    assert "立即" in result["next_checkpoint_directive"]["agent_instruction"]
    assert result["interaction_guidance"]["schema"] == (
        "assist_interaction_guidance.v1"
    )
    assert "后续页" in result["interaction_guidance"]["agent_instruction"]
    assert "agent_instruction" not in result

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
            output_target="列出全部工作包并形成完整工作目录",
            result_extent="exhaustive",
        ),
        continued,
    )

    assert progress.read_calls == 5
    assert progress.query_requests[1].known_work_view_token == (
        _token_for_request(token, progress.query_requests[0])
    )
    assert progress.query_requests[1].continuation == _continuation(
        token, 3, total=5
    )
    assert second.cursors[-1].state == "active"
    assert second.cursors[-1].payload.traversal is not None
    assert second.cursors[-1].payload.traversal.state == "complete"
    assert len(second.cursors[-1].payload.work_item_binding_ids) == 5
    assert AssistOrchestrator._next_pending_checkpoint(
        _declaration(
            request_id="pending_page_2",
            checkpoint_type="replan",
            result_extent="exhaustive",
        ),
        second,
    ) == ""

    closed_notification, closed_attention = orchestrator.notification_policy.decide(
        second,
        continued.attention_policy,
        observed_at="2026-07-29T10:01:30+08:00",
    )
    closed = continued.evolve(
        updated_at="2026-07-29T10:01:30+08:00",
        context_lease=second.lease,
        mode_instances=second.modes,
        application_cursors=second.cursors,
        attention_policy=closed_attention,
        pending_checkpoint="",
    )
    closed_result = orchestrator._checkpoint_result(
        _declaration(
            request_id="closed_page_2",
            checkpoint_type="replan",
            result_extent="exhaustive",
        ),
        closed,
        second,
        closed_notification,
        decision_id="decision_public_page_2",
        ledger=(),
        prior_mode_instances=continued.mode_instances,
    )
    assert closed_result["interaction_guidance"]["schema"] == (
        "assist_interaction_guidance.v1"
    )
    assert "后续页" not in closed_result["interaction_guidance"]["agent_instruction"]
    assert closed_result["next_checkpoint_directive"] == {}


def test_route4_default_work_pulse_closes_one_page_without_replan() -> None:
    token = _token(2)
    progress = ProgressStub()
    progress.responses.append(
        _page(
            token=token,
            items=tuple(_work_item(index) for index in range(1, 4)),
            offset=0,
            total=5,
            next_offset=3,
        )
    )
    declaration = _declaration(
        request_id="req_public_default_page",
        context_needs=("work_context", "dependencies"),
        output_target="告诉我唯一入口工作包和直接解锁项",
    )
    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        declaration,
        _empty_aggregate(),
    )

    cursor = decision.cursors[-1]
    assert progress.query_requests[0].max_total_items == 3
    assert progress.query_requests[0].result_extent == "bounded"
    assert progress.read_calls == 3
    assert cursor.state == "active"
    assert cursor.payload.traversal is None
    assert AssistOrchestrator._next_pending_checkpoint(
        declaration,
        decision,
    ) == ""


def test_route4_global_proof_language_does_not_request_catalog_output() -> None:
    token = _token(2)
    progress = ProgressStub()
    progress.responses.append(
        _page(
            token=token,
            items=tuple(_work_item(index) for index in range(1, 4)),
            offset=0,
            total=5,
            next_offset=3,
        )
    )
    declaration = _declaration(
        request_id="req_public_global_proof_not_catalog",
        goal="判断当前项目唯一入口工作包及其直接解锁项",
        context_needs=("核对全部工作包以证明入口唯一", "工作包状态与依赖关系"),
        uncertainties=("需要确认完整工作目录中不存在并列入口",),
        planned_actions=("检查所有工作包的依赖关系",),
        output_target="直接回答唯一入口、入口原因及直接解锁项",
    )
    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        declaration,
        _empty_aggregate(),
    )

    cursor = decision.cursors[-1]
    assert progress.query_requests[0].analysis_kind == "priority_entry"
    assert progress.query_requests[0].max_total_items == 3
    assert progress.query_requests[0].result_extent == "bounded"
    assert cursor.state == "active"
    assert cursor.payload.traversal is None
    assert AssistOrchestrator._next_pending_checkpoint(
        declaration,
        decision,
    ) == ""


def test_route4_repeated_exhaustive_page_never_claims_traversal_complete() -> None:
    token = _token(2)
    repeated_page = _page(
        token=token,
        items=tuple(_work_item(index) for index in range(1, 4)),
        offset=0,
        total=5,
        next_offset=3,
    )
    progress = ProgressStub()
    progress.responses.extend((repeated_page, repeated_page))
    kernel = ConsumptionKernel(_ports(progress=progress))
    aggregate = _empty_aggregate()
    output_target = "列出全部工作包并形成完整工作目录"
    first_declaration = _declaration(
        request_id="req_public_full_repeat_1",
        context_needs=("work_progress",),
        output_target=output_target,
        result_extent="exhaustive",
    )
    first = kernel.evaluate(first_declaration, aggregate)
    active = _apply_kernel_decision(aggregate, first)
    second_declaration = _declaration(
        request_id="req_public_full_repeat_2",
        task_id=active.task_id,
        checkpoint_type="replan",
        context_needs=("work_progress",),
        output_target=output_target,
        result_extent="exhaustive",
    )
    second = kernel.evaluate(second_declaration, active)

    assert second.envelopes == ()
    assert second.cursors[-1].state == "dirty"
    assert second.cursors[-1].payload.traversal is not None
    assert second.cursors[-1].payload.traversal.state == "reading"
    assert any(
        item.get("reason") == "public_work_traversal_did_not_advance"
        for item in second.skipped
    )
    assert AssistOrchestrator._next_pending_checkpoint(
        second_declaration,
        second,
    ) == ""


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
                result_extent="bounded",
            ),
            _page(
                token=token,
                items=tuple(_work_item(index) for index in range(4, 6)),
                offset=3,
                total=5,
                next_offset=None,
                result_extent="bounded",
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
    assert progress.query_requests[0].result_extent == "bounded"
    assert progress.query_requests[0].max_total_items == 16
    expected_token = _token_for_request(token, progress.query_requests[0])
    assert progress.query_requests[1].known_work_view_token == expected_token
    assert progress.query_requests[1].result_extent == "bounded"
    assert progress.query_requests[2].known_work_view_token == expected_token
    assert progress.query_requests[2].continuation is None
    assert progress.query_requests[2].result_extent == "bounded"
    assert progress.read_calls == 5
    assert decision.verification_outcome.status == "passed", (
        decision.verification_outcome
    )
    assert decision.cursors[-1].state == "active"


def test_route4_focused_verify_uses_bounded_typed_focus() -> None:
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
                result_extent="bounded",
            ),
            _barrier(token),
        )
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_public_focused_verify",
            task_id="task_public_resume",
            checkpoint_type="verify",
            work_focus=(
                {"object_kind": "work_package", "object_id": "wp_1"},
            ),
            result_extent="exhaustive",
            completion_claims=("Work package 1 is complete.",),
        ),
        _public_work_aggregate(cursor_state="active"),
    )

    assert len(progress.query_requests) == 2
    first, barrier = progress.query_requests
    assert first.result_extent == "bounded"
    assert first.max_total_items == 16
    assert first.focus_work_package_ids == ("wp_1",)
    assert first.known_work_view_token is None
    assert first.continuation is None
    assert barrier.result_extent == "bounded"
    assert barrier.focus_work_package_ids == ("wp_1",)
    assert barrier.known_work_view_token == _token_for_request(token, first)
    assert progress.read_calls == 1
    assert decision.verification_outcome.status == "passed"


def test_route4_focused_verify_ignores_existing_exhaustive_traversal() -> None:
    token = _token(2)
    progress = ProgressStub()
    progress.responses.extend(
        (
            _page(
                token=token,
                items=(_work_item(1, revision=2),),
                offset=0,
                total=2,
                next_offset=1,
            ),
            _page(
                token=token,
                items=(_work_item(2, revision=2),),
                offset=0,
                total=1,
                next_offset=None,
                result_extent="bounded",
            ),
            _barrier(token),
        )
    )
    kernel = ConsumptionKernel(_ports(progress=progress))
    aggregate = _empty_aggregate("task_public_verify_replaces_traversal")
    exhaustive = kernel.evaluate(
        _declaration(
            request_id="req_public_exhaustive_before_verify",
            task_id=aggregate.task_id,
            context_needs=("work_progress",),
            output_target="列出全部工作包",
            result_extent="exhaustive",
            capabilities=("explain",),
        ),
        aggregate,
    )
    assert exhaustive.cursors[-1].payload.traversal is not None
    assert exhaustive.cursors[-1].payload.traversal.state == "reading"
    active = _apply_kernel_decision(aggregate, exhaustive)

    verified = kernel.evaluate(
        _declaration(
            request_id="req_public_focused_verify_after_exhaustive",
            task_id=aggregate.task_id,
            checkpoint_type="verify",
            work_focus=(
                {"object_kind": "work_package", "object_id": "wp_2"},
            ),
            completion_claims=("Work package 2 is complete.",),
        ),
        active,
    )

    initial_verify = progress.query_requests[1]
    assert initial_verify.result_extent == "bounded"
    assert initial_verify.focus_work_package_ids == ("wp_2",)
    assert initial_verify.known_work_view_token is None
    assert initial_verify.continuation is None
    assert progress.query_requests[2].focus_work_package_ids == ("wp_2",)
    assert verified.verification_outcome.status == "passed", (
        verified.verification_outcome
    )
    assert verified.cursors[-1].payload.traversal is None


def test_route4_scoped_exhaustive_fails_before_central_query() -> None:
    progress = ProgressStub()
    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_public_scoped_exhaustive",
            context_needs=("work_progress",),
            output_target="列出这个 Feature 下的全部工作包",
            result_extent="exhaustive",
            work_focus=(
                {"object_kind": "feature", "object_id": "feature-page"},
            ),
            capabilities=("explain",),
        ),
        _empty_aggregate(),
    )

    assert progress.query_requests == []
    assert progress.read_calls == 0
    assert decision.envelopes == ()
    assert decision.cursors == ()
    assert any(
        item.get("reason") == "public_work_scoped_exhaustive_unsupported"
        for item in decision.skipped
    )
    assert any(
        item.get("status") == "partial"
        and item.get("dependency_coverage") == "unresolved"
        for item in decision.query_statuses
        if item.get("route_scope") == "public_project_work_progress"
    )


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
    assert decision.cursors[-1].payload.traversal is None
    assert progress.query_requests[-1].known_work_view_token == (
        _token_for_request(initial_token, progress.query_requests[0])
    )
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
                    "latest_progress": "",
                    "current_blocker": "",
                    "next_action": "",
                    "verification_state": "missing",
                    "delivery_state": {
                        "formal_status": "blocked",
                        "implementation_status": "not_started",
                        "implementation_reported_complete": False,
                        "completion_claim_provenance": "none",
                        "verification_status": "missing",
                        "catalog_stage_id": "",
                        "observed_stage_ids": [],
                        "blocked_reason_types": ["dependency"],
                        "blocking_dependency_ids": ["wp_2"],
                        "has_progress_observation": False,
                        "has_reported_blocker": False,
                        "declared_dependencies": [
                            {
                                "work_package_id": "wp_2",
                                "title": "Dependency package",
                            }
                        ],
                        "blocking_dependencies": [
                            {
                                "work_package_id": "wp_2",
                                "title": "Dependency package",
                            }
                        ],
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
                    "latest_progress": "",
                    "current_blocker": "",
                    "next_action": "Complete dependency planning.",
                    "verification_state": "missing",
                    "delivery_state": {
                        "formal_status": "planning",
                        "implementation_status": "not_started",
                        "implementation_reported_complete": False,
                        "completion_claim_provenance": "none",
                        "verification_status": "missing",
                        "catalog_stage_id": "planning",
                        "observed_stage_ids": [],
                        "blocked_reason_types": [],
                        "blocking_dependency_ids": [],
                        "has_progress_observation": False,
                        "has_reported_blocker": False,
                        "declared_dependencies": [],
                        "blocking_dependencies": [],
                    },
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
            output_target="解释当前工作包的阻塞原因与直接解锁项",
            work_focus=(
                {"object_kind": "work_package", "object_id": "wp_1"},
            ),
        ),
        _empty_aggregate(),
    )

    payload = decision.envelopes[0].payload
    assert decision.envelopes[0].output_target == (
        "解释当前工作包的阻塞原因与直接解锁项"
    )
    blocked_view = next(item for item in payload.items if item.title == "Blocked package")
    assert "No current contribution." in blocked_view.summary
    assert blocked_view.facts == {
        "schema": "work_package_delivery_facts.v1",
        "object_kind": "work_package",
        "work_package_id": "wp_1",
        "formal_status": "blocked",
        "implementation_status": "not_started",
        "implementation_reported_complete": False,
        "completion_claim_provenance": "none",
        "verification_status": "missing",
        "latest_progress": "",
        "current_blocker": "",
        "next_action": "",
        "catalog_planned_stage_id": "",
        "observed_stage_ids": [],
        "blocked_reason_types": ["dependency"],
        "declared_dependencies": [
            {"work_package_id": "wp_2", "title": "Dependency package"}
        ],
        "blocking_dependencies": [
            {"work_package_id": "wp_2", "title": "Dependency package"}
        ],
    }


def test_route4_compiles_rich_delivery_and_one_bound_query_summary() -> None:
    token = _token(2)
    progress = ProgressStub()
    progress.responses.append(
        ProgressDeltaResponse(
            status="changed",
            work_view_token=token,
            context={
                "project": {
                    "project_id": "project_1",
                    "display_name": "Rich project",
                    "role": "member",
                },
                "allowed_next_actions": ["query_project_work", "verify"],
                "query_summary": _query_summary(),
                "page": {
                    "offset": 0,
                    "returned_count": 2,
                    "matched_total": 2,
                    "has_more": False,
                },
            },
            relevant_items=(_rich_work_package(), _rich_feature()),
            coverage_complete=True,
            total_items=2,
            consumed_prefix_digest=sha256_text("prefix:2"),
        )
    )
    declaration = _declaration(
        request_id="req_public_rich_delivery",
        goal="解释当前项目工作状态",
        context_needs=("work_progress",),
        output_target="解释当前项目工作状态",
        capabilities=("explain",),
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        declaration,
        _empty_aggregate(),
    )

    assert len(decision.envelopes) == 1
    envelope = decision.envelopes[0]
    assert envelope.capability == "explain"
    payload = envelope.payload
    aggregates = [
        item
        for item in payload.items
        if item.facts.get("schema") == "matched_work_summary_facts.v2"
    ]
    assert len(aggregates) == 1
    aggregate = aggregates[0]
    digest = aggregate.facts["query_summary_digest"]
    assert aggregate.exact_selector["query_summary_digest"] == digest
    assert aggregate.exact_selector["catalog_revision"] == token.catalog_revision
    assert aggregate.exact_selector["scope_lifecycle_epoch"] == (
        token.scope_lifecycle_epoch
    )
    assert aggregate.facts["feature_summaries"][0][
        "notable_work_packages"
    ]["implementation_reported_complete"][0]["title"] == "Rich work package"
    assert aggregate.facts["feature_summaries"][0][
        "notable_work_packages_truncated"
    ] == {
        "implementation_reported_complete": False,
        "implementation_in_progress": False,
        "reported_blocker": False,
        "waiting_on_dependency": False,
        "verification_failed": False,
    }
    assert payload.query_closure == {
        "schema": "work_query_summary_closure.v2",
        "analysis_kind": "query_summary",
        "coverage_complete": True,
        "answer_ready": True,
        "project_id": token.project_id,
        "principal_fingerprint": token.principal_fingerprint,
        "scope_lifecycle_epoch": token.scope_lifecycle_epoch,
        "acl_version": token.acl_version,
        "catalog_revision": token.catalog_revision,
        "source_generation": token.source_generation,
        "query_view_generation": token.query_view_generation,
        "focus_digest": payload.work_view_token.focus_digest,
        "visible_object_digest": token.visible_object_digest,
        "query_summary_digest": digest,
        "result_extent": "bounded",
        "matched_total": 2,
        "enumerated_item_count": 2,
        "enumeration_complete": False,
        "consumed_prefix_digest": sha256_text("prefix:2"),
        "continuation_pending": False,
        "truncation": {
            "feature_summaries": False,
            "workstream_summaries": False,
            "feature_notables": False,
        },
        "must_not_claim": [
            "该汇总只覆盖中央服已接收的 Route 4 事实；尚未提交的活跃窗口进展不可见。",
            "实现完成声明不能替代正式 Verification Attestation。",
            (
                "no_progress_observed 只表示中央服尚未收到可见进展；不能据此"
                "推断尚未实施、待实施，或把它计入实现完成比例。"
            ),
            (
                "reported_blocker 才是 blocker；依赖等待/formal blocked 不是真实阻塞；"
                "进展计数可重叠正交，不可相加为完成率。"
            ),
            "代表项只用于解释聚合结论，不能表述成完整匹配对象列表。",
        ],
    }
    work_package = next(
        item for item in payload.items if item.title == "Rich work package"
    )
    assert work_package.facts["implementation_status"] == "reported_complete"
    assert work_package.facts["completion_claim_provenance"] == (
        "agent_reported_unverified"
    )
    assert work_package.facts["catalog_planned_stage_id"] == "implementation"
    assert work_package.facts["observed_stage_ids"] == ["implementation"]
    assert work_package.facts["declared_dependencies"] == [
        {"work_package_id": "wp_dependency", "title": "Foundation"}
    ]
    feature = next(item for item in payload.items if item.title == "Rich feature")
    assert feature.facts["progress_counts"] == {
        "implementation_reported_complete": 1,
        "verification_pending_after_completion_claim": 1,
        "reported_blocker": 0,
        "waiting_on_dependency": 0,
    }
    assert feature.facts["representative_items"][
        "verification_pending_after_completion_claim"
    ][0]["title"] == "Rich work package"


def test_route4_mixed_feature_keeps_orthogonal_counts_and_bounded_notables() -> None:
    token = _token(2)
    summary = _mixed_query_summary()
    progress = ProgressStub()
    progress.responses.append(
        ProgressDeltaResponse(
            status="changed",
            work_view_token=token,
            context={
                "project": {
                    "project_id": "project_1",
                    "display_name": "Mixed project",
                    "role": "member",
                },
                "allowed_next_actions": ["query_project_work"],
                "query_summary": summary,
                "page": {
                    "offset": 0,
                    "returned_count": 2,
                    "matched_total": 7,
                    "has_more": True,
                },
            },
            relevant_items=(_rich_work_package(), _rich_feature()),
            coverage_complete=True,
            total_items=7,
            consumed_prefix_digest=sha256_text("prefix:2"),
        )
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_public_mixed_feature",
            goal="解释混合 Feature 的真实交付状态",
            context_needs=("work_progress",),
            output_target="区分实现、验证、真实阻塞和依赖等待",
            capabilities=("explain",),
            max_context_tokens=3000,
        ),
        _empty_aggregate(),
    )

    envelope = decision.envelopes[0]
    aggregate = next(
        item
        for item in envelope.payload.items
        if item.facts.get("schema") == "matched_work_summary_facts.v2"
    )
    feature = aggregate.facts["feature_summaries"][0]
    assert feature["work_package_progress_counts"] == {
        "no_progress_observed": 3,
        "implementation_in_progress": 1,
        "implementation_reported_complete": 2,
        "verification_pending_after_completion_claim": 2,
        "reported_blocker": 1,
        "waiting_on_dependency": 3,
        "formal_done": 0,
        "verification_failed": 1,
    }
    notables = feature["notable_work_packages"]
    assert [
        item["work_package_id"]
        for item in notables["implementation_reported_complete"]
    ] == ["wp_complete", "wp_complete_blocked"]
    assert notables["reported_blocker"][0]["work_package_id"] == (
        "wp_complete_blocked"
    )
    assert [
        item["work_package_id"]
        for item in notables["waiting_on_dependency"]
    ] == ["wp_waiting_1", "wp_waiting_2"]
    assert feature["notable_work_packages_truncated"][
        "waiting_on_dependency"
    ] is True
    assert envelope.payload.query_closure["truncation"][
        "feature_notables"
    ] is True
    assert any(
        "可重叠正交" in boundary
        for boundary in envelope.payload.query_closure["must_not_claim"]
    )
    aggregate_bindings = [
        binding
        for binding in decision.new_bindings
        if binding.fragment_locator == "public_work:query_summary"
    ]
    assert len(aggregate_bindings) == 1
    assert aggregate_bindings[0].exact_selector["query_summary_digest"] == (
        aggregate.facts["query_summary_digest"]
    )


@pytest.mark.parametrize("checkpoint_type", ("plan", "replan"))
def test_route4_non_verify_rejects_verify_capability(
    checkpoint_type: str,
) -> None:
    with pytest.raises(
        ValueError,
        match="assist_non_verify_capability_verify_against_forbidden",
    ):
        _declaration(
            request_id=f"req_public_non_verify_capability_{checkpoint_type}",
            checkpoint_type=checkpoint_type,
            goal="解释工作包实现到了哪里以及为什么不能正式完成",
            context_needs=("work_progress",),
            output_target="解释工作包状态与正式完成边界",
            capabilities=("explain", "verify_against"),
            completion_claims=(),
        )


@pytest.mark.parametrize("checkpoint_type", ("plan", "replan"))
def test_route4_completion_claim_requires_verify_checkpoint(
    checkpoint_type: str,
) -> None:
    with pytest.raises(
        ValueError,
        match="assist_non_verify_completion_claims_forbidden",
    ):
        _declaration(
            request_id=f"req_public_completion_claim_{checkpoint_type}",
            checkpoint_type=checkpoint_type,
            goal="检查我刚完成的交付能否正式完成",
            context_needs=("work_progress",),
            output_target="检查正式完成条件",
            capabilities=("verify_against",),
            completion_claims=("实现和测试已经完成。",),
        )


def test_route4_bounded_summary_preserves_truncated_notable_semantics() -> None:
    token = _token(2)
    summary = _query_summary()
    summary["feature_summaries"][0]["notable_work_packages_truncated"][
        "implementation_reported_complete"
    ] = True
    progress = ProgressStub()
    progress.responses.append(
        ProgressDeltaResponse(
            status="changed",
            work_view_token=token,
            context={
                "project": {"project_id": "project_1", "role": "member"},
                "allowed_next_actions": ["query_project_work"],
                "query_summary": summary,
                "page": {
                    "offset": 0,
                    "returned_count": 2,
                    "matched_total": 2,
                    "has_more": False,
                },
            },
            relevant_items=(_rich_work_package(), _rich_feature()),
            coverage_complete=True,
            total_items=2,
            consumed_prefix_digest=sha256_text("prefix:2"),
        )
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_public_truncated_notables",
            goal="解释当前项目工作状态",
            context_needs=("work_progress",),
            output_target="解释当前项目工作状态",
            capabilities=("explain",),
        ),
        _empty_aggregate(),
    )

    envelope = decision.envelopes[0]
    aggregate = next(
        item
        for item in envelope.payload.items
        if item.facts.get("schema") == "matched_work_summary_facts.v2"
    )
    assert aggregate.facts["feature_summaries"][0][
        "notable_work_packages_truncated"
    ]["implementation_reported_complete"] is True
    closure = envelope.payload.query_closure
    assert closure["answer_ready"] is True
    assert closure["result_extent"] == "bounded"
    assert closure["truncation"]["feature_notables"] is True
    assert (
        "代表项只用于解释聚合结论，不能表述成完整匹配对象列表。"
        in closure["must_not_claim"]
    )


@pytest.mark.parametrize(
    "source_item",
    (_rich_work_package(), _rich_feature()),
)
@pytest.mark.parametrize("remove_rich_field", (False, True))
def test_route4_malformed_rich_delivery_source_fails_closed(
    source_item: dict[str, Any],
    remove_rich_field: bool,
) -> None:
    item = {
        **source_item,
        "compact": dict(source_item["compact"]),
    }
    rich_field = (
        "delivery_state"
        if item["object_kind"] == "work_package"
        else "delivery_summary"
    )
    if remove_rich_field:
        item["compact"].pop(rich_field)
    else:
        malformed = dict(item["compact"][rich_field])
        malformed.pop(next(iter(malformed)))
        item["compact"][rich_field] = malformed
    progress = ProgressStub()
    progress.responses.append(
        _page(
            token=_token(2),
            items=(item,),
            offset=0,
            total=1,
            next_offset=None,
        )
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id=(
                f"req_malformed_{item['object_kind']}_{remove_rich_field}"
            ),
            context_needs=("work_progress",),
        ),
        _empty_aggregate(),
    )

    assert decision.envelopes == ()
    assert any(
        skipped.get("reason") == "public_work_delivery_facts_invalid"
        for skipped in decision.skipped
    )


@pytest.mark.parametrize(
    "malformation",
    (
        "missing_field",
        "missing_waiting_notable",
        "too_many_features",
        "overlong_title",
    ),
)
def test_route4_malformed_query_summary_fails_closed(
    malformation: str,
) -> None:
    summary = _query_summary()
    if malformation == "missing_field":
        summary.pop("observation_coverage")
    elif malformation == "missing_waiting_notable":
        summary["feature_summaries"][0]["notable_work_packages"].pop(
            "waiting_on_dependency"
        )
    elif malformation == "too_many_features":
        summary["feature_summaries"] = summary["feature_summaries"] * 17
    else:
        summary["feature_summaries"][0]["title"] = "x" * 1001
    progress = ProgressStub()
    progress.responses.append(
        ProgressDeltaResponse(
            status="changed",
            work_view_token=_token(2),
            context={
                "project": {"project_id": "project_1", "role": "member"},
                "allowed_next_actions": ["query_project_work"],
                "query_summary": summary,
            },
            relevant_items=(),
            coverage_complete=True,
        )
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id=f"req_malformed_query_summary_{malformation}",
            context_needs=("work_progress",),
        ),
        _empty_aggregate(),
    )

    assert decision.envelopes == ()
    assert any(
        skipped.get("reason") == "public_work_query_summary_invalid"
        for skipped in decision.skipped
    )


def test_route4_inconsistent_exhaustive_summary_never_answers() -> None:
    token = _token(2)
    progress = ProgressStub()
    progress.responses.append(
        ProgressDeltaResponse(
            status="changed",
            work_view_token=token,
            context={
                "project": {"project_id": "project_1", "role": "member"},
                "allowed_next_actions": ["query_project_work"],
                "query_summary": _query_summary(matched_total=22),
                "page": {
                    "offset": 0,
                    "returned_count": 1,
                    "matched_total": 22,
                    "has_more": True,
                },
            },
            relevant_items=(_rich_work_package(),),
            coverage_complete=True,
            total_items=1,
            consumed_prefix_digest=sha256_text("prefix:1"),
            next_continuation=None,
        )
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_full_catalog_source_gap",
            context_needs=("work_progress",),
            output_target="列出完整工作目录中的全部工作包",
            result_extent="exhaustive",
            capabilities=("explain",),
        ),
        _empty_aggregate(),
    )

    envelope = decision.envelopes[0]
    assert envelope.capability == "watch_delta"
    assert envelope.capability != "explain"
    closure = envelope.payload.query_closure
    assert closure["coverage_complete"] is False
    assert closure["answer_ready"] is False
    assert closure["continuation_pending"] is False
    assert closure["enumeration_complete"] is False
    assert closure["matched_total"] == 22
    assert closure["enumerated_item_count"] == 1
    assert closure["result_extent"] == "exhaustive"


def test_route4_allowed_capability_is_not_invented_as_next_action() -> None:
    progress = ProgressStub()
    progress.responses.append(
        _page(
            token=_token(2),
            items=(_work_item(1, revision=2),),
            offset=0,
            total=1,
            next_offset=None,
        )
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_no_invented_next_action",
            context_needs=("work_progress",),
        ),
        _empty_aggregate(),
    )

    assert all(
        item.item_kind != "next_best_action"
        for item in decision.envelopes[0].payload.items
    )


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
        budget_query = next(
            item
            for item in decision.query_statuses
            if item["channel"] == "checkpoint_budget"
        )
        assert budget_query["status"] == "hard_timeout"
        assert budget_query["dependency_coverage"] == "unresolved"
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
