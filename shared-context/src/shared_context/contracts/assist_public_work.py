"""Closed transport schema names for the internal Assist/Progress boundary."""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from .utils import sha256_text


ASSIST_PUBLIC_PROJECT_WORK_DELTA_REQUEST_SCHEMA = (
    "assist_public_project_work_delta_request.v6"
)
ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA = (
    "assist_public_project_work_delta_response.v5"
)
WORK_VIEW_TOKEN_SCHEMA = "work_view_token.v1"
PUBLIC_WORK_CONTINUATION_SCHEMA = "public_work_continuation.v2"
PUBLIC_WORK_QUERY_CLOSURE_SCHEMA = "public_work_query_closure.v2"
PUBLIC_WORK_ANALYSIS_KINDS = frozenset({"none", "priority_entry"})
PUBLIC_WORK_RESULT_EXTENTS = frozenset({"bounded", "exhaustive"})
PUBLIC_WORK_BASELINE_MODES = frozenset({"establish", "recheck"})
PUBLIC_WORK_EXHAUSTIVE_MAX_TOTAL_ITEMS = 256
PUBLIC_WORK_EMPTY_PREFIX_DIGEST = sha256_text(
    json.dumps(
        {"schema": "public_work_consumed_prefix.v1", "items": []},
        sort_keys=True,
        separators=(",", ":"),
    )
)


def public_work_consumed_prefix_digest(
    prior_digest: str,
    page_offset: int,
    items: Sequence[Mapping[str, Any]],
) -> str:
    """Return the deterministic rolling digest for one authoritative page."""

    return sha256_text(
        json.dumps(
            {
                "schema": "public_work_consumed_prefix.v1",
                "prior_digest": prior_digest,
                "page_offset": int(page_offset),
                "items": [dict(item) for item in items],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def public_work_focus_digest(
    *,
    query: str,
    max_total_items: int,
    result_extent: str,
    focus: Mapping[str, Sequence[str]],
    coverage_complete: bool = True,
    analysis_kind: str = "none",
) -> str:
    """Bind one conditional Work View token to its complete query scope."""

    if any(focus.get(field, ()) for field in (
        "workstream_ids",
        "feature_ids",
        "work_package_ids",
    )):
        material: dict[str, Any] = {
            "mode": "explicit_object_closure",
            "focus": {
                field: list(focus.get(field, ()))
                for field in (
                    "workstream_ids",
                    "feature_ids",
                    "work_package_ids",
                )
            },
            "max_total_items": int(max_total_items),
            "result_extent": result_extent,
        }
    else:
        material = {
            "mode": "role_query",
            "query": query,
            "max_total_items": int(max_total_items),
            "result_extent": result_extent,
        }
    material["response_schema"] = (
        ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA
    )
    material["coverage_complete"] = bool(coverage_complete)
    material["analysis_kind"] = analysis_kind
    if analysis_kind != "none":
        material["query_closure_schema"] = PUBLIC_WORK_QUERY_CLOSURE_SCHEMA
    return sha256_text(
        json.dumps(
            material,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


__all__ = [
    "ASSIST_PUBLIC_PROJECT_WORK_DELTA_REQUEST_SCHEMA",
    "ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA",
    "PUBLIC_WORK_ANALYSIS_KINDS",
    "PUBLIC_WORK_BASELINE_MODES",
    "PUBLIC_WORK_CONTINUATION_SCHEMA",
    "PUBLIC_WORK_QUERY_CLOSURE_SCHEMA",
    "PUBLIC_WORK_RESULT_EXTENTS",
    "PUBLIC_WORK_EXHAUSTIVE_MAX_TOTAL_ITEMS",
    "PUBLIC_WORK_EMPTY_PREFIX_DIGEST",
    "public_work_consumed_prefix_digest",
    "public_work_focus_digest",
    "WORK_VIEW_TOKEN_SCHEMA",
]
