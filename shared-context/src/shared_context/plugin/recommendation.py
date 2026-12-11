from __future__ import annotations

from collections.abc import Mapping
from pathlib import PurePosixPath
import re
from typing import Any

from ..contracts.models import Identity, ResourceManifest, WorkspaceRecord
from ..contracts.policy import can_discover
from ..contracts.query import SEARCH_QUERY_MAX_TERMS, validate_search_query
from ..contracts.risk import central_risk_flags, requires_confirmation_for_risks, risk_score_penalty, string_list
from ..contracts.selectors import exact_resource_selector
from .artifact_registry import LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY

QUERY_INTENT_ALIASES: dict[str, dict[str, set[str]]] = {
    "workflow": {
        "phrases": {"workflow", "workflows", "工作流", "流程", "步骤", "sop", "清单", "checklist"},
        "terms": {"workflow", "工作流", "流程", "sop", "checklist", "清单"},
        "types": {"workflow", "project_workflow"},
    },
    "skill": {
        "phrases": {"skill", "skills", "技能", "能力", "方法论", "方法", "工具"},
        "terms": {"skill", "技能", "能力", "方法论", "方法", "工具"},
        "types": {"codex_skill", "cursor_skill", "project_skill"},
    },
    "rule": {
        "phrases": {"rule", "rules", "规则", "规范", "约束", "要求"},
        "terms": {"rule", "rules", "规则", "规范", "约束", "要求"},
        "types": {"project_rule", "cursor_rule"},
    },
    "demo": {
        "phrases": {"demo", "演示", "样例", "示例", "原型"},
        "terms": {"demo", "演示", "样例", "示例", "原型", "prototype"},
        "types": set(),
    },
    "plan": {
        "phrases": {"plan", "方案", "计划", "规划", "设计"},
        "terms": {"plan", "方案", "计划", "规划", "设计"},
        "types": {"design_artifact", "design_evolution"},
    },
}

QUERY_STOP_TERMS = {
    "当前",
    "有没有",
    "是否",
    "可以",
    "帮我",
    "一下",
    "一个",
    "某个",
    "这个",
    "那个",
    "需要",
    "有没有做",
    "project_rules",
    "project",
    "shared",
    "current",
    "related",
    "available",
    "find",
    "whether",
    "the",
    "and",
    "or",
    "for",
    "with",
    "只读",
    "查询",
    "相关",
    "有关",
    "概述",
    "范围",
    "适用",
}


def candidate_relevance_score(candidate: Mapping[str, Any], query: str) -> float:
    """Rank positive source meaning ahead of format words and index mirrors."""

    generic_terms = QUERY_STOP_TERMS | {
        term
        for alias in QUERY_INTENT_ALIASES.values()
        for term in alias["terms"]
    }
    terms = [
        term
        for term in validate_search_query(query).terms
        if term not in generic_terms and len(term) >= 2
    ]
    if not terms:
        return 0.0
    raw_source = candidate.get("source", {})
    source = raw_source if isinstance(raw_source, Mapping) else {}
    raw_metadata = source.get("metadata", {})
    metadata = raw_metadata if isinstance(raw_metadata, Mapping) else {}
    raw_index = candidate.get("content_index", {})
    index = raw_index if isinstance(raw_index, Mapping) else {}

    def text(value: Any) -> str:
        if isinstance(value, (list, tuple)):
            return " ".join(str(item) for item in value).casefold()
        return str(value or "").casefold()

    def matches(term: str, value: str) -> bool:
        if term.isascii():
            return re.search(
                rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", value
            ) is not None
        return term in value

    fields = (
        (4.0, text(candidate.get("title"))),
        (3.0, text(candidate.get("canonical_name") or metadata.get("canonical_name"))),
        (3.0, text(candidate.get("object_aliases") or metadata.get("object_aliases"))),
        (2.0, text(candidate.get("tags") or index.get("tags"))),
        (1.0, text(candidate.get("summary") or index.get("summary") or candidate.get("description"))),
        (1.0, text(candidate.get("intents") or index.get("intents"))),
    )
    score = sum(
        weight * min(len(term), 8) / 2.0
        for weight, value in fields
        for term in terms
        if matches(term, value)
    )
    path = PurePosixPath(
        str(
            candidate.get("relative_path_display")
            or source.get("path_display")
            or candidate.get("source_display")
            or ""
        ).replace("\\", "/").casefold()
    )
    if path.name == "skill.md":
        if path.parent.name in terms:
            score += 100.0
        elif score > 0:
            score += 8.0
    return score


class RecommendationEngine:
    def recommend(
        self,
        resources: list[ResourceManifest],
        identity: Identity,
        workspace: WorkspaceRecord | None,
        query: str = "",
        scope: str = "all",
        limit: int = 10,
    ) -> list[dict]:
        visible = [
            item
            for item in resources
            if can_discover(identity, item, workspace)
        ]
        if scope == "team":
            visible = [
                item
                for item in visible
                if item.status == "shared"
                and item.space != "personal"
                and item.visibility not in {"private", "personal"}
            ]
        elif scope in {"workspace", "project"}:
            if workspace is None:
                visible = []
            else:
                visible = [
                    item
                    for item in visible
                    if item.workspace_id == workspace.workspace_id
                    and (
                        item.space in {"workspace", "project"}
                        or item.visibility in {"workspace", "project"}
                    )
                ]
        elif scope not in {"all", "local"}:
            visible = [item for item in visible if item.space == scope or item.visibility == scope]
        query_features = analyze_query(query)
        if query.strip():
            visible = [
                item
                for item in visible
                if resource_matches_query(item, query_features)
            ]
        scored = [
            (score_resource(item, query, workspace, query_features), item)
            for item in visible
        ]
        scored.sort(key=lambda pair: (pair[0], pair[1].updated_at), reverse=True)
        return [candidate_payload(item, score, query) for score, item in scored[: max(0, limit)]]


def score_resource(
    resource: ResourceManifest,
    query: str,
    workspace: WorkspaceRecord | None,
    query_features: dict[str, set[str]] | None = None,
) -> float:
    score = float(resource.quality.confidence)
    query_features = query_features or analyze_query(query)
    haystack = resource_search_text(resource)
    terms = query_features["terms"]
    if terms:
        hits = sum(1 for term in terms if term in haystack)
        score += min(0.45, hits * 0.08)
    if resource.resource_type in query_features["resource_types"]:
        score += 0.25
    if {item.lower() for item in resource.content_index.tags}.intersection(query_features["terms"]):
        score += 0.12
    if {item.lower() for item in resource.content_index.intents}.intersection(query_features["terms"]):
        score += 0.12
    if workspace and resource.workspace_id == workspace.workspace_id:
        score += 0.2
    if resource.resource_type in {"project_rule", "cursor_rule", "codex_skill", "workflow"}:
        score += 0.05
    normalized_query = query.casefold()
    current_solution_query = "方案" in normalized_query and any(
        marker in normalized_query for marker in ["当前", "现在", "实际", "是什么", "怎么样"]
    )
    rationale_query = any(marker in normalized_query for marker in ["为什么", "为何", "原因", "取舍", "改动", "修改"])
    if current_solution_query:
        if resource.resource_type == "design_artifact":
            score += 0.6
        elif resource.resource_type == "design_evolution":
            score += 0.15
    if rationale_query:
        if resource.resource_type == "design_evolution":
            score += 0.5
        elif resource.resource_type == "design_artifact":
            score += 0.08
    lifecycle = str(resource.source.metadata.get("lifecycle_state", ""))
    if lifecycle == "current":
        score += 0.12
    elif lifecycle == "superseded":
        score -= 0.8
    if resource.status in {"deprecated", "revoked"}:
        score -= 0.5
    score -= risk_score_penalty(central_risk_flags(resource))
    return round(max(0.0, score), 4)


def resource_search_text(resource: ResourceManifest) -> str:
    haystack_parts = [
        resource.title,
        resource.description,
        resource.content_index.summary,
        " ".join(resource.content_index.tags),
        " ".join(resource.content_index.intents),
        " ".join(resource.content_index.examples),
        resource.resource_type,
        str(resource.source.metadata.get("canonical_name", "")),
        " ".join(string_list(resource.source.metadata.get("object_aliases"))),
        " ".join(string_list(resource.source.metadata.get("module_terms"))),
    ]
    return " ".join(haystack_parts).casefold()


def resource_matches_query(
    resource: ResourceManifest,
    query_features: dict[str, set[str]],
) -> bool:
    if resource.resource_type in query_features["resource_types"]:
        return True
    haystack = resource_search_text(resource)
    return any(term in haystack for term in query_features["terms"])


def analyze_query(query: str) -> dict[str, set[str]]:
    contract = validate_search_query(query)
    normalized = contract.normalized.casefold()
    intent_terms: list[str] = []
    synonyms: list[str] = []
    resource_types: set[str] = set()
    for intent, alias in QUERY_INTENT_ALIASES.items():
        if any(phrase in normalized for phrase in alias["phrases"]):
            intent_terms.append(intent)
            synonyms.extend(sorted(alias["terms"]))
            resource_types.update(alias["types"])
    ordered_terms = [*intent_terms, *contract.terms, *synonyms]
    terms = set(
        list(
            dict.fromkeys(
                item
                for item in ordered_terms
                if item not in {value.casefold() for value in QUERY_STOP_TERMS}
            )
        )[:SEARCH_QUERY_MAX_TERMS]
    )
    return {"terms": terms, "resource_types": resource_types}


def candidate_payload(resource: ResourceManifest, score: float, query: str) -> dict:
    access_status = "readable_now"
    if resource.status == "revoked" or resource.access.publish_state == "revoked":
        access_status = "revoked"
    elif (
        resource.content_strategy.mode == "reference_only"
        and resource.source.metadata.get("identity_kind")
        not in {"local_generated_asset", "canonical_generated_asset"}
    ):
        access_status = "summary_only"
    elif resource.content_strategy.mode == "owner_read_through":
        access_status = "readable_now"
    risk_flags = central_risk_flags(resource)
    requires_confirmation = requires_confirmation_for_risks(risk_flags)
    artifact_view_authority = str(
        resource.source.metadata.get("artifact_view_authority", "")
    )
    local_workspace_view = (
        artifact_view_authority
        == LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY
    )
    artifact_view_ref = str(
        resource.source.metadata.get(
            "local_workspace_view_ref"
            if local_workspace_view
            else "governed_view_scope_ref",
            "",
        )
    )
    payload = {
        "resource_id": resource.resource_id,
        "local_artifact_id": str(
            resource.source.metadata.get("local_artifact_id", "")
        ),
        "artifact_view_id": str(
            resource.source.metadata.get("artifact_view_id", "")
        ),
        "artifact_route_scope": str(
            resource.source.metadata.get("route_scope", "")
        ),
        "artifact_view_authority": artifact_view_authority,
        "artifact_scope_ref": (
            "" if local_workspace_view else artifact_view_ref
        ),
        "local_workspace_view_ref": (
            artifact_view_ref if local_workspace_view else ""
        ),
        "title": resource.title,
        "resource_type": resource.resource_type,
        "owner_user_id": resource.owner_user_id,
        "space": resource.space,
        "visibility": resource.visibility,
        "access_status": access_status,
        "summary": resource.content_index.summary,
        "tags": resource.content_index.tags,
        "intents": resource.content_index.intents,
        "module_terms": string_list(resource.source.metadata.get("module_terms")),
        "design_domain": str(resource.source.metadata.get("design_domain", "")),
        "object_kind": str(resource.source.metadata.get("object_kind", "")),
        "design_object_key": str(resource.source.metadata.get("design_object_key", "")),
        "canonical_name": str(resource.source.metadata.get("canonical_name", "")),
        "object_aliases": string_list(resource.source.metadata.get("object_aliases")),
        "document_role": str(resource.source.metadata.get("document_role", "")),
        "lifecycle_state": str(resource.source.metadata.get("lifecycle_state", "")),
        "relative_path_display": resource.source.relative_path,
        "confidence": score,
        "recommend_reason": recommend_reason(resource, query),
        "central_view_route": str(resource.source.metadata.get("central_view_route", "")),
        "risk_flags": risk_flags,
        "applicability": string_list(resource.source.metadata.get("central_applicability")),
        "anti_applicability": string_list(resource.source.metadata.get("central_anti_applicability")),
        "source_display": resource.source.path_display or resource.source.source_type,
        "requires_user_confirmation": requires_confirmation,
        "allowed_next_actions": ["inspect_context_resource", "check_context_access", "get_context_pack"],
    }
    if resource.source.metadata.get("identity_kind") == "local_generated_asset":
        payload["exact_selector"] = exact_resource_selector(resource)
    return payload


def recommend_reason(resource: ResourceManifest, query: str) -> str:
    central_reason = str(resource.source.metadata.get("central_recommend_reason", "")).strip()
    if central_reason:
        return central_reason
    if query.strip():
        return "资源标题、摘要、标签或意图与当前请求相关。"
    if resource.resource_type in {"project_rule", "cursor_rule"}:
        return "当前工作区规则类资源，适合先加载以避免 Agent 偏离项目约束。"
    if resource.resource_type in {"workflow", "codex_skill", "cursor_skill"}:
        return "能力或流程类资源，可复用到当前任务执行。"
    return "当前权限范围内可见的上下文资源。"
