from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from shared_context.central.public_project_work import PublicProjectWorkContractError
from shared_context.contracts.assist_public_work import (
    PUBLIC_WORK_EMPTY_PREFIX_DIGEST,
    public_work_focus_digest,
)
from shared_context.plugin.assist_runtime.domain.application_cursor import (
    PublicWorkMatchTraversal,
    PublicWorkPulseCursorPayload,
    PublicWorkQueryBaseline,
)
from shared_context.plugin.assist_runtime.domain.work_view_token import WorkViewToken
from shared_context.plugin.assist_runtime.ports.consumption import (
    CallableProgressQueryPort,
    ProgressDeltaRequest,
)

from test_assist_progress_conditional_query import PROJECT_ID, _service


def _install_exhaustive_snapshot(
    service: Any,
    principal: Any,
    *,
    matched_total: int,
) -> None:
    original = service.context
    base = original(principal, PROJECT_ID, query="", limit=1)
    items = [
        {
            "object_kind": "work_package",
            "work_package_id": f"wp_{index:03d}",
            "compact": {"title": f"Work package {index:03d}"},
        }
        for index in range(matched_total)
    ]

    def context(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("selector") is not None:
            return original(*args, **kwargs)
        cursor = kwargs.get("cursor")
        offset = 0 if cursor is None else int(cursor["next_offset"])
        limit = int(kwargs["limit"])
        page_items = items[offset : offset + limit]
        return {
            **base,
            "query_summary": {
                **base["query_summary"],
                "matched_total": matched_total,
                "complete_for_query_view_generation": True,
                "source_projection_pending": False,
            },
            "page": {
                "offset": offset,
                "returned_count": len(page_items),
                "matched_total": matched_total,
                "has_more": offset + len(page_items) < matched_total,
            },
            "relevant_work_items": [dict(item) for item in page_items],
        }

    service.context = context


def _query_page(
    service: Any,
    principal: Any,
    *,
    token: dict[str, Any] | None = None,
    continuation: dict[str, Any] | None = None,
    max_total_items: int = 256,
) -> dict[str, Any]:
    return service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="all work",
        max_total_items=max_total_items,
        result_extent="exhaustive",
        page_size=3,
        focus={
            "workstream_ids": [],
            "feature_ids": [],
            "work_package_ids": [],
        },
        known_work_view_token=token,
        continuation=continuation,
        baseline_mode="establish" if token is None else "recheck",
    )


def test_exhaustive_assist_delta_reads_twenty_two_items_across_snapshot_pages(
    tmp_path: Path,
) -> None:
    service, principal = _service(tmp_path)
    _install_exhaustive_snapshot(service, principal, matched_total=22)

    token = None
    continuation = None
    seen: list[str] = []
    offsets: list[int] = []
    prefix_digests: list[str] = []
    while True:
        page = _query_page(
            service,
            principal,
            token=token,
            continuation=continuation,
        )
        offsets.append(int(page["coverage"]["page_offset"]))
        prefix_digests.append(str(page["coverage"]["consumed_prefix_digest"]))
        seen.extend(
            str(item["work_package_id"])
            for item in page["relevant_work_items"]
        )
        if token is not None:
            assert page["work_view_token"] == token
        token = dict(page["work_view_token"])
        continuation = page["coverage"]["next_continuation"]
        if continuation is None:
            break

    assert offsets == [0, 3, 6, 9, 12, 15, 18, 21]
    assert len(seen) == len(set(seen)) == 22
    assert len(prefix_digests) == len(set(prefix_digests)) == 8
    assert page["coverage"]["total_items"] == 22


def test_exhaustive_assist_delta_fails_closed_above_global_item_budget(
    tmp_path: Path,
) -> None:
    service, principal = _service(tmp_path)
    _install_exhaustive_snapshot(service, principal, matched_total=257)

    result = _query_page(service, principal)

    assert result["coverage"] == {
        "complete": False,
        "reasons": ["exhaustive_result_limit_exceeded"],
        "page_offset": 0,
        "total_items": 257,
        "consumed_prefix_digest": "",
        "next_continuation": None,
        "continuation_reset": False,
    }
    assert result["relevant_work_items"] == []


def test_zero_match_completed_traversal_round_trips() -> None:
    focus = {
        "workstream_ids": (),
        "feature_ids": (),
        "work_package_ids": (),
    }
    baseline = PublicWorkQueryBaseline(
        query="no matches",
        analysis_kind="none",
        result_extent="exhaustive",
        max_total_items=256,
        page_size=3,
        focus_workstream_ids=(),
        focus_feature_ids=(),
        focus_work_package_ids=(),
        focus_digest=public_work_focus_digest(
            query="no matches",
            max_total_items=256,
            result_extent="exhaustive",
            focus=focus,
            analysis_kind="none",
        ),
    )
    traversal = PublicWorkMatchTraversal(
        state="complete",
        query="no matches",
        result_extent="exhaustive",
        max_total_items=256,
        total_items=0,
        delivered_item_count=0,
        delivered_prefix_digest=PUBLIC_WORK_EMPTY_PREFIX_DIGEST,
        continuation=None,
    )
    payload = PublicWorkPulseCursorPayload(
        project_id="project_1",
        role_view="reader",
        query_baseline=baseline,
        known_work_view_token=None,
        last_delivered_fingerprint="",
        work_item_binding_ids=(),
        traversal=traversal,
    )

    assert PublicWorkPulseCursorPayload.from_dict(payload.to_dict()) == payload


def test_progress_port_rejects_replayed_old_page_for_next_continuation(
    tmp_path: Path,
) -> None:
    service, principal = _service(tmp_path)
    _install_exhaustive_snapshot(service, principal, matched_total=4)
    first = _query_page(service, principal)
    token = WorkViewToken.from_dict(first["work_view_token"])

    port = CallableProgressQueryPort(
        lambda **_kwargs: first,
        lambda **_kwargs: {},
    )
    # The request itself must use the parsed, sealed continuation.  Rebuild it
    # separately so the callback can still replay the first source page.
    from shared_context.plugin.assist_runtime.domain.application_cursor import (
        PublicWorkContinuation,
    )

    result = port.query_delta(
        ProgressDeltaRequest(
            workspace_path=".",
            query="all work",
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=(),
            known_work_view_token=token,
            max_total_items=256,
            result_extent="exhaustive",
            baseline_mode="recheck",
            page_size=3,
            continuation=PublicWorkContinuation.from_dict(
                first["coverage"]["next_continuation"]
            ),
        )
    )

    assert result.status == "invalid_response"
    assert result.reason == "assist_public_work_delta_page_fence_invalid"


def test_central_rejects_tampered_exhaustive_prefix_before_source_read(
    tmp_path: Path,
) -> None:
    service, principal = _service(tmp_path)
    _install_exhaustive_snapshot(service, principal, matched_total=4)
    first = _query_page(service, principal)
    continuation = dict(first["coverage"]["next_continuation"])
    continuation["consumed_prefix_digest"] = "sha256:" + "0" * 64

    with pytest.raises(
        PublicProjectWorkContractError,
        match="continuation_seal_invalid",
    ):
        _query_page(
            service,
            principal,
            token=first["work_view_token"],
            continuation=continuation,
        )
