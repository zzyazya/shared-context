from __future__ import annotations

import re
import unicodedata
from dataclasses import replace
from typing import Any, Mapping

from shared_context.contracts.assist_public_work import (
    PUBLIC_WORK_EMPTY_PREFIX_DIGEST,
    PUBLIC_WORK_EXHAUSTIVE_MAX_TOTAL_ITEMS,
)
from shared_context.contracts.query import compose_bounded_search_query
from shared_context.contracts.utils import sha256_text, stable_id

from ..application.contracts import CheckpointDeclaration
from ..domain.application_cursor import (
    ApplicationCursor,
    PublicWorkContinuation,
    PublicWorkMatchTraversal,
    PublicWorkPulseCursorPayload,
    PublicWorkQueryBaseline,
)
from ..domain.consumption_envelope import (
    ConsumptionEnvelope,
    WorkApplicationItem,
    WorkApplicationViewPayload,
)
from ..domain.evidence_binding import EvidenceBinding
from ..domain.verification_outcome import (
    VerificationOutcome,
    merge_verification_outcomes,
)
from ..ports.consumption import ProgressDeltaRequest, ProgressQueryPort
from ..profiles.consumption_profiles import PUBLIC_WORK_PROFILE
from .base import AdapterInput, AdapterResult, BaseRouteAdapter, MatchResult
from .shared import (
    AUTHORITATIVE_READ_STATUSES,
    applies_to,
    authority_permission_signal,
    authority_result_terminal,
    authoritative_read_outcome,
    binding_source_applicability,
    canonical_json,
    compact_claim,
    make_binding,
    selector_digest,
    source_bound_context_types,
)


PUBLIC_WORK_NEEDS = frozenset(
    {
        "work_context",
        "work_progress",
        "scope_and_assignment",
        "dependencies",
        "blockers",
        "acceptance_requirements",
        "verification_requirements",
        "completion_gate",
    }
)
PUBLIC_WORK_DISCOVERY_QUERY = "工作包 依赖 解锁 required 生命周期 验证"
PUBLIC_WORK_QUERY_INTENTS = frozenset({"priority_entry"})


# Agent declarations intentionally use readable task language rather than
# leaking this internal enum.  Normalize the public-work signals at the
# adapter boundary so Chinese (and ordinary English) requests can select the
# Route 4 consumer without requiring hidden prompt instructions.
_PUBLIC_WORK_SEMANTIC_SIGNALS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "work_context",
        (
            "工作目录",
            "工作包",
            "项目当前状态",
            "项目状态",
            "公共项目",
            "work package",
            "workstream",
            "project status",
            "project context",
        ),
    ),
    (
        "work_progress",
        (
            "当前状态",
            "当前进展",
            "进展",
            "推进",
            "progress",
            "in progress",
            "active",
        ),
    ),
    (
        "scope_and_assignment",
        ("负责人", "负责人员", "分配", "归属", "assignee", "owner"),
    ),
    (
        "dependencies",
        ("依赖", "前置", "下游", "解锁", "dependency", "depends on", "dependent"),
    ),
    (
        "blockers",
        ("阻塞", "阻碍", "卡点", "blocked", "blocker"),
    ),
    (
        "acceptance_requirements",
        ("验收条件", "验收标准", "完成条件", "acceptance", "acceptance criteria"),
    ),
    (
        "verification_requirements",
        ("验证要求", "验证条件", "verification", "verification criteria"),
    ),
    (
        "completion_gate",
        ("完成门", "完成声明", "是否完成", "complete", "completion gate"),
    ),
)


_PRIORITY_ENTRY_CONCEPT_SIGNALS: dict[str, tuple[str, ...]] = {
    "singular": (
        "唯一",
        "只能",
        "仅能",
        "只应",
        "没有并列",
        "unique",
        "only",
        "one and only",
        "no parallel",
    ),
    "first_action": (
        "先推进",
        "优先推进",
        "应该先",
        "应先",
        "先做",
        "先处理",
        "first advance",
        "advance first",
        "work on first",
        "do first",
    ),
    "entry": (
        "入口",
        "entry",
    ),
    "strong_root": (
        "入口工作包",
        "入口任务",
        "依赖根",
        "根节点",
        "根工作包",
        "dependency root",
        "catalog root",
        "entry work package",
        "entry task",
        "root work package",
    ),
    "reason": (
        "为什么",
        "为何",
        "原因",
        "why",
        "reason",
    ),
}
_QUOTED_IDENTITY_RE = re.compile(
    r"“[^”\r\n]{0,512}”|「[^」\r\n]{0,512}」|"
    r"『[^』\r\n]{0,512}』|\"[^\"\r\n]{0,512}\"|"
    r"'[^'\r\n]{0,512}'"
)


def _normalized_analysis_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _contains_analysis_signal(text: str, signals: tuple[str, ...]) -> bool:
    for raw_signal in signals:
        signal = _normalized_analysis_text(raw_signal)
        if signal.isascii():
            if re.search(
                rf"(?<![a-z0-9_]){re.escape(signal)}(?![a-z0-9_])",
                text,
            ):
                return True
        elif signal in text:
            return True
    return False


def _public_work_analysis_text(declaration: CheckpointDeclaration) -> str:
    """Build intent text without treating governed identities as instructions.

    Route 3 requires the exact named method to appear in the task goal.  A
    method title (or another quoted identity) can itself contain words such as
    "entry" or "first"; those identity words must not select a Route 4 graph
    analysis.  The Agent's unquoted goal, planned actions, uncertainties,
    delivery target, and declared context needs remain the intent surface.
    """

    identity = declaration.consumption_request.team_method_focus.identity_value
    values = (
        declaration.task_understanding.goal,
        *declaration.planned_actions,
        *declaration.uncertainties,
        declaration.consumption_request.output_target,
        *declaration.context_needs,
    )
    prepared: list[str] = []
    for raw_value in values:
        value = str(raw_value)
        if identity:
            value = value.replace(identity, " ")
        prepared.append(_QUOTED_IDENTITY_RE.sub(" ", value))
    return _normalized_analysis_text(" ".join(prepared))


def _public_work_analysis_kind(
    declaration: CheckpointDeclaration,
    *,
    semantic_needs: set[str],
    requested_focus: bool,
) -> str:
    """Choose the closed Route 4 analysis from semantic concepts.

    Direct authority selection (``work_state``) decides whether Route 4 may be
    used.  This classifier separately decides which bounded analysis the user
    needs.  It intentionally combines concepts instead of keying a special
    case to one prompt sentence.
    """

    if (
        declaration.checkpoint_type == "verify"
        or requested_focus
        or declaration.consumption_request.result_extent != "bounded"
    ):
        return "none"
    if PUBLIC_WORK_QUERY_INTENTS.intersection(declaration.context_needs):
        return "priority_entry"

    work_state_declared = "work_state" in (
        declaration.semantic_admission.context_dependencies
    )
    if not work_state_declared and "work_context" not in semantic_needs:
        return "none"

    text = _public_work_analysis_text(declaration)
    concepts = {
        name: _contains_analysis_signal(text, signals)
        for name, signals in _PRIORITY_ENTRY_CONCEPT_SIGNALS.items()
    }
    graph_declared = "dependencies" in semantic_needs
    priority_entry = bool(
        concepts["strong_root"]
        or (concepts["singular"] and concepts["first_action"])
        or (
            concepts["entry"]
            and (
                concepts["singular"]
                or concepts["reason"]
                or graph_declared
            )
        )
    )
    return "priority_entry" if priority_entry else "none"


def _semantic_public_work_needs(
    declaration: CheckpointDeclaration,
) -> tuple[str, ...]:
    text = " ".join(
        (
            *declaration.context_needs,
            declaration.consumption_request.output_target,
            declaration.task_understanding.goal,
            *declaration.task_understanding.features,
            *declaration.task_understanding.modules,
            *declaration.uncertainties,
            *declaration.planned_actions,
        )
    ).casefold()
    detected = tuple(
        need
        for need, signals in _PUBLIC_WORK_SEMANTIC_SIGNALS
        if any(signal.casefold() in text for signal in signals)
    )
    # A generic completion sentence is not enough to enter the Progress
    # consumer; ordinary implementation tasks often contain "完成" too.
    # Require an observable work/status/dependency signal before adding the
    # lower-level completion gate signal.
    primary = {
        "work_context",
        "work_progress",
        "scope_and_assignment",
        "dependencies",
        "blockers",
        "acceptance_requirements",
        "verification_requirements",
    }
    if not set(detected).intersection(primary):
        return ()
    return detected


def _public_work_binding_context_types(
    item: Mapping[str, Any],
    exact: Mapping[str, Any],
) -> tuple[str, ...]:
    compact_value = item.get("compact", {})
    compact = dict(compact_value) if isinstance(compact_value, Mapping) else {}
    defaults: list[str] = ["work_context"]
    if any(
        item.get(key)
        for key in (
            "assignee_user_id",
            "owner_user_id",
        )
    ):
        defaults.append("scope_and_assignment")
    if any(
        key in item or key in compact or key in exact
        for key in ("status", "progress")
    ):
        defaults.append("work_progress")
    for context_type, keys in (
        ("dependencies", ("dependencies", "dependency_ids")),
        ("blockers", ("blockers", "blocker_ids", "blocked_reason")),
        (
            "acceptance_requirements",
            ("acceptance_requirements", "acceptance_criteria"),
        ),
        (
            "verification_requirements",
            ("verification_requirements", "verification_criteria"),
        ),
    ):
        if any(key in item or key in compact or key in exact for key in keys):
            defaults.append(context_type)
    return source_bound_context_types(
        item,
        exact,
        allowed=PUBLIC_WORK_NEEDS.difference({"completion_gate"}),
        defaults=defaults,
    )


def _closed_priority_entry_without_unique_root(
    query_closure: Mapping[str, Any],
) -> bool:
    return bool(
        query_closure.get("analysis_kind") == "priority_entry"
        and query_closure.get("coverage_complete") is True
        and query_closure.get("answer_ready") is False
        and int(query_closure.get("dependency_root_count", -1)) != 1
        and not query_closure.get("unique_entry")
    )


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _text(value: Any, *, maximum: int = 1200) -> str:
    return str(value or "").strip()[:maximum]


def _token(value: Any, *, fallback: str = "unknown") -> str:
    selected = _text(value, maximum=192)
    return selected or fallback


def _count(value: Any) -> int:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _count_map(value: Any, *, maximum_items: int = 32) -> dict[str, int]:
    selected = _mapping(value)
    result: dict[str, int] = {}
    for key, raw_count in selected.items():
        name = _text(key, maximum=192)
        if not name or name in result:
            continue
        result[name] = _count(raw_count)
        if len(result) >= maximum_items:
            break
    return result


def _work_package_references(
    value: Any,
    visible_items: Mapping[str, Mapping[str, Any]],
    *,
    maximum_items: int = 32,
) -> list[dict[str, str]]:
    raw_items = value if isinstance(value, (list, tuple)) else (value,)
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in raw_items:
        selected = _mapping(raw)
        work_package_id = _text(
            selected.get("work_package_id")
            or selected.get("object_id")
            or selected.get("id")
            or (raw if isinstance(raw, str) else ""),
            maximum=192,
        )
        if not work_package_id or work_package_id in seen:
            continue
        seen.add(work_package_id)
        related = _mapping(visible_items.get(work_package_id, {}))
        related_compact = _mapping(related.get("compact"))
        result.append(
            {
                "work_package_id": work_package_id,
                "title": _text(
                    selected.get("title") or related_compact.get("title"),
                    maximum=1000,
                ),
            }
        )
        if len(result) >= maximum_items:
            break
    return result


def _notable_references(value: Any, *, maximum_items: int = 2) -> list[dict[str, str]]:
    raw_items = value if isinstance(value, (list, tuple)) else ()
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in raw_items:
        selected = _mapping(raw)
        work_package_id = _text(selected.get("work_package_id"), maximum=192)
        if not work_package_id or work_package_id in seen:
            continue
        seen.add(work_package_id)
        result.append(
            {
                "work_package_id": work_package_id,
                "title": _text(selected.get("title"), maximum=1000),
                "latest_progress": _text(selected.get("latest_progress")),
                "current_blocker": _text(selected.get("current_blocker")),
                "next_action": _text(selected.get("next_action")),
            }
        )
        if len(result) >= maximum_items:
            break
    return result


_FEATURE_PROGRESS_FIELDS = (
    "implementation_reported_complete",
    "verification_pending_after_completion_claim",
    "reported_blocker",
    "waiting_on_dependency",
)
_QUERY_PROGRESS_FIELDS = (
    "matched",
    "no_progress_observed",
    "implementation_in_progress",
    "implementation_reported_complete",
    "verification_pending_after_completion_claim",
    "reported_blocker",
    "waiting_on_dependency",
    "formal_done",
    "verification_failed",
)
_QUERY_NOTABLE_FIELDS = (
    "implementation_reported_complete",
    "implementation_in_progress",
    "reported_blocker",
    "waiting_on_dependency",
    "verification_failed",
)
_WORK_PACKAGE_DELIVERY_SOURCE_FIELDS = {
    "formal_status",
    "implementation_status",
    "implementation_reported_complete",
    "completion_claim_provenance",
    "verification_status",
    "catalog_stage_id",
    "observed_stage_ids",
    "blocked_reason_types",
    "blocking_dependency_ids",
    "has_progress_observation",
    "has_reported_blocker",
    "declared_dependencies",
    "blocking_dependencies",
}
_FEATURE_DELIVERY_SOURCE_FIELDS = {
    "formal_status",
    "work_package_status_counts",
    "implementation_reported_complete_count",
    "verification_pending_after_completion_claim_count",
    "reported_blocker_count",
    "dependency_blocker_count",
    "implementation_reported_complete_items",
    "verification_pending_after_completion_claim_items",
    "reported_blocker_items",
    "waiting_on_dependency_items",
}
_QUERY_SUMMARY_SOURCE_FIELDS = {
    "matched_total",
    "target_resolution",
    "object_kind_counts",
    "formal_status_counts",
    "work_package_formal_status_counts",
    "work_package_progress_counts",
    "latest_matched_work_update_at",
    "feature_count",
    "feature_summaries",
    "feature_summaries_truncated",
    "workstream_count",
    "workstream_summaries",
    "workstream_summaries_truncated",
    "complete_for_query_view_generation",
    "source_projection_pending",
    "observation_coverage",
}
_QUERY_FEATURE_SOURCE_FIELDS = {
    "feature_id",
    "title",
    "goal_and_boundary",
    "formal_status",
    "business_lifecycle",
    "freshness",
    "updated_at",
    "matched_object_count",
    "matched_work_package_count",
    "work_package_count",
    "work_package_progress_counts",
    "latest_work_update_at",
    "notable_work_packages",
    "notable_work_packages_truncated",
}
_QUERY_WORKSTREAM_SOURCE_FIELDS = {
    "workstream_id",
    "title",
    "matched_object_count",
    "feature_count",
    "work_package_count",
    "formal_done_work_package_count",
    "implementation_reported_complete_count",
    "verification_pending_after_completion_claim_count",
}


class _InvalidWorkSource(ValueError):
    pass


def _closed_source_mapping(
    value: Any,
    *,
    label: str,
    fields: set[str],
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != fields:
        raise _InvalidWorkSource(f"{label}_fields_invalid")
    return dict(value)


def _source_count(value: Any, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _InvalidWorkSource(f"{label}_count_invalid")
    return value


def _source_text(
    value: Any,
    *,
    label: str,
    maximum: int,
    required: bool = False,
) -> str:
    if (
        not isinstance(value, str)
        or len(value) > maximum
        or (required and not value.strip())
    ):
        raise _InvalidWorkSource(f"{label}_text_invalid")
    return value


def _source_string_list(
    value: Any,
    *,
    label: str,
    maximum_items: int,
    item_maximum: int = 512,
) -> list[str]:
    if (
        not isinstance(value, list)
        or len(value) > maximum_items
        or any(
            not isinstance(item, str) or len(item) > item_maximum
            for item in value
        )
    ):
        raise _InvalidWorkSource(f"{label}_array_invalid")
    return list(value)


def _source_count_map(
    value: Any,
    *,
    label: str,
    exact_fields: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise _InvalidWorkSource(f"{label}_object_required")
    selected = dict(value)
    if len(selected) > 32:
        raise _InvalidWorkSource(f"{label}_too_many_items")
    if exact_fields is not None and set(selected) != set(exact_fields):
        raise _InvalidWorkSource(f"{label}_fields_invalid")
    for key, count in selected.items():
        if not isinstance(key, str) or not key or len(key) > 192:
            raise _InvalidWorkSource(f"{label}_key_invalid")
        _source_count(count, label=f"{label}_{key}")
    return selected


def _source_references(
    value: Any,
    *,
    label: str,
    maximum_items: int = 32,
) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > maximum_items:
        raise _InvalidWorkSource(f"{label}_array_required")
    result: list[dict[str, Any]] = []
    for raw in value:
        selected = _closed_source_mapping(
            raw,
            label=f"{label}_item",
            fields={"work_package_id", "title"},
        )
        if not all(
            isinstance(selected[field], str)
            for field in ("work_package_id", "title")
        ) or len(selected["work_package_id"]) > 192 or len(selected["title"]) > 1000:
            raise _InvalidWorkSource(f"{label}_item_invalid")
        result.append(selected)
    return result


def _validate_work_package_delivery_source(value: Any) -> dict[str, Any]:
    delivery = _closed_source_mapping(
        value,
        label="work_package_delivery_source",
        fields=_WORK_PACKAGE_DELIVERY_SOURCE_FIELDS,
    )
    for field in (
        "formal_status",
        "implementation_status",
        "completion_claim_provenance",
        "verification_status",
    ):
        _source_text(
            delivery[field],
            label=f"work_package_delivery_{field}",
            maximum=192,
            required=True,
        )
    _source_text(
        delivery["catalog_stage_id"],
        label="work_package_delivery_catalog_stage_id",
        maximum=192,
    )
    for field in (
        "implementation_reported_complete",
        "has_progress_observation",
        "has_reported_blocker",
    ):
        if not isinstance(delivery[field], bool):
            raise _InvalidWorkSource(f"work_package_delivery_{field}_invalid")
    for field in (
        "observed_stage_ids",
        "blocked_reason_types",
        "blocking_dependency_ids",
    ):
        _source_string_list(
            delivery[field],
            label=f"work_package_delivery_{field}",
            maximum_items=(32 if field == "blocking_dependency_ids" else 16),
            item_maximum=192,
        )
    declared = _source_references(
        delivery["declared_dependencies"],
        label="work_package_delivery_declared_dependencies",
    )
    blocking = _source_references(
        delivery["blocking_dependencies"],
        label="work_package_delivery_blocking_dependencies",
    )
    if [item["work_package_id"] for item in blocking] != delivery[
        "blocking_dependency_ids"
    ]:
        raise _InvalidWorkSource(
            "work_package_delivery_blocking_dependencies_inconsistent"
        )
    del declared
    return delivery


def _validate_feature_delivery_source(value: Any) -> dict[str, Any]:
    delivery = _closed_source_mapping(
        value,
        label="feature_delivery_source",
        fields=_FEATURE_DELIVERY_SOURCE_FIELDS,
    )
    _source_text(
        delivery["formal_status"],
        label="feature_delivery_formal_status",
        maximum=192,
        required=True,
    )
    _source_count_map(
        delivery["work_package_status_counts"],
        label="feature_delivery_work_package_status_counts",
    )
    for field in (
        "implementation_reported_complete_count",
        "verification_pending_after_completion_claim_count",
        "reported_blocker_count",
        "dependency_blocker_count",
    ):
        _source_count(delivery[field], label=f"feature_delivery_{field}")
    for field in (
        "implementation_reported_complete_items",
        "verification_pending_after_completion_claim_items",
        "reported_blocker_items",
        "waiting_on_dependency_items",
    ):
        _source_references(
            delivery[field],
            label=f"feature_delivery_{field}",
            maximum_items=8,
        )
    return delivery


def _validate_query_summary_source(value: Any) -> dict[str, Any]:
    summary = _closed_source_mapping(
        value,
        label="query_summary_source",
        fields=_QUERY_SUMMARY_SOURCE_FIELDS,
    )
    for field in ("matched_total", "feature_count", "workstream_count"):
        _source_count(summary[field], label=f"query_summary_{field}")
    for field in (
        "feature_summaries_truncated",
        "workstream_summaries_truncated",
        "complete_for_query_view_generation",
        "source_projection_pending",
    ):
        if not isinstance(summary[field], bool):
            raise _InvalidWorkSource(f"query_summary_{field}_invalid")
    _source_text(
        summary["latest_matched_work_update_at"],
        label="query_summary_latest_update",
        maximum=128,
    )
    target = _closed_source_mapping(
        summary["target_resolution"],
        label="query_summary_target_resolution",
        fields={"mode", "is_unique", "resolved_object"},
    )
    if not isinstance(target["is_unique"], bool):
        raise _InvalidWorkSource("query_summary_target_resolution_invalid")
    _source_text(
        target["mode"],
        label="query_summary_target_mode",
        maximum=192,
        required=True,
    )
    resolved = target["resolved_object"]
    if not isinstance(resolved, Mapping):
        raise _InvalidWorkSource("query_summary_resolved_object_invalid")
    if resolved:
        selected_resolved = _closed_source_mapping(
            resolved,
            label="query_summary_resolved_object",
            fields={"object_kind", "title", "feature_id", "work_package_id"},
        )
        _source_text(
            selected_resolved["object_kind"],
            label="query_summary_resolved_object_kind",
            maximum=192,
            required=True,
        )
        _source_text(
            selected_resolved["title"],
            label="query_summary_resolved_title",
            maximum=1000,
        )
        for field in ("feature_id", "work_package_id"):
            _source_text(
                selected_resolved[field],
                label=f"query_summary_resolved_{field}",
                maximum=192,
            )
    for field in (
        "object_kind_counts",
        "formal_status_counts",
        "work_package_formal_status_counts",
    ):
        _source_count_map(summary[field], label=f"query_summary_{field}")
    _source_count_map(
        summary["work_package_progress_counts"],
        label="query_summary_work_package_progress_counts",
        exact_fields=_QUERY_PROGRESS_FIELDS,
    )
    if (
        not isinstance(summary["feature_summaries"], list)
        or len(summary["feature_summaries"]) > 16
        or not isinstance(summary["workstream_summaries"], list)
        or len(summary["workstream_summaries"]) > 8
    ):
        raise _InvalidWorkSource("query_summary_aggregate_arrays_invalid")
    for raw_feature in summary["feature_summaries"]:
        feature = _closed_source_mapping(
            raw_feature,
            label="query_summary_feature",
            fields=_QUERY_FEATURE_SOURCE_FIELDS,
        )
        _source_text(
            feature["feature_id"],
            label="query_summary_feature_id",
            maximum=192,
            required=True,
        )
        _source_text(
            feature["title"],
            label="query_summary_feature_title",
            maximum=1000,
        )
        _source_text(
            feature["goal_and_boundary"],
            label="query_summary_feature_goal_and_boundary",
            maximum=1200,
        )
        for field in ("formal_status", "business_lifecycle", "freshness"):
            _source_text(
                feature[field],
                label=f"query_summary_feature_{field}",
                maximum=192,
                required=True,
            )
        for field in ("updated_at", "latest_work_update_at"):
            _source_text(
                feature[field],
                label=f"query_summary_feature_{field}",
                maximum=128,
            )
        for field in (
            "matched_object_count",
            "matched_work_package_count",
            "work_package_count",
        ):
            _source_count(feature[field], label=f"query_summary_feature_{field}")
        _source_count_map(
            feature["work_package_progress_counts"],
            label="query_summary_feature_progress_counts",
            exact_fields=tuple(
                field for field in _QUERY_PROGRESS_FIELDS if field != "matched"
            ),
        )
        notable = _closed_source_mapping(
            feature["notable_work_packages"],
            label="query_summary_feature_notable",
            fields=set(_QUERY_NOTABLE_FIELDS),
        )
        notable_truncated = _closed_source_mapping(
            feature["notable_work_packages_truncated"],
            label="query_summary_feature_notable_truncated",
            fields=set(_QUERY_NOTABLE_FIELDS),
        )
        for category in _QUERY_NOTABLE_FIELDS:
            if not isinstance(notable[category], list) or not isinstance(
                notable_truncated[category], bool
            ) or len(notable[category]) > 8:
                raise _InvalidWorkSource(
                    f"query_summary_feature_{category}_invalid"
                )
            for raw_reference in notable[category]:
                reference = _closed_source_mapping(
                    raw_reference,
                    label=f"query_summary_feature_{category}_item",
                    fields={
                        "work_package_id",
                        "title",
                        "latest_progress",
                        "current_blocker",
                        "next_action",
                        "updated_at",
                    },
                )
                _source_text(
                    reference["work_package_id"],
                    label=f"query_summary_feature_{category}_work_package_id",
                    maximum=192,
                    required=True,
                )
                _source_text(
                    reference["title"],
                    label=f"query_summary_feature_{category}_title",
                    maximum=1000,
                )
                for field in ("latest_progress", "current_blocker", "next_action"):
                    _source_text(
                        reference[field],
                        label=f"query_summary_feature_{category}_{field}",
                        maximum=1200,
                    )
                _source_text(
                    reference["updated_at"],
                    label=f"query_summary_feature_{category}_updated_at",
                    maximum=128,
                )
    for raw_workstream in summary["workstream_summaries"]:
        workstream = _closed_source_mapping(
            raw_workstream,
            label="query_summary_workstream",
            fields=_QUERY_WORKSTREAM_SOURCE_FIELDS,
        )
        _source_text(
            workstream["workstream_id"],
            label="query_summary_workstream_id",
            maximum=192,
            required=True,
        )
        _source_text(
            workstream["title"],
            label="query_summary_workstream_title",
            maximum=1000,
        )
        for field in _QUERY_WORKSTREAM_SOURCE_FIELDS.difference(
            {"workstream_id", "title"}
        ):
            _source_count(
                workstream[field], label=f"query_summary_workstream_{field}"
            )
    observation = _closed_source_mapping(
        summary["observation_coverage"],
        label="query_summary_observation_coverage",
        fields={
            "covers",
            "observed_through",
            "current_active_windows_fully_observed",
            "limitations",
        },
    )
    _source_text(
        observation["covers"],
        label="query_summary_observation_covers",
        maximum=192,
        required=True,
    )
    _source_text(
        observation["observed_through"],
        label="query_summary_observation_observed_through",
        maximum=128,
    )
    _source_text(
        observation["current_active_windows_fully_observed"],
        label="query_summary_observation_active_windows",
        maximum=192,
        required=True,
    )
    _source_string_list(
        observation["limitations"],
        label="query_summary_observation_limitations",
        maximum_items=8,
    )
    return summary


def _text_values(
    value: Any,
    *,
    maximum_items: int,
    item_maximum: int = 1200,
) -> list[str]:
    raw_items = value if isinstance(value, (list, tuple)) else ()
    result: list[str] = []
    for raw in raw_items:
        selected = _text(raw, maximum=item_maximum)
        if selected and selected not in result:
            result.append(selected)
        if len(result) >= maximum_items:
            break
    return result


def _read_only_work_request(declaration: CheckpointDeclaration) -> bool:
    """Use the Agent's typed capability declaration, never wording heuristics."""

    if declaration.checkpoint_type == "verify" or declaration.completion_claims:
        return False
    capabilities = set(declaration.consumption_request.capabilities)
    mutating_or_embedded = {
        "apply",
        "review_against",
        "generate_from",
        "activate_lens",
        "watch_delta",
        "compose",
        "verify_against",
    }
    return bool(capabilities.intersection({"explain", "compare"})) and not bool(
        capabilities.intersection(mutating_or_embedded)
    )


class PublicWorkAdapter(BaseRouteAdapter):
    profile = PUBLIC_WORK_PROFILE
    query_kind = "progress_delta"

    def __init__(self, progress: ProgressQueryPort) -> None:
        self._progress = progress

    @staticmethod
    def _cursor(aggregate: Any) -> ApplicationCursor | None:
        return next(
            (
                item
                for item in getattr(aggregate, "application_cursors", ())
                if item.cursor_kind == "public_work_pulse"
                and item.state in {"active", "dirty", "paused"}
            ),
            None,
        )

    def match(self, declaration: CheckpointDeclaration, aggregate: Any) -> MatchResult:
        closed_need_match = self.allows_closed_need_match(declaration)
        explicit_needs = (
            PUBLIC_WORK_NEEDS.intersection(declaration.context_needs)
            if closed_need_match
            else frozenset()
        )
        explicit_query_intents = (
            PUBLIC_WORK_QUERY_INTENTS.intersection(
                declaration.context_needs
            )
            if closed_need_match
            else frozenset()
        )
        dependency_reasons = self.semantic_dependency_reasons(declaration)
        semantic_needs = (
            set(_semantic_public_work_needs(declaration))
            if self.allows_text_domain_inference(declaration)
            else set()
        )
        needs = explicit_needs.union(semantic_needs)
        focus = declaration.consumption_request.work_focus_selectors
        existing = self._cursor(aggregate)
        existing_binding = any(
            item.route_scope == self.profile.route_scope
            and item.state in {"valid", "dirty"}
            for item in aggregate.context_lease.bindings
        )
        verify = declaration.checkpoint_type == "verify" and bool(
            existing or existing_binding
        )
        resume = (
            declaration.checkpoint_type == "replan"
            and existing is not None
            and existing.state == "paused"
        )
        return MatchResult(
            bool(
                needs
                or explicit_query_intents
                or dependency_reasons
                or focus
                or verify
                or resume
                or existing and existing.state == "dirty"
            ),
            tuple(sorted(explicit_needs))
            + tuple(sorted(explicit_query_intents))
            + dependency_reasons
            + (("public_work_semantic_signal",) if semantic_needs else ())
            + (("explicit_work_focus",) if focus else ())
            + (("completion_check",) if verify else ())
            + (("work_cursor_resume",) if resume else ())
            + (("work_cursor_dirty",) if existing and existing.state == "dirty" else ()),
        )

    @staticmethod
    def _failure_bindings(
        aggregate: Any, *, terminal: bool
    ) -> tuple[EvidenceBinding, ...]:
        return tuple(
            item.transition("invalid" if terminal else "dirty")
            for item in aggregate.context_lease.bindings
            if item.route_scope == PUBLIC_WORK_PROFILE.route_scope
            and item.state in {"valid", "dirty"}
        )

    @staticmethod
    def _failure_cursor(
        existing: ApplicationCursor | None,
        declaration: CheckpointDeclaration,
        *,
        query_baseline: PublicWorkQueryBaseline,
        terminal: bool,
    ) -> tuple[ApplicationCursor, ...]:
        if existing is not None:
            payload = existing.payload
            if isinstance(payload, PublicWorkPulseCursorPayload):
                payload = replace(
                    payload,
                    known_work_view_token=None,
                    work_item_binding_ids=(),
                    traversal=None,
                )
            return (
                replace(
                    existing.transition("closed" if terminal else "dirty"),
                    payload=payload,
                ),
            )
        if terminal or not declaration.workspace_ref.project_id:
            return ()
        return (
            ApplicationCursor(
                cursor_id=stable_id(
                    "cursor",
                    f"{declaration.workspace_ref.project_id}:pending",
                ),
                cursor_kind="public_work_pulse",
                state="dirty",
                payload=PublicWorkPulseCursorPayload(
                    project_id=declaration.workspace_ref.project_id,
                    role_view="reader",
                    query_baseline=query_baseline,
                    known_work_view_token=None,
                    last_delivered_fingerprint="",
                    work_item_binding_ids=(),
                ),
            ),
        )

    @staticmethod
    def _completion_gate_outcome(
        exact: Mapping[str, Any],
    ) -> VerificationOutcome:
        """Evaluate a gate only from the post-ACL Exact Read response.

        The Delta compact is useful presentation material, but it is not the
        Completion authority.  Central exact responses expose business state
        either at the top level (for example ``work_package_status``) or in a
        structured ``content`` object.  Missing structured gate state is an
        incomplete proof even when the recalled compact claims ``done``.
        """

        content_value = exact.get("content")
        content = (
            dict(content_value) if isinstance(content_value, Mapping) else {}
        )
        work_state_value = content.get("work_package_state", {})
        work_state = (
            dict(work_state_value)
            if isinstance(work_state_value, Mapping)
            else {}
        )
        def state_token(value: Any) -> str:
            if isinstance(value, Mapping):
                for key in (
                    "verification_status",
                    "status",
                    "state",
                    "outcome",
                    "summary",
                ):
                    token = value.get(key)
                    if isinstance(token, str) and token.strip():
                        return token.strip().casefold()
                return ""
            return (
                value.strip().casefold()
                if isinstance(value, str) and value.strip()
                else ""
            )

        verification = next(
            (
                token
                for token in (
                    state_token(exact.get("verification_status")),
                    state_token(exact.get("verification_state")),
                    state_token(content.get("verification_status")),
                    state_token(content.get("verification_state")),
                    state_token(content.get("feature_verification_summary")),
                    state_token(work_state.get("verification_state")),
                )
                if token
            ),
            "",
        )
        status = next(
            (
                str(value).strip().casefold()
                for value in (
                    exact.get("work_package_status"),
                    exact.get("feature_status"),
                    exact.get("overall_status"),
                    content.get("overall_status"),
                    content.get("work_package_status"),
                    work_state.get("status"),
                )
                if isinstance(value, str) and value.strip()
            ),
            "",
        )
        review_state = next(
            (
                str(value).strip().casefold()
                for value in (
                    exact.get("review_state"),
                    content.get("review_state"),
                    work_state.get("review_state"),
                )
                if isinstance(value, str) and value.strip()
            ),
            "",
        )
        conflicts = next(
            (
                value
                for value in (
                    exact.get("conflict_fields"),
                    content.get("conflict_fields"),
                    content.get("conflict_work_package_ids"),
                    work_state.get("conflict_fields"),
                )
                if isinstance(value, (list, tuple)) and value
            ),
            (),
        )
        if (
            status in {"blocked", "conflict", "failed", "verification_failed"}
            or verification in {"failed", "withdrawn"}
            or review_state == "conflict"
            or bool(conflicts)
        ):
            return VerificationOutcome(
                "blocked", ("public_work.completion_gate_blocked",)
            )
        if status == "done" or (not status and verification == "passed"):
            return VerificationOutcome(
                "passed", ("public_work.completion_gate_passed",)
            )
        if (
            "stale" in verification
            or str(exact.get("freshness", "")).casefold()
            in {"pending", "pending_merge"}
            or str(content.get("freshness", "")).casefold()
            in {"pending", "pending_merge"}
        ):
            return VerificationOutcome(
                "unavailable", ("public_work.completion_gate_stale",)
            )
        return VerificationOutcome(
            "incomplete", ("public_work.completion_gate_incomplete",)
        )

    @staticmethod
    def _existing_binding(
        aggregate: Any,
        *,
        resource_kind: str,
        resource_id: str,
        selector: Mapping[str, Any],
        fragment_locator: str,
    ) -> EvidenceBinding | None:
        selected = dict(selector)
        return next(
            (
                item
                for item in aggregate.context_lease.bindings
                if item.route_scope == PUBLIC_WORK_PROFILE.route_scope
                and item.resource_kind == resource_kind
                and item.resource_id == resource_id
                and item.exact_selector == selected
                and item.fragment_locator == fragment_locator
                and item.state in {"valid", "dirty"}
            ),
            None,
        )

    def _closed_priority_entry_result(
        self,
        value: AdapterInput,
        delta: Any,
        existing: ApplicationCursor | None,
        *,
        query_baseline: PublicWorkQueryBaseline,
    ) -> AdapterResult:
        declaration = value.declaration
        closure = dict(delta.query_closure)
        root_count = int(closure["dependency_root_count"])
        root_ids = tuple(str(item) for item in closure["dependency_root_ids"])
        proof_digest = str(closure["proof_digest"])
        project_id = delta.work_view_token.project_id
        selector = {
            "schema": "public_work_query_closure_selector.v2",
            "project_id": project_id,
            "principal_fingerprint": (
                delta.work_view_token.principal_fingerprint
            ),
            "scope_lifecycle_epoch": (
                delta.work_view_token.scope_lifecycle_epoch
            ),
            "acl_version": delta.work_view_token.acl_version,
            "catalog_revision": delta.work_view_token.catalog_revision,
            "source_generation": delta.work_view_token.source_generation,
            "query_view_generation": delta.work_view_token.query_view_generation,
            "focus_digest": delta.work_view_token.focus_digest,
            "visible_object_digest": (
                delta.work_view_token.visible_object_digest
            ),
            "proof_digest": proof_digest,
        }
        fragment_locator = "public_work:priority_entry_closure"
        binding = make_binding(
            declaration=declaration,
            route_scope=self.profile.route_scope,
            resource_kind="catalog",
            resource_id=project_id,
            covered_context_types=("work_context", "dependencies"),
            source_applicability=binding_source_applicability({}),
            exact_selector=selector,
            fragment_locator=fragment_locator,
            usage_role="must_follow",
            invalidation_keys=self.profile.invalidation,
            existing_binding=self._existing_binding(
                value.aggregate,
                resource_kind="catalog",
                resource_id=project_id,
                selector=selector,
                fragment_locator=fragment_locator,
            ),
        )
        boundaries = tuple(
            dict.fromkeys(
                str(item).strip()
                for item in closure.get("must_not_claim", [])
                if str(item).strip()
            )
        ) or ("该结论只回答当前是否存在唯一入口，不代表任何工作已经完成。",)
        summary = (
            "No dependency root is present in the authorized work view."
            if root_count == 0
            else f"The authorized work view contains {root_count} dependency roots."
        )
        item = WorkApplicationItem(
            item_id=stable_id(
                "work-item",
                f"priority-entry-conclusion:{proof_digest}",
            ),
            item_kind="work_brief",
            title="Priority entry conclusion",
            summary=summary,
            facts={
                "schema": "priority_entry_conclusion_facts.v1",
                "dependency_root_count": root_count,
                "dependency_root_ids": list(root_ids),
            },
            exact_selector=dict(selector),
            allowed_actions=(),
            boundaries=boundaries,
        )
        fingerprint = sha256_text(
            canonical_json(
                {
                    "items": [item.to_dict()],
                    "query_closure": closure,
                }
            )
        )
        project_value = delta.context.get("project", {})
        project = (
            dict(project_value)
            if isinstance(project_value, Mapping)
            else {}
        )
        cursor = ApplicationCursor(
            cursor_id=(
                existing.cursor_id
                if existing is not None
                else stable_id("cursor", f"{project_id}:{fingerprint}")
            ),
            cursor_kind="public_work_pulse",
            state="active",
            payload=PublicWorkPulseCursorPayload(
                project_id=project_id,
                role_view=str(project.get("role", "reader")),
                query_baseline=query_baseline,
                known_work_view_token=delta.work_view_token,
                last_delivered_fingerprint=fingerprint,
                work_item_binding_ids=(binding.binding_id,),
            ),
        )
        retired_bindings = tuple(
            current.transition("invalid")
            for current in value.aggregate.context_lease.bindings
            if current.route_scope == self.profile.route_scope
            and current.binding_id != binding.binding_id
            and str(current.exact_selector.get("project_id", "")) == project_id
            and current.state in {"valid", "dirty"}
        )
        payload = WorkApplicationViewPayload(
            project_id=project_id,
            work_view_token=delta.work_view_token,
            items=(item,),
            last_delivered_fingerprint=fingerprint,
            query_closure=closure,
        )
        envelope = ConsumptionEnvelope(
            envelope_id=stable_id(
                "envelope",
                f"public-work:{fingerprint}",
            ),
            profile_id=self.profile.profile_id,
            payload_type=self.profile.payload_type,
            evidence_binding_ids=(binding.binding_id,),
            capability="explain",
            output_target=declaration.consumption_request.output_target,
            authority_domain=self.profile.authority_domain,
            freshness="current",
            confidence="high",
            applies_to=applies_to(declaration),
            action_delta=(
                "直接说明当前不存在唯一依赖入口；不要选择与根证明无关的工作包，"
                "也不要分页重建同一全局证明。"
            ),
            must_not_claim=boundaries,
            conflict_keys=(),
            invalidation_keys=self.profile.invalidation,
            payload=payload,
        )
        return AdapterResult(
            bindings=(*retired_bindings, binding),
            cursors=(cursor,),
            envelopes=(envelope,),
            recheck_conditions=(
                {
                    "type": "bound_work_view_may_have_changed",
                    "recheck_scope": "bound_view",
                    "checkpoint_type": "replan",
                    "capabilities": ["watch_delta"],
                    "focus_policy": "reuse_bound_cursor",
                    "work_focus_selectors": [],
                    "result_extent_policy": "reuse_bound_cursor",
                    "result_extent": query_baseline.result_extent,
                    "description": (
                        "复查当前已绑定的完整 Work View；使用最新 Ticket 提交"
                        " replan + watch_delta，并保持 work_focus_selectors=[]。"
                        "Sidecar 会复用本地 Cursor，绝不能复制 Exact Selector、"
                        "Work View Token 或 Query Closure 字段。"
                    ),
                },
            ),
            query_status="changed",
            verification_outcome=VerificationOutcome.not_applicable(),
        )

    @staticmethod
    def _verification_barrier_passed(
        expected_token: Any,
        result: Any,
    ) -> bool:
        return bool(
            result.status == "not_modified"
            and result.coverage_complete
            and result.work_view_token == expected_token
            and not result.continuation_reset
            and result.next_continuation is None
            and not result.relevant_items
        )

    @staticmethod
    def _focus_ids(
        declaration: CheckpointDeclaration,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        direct = {
            kind: tuple(
                dict.fromkeys(
                    item.object_id
                    for item in declaration.consumption_request.work_focus_selectors
                    if item.object_kind == kind
                )
            )
            for kind in ("workstream", "feature", "work_package")
        }
        return (
            direct["workstream"],
            direct["feature"],
            direct["work_package"],
        )

    @staticmethod
    def _work_package_facts(
        item: Mapping[str, Any],
        exact: Mapping[str, Any],
        visible_items: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        compact = _mapping(item.get("compact"))
        required_compact_fields = {
            "title",
            "summary",
            "verification_state",
            "delivery_state",
            "latest_progress",
            "current_blocker",
            "next_action",
        }
        if not required_compact_fields.issubset(compact) or any(
            not isinstance(compact[field], str)
            for field in required_compact_fields.difference({"delivery_state"})
        ) or not compact["title"].strip() or not compact[
            "verification_state"
        ].strip():
            raise _InvalidWorkSource(
                "work_package_compact_delivery_fields_invalid"
            )
        _source_text(
            compact["title"],
            label="work_package_compact_title",
            maximum=1000,
            required=True,
        )
        for field in ("summary", "latest_progress", "current_blocker", "next_action"):
            _source_text(
                compact[field],
                label=f"work_package_compact_{field}",
                maximum=1200,
            )
        _source_text(
            compact["verification_state"],
            label="work_package_compact_verification_state",
            maximum=192,
            required=True,
        )
        delivery = _validate_work_package_delivery_source(
            compact.get("delivery_state")
        )
        work_package_id = _source_text(
            item.get("work_package_id"),
            label="work_package_id",
            maximum=192,
            required=True,
        ).strip()
        return {
            "schema": "work_package_delivery_facts.v1",
            "object_kind": "work_package",
            "work_package_id": work_package_id,
            "formal_status": _token(delivery["formal_status"]),
            "implementation_status": _token(
                delivery["implementation_status"], fallback="not_started"
            ),
            "implementation_reported_complete": (
                delivery["implementation_reported_complete"] is True
            ),
            "completion_claim_provenance": _token(
                delivery["completion_claim_provenance"], fallback="none"
            ),
            # Route 4 deliberately exposes this derived delivery fact.  Do
            # not let a looser exact-read display field overwrite it.
            "verification_status": _token(
                delivery["verification_status"], fallback="missing"
            ),
            "latest_progress": _text(compact["latest_progress"]),
            "current_blocker": _text(compact["current_blocker"]),
            "next_action": _text(compact["next_action"]),
            "catalog_planned_stage_id": _text(
                delivery["catalog_stage_id"], maximum=192
            ),
            "observed_stage_ids": _text_values(
                delivery["observed_stage_ids"],
                maximum_items=16,
                item_maximum=192,
            ),
            "blocked_reason_types": _text_values(
                delivery["blocked_reason_types"],
                maximum_items=16,
                item_maximum=192,
            ),
            "declared_dependencies": _work_package_references(
                delivery["declared_dependencies"],
                visible_items,
                maximum_items=32,
            ),
            "blocking_dependencies": _work_package_references(
                delivery["blocking_dependencies"],
                visible_items,
                maximum_items=32,
            ),
        }

    @staticmethod
    def _feature_facts(
        item: Mapping[str, Any],
        exact: Mapping[str, Any],
        visible_items: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        compact = _mapping(item.get("compact"))
        required_compact_fields = {
            "title",
            "summary",
            "verification_state",
            "delivery_summary",
        }
        if not required_compact_fields.issubset(compact) or any(
            not isinstance(compact[field], str)
            for field in required_compact_fields.difference({"delivery_summary"})
        ) or not compact["title"].strip() or not compact[
            "verification_state"
        ].strip():
            raise _InvalidWorkSource("feature_compact_delivery_fields_invalid")
        _source_text(
            compact["title"],
            label="feature_compact_title",
            maximum=1000,
            required=True,
        )
        _source_text(
            compact["summary"],
            label="feature_compact_summary",
            maximum=1200,
        )
        _source_text(
            compact["verification_state"],
            label="feature_compact_verification_state",
            maximum=192,
            required=True,
        )
        delivery = _validate_feature_delivery_source(
            compact.get("delivery_summary")
        )
        feature_id = _source_text(
            item.get("feature_id"),
            label="feature_id",
            maximum=192,
            required=True,
        ).strip()
        progress_counts = {
            "implementation_reported_complete": _count(
                delivery.get("implementation_reported_complete_count")
            ),
            "verification_pending_after_completion_claim": _count(
                delivery.get(
                    "verification_pending_after_completion_claim_count"
                )
            ),
            "reported_blocker": _count(
                delivery.get("reported_blocker_count")
            ),
            "waiting_on_dependency": _count(
                delivery.get("dependency_blocker_count")
            ),
        }
        representative_sources = {
            "implementation_reported_complete": delivery.get(
                "implementation_reported_complete_items", ()
            ),
            "verification_pending_after_completion_claim": delivery.get(
                "verification_pending_after_completion_claim_items", ()
            ),
            "reported_blocker": delivery.get("reported_blocker_items", ()),
            "waiting_on_dependency": delivery.get(
                "waiting_on_dependency_items", ()
            ),
        }
        return {
            "schema": "feature_delivery_facts.v1",
            "object_kind": "feature",
            "feature_id": feature_id,
            "formal_status": _token(delivery["formal_status"]),
            "verification_status": _token(
                compact["verification_state"], fallback="missing"
            ),
            "work_package_status_counts": _count_map(
                delivery.get("work_package_status_counts")
            ),
            "progress_counts": progress_counts,
            "representative_items": {
                category: _work_package_references(
                    representative_sources[category],
                    visible_items,
                    maximum_items=8,
                )
                for category in _FEATURE_PROGRESS_FIELDS
            },
        }

    @classmethod
    def _item_facts(
        cls,
        item: Mapping[str, Any],
        exact: Mapping[str, Any],
        visible_items: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        object_kind = _token(item.get("object_kind"), fallback="work_package")
        compact = _mapping(item.get("compact"))
        if object_kind == "work_package":
            return cls._work_package_facts(item, exact, visible_items)
        if object_kind == "feature":
            return cls._feature_facts(item, exact, visible_items)
        return {
            "schema": "work_object_facts.v1",
            "object_kind": object_kind,
            "formal_status": _token(
                item.get("status")
                or compact.get("status")
                or exact.get("status_name")
            ),
            "verification_status": _token(
                compact.get("verification_state")
                or exact.get("verification_status")
                or exact.get("verification_state"),
                fallback="missing",
            ),
        }

    @staticmethod
    def _compact_summary(
        item: Mapping[str, Any],
        facts: Mapping[str, Any],
    ) -> str:
        """Keep source prose compact; typed facts retain the delivery model."""

        compact = _mapping(item.get("compact"))
        candidates: tuple[Any, ...]
        if facts.get("schema") == "work_package_delivery_facts.v1":
            candidates = (
                facts.get("latest_progress"),
                facts.get("current_blocker"),
                facts.get("next_action"),
                compact.get("summary"),
            )
        else:
            candidates = (
                compact.get("summary"),
                compact.get("goal"),
                compact.get("current_state"),
            )
        parts: list[str] = []
        for value in candidates:
            selected = _text(value)
            if selected and selected not in parts:
                parts.append(selected)
            if len(parts) >= 4:
                break
        if parts:
            return compact_claim(" · ".join(parts))
        title = _text(compact.get("title") or item.get("object_kind"))
        status = _text(facts.get("formal_status"), maximum=192)
        return compact_claim(" · ".join(value for value in (title, status) if value))

    @staticmethod
    def _query_summary_facts(delta: Any) -> tuple[dict[str, Any], str] | None:
        raw_summary = delta.context.get("query_summary")
        token = delta.work_view_token
        if raw_summary is None or token is None:
            return None
        summary = _validate_query_summary_source(raw_summary)
        query_summary_digest = sha256_text(canonical_json(summary))
        target = _mapping(summary.get("target_resolution"))
        resolved_source = _mapping(target.get("resolved_object"))
        resolved_object = (
            {
                "object_kind": _token(
                    resolved_source.get("object_kind"), fallback="work_package"
                ),
                "title": _text(resolved_source.get("title"), maximum=1000),
                "feature_id": _text(
                    resolved_source.get("feature_id"), maximum=192
                ),
                "work_package_id": _text(
                    resolved_source.get("work_package_id"), maximum=192
                ),
            }
            if resolved_source
            else {}
        )
        raw_features = summary.get("feature_summaries", ())
        feature_sources = (
            list(raw_features) if isinstance(raw_features, (list, tuple)) else []
        )
        features: list[dict[str, Any]] = []
        for raw_feature in feature_sources:
            feature = _mapping(raw_feature)
            feature_id = _text(feature.get("feature_id"), maximum=192)
            if not feature_id:
                continue
            raw_progress = _mapping(feature.get("work_package_progress_counts"))
            raw_notable = _mapping(feature.get("notable_work_packages"))
            raw_notable_truncated = _mapping(
                feature.get("notable_work_packages_truncated")
            )
            features.append(
                {
                    "feature_id": feature_id,
                    "title": _text(feature.get("title"), maximum=1000),
                    "formal_status": _token(feature.get("formal_status")),
                    "work_package_count": _count(
                        feature.get("work_package_count")
                    ),
                    "work_package_progress_counts": {
                        field: _count(raw_progress.get(field))
                        for field in _QUERY_PROGRESS_FIELDS
                        if field != "matched"
                    },
                    "notable_work_packages": {
                        category: _notable_references(
                            raw_notable.get(category, ()), maximum_items=2
                        )
                        for category in _QUERY_NOTABLE_FIELDS
                    },
                    "notable_work_packages_truncated": {
                        category: bool(
                            raw_notable_truncated.get(category)
                            or (
                                isinstance(
                                    raw_notable.get(category), (list, tuple)
                                )
                                and len(raw_notable.get(category, ())) > 2
                            )
                        )
                        for category in _QUERY_NOTABLE_FIELDS
                    },
                }
            )
            if len(features) >= 4:
                break
        raw_workstreams = summary.get("workstream_summaries", ())
        workstream_sources = (
            list(raw_workstreams)
            if isinstance(raw_workstreams, (list, tuple))
            else []
        )
        workstreams: list[dict[str, Any]] = []
        for raw_workstream in workstream_sources:
            workstream = _mapping(raw_workstream)
            workstream_id = _text(
                workstream.get("workstream_id"), maximum=192
            )
            if not workstream_id:
                continue
            workstreams.append(
                {
                    "workstream_id": workstream_id,
                    "title": _text(workstream.get("title"), maximum=1000),
                    "feature_count": _count(workstream.get("feature_count")),
                    "work_package_count": _count(
                        workstream.get("work_package_count")
                    ),
                    "formal_done_work_package_count": _count(
                        workstream.get("formal_done_work_package_count")
                    ),
                    "implementation_reported_complete_count": _count(
                        workstream.get(
                            "implementation_reported_complete_count"
                        )
                    ),
                    "verification_pending_after_completion_claim_count": _count(
                        workstream.get(
                            "verification_pending_after_completion_claim_count"
                        )
                    ),
                }
            )
            if len(workstreams) >= 4:
                break
        raw_observation = _mapping(summary.get("observation_coverage"))
        feature_count = max(
            _count(summary.get("feature_count")), len(feature_sources)
        )
        workstream_count = max(
            _count(summary.get("workstream_count")), len(workstream_sources)
        )
        facts = {
            "schema": "matched_work_summary_facts.v2",
            "project_id": token.project_id,
            "scope_lifecycle_epoch": token.scope_lifecycle_epoch,
            "acl_version": token.acl_version,
            "catalog_revision": token.catalog_revision,
            "source_generation": token.source_generation,
            "query_view_generation": token.query_view_generation,
            "focus_digest": token.focus_digest,
            "query_summary_digest": query_summary_digest,
            "matched_total": _count(summary.get("matched_total")),
            "target_resolution": {
                "mode": _token(target.get("mode"), fallback="unfiltered"),
                "is_unique": target.get("is_unique") is True,
                "resolved_object": resolved_object,
            },
            "object_kind_counts": _count_map(summary.get("object_kind_counts")),
            "formal_status_counts": _count_map(
                summary.get("formal_status_counts")
            ),
            "work_package_formal_status_counts": _count_map(
                summary.get("work_package_formal_status_counts")
            ),
            "work_package_progress_counts": {
                field: _count(
                    _mapping(summary.get("work_package_progress_counts")).get(
                        field
                    )
                )
                for field in _QUERY_PROGRESS_FIELDS
            },
            "latest_matched_work_update_at": _text(
                summary.get("latest_matched_work_update_at"), maximum=128
            ),
            "feature_count": feature_count,
            "feature_summaries": features,
            "feature_summaries_truncated": bool(
                summary.get("feature_summaries_truncated")
                or len(feature_sources) > len(features)
                or feature_count > len(features)
            ),
            "workstream_count": workstream_count,
            "workstream_summaries": workstreams,
            "workstream_summaries_truncated": bool(
                summary.get("workstream_summaries_truncated")
                or len(workstream_sources) > len(workstreams)
                or workstream_count > len(workstreams)
            ),
            "observation_coverage": {
                "covers": _token(
                    raw_observation.get("covers"),
                    fallback="central_accepted_route4_facts",
                ),
                "observed_through": _text(
                    raw_observation.get("observed_through"), maximum=128
                ),
                "current_active_windows_fully_observed": _token(
                    raw_observation.get(
                        "current_active_windows_fully_observed"
                    ),
                    fallback="unknown",
                ),
                "limitations": _text_values(
                    raw_observation.get("limitations", ()),
                    maximum_items=8,
                    item_maximum=512,
                ),
            },
        }
        return facts, query_summary_digest

    @staticmethod
    def _query_summary_closure(
        declaration: CheckpointDeclaration,
        delta: Any,
        *,
        facts: Mapping[str, Any],
        query_summary_digest: str,
    ) -> dict[str, Any]:
        summary = _mapping(delta.context.get("query_summary"))
        matched_total = _count(summary.get("matched_total"))
        result_extent = declaration.consumption_request.result_extent
        page_end = _count(delta.page_offset) + len(delta.relevant_items)
        continuation_pending = bool(
            result_extent == "exhaustive"
            and delta.next_continuation is not None
        )
        enumeration_complete = bool(
            result_extent == "exhaustive"
            and delta.coverage_complete
            and delta.total_items == matched_total
            and page_end == matched_total
            and not continuation_pending
            and isinstance(delta.consumed_prefix_digest, str)
            and delta.consumed_prefix_digest.startswith("sha256:")
            and len(delta.consumed_prefix_digest) == 71
        )
        feature_notables_truncated = any(
            any(
                bool(value)
                for value in _mapping(
                    feature.get("notable_work_packages_truncated")
                ).values()
            )
            for feature in facts.get("feature_summaries", ())
            if isinstance(feature, Mapping)
        )
        truncation = {
            "feature_summaries": facts.get("feature_summaries_truncated")
            is True,
            "workstream_summaries": facts.get(
                "workstream_summaries_truncated"
            )
            is True,
            "feature_notables": feature_notables_truncated,
        }
        complete = bool(
            delta.coverage_complete
            and summary.get("complete_for_query_view_generation") is True
            and summary.get("source_projection_pending") is False
            and delta.reason != "projection_pending"
            and (
                result_extent == "bounded"
                or delta.total_items == matched_total
            )
        )
        answer_ready = bool(
            complete
            and not continuation_pending
            and (result_extent == "bounded" or enumeration_complete)
            and declaration.checkpoint_type != "verify"
            and _read_only_work_request(declaration)
        )
        token = delta.work_view_token
        must_not_claim = [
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
        ]
        if result_extent == "bounded":
            must_not_claim.append(
                "代表项只用于解释聚合结论，不能表述成完整匹配对象列表。"
            )
        if any(truncation.values()):
            must_not_claim.append(
                "摘要中的 Feature、Workstream 或代表工作包存在裁剪；不得把可见代表项表述成全部。"
            )
        return {
            "schema": "work_query_summary_closure.v2",
            "analysis_kind": "query_summary",
            "coverage_complete": complete,
            "answer_ready": answer_ready,
            "project_id": token.project_id,
            "principal_fingerprint": token.principal_fingerprint,
            "scope_lifecycle_epoch": token.scope_lifecycle_epoch,
            "acl_version": token.acl_version,
            "catalog_revision": token.catalog_revision,
            "source_generation": token.source_generation,
            "query_view_generation": token.query_view_generation,
            "focus_digest": token.focus_digest,
            "visible_object_digest": token.visible_object_digest,
            "query_summary_digest": query_summary_digest,
            "result_extent": result_extent,
            "matched_total": matched_total,
            "enumerated_item_count": page_end,
            "enumeration_complete": enumeration_complete,
            "consumed_prefix_digest": delta.consumed_prefix_digest,
            "continuation_pending": continuation_pending,
            "truncation": truncation,
            "must_not_claim": must_not_claim,
        }

    def _query_summary_pack(
        self,
        value: AdapterInput,
        delta: Any,
    ) -> tuple[WorkApplicationItem, EvidenceBinding, dict[str, Any]] | None:
        if (
            value.declaration.checkpoint_type == "verify"
            or delta.query_closure.get("analysis_kind") == "priority_entry"
        ):
            return None
        compiled = self._query_summary_facts(delta)
        if compiled is None:
            return None
        facts, query_summary_digest = compiled
        token = delta.work_view_token
        selector = {
            "schema": "public_work_query_summary_selector.v2",
            "project_id": token.project_id,
            "principal_fingerprint": token.principal_fingerprint,
            "scope_lifecycle_epoch": token.scope_lifecycle_epoch,
            "acl_version": token.acl_version,
            "catalog_revision": token.catalog_revision,
            "source_generation": token.source_generation,
            "query_view_generation": token.query_view_generation,
            "focus_digest": token.focus_digest,
            "visible_object_digest": token.visible_object_digest,
            "query_summary_digest": query_summary_digest,
            "result_extent": value.declaration.consumption_request.result_extent,
        }
        fragment_locator = "public_work:query_summary"
        binding = make_binding(
            declaration=value.declaration,
            route_scope=self.profile.route_scope,
            resource_kind="catalog",
            resource_id=token.project_id,
            covered_context_types=(
                "work_context",
                "work_progress",
                "dependencies",
                "blockers",
                "verification_requirements",
            ),
            source_applicability=binding_source_applicability({}),
            exact_selector=selector,
            fragment_locator=fragment_locator,
            usage_role="must_follow",
            invalidation_keys=self.profile.invalidation,
            existing_binding=self._existing_binding(
                value.aggregate,
                resource_kind="catalog",
                resource_id=token.project_id,
                selector=selector,
                fragment_locator=fragment_locator,
            ),
        )
        project = _mapping(delta.context.get("project"))
        resolved = _mapping(
            _mapping(facts.get("target_resolution")).get("resolved_object")
        )
        title = _text(
            resolved.get("title")
            or project.get("display_name")
            or "Project work view",
            maximum=1000,
        )
        summary = compact_claim(
            " · ".join(
                (
                    f"{facts['matched_total']} matched work objects",
                    f"{facts['feature_count']} features",
                    f"{facts['workstream_count']} workstreams",
                )
            )
        )
        item = WorkApplicationItem(
            item_id=stable_id(
                "work-item", f"query-summary:{query_summary_digest}"
            ),
            item_kind="work_brief",
            title=title,
            summary=summary,
            facts=facts,
            exact_selector=selector,
            allowed_actions=(),
            boundaries=(
                "只覆盖中央服已经接收并对当前 principal 可见的 Route 4 事实",
                "不能把实现完成声明当作正式 Verification",
            ),
        )
        closure = self._query_summary_closure(
            value.declaration,
            delta,
            facts=facts,
            query_summary_digest=query_summary_digest,
        )
        return item, binding, closure

    @staticmethod
    def _queue_values(value: Any) -> tuple[str, ...]:
        raw = value if isinstance(value, (list, tuple)) else (value,)
        result: list[str] = []
        for item in raw:
            if isinstance(item, Mapping):
                text = str(
                    item.get("summary")
                    or item.get("question")
                    or item.get("title")
                    or ""
                ).strip()
            else:
                text = str(item).strip() if item is not None else ""
            if text and text not in result:
                result.append(compact_claim(text))
        return tuple(result[:8])

    @classmethod
    def _derived_queue_items(
        cls,
        *,
        object_id: str,
        selector: Mapping[str, Any],
        item: Mapping[str, Any],
        exact: Mapping[str, Any],
        allowed_actions: tuple[str, ...],
    ) -> tuple[WorkApplicationItem, ...]:
        compact_value = item.get("compact", {})
        compact = dict(compact_value) if isinstance(compact_value, Mapping) else {}
        result: list[WorkApplicationItem] = []
        next_action = str(compact.get("next_action") or "").strip()
        if next_action:
            result.append(
                WorkApplicationItem(
                    item_id=stable_id("workview", f"{object_id}:next:{next_action}"),
                    item_kind="next_best_action",
                    title="Next Best Action",
                    summary=compact_claim(next_action),
                    facts={
                        "schema": "work_action_facts.v1",
                        "action_kind": "next_action",
                        "entries": [next_action],
                    },
                    exact_selector=dict(selector),
                    allowed_actions=allowed_actions,
                    boundaries=(
                        "下一动作来自当前角色可见状态、依赖和阻塞，不从活动量推断",
                    ),
                )
            )
        decision_values = cls._queue_values(
            compact.get("decision_queue")
            or compact.get("open_decisions")
            or exact.get("decision_queue")
        )
        decision_authorized = any(
            token in action.casefold()
            for action in allowed_actions
            for token in ("decide", "approve", "resolve", "update")
        )
        if decision_values and decision_authorized:
            result.append(
                WorkApplicationItem(
                    item_id=stable_id(
                        "workview", f"{object_id}:decisions:{canonical_json(decision_values)}"
                    ),
                    item_kind="decision_queue",
                    title="Decision Queue",
                    summary="；".join(decision_values),
                    facts={
                        "schema": "work_action_facts.v1",
                        "action_kind": "decision_queue",
                        "entries": list(decision_values),
                    },
                    exact_selector=dict(selector),
                    allowed_actions=allowed_actions,
                    boundaries=("仅包含 caller 当前有权决定且会改变业务结果的问题",),
                )
            )
        verification_values = cls._queue_values(
            compact.get("verification_queue")
            or exact.get("verification_queue")
        )
        verification_state = str(
            compact.get("verification_state")
            or exact.get("verification_state")
            or ""
        ).casefold()
        verification_authorized = any(
            token in action.casefold()
            for action in allowed_actions
            for token in ("verify", "attest", "accept", "review")
        )
        if not verification_values and verification_authorized and verification_state not in {
            "",
            "passed",
        }:
            verification_values = (
                compact_claim(f"Verification state: {verification_state}"),
            )
        if verification_values and verification_authorized:
            result.append(
                WorkApplicationItem(
                    item_id=stable_id(
                        "workview",
                        f"{object_id}:verification:{canonical_json(verification_values)}",
                    ),
                    item_kind="verification_queue",
                    title="Verification Queue",
                    summary="；".join(verification_values),
                    facts={
                        "schema": "work_action_facts.v1",
                        "action_kind": "verification_queue",
                        "entries": list(verification_values),
                    },
                    exact_selector=dict(selector),
                    allowed_actions=allowed_actions,
                    boundaries=("仅包含 caller 当前 tester / acceptance 权限允许处理的对象",),
                )
            )
        return tuple(result)

    def consume(self, value: AdapterInput) -> AdapterResult:
        declaration = value.declaration
        semantic_needs = set(_semantic_public_work_needs(declaration))
        existing = self._cursor(value.aggregate)
        outcomes: list[VerificationOutcome] = []
        policy_signals = []
        requested_result_extent = declaration.consumption_request.result_extent
        requested_focus = declaration.consumption_request.work_focus_selectors
        watch_delta_requested = (
            "watch_delta" in declaration.consumption_request.capabilities
        )
        if watch_delta_requested and declaration.checkpoint_type != "replan":
            reason = "public_work_watch_replan_required"
            return AdapterResult(
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": reason,
                    },
                ),
                query_status="partial",
                verification_outcome=VerificationOutcome.not_applicable(),
            )
        if (
            declaration.checkpoint_type != "verify"
            and requested_result_extent == "exhaustive"
            and requested_focus
        ):
            reason = "public_work_scoped_exhaustive_unsupported"
            return AdapterResult(
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": reason,
                    },
                ),
                query_status="partial",
                verification_outcome=(
                    VerificationOutcome("incomplete", (reason,))
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        existing_payload = (
            existing.payload
            if existing is not None
            and isinstance(existing.payload, PublicWorkPulseCursorPayload)
            else None
        )
        requested_focus_ids = self._focus_ids(declaration)
        continuing_traversal = (
            existing_payload.traversal
            if declaration.checkpoint_type != "verify"
            and existing is not None
            and existing.state == "dirty"
            and existing_payload is not None
            and existing_payload.traversal is not None
            and existing_payload.traversal.state == "reading"
            else None
        )
        watch_delta = watch_delta_requested
        cursor_state_recheck = bool(
            declaration.checkpoint_type == "replan"
            and existing is not None
            and existing.state in {"dirty", "paused"}
        )
        recheck_existing = bool(
            continuing_traversal is not None
            or watch_delta
            or cursor_state_recheck
        )
        if recheck_existing:
            if (
                existing_payload is None
                or existing_payload.known_work_view_token is None
                or existing_payload.project_id
                != declaration.workspace_ref.project_id
            ):
                reason = "public_work_watch_baseline_missing"
                return AdapterResult(
                    skipped=(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": reason,
                        },
                    ),
                    query_status="partial",
                    verification_outcome=VerificationOutcome.not_applicable(),
                )
            query_baseline = existing_payload.query_baseline
            baseline_focus = (
                query_baseline.focus_workstream_ids,
                query_baseline.focus_feature_ids,
                query_baseline.focus_work_package_ids,
            )
            if requested_result_extent != query_baseline.result_extent:
                reason = "public_work_watch_extent_mismatch"
                return AdapterResult(
                    skipped=(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": reason,
                        },
                    ),
                    query_status="partial",
                    verification_outcome=VerificationOutcome.not_applicable(),
                )
            if requested_focus:
                reason = "public_work_watch_focus_must_be_empty"
                return AdapterResult(
                    skipped=(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": reason,
                        },
                    ),
                    query_status="partial",
                    verification_outcome=VerificationOutcome.not_applicable(),
                )
            query = query_baseline.query
            analysis_kind = query_baseline.analysis_kind
            result_extent = query_baseline.result_extent
            max_total_items = query_baseline.max_total_items
            page_size = query_baseline.page_size
            (
                focus_workstream_ids,
                focus_feature_ids,
                focus_ids,
            ) = baseline_focus
            continuation = (
                continuing_traversal.continuation
                if continuing_traversal is not None
                else None
            )
            known = existing_payload.known_work_view_token
            baseline_mode = "recheck"
        else:
            result_extent = (
                "bounded"
                if declaration.checkpoint_type == "verify"
                else requested_result_extent
            )
            (
                focus_workstream_ids,
                focus_feature_ids,
                focus_ids,
            ) = requested_focus_ids
            if (
                declaration.checkpoint_type == "verify"
                and not requested_focus
                and existing_payload is not None
            ):
                prior_baseline = existing_payload.query_baseline
                prior_focus = (
                    prior_baseline.focus_workstream_ids,
                    prior_baseline.focus_feature_ids,
                    prior_baseline.focus_work_package_ids,
                )
                if any(prior_focus):
                    (
                        focus_workstream_ids,
                        focus_feature_ids,
                        focus_ids,
                    ) = prior_focus
            query_parts = (
                declaration.task_understanding.goal,
                *declaration.task_understanding.features,
                *(
                    item.object_id
                    for item in declaration.consumption_request.work_focus_selectors
                ),
            )
            analysis_kind = _public_work_analysis_kind(
                declaration,
                semantic_needs=semantic_needs,
                requested_focus=bool(requested_focus),
            )
            canonical_discovery = analysis_kind == "priority_entry"
            if canonical_discovery:
                query_parts = (PUBLIC_WORK_DISCOVERY_QUERY,)
            query = compose_bounded_search_query(
                query_parts,
                separator=" ",
                reason_prefix="assist_public_work_query",
            ).value
            max_total_items = (
                self.profile.max_verification_exact_reads
                if declaration.checkpoint_type == "verify"
                else PUBLIC_WORK_EXHAUSTIVE_MAX_TOTAL_ITEMS
                if result_extent == "exhaustive"
                else min(
                    declaration.limits.max_candidates,
                    self.profile.max_exact_reads,
                )
            )
            page_size = self.profile.max_exact_reads
            query_baseline = PublicWorkQueryBaseline.create(
                query=query,
                analysis_kind=analysis_kind,
                result_extent=result_extent,
                max_total_items=max_total_items,
                page_size=page_size,
                focus_workstream_ids=focus_workstream_ids,
                focus_feature_ids=focus_feature_ids,
                focus_work_package_ids=focus_ids,
            )
            continuation = None
            known = None
            baseline_mode = "establish"
        delta_focus_workstream_ids = focus_workstream_ids
        delta_focus_feature_ids = focus_feature_ids
        delta_focus_ids = focus_ids
        delta = self._progress.query_delta(
            ProgressDeltaRequest(
                workspace_path=declaration.workspace_ref.workspace_path,
                query=query,
                focus_workstream_ids=delta_focus_workstream_ids,
                focus_feature_ids=delta_focus_feature_ids,
                focus_work_package_ids=delta_focus_ids,
                known_work_view_token=known,
                max_total_items=max_total_items,
                result_extent=result_extent,
                page_size=page_size,
                continuation=continuation,
                analysis_kind=analysis_kind,
                baseline_mode=baseline_mode,
            )
        )
        if delta.status == "not_modified" and baseline_mode != "recheck":
            reason = "public_work_establish_not_modified_invalid"
            return AdapterResult(
                cursors=((existing,) if existing is not None else ()),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": reason,
                    },
                ),
                query_status="partial",
                verification_outcome=(
                    VerificationOutcome(
                        "incomplete",
                        (
                            "public_work.completion_gate_exact_revalidation_required",
                        ),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        if delta.status == "not_modified" and not delta.coverage_complete:
            return AdapterResult(
                bindings=self._failure_bindings(value.aggregate, terminal=False),
                cursors=self._failure_cursor(
                    existing,
                    declaration,
                    query_baseline=query_baseline,
                    terminal=False,
                ),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "authoritative_work_coverage_incomplete",
                        "coverage_reasons": list(delta.coverage_reasons),
                    },
                ),
                query_status="partial",
                verification_outcome=(
                    VerificationOutcome(
                        "incomplete",
                        ("public_work.authoritative_coverage_incomplete",),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        if delta.status == "not_modified" and continuing_traversal is not None:
            return AdapterResult(
                cursors=((existing,) if existing is not None else ()),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "public_work_traversal_did_not_advance",
                    },
                ),
                query_status="partial",
                verification_outcome=VerificationOutcome.not_applicable(),
            )
        if delta.status == "not_modified":
            cursors: tuple[ApplicationCursor, ...] = ()
            if existing is not None:
                payload = existing.payload
                if (
                    isinstance(payload, PublicWorkPulseCursorPayload)
                    and delta.work_view_token is not None
                ):
                    payload = replace(
                        payload,
                        known_work_view_token=delta.work_view_token,
                        traversal=None,
                    )
                cursors = (
                    replace(existing, state="active", payload=payload),
                )
            verification_outcome = (
                VerificationOutcome(
                    "incomplete",
                    (
                        "public_work.completion_gate_exact_revalidation_required",
                    ),
                )
                if declaration.checkpoint_type == "verify"
                else VerificationOutcome.not_applicable()
            )
            return AdapterResult(
                cursors=cursors,
                skipped=({"route_scope": self.profile.route_scope, "reason": "no_work_delta"},),
                query_status="not_modified",
                verification_outcome=verification_outcome,
            )
        if delta.status != "changed" or delta.work_view_token is None:
            raw_result = {
                "status": delta.status,
                "reason": delta.reason,
            }
            outcome = authoritative_read_outcome(
                raw_result,
                reason_prefix="public_work",
                evidence_present=False,
            )
            terminal = outcome.status == "blocked" or authority_result_terminal(
                raw_result
            )
            permission_signal = authority_permission_signal(
                raw_result,
                route_scope=self.profile.route_scope,
                subject_ref=declaration.workspace_ref.project_id,
            )
            return AdapterResult(
                bindings=self._failure_bindings(
                    value.aggregate, terminal=terminal
                ),
                cursors=self._failure_cursor(
                    existing,
                    declaration,
                    query_baseline=query_baseline,
                    terminal=terminal,
                ),
                skipped=({"route_scope": self.profile.route_scope, "reason": delta.reason or delta.status},),
                query_status=delta.status,
                verification_outcome=(
                    outcome
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
                policy_signals=(
                    (permission_signal,)
                    if permission_signal is not None
                    else ()
                ),
            )
        if delta.reason == "projection_pending":
            return AdapterResult(
                bindings=self._failure_bindings(
                    value.aggregate, terminal=False
                ),
                cursors=self._failure_cursor(
                    existing,
                    declaration,
                    query_baseline=query_baseline,
                    terminal=False,
                ),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "projection_pending",
                    },
                ),
                query_status="pending",
                verification_outcome=(
                    VerificationOutcome(
                        "unavailable",
                        ("public_work.projection_pending",),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        continuation_did_not_advance = bool(
            continuation is not None
            and delta.work_view_token == known
            and not delta.continuation_reset
            and (
                delta.page_offset < continuation.next_offset
                or (
                    delta.next_continuation is not None
                    and delta.next_continuation.next_offset
                    <= continuation.next_offset
                )
            )
        )
        if continuation_did_not_advance and existing is not None:
            return AdapterResult(
                cursors=(existing,),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "public_work_traversal_did_not_advance",
                        "detail": "continuation_did_not_advance",
                    },
                ),
                query_status="partial",
                verification_outcome=VerificationOutcome.not_applicable(),
            )
        if (
            declaration.checkpoint_type == "verify"
            and delta.coverage_complete
            and delta.next_continuation is not None
        ):
            if delta.total_items > self.profile.max_verification_exact_reads:
                delta = replace(
                    delta,
                    coverage_complete=False,
                    coverage_reasons=("verification_exact_scope_too_large",),
                )
            else:
                first_delta = delta
                combined_items = list(delta.relevant_items)
                final_prefix = delta.consumed_prefix_digest
                next_page: PublicWorkContinuation | None = (
                    delta.next_continuation
                )
                while next_page is not None:
                    page = self._progress.query_delta(
                        ProgressDeltaRequest(
                            workspace_path=(
                                declaration.workspace_ref.workspace_path
                            ),
                            query=query,
                            focus_workstream_ids=delta_focus_workstream_ids,
                            focus_feature_ids=delta_focus_feature_ids,
                            focus_work_package_ids=delta_focus_ids,
                            known_work_view_token=first_delta.work_view_token,
                            max_total_items=max_total_items,
                            result_extent=result_extent,
                            page_size=page_size,
                            continuation=next_page,
                            analysis_kind=analysis_kind,
                            baseline_mode="recheck",
                        )
                    )
                    if (
                        page.status != "changed"
                        or page.work_view_token != first_delta.work_view_token
                        or not page.coverage_complete
                        or page.continuation_reset
                        or page.page_offset != len(combined_items)
                    ):
                        delta = replace(
                            first_delta,
                            coverage_complete=False,
                            coverage_reasons=(
                                "verification_snapshot_changed_during_revalidation",
                            ),
                        )
                        break
                    combined_items.extend(page.relevant_items)
                    final_prefix = page.consumed_prefix_digest
                    next_page = page.next_continuation
                else:
                    delta = replace(
                        first_delta,
                        relevant_items=tuple(combined_items),
                        page_offset=0,
                        consumed_prefix_digest=final_prefix,
                        next_continuation=None,
                        continuation_reset=False,
                    )
        work_item_budget_exceeded = (
            len(delta.relevant_items)
            > (
                self.profile.max_verification_exact_reads
                if declaration.checkpoint_type == "verify"
                else self.profile.max_exact_reads
            )
        )
        if not delta.coverage_complete or work_item_budget_exceeded:
            coverage_reasons = list(delta.coverage_reasons)
            if work_item_budget_exceeded:
                coverage_reasons.append("exact_read_budget_exceeded")
            return AdapterResult(
                bindings=self._failure_bindings(value.aggregate, terminal=False),
                cursors=self._failure_cursor(
                    existing,
                    declaration,
                    query_baseline=query_baseline,
                    terminal=False,
                ),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "authoritative_work_coverage_incomplete",
                        "coverage_reasons": coverage_reasons,
                    },
                ),
                query_status="partial",
                verification_outcome=(
                    VerificationOutcome(
                        "incomplete",
                        ("public_work.authoritative_coverage_incomplete",),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        if _closed_priority_entry_without_unique_root(delta.query_closure):
            return self._closed_priority_entry_result(
                value,
                delta,
                existing,
                query_baseline=query_baseline,
            )
        try:
            query_pack = self._query_summary_pack(
                value,
                delta,
            )
        except _InvalidWorkSource as exc:
            return AdapterResult(
                bindings=self._failure_bindings(value.aggregate, terminal=False),
                cursors=self._failure_cursor(
                    existing,
                    declaration,
                    query_baseline=query_baseline,
                    terminal=False,
                ),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "public_work_query_summary_invalid",
                        "detail": str(exc),
                    },
                ),
                query_status="partial",
                verification_outcome=VerificationOutcome.not_applicable(),
            )
        if not delta.relevant_items and query_pack is None:
            fingerprint = sha256_text(canonical_json([]))
            project_value = delta.context.get("project", {})
            project = dict(project_value) if isinstance(project_value, Mapping) else {}
            retired_bindings = tuple(
                binding.transition("invalid")
                for binding in value.aggregate.context_lease.bindings
                if binding.route_scope == self.profile.route_scope
                and str(binding.exact_selector.get("project_id", ""))
                == delta.work_view_token.project_id
                and binding.state in {"valid", "dirty"}
            )
            cursor = ApplicationCursor(
                cursor_id=(
                    existing.cursor_id
                    if existing is not None
                    else stable_id(
                        "cursor",
                        f"{delta.work_view_token.project_id}:{fingerprint}",
                    )
                ),
                cursor_kind="public_work_pulse",
                state="active",
                payload=PublicWorkPulseCursorPayload(
                    project_id=delta.work_view_token.project_id,
                    role_view=str(project.get("role", "reader")),
                    query_baseline=query_baseline,
                    known_work_view_token=delta.work_view_token,
                    last_delivered_fingerprint=fingerprint,
                    work_item_binding_ids=(),
                ),
            )
            return AdapterResult(
                bindings=retired_bindings,
                cursors=(cursor,),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "empty_work_view",
                    },
                ),
                query_status="changed",
                verification_outcome=(
                    VerificationOutcome(
                        "incomplete",
                        ("public_work.completion_gate_missing",),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        bindings = [query_pack[1]] if query_pack is not None else []
        view_items = [query_pack[0]] if query_pack is not None else []
        delivery_closure = (
            query_pack[2]
            if query_pack is not None
            else dict(delta.query_closure)
        )
        skipped: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        exact_failure = False
        terminal_failure = False
        visible_items: dict[str, Mapping[str, Any]] = {}
        for visible_item in delta.relevant_items:
            visible_id = str(
                visible_item.get("work_package_id")
                or visible_item.get("feature_id")
                or visible_item.get("workstream_id")
                or ""
            ).strip()
            if visible_id:
                visible_items[visible_id] = visible_item
        for item_index, item in enumerate(delta.relevant_items):
            selector_value = item.get("exact_selector", {})
            selector = dict(selector_value) if isinstance(selector_value, Mapping) else {}
            if not selector:
                skipped.append({"route_scope": self.profile.route_scope, "reason": "work_exact_selector_required"})
                exact_failure = True
                if declaration.checkpoint_type == "verify":
                    outcomes.append(
                        VerificationOutcome(
                            "incomplete",
                            ("public_work.exact_selector_missing",),
                        )
                    )
                continue
            exact = self._progress.read_exact(
                workspace_path=declaration.workspace_ref.workspace_path,
                selector=selector,
                operation="summary",
            )
            # A Delta compact cannot fill an empty Exact Read.  The selector
            # revalidation must return its own authority material before any
            # Binding or Completion proof can be committed.
            evidence_present = bool(
                exact.get("content") or exact.get("summary")
            )
            exact_outcome = authoritative_read_outcome(
                exact,
                reason_prefix="public_work",
                evidence_present=evidence_present,
            )
            if (
                str(exact.get("status", "")).casefold()
                not in AUTHORITATIVE_READ_STATUSES
                or exact_outcome.status != "passed"
            ):
                failed_object_id = str(
                    item.get("work_package_id")
                    or item.get("feature_id")
                    or item.get("workstream_id")
                    or ""
                )
                skipped.append({"route_scope": self.profile.route_scope, "reason": str(exact.get("reason") or exact.get("status") or "work_exact_read_failed"), "object_id": failed_object_id})
                permission_signal = authority_permission_signal(
                    exact,
                    route_scope=self.profile.route_scope,
                    subject_ref=failed_object_id,
                )
                if permission_signal is not None:
                    policy_signals.append(permission_signal)
                exact_failure = True
                terminal = exact_outcome.status == "blocked" or authority_result_terminal(exact)
                terminal_failure = terminal_failure or terminal
                if declaration.checkpoint_type == "verify":
                    outcomes.append(exact_outcome)
                if exact_outcome.status == "blocked":
                    conflicts.append(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": exact_outcome.reasons[0],
                            "object_id": str(
                                item.get("work_package_id")
                                or item.get("feature_id")
                                or ""
                            ),
                        }
                    )
                continue
            gate_outcome: VerificationOutcome | None = None
            if declaration.checkpoint_type == "verify":
                gate_outcome = self._completion_gate_outcome(exact)
                outcomes.append(
                    merge_verification_outcomes(
                        (exact_outcome, gate_outcome)
                    )
                )
                if gate_outcome.status == "blocked":
                    conflicts.append(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": gate_outcome.reasons[0],
                            "object_id": str(
                                item.get("work_package_id")
                                or item.get("feature_id")
                                or ""
                            ),
                        }
                    )
            object_kind = str(item.get("object_kind", "work_package"))
            object_id = str(
                item.get("work_package_id")
                or item.get("feature_id")
                or item.get("workstream_id")
                or selector_digest(selector)
            )
            summary_fragment = "public_work:exact_summary"
            gate_fragment = "public_work:completion_gate"
            binding = make_binding(
                declaration=declaration,
                route_scope=self.profile.route_scope,
                resource_kind=object_kind,
                resource_id=object_id,
                covered_context_types=_public_work_binding_context_types(
                    item,
                    exact,
                ),
                source_applicability=binding_source_applicability(item),
                exact_selector=selector,
                fragment_locator=summary_fragment,
                usage_role="must_follow",
                invalidation_keys=self.profile.invalidation,
                existing_binding=self._existing_binding(
                    value.aggregate,
                    resource_kind=object_kind,
                    resource_id=object_id,
                    selector=selector,
                    fragment_locator=summary_fragment,
                ),
            )
            gate_binding = (
                make_binding(
                    declaration=declaration,
                    route_scope=self.profile.route_scope,
                    resource_kind=object_kind,
                    resource_id=object_id,
                    covered_context_types=("completion_gate",),
                    source_applicability=binding_source_applicability(item),
                    exact_selector=selector,
                    fragment_locator=gate_fragment,
                    usage_role="must_follow",
                    invalidation_keys=self.profile.invalidation,
                    existing_binding=self._existing_binding(
                        value.aggregate,
                        resource_kind=object_kind,
                        resource_id=object_id,
                        selector=selector,
                        fragment_locator=gate_fragment,
                    ),
                )
                if gate_outcome is not None
                and gate_outcome.status == "passed"
                else None
            )
            item_kind = (
                "completion_gate"
                if declaration.checkpoint_type == "verify"
                else "work_delta"
                if existing is not None
                else "work_brief"
            )
            context_actions = delta.context.get("allowed_next_actions", [])
            allowed_actions = tuple(
                str(action) for action in context_actions if isinstance(action, str)
            )
            try:
                item_facts = self._item_facts(item, exact, visible_items)
            except _InvalidWorkSource as exc:
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "public_work_delivery_facts_invalid",
                        "detail": str(exc),
                        "object_id": object_id,
                    }
                )
                exact_failure = True
                continue
            view_item = WorkApplicationItem(
                item_id=stable_id("workview", f"{object_id}:{item_kind}:{selector_digest(selector)}"),
                item_kind=item_kind,
                title=str(
                    dict(item.get("compact", {})).get("title")
                    if isinstance(item.get("compact"), Mapping)
                    else object_id
                ) or object_id,
                summary=self._compact_summary(item, item_facts),
                facts=item_facts,
                exact_selector=selector,
                allowed_actions=allowed_actions,
                boundaries=(
                    f"caller role: {dict(delta.context.get('project', {})).get('role', 'reader')}",
                    "开发完成声明不能替代正式 Verification Attestation",
                    "仅可执行 principal_capabilities 允许的业务动作",
                ),
            )
            bindings.append(binding)
            if gate_binding is not None:
                bindings.append(gate_binding)
            view_items.append(view_item)
            # Queue projections repeat the same exact selector and action
            # boundaries as their parent work brief.  In the canonical Route
            # 4 discovery view, only the first (highest-ranked) work package
            # is the actionable entry point; duplicating those projections
            # for every downstream package makes the default 2500-token pack
            # fail atomically.  Keep the downstream briefs authoritative and
            # compact, while retaining the entry package's actionable queues.
            if declaration.checkpoint_type != "verify" and item_index == 0:
                view_items.extend(
                    self._derived_queue_items(
                        object_id=object_id,
                        selector=selector,
                        item=item,
                        exact=exact,
                        allowed_actions=allowed_actions,
                    )
                )
        if exact_failure:
            return AdapterResult(
                bindings=self._failure_bindings(
                    value.aggregate, terminal=terminal_failure
                ),
                cursors=self._failure_cursor(
                    existing,
                    declaration,
                    query_baseline=query_baseline,
                    terminal=terminal_failure,
                ),
                skipped=tuple(skipped),
                conflicts=tuple(conflicts),
                policy_signals=tuple(policy_signals),
                query_status="partial",
                verification_outcome=(
                    merge_verification_outcomes(
                        outcomes,
                        default=VerificationOutcome(
                            "incomplete",
                            ("public_work.exact_evidence_incomplete",),
                        ),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        if declaration.checkpoint_type == "verify":
            # Exact Reads are not atomic with the initial Delta snapshot.  A
            # final conditional read closes that race: only the identical
            # token returning a complete, empty not-modified response proves
            # that every gate above belonged to one unchanged Work View.
            barrier = self._progress.query_delta(
                ProgressDeltaRequest(
                    workspace_path=declaration.workspace_ref.workspace_path,
                    query=query,
                    focus_workstream_ids=delta_focus_workstream_ids,
                    focus_feature_ids=delta_focus_feature_ids,
                    focus_work_package_ids=delta_focus_ids,
                    known_work_view_token=delta.work_view_token,
                    max_total_items=max_total_items,
                    result_extent=result_extent,
                    page_size=page_size,
                    continuation=None,
                    analysis_kind="none",
                    baseline_mode="recheck",
                )
            )
            if not self._verification_barrier_passed(
                delta.work_view_token,
                barrier,
            ):
                barrier_value = {
                    "status": barrier.status,
                    "reason": barrier.reason,
                }
                terminal = authority_result_terminal(barrier_value)
                permission_signal = authority_permission_signal(
                    barrier_value,
                    route_scope=self.profile.route_scope,
                    subject_ref=declaration.workspace_ref.project_id,
                )
                if permission_signal is not None:
                    policy_signals.append(permission_signal)
                barrier_outcome = VerificationOutcome(
                    "incomplete",
                    (
                        "public_work.verification_snapshot_changed_after_exact_read",
                    ),
                )
                return AdapterResult(
                    bindings=self._failure_bindings(
                        value.aggregate,
                        terminal=terminal,
                    ),
                    cursors=self._failure_cursor(
                        existing,
                        declaration,
                        query_baseline=query_baseline,
                        terminal=terminal,
                    ),
                    skipped=(
                        *tuple(skipped),
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": (
                                "verification_snapshot_changed_after_exact_read"
                            ),
                            "barrier_status": barrier.status,
                        },
                    ),
                    conflicts=tuple(conflicts),
                    policy_signals=tuple(policy_signals),
                    query_status="partial",
                    verification_outcome=merge_verification_outcomes(
                        (*outcomes, barrier_outcome),
                        default=barrier_outcome,
                    ),
                )
        if not bindings or not view_items:
            return AdapterResult(
                skipped=tuple(skipped) or ({"route_scope": self.profile.route_scope, "reason": "no_relevant_work_items"},),
                query_status="no_op",
                policy_signals=tuple(policy_signals),
                verification_outcome=(
                    merge_verification_outcomes(
                        outcomes,
                        default=VerificationOutcome(
                            "incomplete",
                            ("public_work.completion_gate_missing",),
                        ),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        fingerprint = sha256_text(
            canonical_json(
                {
                    "items": [item.to_dict() for item in view_items],
                    "query_closure": delivery_closure,
                }
            )
        )
        payload = WorkApplicationViewPayload(
            project_id=delta.work_view_token.project_id,
            work_view_token=delta.work_view_token,
            items=tuple(view_items),
            last_delivered_fingerprint=fingerprint,
            query_closure=delivery_closure,
        )
        answer_ready = bool(delivery_closure.get("answer_ready", False))
        envelope = ConsumptionEnvelope(
            envelope_id=stable_id("envelope", f"public-work:{fingerprint}"),
            profile_id=self.profile.profile_id,
            payload_type=self.profile.payload_type,
            evidence_binding_ids=tuple(item.binding_id for item in bindings),
            capability=(
                "verify_against"
                if declaration.checkpoint_type == "verify"
                else "explain"
                if answer_ready
                else "watch_delta"
            ),
            output_target=declaration.consumption_request.output_target,
            authority_domain=self.profile.authority_domain,
            freshness=("pending" if delta.reason == "projection_pending" else "current"),
            confidence="high",
            applies_to=applies_to(declaration),
            action_delta=(
                "在完成声明前按正式 Completion Gate 和 Verification 状态逐项核对。"
                if declaration.checkpoint_type == "verify"
                else "继续同一权威快照的有界续读；完整枚举闭合前不要交付最终列表。"
                if delta.next_continuation is not None
                else "依据已闭合的工作事实回答当前问题，并将结构化 Facts 整理成人能直接理解的结论。"
                if answer_ready
                else "把当前角色可见的任务边界、依赖和下一动作加入开发计划。"
            ),
            must_not_claim=(
                "不能把普通 Contribution 当作正式 Verification Attestation",
                "不能从活动量推断任务完成或成员表现",
            ),
            conflict_keys=(),
            invalidation_keys=self.profile.invalidation,
            payload=payload,
        )
        project = delta.context.get("project", {})
        project = dict(project) if isinstance(project, Mapping) else {}
        continuing_snapshot = bool(
            existing_payload is not None
            and existing_payload.known_work_view_token == delta.work_view_token
            and delta.page_offset > 0
            and not delta.continuation_reset
        )
        prior_binding_ids = (
            existing_payload.work_item_binding_ids
            if continuing_snapshot and existing_payload is not None
            else ()
        )
        current_binding_ids = tuple(item.binding_id for item in bindings)
        cursor_binding_ids = tuple(
            dict.fromkeys((*prior_binding_ids, *current_binding_ids))
        )
        if result_extent == "exhaustive":
            envelope = replace(
                envelope,
                evidence_binding_ids=cursor_binding_ids,
            )
        retired_bindings = (
            tuple(
                item.transition("invalid")
                for item in value.aggregate.context_lease.bindings
                if item.route_scope == self.profile.route_scope
                and item.binding_id not in current_binding_ids
                and item.state in {"valid", "dirty"}
            )
            if not continuing_snapshot
            else ()
        )
        binding_updates = (*retired_bindings, *bindings)
        traversal: PublicWorkMatchTraversal | None = None
        if (
            declaration.checkpoint_type != "verify"
            and result_extent == "exhaustive"
        ):
            delivered_item_count = delta.page_offset + len(
                delta.relevant_items
            )
            traversal = PublicWorkMatchTraversal(
                state=(
                    "reading"
                    if delta.next_continuation is not None
                    else "complete"
                ),
                query=query,
                result_extent=result_extent,
                max_total_items=max_total_items,
                total_items=delta.total_items,
                delivered_item_count=delivered_item_count,
                delivered_prefix_digest=delta.consumed_prefix_digest,
                continuation=delta.next_continuation,
            )
        no_action_delta = bool(
            existing is not None
            and isinstance(existing.payload, PublicWorkPulseCursorPayload)
            and existing.payload.last_delivered_fingerprint == fingerprint
        )
        cursor = ApplicationCursor(
            cursor_id=(existing.cursor_id if existing is not None else stable_id("cursor", f"{delta.work_view_token.project_id}:{fingerprint}")),
            cursor_kind="public_work_pulse",
            state=(
                "dirty"
                if traversal is not None and traversal.state == "reading"
                else "active"
            ),
            payload=PublicWorkPulseCursorPayload(
                project_id=delta.work_view_token.project_id,
                role_view=str(project.get("role", "reader")),
                query_baseline=query_baseline,
                known_work_view_token=delta.work_view_token,
                last_delivered_fingerprint=fingerprint,
                work_item_binding_ids=cursor_binding_ids,
                traversal=traversal,
            ),
        )
        if no_action_delta:
            return AdapterResult(
                bindings=tuple(binding_updates),
                cursors=(cursor,),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "no_work_action_delta",
                    },
                ),
                conflicts=tuple(conflicts),
                policy_signals=tuple(policy_signals),
                query_status="not_modified",
                verification_outcome=(
                    merge_verification_outcomes(
                        outcomes,
                        default=VerificationOutcome(
                            "incomplete",
                            ("public_work.completion_gate_missing",),
                        ),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        return AdapterResult(
            bindings=tuple(binding_updates),
            envelopes=(envelope,),
            cursors=(cursor,),
            skipped=tuple(skipped),
            conflicts=tuple(conflicts),
            policy_signals=tuple(policy_signals),
            recheck_conditions=(
                {
                    "type": "bound_work_view_may_have_changed",
                    "recheck_scope": "bound_view",
                    "checkpoint_type": "replan",
                    "capabilities": ["watch_delta"],
                    "focus_policy": "reuse_bound_cursor",
                    "work_focus_selectors": [],
                    "result_extent_policy": "reuse_bound_cursor",
                    "result_extent": query_baseline.result_extent,
                    "description": (
                        "复查当前已绑定的完整 Work View；使用最新 Ticket 提交"
                        " replan + watch_delta，并保持 work_focus_selectors=[]。"
                        "Sidecar 会复用本地 Cursor，绝不能复制 Exact Selector、"
                        "Work View Token 或 Query Closure 字段。"
                    ),
                },
                {"type": "task_phase_entered", "phase": "verify"},
            ),
            query_status="changed",
            verification_outcome=(
                merge_verification_outcomes(
                    outcomes,
                    default=VerificationOutcome(
                        "incomplete",
                        ("public_work.completion_gate_missing",),
                    ),
                )
                if declaration.checkpoint_type == "verify"
                else VerificationOutcome.not_applicable()
            ),
        )


__all__ = [
    "PUBLIC_WORK_DISCOVERY_QUERY",
    "PUBLIC_WORK_NEEDS",
    "PUBLIC_WORK_QUERY_INTENTS",
    "PublicWorkAdapter",
]
