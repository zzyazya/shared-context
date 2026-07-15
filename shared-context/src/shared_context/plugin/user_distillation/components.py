from __future__ import annotations

import json
import re
from typing import Any, Mapping

from ...contracts.utils import sha256_text
from .models import KnowledgeCardDraft


def canonical_component_contract_hash(value: Mapping[str, Any]) -> str:
    return sha256_text(
        json.dumps(
            dict(value),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def bind_canonical_component(
    values: list[dict[str, Any]],
    *,
    component_ref_id: str,
    expected_contract_hash: str,
    canonical_artifact_resource_id: str,
    canonical_artifact_view_id: str,
    canonical_artifact_view_revision: int,
    route_scope: str,
    governed_scope_ref: str,
    expected_canonical_artifact_record_revision: int,
    expected_full_content_digest: str,
    content_strategy: str,
) -> list[dict[str, Any]]:
    if not component_ref_id:
        raise ValueError("component_ref_id_required")
    if content_strategy != "owner_read_through":
        raise ValueError("canonical_component_content_strategy_invalid")
    if (
        not canonical_artifact_resource_id
        or not canonical_artifact_view_id
        or canonical_artifact_view_revision < 1
        or not route_scope
        or not governed_scope_ref
        or expected_canonical_artifact_record_revision < 1
        or not expected_full_content_digest.startswith("sha256:")
    ):
        raise ValueError("canonical_component_target_incomplete")
    result: list[dict[str, Any]] = []
    matched = 0
    for raw in values:
        item = dict(raw)
        if str(item.get("component_ref_id", "")) == component_ref_id:
            matched += 1
            if canonical_component_contract_hash(item) != expected_contract_hash:
                raise ValueError("component_contract_stale")
            item["component_target"] = {
                "kind": "canonical_artifact_view",
                "canonical_artifact_resource_id": canonical_artifact_resource_id,
                "canonical_artifact_view_id": canonical_artifact_view_id,
                "route_scope": route_scope,
                "governed_scope_ref": governed_scope_ref,
                "canonical_view_revision": int(
                    canonical_artifact_view_revision
                ),
            }
            item["expected_canonical_artifact_record_revision"] = int(
                expected_canonical_artifact_record_revision
            )
            item["expected_full_content_digest"] = expected_full_content_digest
            item["content_strategy"] = content_strategy
            item["binding_generation"] = int(
                item.get("binding_generation", 0) or 0
            ) + 1
        result.append(item)
    if matched != 1:
        raise ValueError("component_slot_not_found_or_ambiguous")
    return result


def apply_canonical_binding_to_local_components(
    values: list[dict[str, Any]],
    bound_components: list[dict[str, Any]],
    *,
    component_ref_id: str,
) -> list[dict[str, Any]]:
    """Mirror one canonical binding into the local-only component shape."""

    bound = next(
        (
            dict(item)
            for item in bound_components
            if str(item.get("component_ref_id", "")) == component_ref_id
        ),
        None,
    )
    if bound is None:
        raise ValueError("bound_component_slot_missing")
    target = dict(bound.get("component_target", {}))
    if target.get("kind") != "canonical_artifact_view":
        raise ValueError("bound_component_target_invalid")
    result: list[dict[str, Any]] = []
    matched = 0
    for raw in values:
        item = dict(raw)
        if str(item.get("component_ref_id", "")) == component_ref_id:
            matched += 1
            existing_artifact_ref = (
                dict(item.get("artifact_ref", {}))
                if isinstance(item.get("artifact_ref"), Mapping)
                else {}
            )
            item["artifact_ref"] = {
                "identity_kind": "canonical_artifact",
                "canonical_resource_id": str(
                    target["canonical_artifact_resource_id"]
                ),
                "canonical_view_id": str(
                    target["canonical_artifact_view_id"]
                ),
                "canonical_view_revision": int(
                    target["canonical_view_revision"]
                ),
                "route_scope": str(target["route_scope"]),
                "governed_scope_ref": str(
                    target["governed_scope_ref"]
                ),
                "local_artifact_id": str(
                    existing_artifact_ref.get("local_artifact_id", "")
                ),
            }
            item["expected_canonical_artifact_record_revision"] = int(
                bound["expected_canonical_artifact_record_revision"]
            )
            item["expected_full_content_digest"] = str(
                bound["expected_full_content_digest"]
            )
            item["content_strategy"] = str(bound["content_strategy"])
            item["binding_generation"] = int(
                bound.get("binding_generation", 1) or 1
            )
            item["resolution_state"] = "resolved"
        result.append(item)
    if matched != 1:
        raise ValueError("component_slot_not_found_or_ambiguous")
    return result


def render_method_component_section(values: list[dict[str, Any]]) -> str:
    lines = ["## 方法组件", ""]
    if not values:
        return "\n".join([*lines, "- 无已解析组件；方法仍可独立阅读。"])
    for item in values:
        target = item.get("component_target", {})
        target_kind = str(target.get("kind", "")) if isinstance(target, Mapping) else ""
        if target_kind == "canonical_artifact_view":
            target_display = (
                "已绑定（绑定状态版本 "
                + str(int(item.get("binding_generation", 1) or 1))
                + "）；内容仍需独立授权"
            )
        elif target_kind == "endpoint_scoped_binding_ref":
            target_display = "owner endpoint binding（不公开 locator）"
        else:
            target_display = "未绑定，仅保留接口契约"
        lines.append(
            "- `{} `：{} / {} / {}；目标：{}；用途：{}；替代约定：{}。".format(
                str(item.get("component_ref_id", "")).strip(),
                str(item.get("component_role", "")) or "未命名角色",
                str(item.get("component_kind", "")) or "other",
                str(item.get("requiredness", "")) or "optional",
                target_display,
                str(item.get("purpose", "")) or "待补充",
                str(item.get("substitution_contract", ""))
                or "不可假定存在等价替代物",
            ).replace("` ", "`")
        )
    return "\n".join(lines)


def replace_method_component_section(
    content: str,
    values: list[dict[str, Any]],
) -> str:
    section = render_method_component_section(values)
    pattern = re.compile(r"(?ms)^## 方法组件\s*$.*?(?=^##\s|\Z)")
    if pattern.search(content):
        updated = pattern.sub(section + "\n\n", content, count=1)
    else:
        updated = content.rstrip() + "\n\n" + section + "\n"
    return updated.rstrip() + "\n"


def knowledge_card_from_local_asset(
    asset: Any,
    content: str,
    method_components: list[dict[str, Any]],
    created_at: str,
) -> KnowledgeCardDraft:
    """Rehydrate the exact local User card shape for deterministic revisions."""

    manifest = dict(asset.manifest)
    return KnowledgeCardDraft(
        local_resource_id=asset.local_resource_id,
        owner_user_id=asset.owner_user_id,
        resource_type=asset.resource_type,
        title=str(manifest.get("title", "")),
        summary=str(manifest.get("summary", "")),
        work_domain=str(manifest.get("work_domain", "")),
        candidate_anchor=str(manifest.get("candidate_anchor", "")),
        candidate_identity=str(manifest.get("candidate_identity", "")),
        content_body=content,
        scope_applications=list(manifest.get("scope_applications", [])),
        evidence_refs=[
            str(item) for item in manifest.get("evidence_refs", [])
        ],
        source_workspace_ids=[
            str(item)
            for item in manifest.get("source_workspace_ids", [])
        ],
        domain_tags=[
            str(item) for item in manifest.get("domain_tags", [])
        ],
        problem_types=[
            str(item) for item in manifest.get("problem_types", [])
        ],
        question_types=[
            str(item) for item in manifest.get("question_types", [])
        ],
        future_use_questions=[
            str(item)
            for item in manifest.get("future_use_questions", [])
        ],
        relation_refs=[
            dict(item)
            for item in manifest.get("relation_refs", [])
            if isinstance(item, Mapping)
        ],
        method_components=method_components,
        claim_basis=str(
            manifest.get("claim_basis", "observed_pattern")
        ),
        confirmation_state="inferred",
        maintenance_state=str(
            manifest.get("maintenance_state", "clean")
        ),
        lifecycle_status=str(
            manifest.get("lifecycle_status", "active")
        ),
        extraction_confidence=float(
            manifest.get("extraction_confidence", 0.0) or 0.0
        ),
        created_at=created_at,
    )


__all__ = [
    "bind_canonical_component",
    "apply_canonical_binding_to_local_components",
    "canonical_component_contract_hash",
    "render_method_component_section",
    "replace_method_component_section",
    "knowledge_card_from_local_asset",
]
