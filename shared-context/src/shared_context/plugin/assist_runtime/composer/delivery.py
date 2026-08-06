from __future__ import annotations

"""Agent-facing projection for Source-to-Work composition.

The Composer keeps a complete, evidence-bound proposal in its local session
store.  That proposal is an implementation object, not a user answer: it
contains handles, receipts, selectors and provenance that an Agent must not
repeat to a person.  This module projects the small semantic surface needed to
explain a proposed Catalog change and to collect the minimum decisions needed
for a later refine/apply call.
"""

from typing import Any, Mapping

from ..domain.interaction_guidance import InteractionGuidance
from .contracts import CatalogSnapshot
from .decisions import DecisionItem


CATALOG_DELIVERY_SCHEMA = "assist_catalog_delivery.v1"

_HIDDEN = (
    "internal_identifiers",
    "revision_and_selector",
    "transport_and_schema_fields",
    "diagnostic_details",
)


def _text(value: Any, maximum: int = 1200) -> str:
    return str(value or "").strip()[:maximum]


def _object_id(kind: str, value: Mapping[str, Any]) -> str:
    selector = value.get("submission_target_selector")
    selector_id = (
        selector.get(f"{kind}_id")
        if isinstance(selector, Mapping)
        else ""
    )
    return _text(
        value.get(f"{kind}_id")
        or value.get("id")
        or value.get("client_ref")
        or selector_id,
        192,
    )


def _snapshot_index(snapshot: CatalogSnapshot | None) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    if snapshot is None:
        return index
    for kind, values in (
        ("workstream", snapshot.workstreams),
        ("feature", snapshot.features),
        ("work_package", snapshot.work_packages),
    ):
        for value in values:
            item = dict(value)
            object_id = _object_id(kind, item)
            if object_id:
                index[object_id] = {"kind": kind, **item}
    return index


def _title_for(reference: Any, index: Mapping[str, Mapping[str, Any]]) -> str:
    value = _text(reference, 192)
    if not value:
        return ""
    return _text(index.get(value, {}).get("title") or value, 1000)


def _ref_titles(
    values: Any,
    index: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if isinstance(value, Mapping):
            reference = value.get("title") or value.get("id") or value.get(
                "work_package_id"
            ) or value.get("feature_id")
        else:
            reference = value
        title = _title_for(reference, index)
        if title and title not in seen:
            result.append(title)
            seen.add(title)
    return result[:32]


def _target_snapshot(
    kind: str,
    value: Mapping[str, Any],
    index: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Any]:
    selector = value.get("submission_target_selector")
    if isinstance(selector, Mapping):
        reference = selector.get(f"{kind}_id")
        if reference and reference in index:
            return index[reference]
    reference = value.get(f"{kind}_id") or value.get("id")
    return index.get(_text(reference, 192), {})


def _project_change(
    kind: str,
    operation: str,
    raw: Mapping[str, Any],
    *,
    index: Mapping[str, Mapping[str, Any]],
    client_titles: Mapping[str, str],
) -> dict[str, Any]:
    value = dict(raw)
    target = _target_snapshot(kind, value, index)
    title = _text(value.get("title") or target.get("title"), 1000)
    parent_key = "workstream_ref" if kind == "feature" else "parent_feature_ref"
    parent_ref = value.get(parent_key) or target.get(parent_key)
    parent_title = client_titles.get(_text(parent_ref, 192)) or _title_for(
        parent_ref, index
    )
    dependency_key = (
        "dependency_feature_refs"
        if kind == "feature"
        else "dependency_work_package_refs"
        if kind == "work_package"
        else "dependency_workstream_refs"
    )
    dependencies = _ref_titles(value.get(dependency_key), index)
    if not dependencies:
        dependencies = _ref_titles(
            target.get(
                "dependency_workstream_ids"
                if kind == "workstream"
                else "dependency_feature_ids"
                if kind == "feature"
                else "dependency_work_package_ids"
            ),
            index,
        )
    projected: dict[str, Any] = {
        "change_kind": operation,
        "object_kind": kind,
        "title": title,
        "goal_and_boundary": _text(
            value.get("goal_and_boundary") or target.get("goal_and_boundary")
        ),
    }
    if parent_title:
        projected["parent"] = parent_title
    if dependencies:
        projected["dependencies"] = dependencies
    for source, target_name in (
        ("primary_owner_user_id", "primary_owner"),
        ("required", "required"),
        ("business_lifecycle", "lifecycle"),
        ("current_stage_id", "stage"),
        ("verification_profile_id", "verification_profile"),
        ("verification_kind", "verification_kind"),
        ("planned_start", "planned_start"),
        ("planned_end", "planned_end"),
        ("module_id", "module"),
        ("release", "release"),
    ):
        candidate = value.get(source)
        if candidate is None:
            candidate = target.get(source)
        if candidate not in (None, "", [], {}):
            projected[target_name] = candidate
    if operation == "update":
        changed = [
            key
            for key in value
            if key
            not in {
                "submission_target_selector",
                "workstream_id",
                "feature_id",
                "work_package_id",
                "client_ref",
            }
        ]
        if changed:
            projected["changed_fields"] = sorted(set(changed))[:32]
    return projected


def _project_hints(
    values: Any,
    *,
    index: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(values, (list, tuple)):
        return []
    result: list[dict[str, Any]] = []
    for raw in values[:32]:
        if not isinstance(raw, Mapping):
            continue
        fields = raw.get("fields")
        fields = fields if isinstance(fields, Mapping) else {}
        item: dict[str, Any] = {
            "kind": _text(raw.get("item_kind") or raw.get("object_kind"), 64),
            "title": _text(fields.get("title"), 1000),
            "summary": _text(
                fields.get("goal_and_boundary")
                or fields.get("summary")
                or fields.get("next_action")
            ),
        }
        parent = raw.get("parent_ref") or fields.get("parent_feature_ref")
        parent_title = _title_for(parent, index)
        if parent_title:
            item["parent"] = parent_title
        if any(item.values()):
            result.append(item)
    return result


def _proposal_overview(
    proposal: Mapping[str, Any],
    *,
    snapshot: CatalogSnapshot | None,
) -> dict[str, Any]:
    business = proposal.get("candidate_business_args")
    business = business if isinstance(business, Mapping) else {}
    index = _snapshot_index(snapshot)
    all_creates = (
        ("workstream", "create", business.get("workstream_creates", [])),
        ("feature", "create", business.get("feature_creates", [])),
        ("work_package", "create", business.get("work_package_creates", [])),
    )
    client_titles: dict[str, str] = {}
    for kind, _operation, values in all_creates:
        if not isinstance(values, (list, tuple)):
            continue
        for raw in values:
            if isinstance(raw, Mapping) and raw.get("client_ref"):
                client_titles[_text(raw["client_ref"], 192)] = _text(
                    raw.get("title"), 1000
                )
    changes: dict[str, list[dict[str, Any]]] = {
        "workstreams": [],
        "features": [],
        "work_packages": [],
    }
    for kind, operation, values in all_creates:
        target = changes[kind + "s"]
        if isinstance(values, (list, tuple)):
            target.extend(
                _project_change(
                    kind,
                    operation,
                    value,
                    index=index,
                    client_titles=client_titles,
                )
                for value in values
                if isinstance(value, Mapping)
            )
    for kind, plural in (
        ("workstream", "workstreams"),
        ("feature", "features"),
        ("work_package", "work_packages"),
    ):
        values = business.get(f"{plural[:-1]}_updates", [])
        if isinstance(values, (list, tuple)):
            changes[plural].extend(
                _project_change(
                    kind,
                    "update",
                    value,
                    index=index,
                    client_titles=client_titles,
                )
                for value in values
                if isinstance(value, Mapping)
            )
    proposal_items = {
        "workstreams": changes["workstreams"],
        "features": changes["features"],
        "work_packages": changes["work_packages"],
        "execution_plan": _project_hints(
            proposal.get("execution_plan_items", []), index=index
        ),
        "contribution_hints": _project_hints(
            proposal.get("contribution_hints", []), index=index
        ),
        "verification_hints": _project_hints(
            proposal.get("verification_hints", []), index=index
        ),
    }
    proposal_items["change_count"] = sum(
        len(proposal_items[name]) for name in ("workstreams", "features", "work_packages")
    )
    proposal_items["proposal_decisions"] = {
        "accept_count": len(
            business.get("proposal_acceptances", [])
            if isinstance(business.get("proposal_acceptances", []), list)
            else []
        ),
        "reject_count": len(
            business.get("proposal_rejections", [])
            if isinstance(business.get("proposal_rejections", []), list)
            else []
        ),
    }
    duplicates = proposal.get("duplicates", [])
    ignored = proposal.get("ignored", [])
    proposal_items["already_aligned_count"] = len(duplicates) if isinstance(duplicates, (list, tuple)) else 0
    proposal_items["not_applied_count"] = len(ignored) if isinstance(ignored, (list, tuple)) else 0
    return proposal_items


def _project_decision(item: DecisionItem) -> dict[str, Any]:
    kinds = ["select_options"] if item.options else ["provide_value"]
    if item.default_value:
        kinds.append("accept_default")
    if not item.blocking:
        kinds.append("defer")
    question = item.question
    # Handle IDs are operational selectors, not useful user-facing language.
    if item.code == "source_resolution_failed":
        question = "有一个或多个已授权来源无法复核；请选择重试或移除。"
    return {
        "decision_ref": item.decision_id,
        "question": question,
        "blocking": item.blocking,
        "answer_kinds": kinds,
        "options": [
            {"option_ref": option.option_id, "label": option.label}
            for option in item.options
        ],
    }


def _guidance(
    status: str,
    queue: tuple[DecisionItem, ...],
    *,
    source_failure_count: int,
) -> InteractionGuidance:
    if status in {"decision_required", "ready_for_confirmation"}:
        intent = "ask"
        if status == "ready_for_confirmation":
            must = (
                "整体方案已经通过本地编译和 dry-run，但尚未修改公共工作目录；需要用户确认后才能一次提交。",
            )
            direction = "先用整体方案说明新增、更新、责任和依赖，再请求一次明确确认。"
        else:
            must = (
                "当前方案仍有需要用户决定的事实；默认建议不能代替用户确认。",
            )
            direction = "先说明整体方案和默认建议，只询问仍会改变责任、边界或提交结果的最小问题。"
    elif status in {
        "invalid",
        "invalid_request",
        "unavailable",
        "conflict",
        "request_rejected",
        "stale",
        "error",
    }:
        intent = "warn"
        must = (
            "本次方案没有形成可提交的公共目录变更；不要把部分候选当作已建立任务。",
        )
        direction = "用人话说明方案未闭合的实际原因，并保留可以安全继续的部分。"
    else:
        intent = "answer"
        must = ()
        direction = "直接说明当前没有需要提交的公共目录变更。"
    if source_failure_count and intent != "warn":
        must = (*must, "有来源未能按授权范围复核；未复核来源不能作为确定事实。")
    return InteractionGuidance(
        delivery_intent=intent,
        confidence="high" if status in {"ready_for_confirmation", "no_catalog_changes"} else "medium",
        impact="high" if intent in {"ask", "warn"} else "low",
        decision_required=intent == "ask",
        must_convey=must,
        hide_by_default=_HIDDEN,
        recommended_direction=direction,
        detail_refs=tuple(item.decision_id for item in queue),
        agent_instruction=(
            "先完成用户当前的目录规划目标。使用 catalog_delivery.proposal_overview"
            " 说明整体变化、默认建议和仍需决定的问题；不要原样转发 source_receipts、"
            "proposal_digest、operation_provenance、内部 selector、revision、handle 或"
            "application_business_args。后续 refine 只复制 decision_ref/option_ref，"
            "确认提交时才把 application_business_args 原样交给现有原子 Catalog 命令；"
            "不要代替用户确认，也不要展示固定 UI。"
        ),
    )


def project_composition_result(
    *,
    status: str,
    session_id: str,
    revision: int,
    proposal: Mapping[str, Any] | None,
    decisions: tuple[DecisionItem, ...] | list[DecisionItem],
    validation_summary: Mapping[str, Any] | None,
    application_business_args: Mapping[str, Any] | None,
    source_count: int = 0,
    resolved_source_count: int = 0,
    source_failure_count: int = 0,
    snapshot: CatalogSnapshot | None = None,
    reason: str = "",
    retryable: bool | None = None,
) -> dict[str, Any]:
    proposal_value = proposal if isinstance(proposal, Mapping) else {}
    queue = tuple(decisions)
    validation = validation_summary if isinstance(validation_summary, Mapping) else {}
    change_count = int(validation.get("business_change_count", 0) or 0)
    if not change_count:
        change_count = int(validation.get("compiled_change_count", 0) or 0)
    delivery = {
        "schema": CATALOG_DELIVERY_SCHEMA,
        "proposal_overview": _proposal_overview(proposal_value, snapshot=snapshot),
        "default_recommendations": [
            {
                "decision_ref": item.decision_id,
                "recommendation": item.default_value,
            }
            for item in queue
            if item.default_value
        ],
        "decision_queue": [_project_decision(item) for item in queue],
        "validation": {
            "status": _text(validation.get("status"), 64) or "not_run",
            "change_count": change_count,
            "ready_for_confirmation": status == "ready_for_confirmation",
        },
        "source_coverage": {
            "provided": max(0, source_count),
            "resolved": max(0, resolved_source_count),
            "unresolved": max(
                0,
                max(0, source_count) - max(0, resolved_source_count),
            ),
            "failure_events": max(0, source_failure_count),
        },
        "boundaries": [
            "方案只在本机生成，当前不会修改公共工作目录。",
            "只有用户明确确认整体方案后，才可执行一次原子提交。",
            "建议、执行计划和验证提示不是正式 Catalog 事实或 Verification Attestation。",
        ],
    }
    guidance = _guidance(
        status,
        queue,
        source_failure_count=source_failure_count,
    )
    result: dict[str, Any] = {
        "schema": "assist_work_catalog_composition_result.v2",
        "status": status,
        "composition_session_id": session_id,
        "composition_revision": revision,
        "catalog_delivery": delivery,
        "interaction_guidance": guidance.to_dict(),
        # This is intentionally copy-through only.  The Agent must not render
        # or edit it; the existing atomic Catalog command consumes it after a
        # separate explicit user confirmation.
        "application_business_args": (
            None
            if application_business_args is None
            else dict(application_business_args)
        ),
        "boundaries": list(delivery["boundaries"]),
    }
    if reason:
        result["reason"] = reason
    if retryable is not None:
        result["retryable"] = retryable
    return result


__all__ = [
    "CATALOG_DELIVERY_SCHEMA",
    "project_composition_result",
]
