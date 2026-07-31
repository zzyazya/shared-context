from __future__ import annotations

import json
from typing import Any, Callable, Mapping, Sequence

from shared_context.contracts.structured_outputs import (
    array_schema,
    strict_object,
    string_array_schema,
    string_schema,
)

from ..composer.contracts import (
    FACT_KINDS,
    PROMOTION_SIGNALS,
    WORK_FACT_SCHEMA,
    ComposerContractError,
    ResolvedSourceEvidence,
    canonical_json,
)
from ..composer.evidence_graph import StructuredEvidenceFactExtractor


WorkFactAnalysisCallback = Callable[[Mapping[str, Any]], Mapping[str, Any]]

_WORK_FACT_EXTRACTION_TASK = "extract_assist_catalog_work_facts"
_MAX_ANALYSIS_INPUT_BYTES = 40_000
_MAX_FACTS_PER_SOURCE = 100

_WORK_FACT_SYSTEM = (
    "你是 Source-to-Work Composer 的本机事实抽取器。输入已经由工程层完成权限、项目、版本、摘要和范围校验。"
    "你只能把来源中明确存在的工作事实转成闭合候选，不能决定权限、权威级别、Catalog 写入或用户确认。"
    "不要补全负责人、参与者、日期、依赖、验收条件或对象 ID；来源没有明确表达时省略该字段，必要时输出 uncertainty。"
    "普通代码步骤、TODO 和实现细节只能是 execution_plan；不能仅凭代码变化创建 Feature 或 Work Package。"
    "Work Package candidate 必须明确具有独立交付边界；promotion_signals 只能来自来源中可核对的表达。"
    "不要输出原文、绝对路径、locator、聊天记录、提示词或思维链。fields_json 必须是单个 JSON object。"
)

_WORK_FACT_RULES = {
    "closed_world": "只输出 schema 允许的字段；没有事实时 facts 为空。",
    "source_bound": "每个事实必须引用至少一个逐字来自 allowed_range_refs 的 evidence_range_ref。",
    "authority": "不要输出 authority、actor、permission 或 Catalog manage capability；工程层会绑定来源回执。",
    "catalog_boundary": "workstream/feature/work_package/catalog_update 只来自明确项目工作表达；assistant summary、Handbook、代码变化不得自行升级。",
    "personnel": "人员责任只能逐字来自来源中的明确分配或本人陈述，禁止根据角色、能力或历史推断。",
    "uncertainty": "边界、责任、依赖或验收事实不明确时输出 uncertainty，不猜默认值。",
}


class AuthorizedEvidenceWorkFactExtractor:
    """Extract closed WorkFact candidates from already-authorized evidence.

    A source that already carries exactly ``{"work_facts": [...]}`` stays on
    the deterministic path.  Text and ordinary JSON projections use either
    the injected strict analyzer or the existing Plugin LLM transport.  There
    is no heuristic fact fabrication and no deterministic fallback that turns
    arbitrary prose into Catalog authority.
    """

    def __init__(
        self,
        analyzer: WorkFactAnalysisCallback | None = None,
    ) -> None:
        self._analyzer = analyzer
        self._structured = StructuredEvidenceFactExtractor()

    def extract(
        self,
        evidence: ResolvedSourceEvidence,
    ) -> Sequence[Mapping[str, Any]]:
        content = evidence.content
        if isinstance(content, Mapping) and set(content) == {"work_facts"}:
            return self._structured.extract(evidence)

        encoded = _analysis_content(content)
        payload = {
            "operation_id": evidence.receipt.source_receipt_id,
            "source": {
                "handle_kind": evidence.receipt.handle_kind,
                "route_scope": evidence.receipt.route_scope,
                "resolved_content_digest": (
                    evidence.receipt.resolved_content_digest
                ),
                "allowed_range_refs": [
                    item.range_ref for item in evidence.receipt.resolved_ranges
                ],
            },
            "content": encoded,
        }
        analyzer = self._analyzer or _plugin_llm_work_fact_analysis
        raw = analyzer(payload)
        return _normalize_analysis(raw, evidence)


def work_fact_analysis_schema() -> dict[str, Any]:
    return strict_object(
        {
            "facts": {
                **array_schema(
                    strict_object(
                        {
                            "fact_kind": string_schema(
                                enum=sorted(FACT_KINDS)
                            ),
                            "object_kind": string_schema(
                                enum=[
                                    "",
                                    "workstream",
                                    "feature",
                                    "work_package",
                                ]
                            ),
                            "target_ref": string_schema(),
                            "parent_ref": string_schema(),
                            "fields_json": string_schema(),
                            "evidence_range_refs": string_array_schema(),
                            "promotion_signals": string_array_schema(),
                            "confidence": string_schema(
                                enum=["high", "medium", "low"]
                            ),
                        }
                    )
                ),
                "maxItems": _MAX_FACTS_PER_SOURCE,
            }
        }
    )


def _plugin_llm_work_fact_analysis(
    payload: Mapping[str, Any],
) -> Mapping[str, Any]:
    # Reuse the existing strict Plugin LLM transport, quota, deadline and
    # provider-slot enforcement.  This adapter adds a new closed task/schema;
    # it does not create a second provider client or an unbudgeted LLM path.
    from shared_context.plugin.public_project_work_progress.llm import (
        request_progress_json,
    )

    return request_progress_json(
        system=_WORK_FACT_SYSTEM,
        task=_WORK_FACT_EXTRACTION_TASK,
        schema=work_fact_analysis_schema(),
        rules=_WORK_FACT_RULES,
        payload=payload,
        max_completion_tokens=8_000,
    )


def _analysis_content(value: Any) -> str:
    text = value if isinstance(value, str) else canonical_json(value)
    if not text.strip():
        raise ComposerContractError("composer_work_fact_source_empty")
    if len(text.encode("utf-8")) > _MAX_ANALYSIS_INPUT_BYTES:
        raise ComposerContractError(
            "composer_work_fact_source_requires_narrower_ranges"
        )
    return text


def _normalize_analysis(
    value: Mapping[str, Any],
    evidence: ResolvedSourceEvidence,
) -> list[dict[str, Any]]:
    if not isinstance(value, Mapping) or set(value) != {"facts"}:
        raise ComposerContractError(
            "composer_work_fact_analysis_fields_invalid"
        )
    values = value["facts"]
    if not isinstance(values, list) or len(values) > _MAX_FACTS_PER_SOURCE:
        raise ComposerContractError(
            "composer_work_fact_analysis_array_invalid"
        )
    allowed_ranges = {
        item.range_ref for item in evidence.receipt.resolved_ranges
    }
    result: list[dict[str, Any]] = []
    expected_fields = {
        "fact_kind",
        "object_kind",
        "target_ref",
        "parent_ref",
        "fields_json",
        "evidence_range_refs",
        "promotion_signals",
        "confidence",
    }
    for raw in values:
        if not isinstance(raw, Mapping) or set(raw) != expected_fields:
            raise ComposerContractError(
                "composer_work_fact_analysis_item_fields_invalid"
            )
        fields_text = raw["fields_json"]
        if not isinstance(fields_text, str):
            raise ComposerContractError(
                "composer_work_fact_analysis_fields_json_required"
            )
        try:
            fields = json.loads(fields_text)
        except json.JSONDecodeError as exc:
            raise ComposerContractError(
                "composer_work_fact_analysis_fields_json_invalid"
            ) from exc
        if not isinstance(fields, dict):
            raise ComposerContractError(
                "composer_work_fact_analysis_fields_object_required"
            )
        range_refs = _closed_string_list(
            raw["evidence_range_refs"],
            label="composer_work_fact_analysis_ranges",
            maximum=64,
        )
        if not range_refs or not set(range_refs).issubset(allowed_ranges):
            raise ComposerContractError(
                "composer_work_fact_analysis_range_out_of_bounds"
            )
        signals = _closed_string_list(
            raw["promotion_signals"],
            label="composer_work_fact_analysis_signals",
            maximum=len(PROMOTION_SIGNALS),
        )
        if not set(signals).issubset(PROMOTION_SIGNALS):
            raise ComposerContractError(
                "composer_work_fact_analysis_signal_invalid"
            )
        result.append(
            {
                "fact_schema": WORK_FACT_SCHEMA,
                "fact_id": "",
                "fact_kind": raw["fact_kind"],
                "object_kind": raw["object_kind"],
                "target_ref": raw["target_ref"],
                "parent_ref": raw["parent_ref"],
                "fields": fields,
                "authority_class": evidence.receipt.authority_class,
                "actor_user_id": evidence.receipt.actor_user_id,
                "evidence_range_refs": range_refs,
                "promotion_signals": signals,
                "contradicts_fact_ids": [],
                "confidence": raw["confidence"],
            }
        )
    return result


def _closed_string_list(
    value: Any,
    *,
    label: str,
    maximum: int,
) -> list[str]:
    if not isinstance(value, list) or len(value) > maximum:
        raise ComposerContractError(label + "_array_invalid")
    result: list[str] = []
    for item in value:
        if (
            not isinstance(item, str)
            or not item
            or item != item.strip()
            or len(item.encode("utf-8")) > 512
            or item in result
        ):
            raise ComposerContractError(label + "_item_invalid")
        result.append(item)
    return result


__all__ = [
    "AuthorizedEvidenceWorkFactExtractor",
    "WorkFactAnalysisCallback",
    "work_fact_analysis_schema",
]
