from __future__ import annotations

import json
import os
import re
from typing import Any, Callable
from urllib import request
from urllib.error import HTTPError, URLError

from ...contracts.utils import sha256_text
from ..plugin_llm import chat_completions_url, load_plugin_llm_config, parse_json_content
from ..llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
    active_llm_timeout,
    assert_llm_start_window,
    charge_active_llm_call,
)
from .models import (
    DesignAdmission,
    DesignDetection,
    DesignMaterialBundle,
    DesignNoteCandidate,
    DesignObjectCandidate,
)


class DesignThinkingLLMError(RuntimeError):
    pass


Analyzer = Callable[[dict[str, Any]], dict[str, Any]]
DESIGN_LLM_TIMEOUT_DEFAULT_SECONDS = 120.0
DESIGN_LLM_TIMEOUT_MAX_SECONDS = 900.0
DESIGN_DOMAINS = {"product", "technology", "art"}
DESIGN_OBJECT_KINDS = {
    "product",
    "feature",
    "system",
    "framework",
    "module",
    "protocol",
    "data_model",
    "visual_style",
    "asset_system",
}
DESIGN_DOMAIN_OBJECT_KINDS = {
    "product": {"product", "feature"},
    "technology": {"system", "framework", "module", "protocol", "data_model"},
    "art": {"visual_style", "asset_system"},
}
DESIGN_OBJECT_LEVELS = {
    "product",
    "capability",
    "system",
    "framework",
    "cross_cutting_contract",
    "visual_system",
    "child_detail",
}
DESIGN_STANDALONE_VALUES = {"high", "insufficient"}
DESIGN_BINDING_STATES = {"bound", "unbound", "rejected"}
DESIGN_ADMISSION_DECISIONS = {
    "formal_note_candidate",
    "unbound_design_candidate",
    "rejected",
    "mixed",
}
DESIGN_SCOPE_TYPES = {"project", "owner_private_professional"}
DESIGN_SCOPE_RELATIONS = {"current_scope", "existing_scope", "cross_scope", "unspecified"}
DESIGN_BINDING_BASES = {
    "existing_note",
    "explicit_scope_statement",
    "governed_artifact",
    "stable_module_identity",
}
FORMAL_ADMISSION_CONFIDENCE = 0.55


class DesignThinkingLLM:
    def __init__(self, analyzer: Analyzer | None = None):
        self.analyzer = analyzer

    def analyze(self, materials: DesignMaterialBundle) -> DesignDetection:
        return self.maintain(materials, self.admit(materials))

    def admit(self, materials: DesignMaterialBundle) -> DesignAdmission:
        admission_payload = material_payload(materials, task="admit_persistent_design_objects", include_note_content=False)
        raw_admission = self.analyzer(admission_payload) if self.analyzer is not None else design_admission_json(admission_payload)
        return validate_design_admission(raw_admission, materials)

    def maintain(
        self,
        materials: DesignMaterialBundle,
        admission: DesignAdmission,
    ) -> DesignDetection:
        bound = [
            item
            for item in admission.objects
            if item.binding_status == "bound" and item.confidence >= FORMAL_ADMISSION_CONFIDENCE
        ]
        is_design_activity = any(item.binding_status in {"bound", "unbound"} for item in admission.objects)
        if not bound:
            return DesignDetection(
                is_design_activity=is_design_activity,
                confidence=admission.confidence,
                notes=[],
                reason=admission.reason,
                admissions=admission.objects,
            )

        note_payload = note_maintenance_payload(materials, bound)
        raw_notes = self.analyzer(note_payload) if self.analyzer is not None else design_note_maintenance_json(note_payload)
        notes = validate_note_maintenance(raw_notes, materials, bound)
        return DesignDetection(
            is_design_activity=True,
            confidence=admission.confidence,
            notes=notes,
            reason=admission.reason,
            admissions=admission.objects,
        )

    def triage_history_windows(
        self,
        windows: list[dict[str, Any]],
    ) -> list[dict[str, str]]:
        if not windows:
            return []
        payload = {
            "task": "triage_design_history_windows",
            "operation_id": sha256_text(
                "\n".join(
                    sorted(str(item.get("preview_digest", "")) for item in windows)
                )
            ),
            "windows": [
                {
                    "binding_id": str(item.get("binding_id", "")),
                    "preview_digest": str(item.get("preview_digest", "")),
                    "preview": item.get("preview", {}),
                }
                for item in windows[:32]
            ],
        }
        raw = (
            self.analyzer(payload)
            if self.analyzer is not None
            else design_history_triage_json(payload)
        )
        return validate_design_history_triage(raw, windows)


def design_history_triage_json(payload: dict[str, Any]) -> dict[str, Any]:
    return request_design_json(
        system=(
            "你是 shared-context Design Route 的历史窗口筛选器。输入不是完整聊天，而是多个窗口的原生摘要、"
            "首尾少量 user/final 消息和 artifact hints。你的任务只是判断每个窗口是否值得进入昂贵的设计演进深化治理。"
            "relevant：明确讨论产品主要能力、技术系统/框架/跨模块契约或整体美术体系的当前设计、取舍或方向变化；"
            "rejected：可以明确判断为普通问答、一次性任务、机械实现/测试流水、用户画像或与设计演进无关；"
            "uncertain：预览不足但可能包含持久设计对象。误拒绝的代价高，所以不能确认无关时必须 uncertain。"
            "不要总结完整方案，不要推断归属，不要输出隐藏思维链。严格逐项返回 JSON。"
        ),
        task="triage_design_history_windows",
        schema={
            "results": [
                {
                    "binding_id": "exact input binding_id",
                    "preview_digest": "exact input preview_digest",
                    "decision": "relevant|rejected|uncertain",
                    "reason": "short screening reason",
                }
            ]
        },
        rules={
            "closed_world": "每个输入窗口恰好返回一项，不得新增或遗漏 binding_id。",
            "summary_first": "优先使用 native_summaries；首尾消息和 artifact hints 只用于补足主题与结果。",
            "false_negative": "存在持久对象、当前方案、取舍、替代方向或演进迹象时 relevant；证据不够时 uncertain。",
            "reject_gate": "只有能明确判断不需要 Route 2 深化时才 rejected。",
            "privacy": "不得输出聊天原文、绝对路径、密钥或内部 locator。",
        },
        payload=payload,
    )


def validate_design_history_triage(
    raw: dict[str, Any],
    windows: list[dict[str, Any]],
) -> list[dict[str, str]]:
    expected = {
        str(item.get("binding_id", "")): str(item.get("preview_digest", ""))
        for item in windows
    }
    if not expected or "" in expected:
        raise DesignThinkingLLMError("design_history_triage_input_invalid")
    values = raw.get("results")
    if not isinstance(values, list) or len(values) != len(expected):
        raise DesignThinkingLLMError("design_history_triage_result_count_invalid")
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, dict):
            raise DesignThinkingLLMError("design_history_triage_result_invalid")
        binding_id = clean_string(item.get("binding_id"))
        preview_digest = clean_string(item.get("preview_digest"))
        decision = clean_string(item.get("decision")).lower()
        reason = clean_multiline(item.get("reason"))[:1000]
        if (
            binding_id not in expected
            or binding_id in seen
            or preview_digest != expected[binding_id]
            or decision not in {"relevant", "rejected", "uncertain"}
            or not reason
        ):
            raise DesignThinkingLLMError("design_history_triage_contract_invalid")
        seen.add(binding_id)
        results.append(
            {
                "binding_id": binding_id,
                "preview_digest": preview_digest,
                "decision": decision,
                "reason": reason,
            }
        )
    if seen != set(expected):
        raise DesignThinkingLLMError("design_history_triage_result_missing")
    return results


def design_admission_from_stage(payload: dict[str, Any]) -> DesignAdmission:
    """Rehydrate a locally validated Admission stage without another LLM call."""

    raw_objects = payload.get("objects")
    if not isinstance(raw_objects, list):
        raise DesignThinkingLLMError("design_admission_stage_objects_invalid")
    allowed_fields = set(DesignObjectCandidate.__dataclass_fields__)
    objects: list[DesignObjectCandidate] = []
    for item in raw_objects:
        if not isinstance(item, dict) or set(item) != allowed_fields:
            raise DesignThinkingLLMError("design_admission_stage_contract_invalid")
        objects.append(DesignObjectCandidate(**item))
    confidence = payload.get("confidence")
    reason = payload.get("reason")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise DesignThinkingLLMError("design_admission_stage_confidence_invalid")
    if not isinstance(reason, str):
        raise DesignThinkingLLMError("design_admission_stage_reason_invalid")
    return DesignAdmission(
        confidence=max(0.0, min(1.0, float(confidence))),
        objects=objects,
        reason=reason,
    )


def design_admission_json(payload: dict[str, Any]) -> dict[str, Any]:
    return request_design_json(
        system=(
            "你是 shared-context 本机 Design Route 的 Admission Pass。你的任务不是总结所有包含选择或修改的讨论，"
            "而是只识别值得长期治理的上层持久设计对象。只允许三类：product（产品/主要能力定位、价值、边界、交互形态）、"
            "technology（系统、框架、跨模块能力、稳定协议、数据模型、架构边界）、art（约束多个页面/功能/资产的整体视觉风格、表现原则）。"
            "分享稿、汇报、文案、案例编排、普通文档编辑、个人方法、一次性任务、普通代码实现和测试流水必须 rejected，"
            "即使它们包含真实选择并且可以被准确总结。"
            "面向开发者的 Codex/Cursor/Claude skill、开发守门 Agent、代码审查或测试评测工具、个人开发工作流也默认 rejected；"
            "只有材料明确证明该对象本身是交付给最终用户使用的产品能力时，才可按其产品设计重新判断，不能因为它服务当前项目开发就准入。"
            "单个路由、页面、组件、动画、图标加载或已经收束的边缘功能也不能仅因长期存在而独立准入；"
            "应给出 parent_object_key 并作为父对象证据，只有改变主要能力、跨模块边界或高影响稳定契约时 standalone_value 才能为 high。"
            "先判断对象是否在本次任务结束后仍会被维护，再判断其独立检索价值、信息半衰期和上层设计影响。"
            "source workspace、session cwd、repo fingerprint 和讨论稿保存路径只说明材料从哪里读取或在哪里孵化，不能证明对象属于该 workspace。"
            "只有材料中明确的产品/项目归属陈述、已有 Note、真实受治理 artifact 或稳定模块 identity 才能 bound；主题相似不能建立归属。"
            "如果材料明确说对象是通用能力、适用于任何项目、不要求具体项目、属于另一个产品，必须输出 cross_scope + unbound；"
            "当前 workspace、repo 或临时 plan 文档不能覆盖这种反向证据。"
            "归属不明但对象和设计价值明确时输出 unbound，不要猜 project。不要生成完整 Note，不要输出隐藏思维链。只能输出严格 JSON。"
        ),
        task="admit_persistent_design_objects",
        schema={
            "decision": "formal_note_candidate|unbound_design_candidate|rejected|mixed",
            "confidence": "number 0..1",
            "reason": "short string",
            "objects": [
                {
                    "binding_status": "bound|unbound|rejected",
                    "design_domain": "product|technology|art",
                    "object_kind": "product|feature|system|framework|module|protocol|data_model|visual_style|asset_system",
                    "object_level": "product|capability|system|framework|cross_cutting_contract|visual_system|child_detail",
                    "standalone_value": "high|insufficient",
                    "parent_object_key": "stable parent object key when this is a child detail, else empty",
                    "object_key": "stable semantic key; empty only when rejected",
                    "canonical_name": "persistent object name",
                    "aliases": ["string"],
                    "persistence_reason": "why it remains useful after this task",
                    "design_value_summary": "current design/tradeoff/change value, not a full Note",
                    "governed_scope_type": "project|owner_private_professional or empty",
                    "governed_scope_id": "one allowed scope id or empty",
                    "scope_relation": "current_scope|existing_scope|cross_scope|unspecified",
                    "binding_basis": ["existing_note|explicit_scope_statement|governed_artifact|stable_module_identity"],
                    "matched_resource_id": "existing bound Note id or empty",
                    "matched_candidate_id": "existing local unbound candidate id or empty",
                    "binding_evidence_refs": ["only values from allowed_binding_evidence_refs"],
                    "artifact_refs": ["allowed relative path"],
                    "evidence_ranges": [{"source_id": "string", "cursor_from": "integer", "cursor_to": "integer"}],
                    "missing_binding_evidence": "required when unbound",
                    "rejection_reason": "required when rejected",
                    "confidence": "number 0..1",
                }
            ],
        },
        rules={
            "persistent_object": "X 必须是产品/主要能力、技术系统/框架/跨模块约束或整体美术风格，不是本次要产出的文档。",
            "future_question": "应能支持当前 X 怎么设计、为什么这么设计、X 中 Y 为什么改动至少一个未来问题。",
            "standalone_gate": "bound/unbound 正式候选必须 object_level 不是 child_detail 且 standalone_value=high；局部功能返回 rejected + insufficient + parent_object_key。",
            "value_half_life": "低频但跨模块且高影响的稳定契约可通过；开发完成后查询价值很低的边缘功能拒绝。热门的一次性内容仍应拒绝。",
            "binding": "bound 必须选择 allowed_governed_scopes，给出 current_scope 或 existing_scope，并引用对象级 allowed_binding_evidence_refs；cwd/repo/source workspace 本身不是证据。",
            "binding_basis": "新对象只有 explicit_scope_statement、governed_artifact、stable_module_identity 可建立当前 scope；已有对象只能以 existing_note 延续原 scope。",
            "negative_scope_evidence": "通用、跨项目、任何项目均可用、不属于当前项目等明确表述优先级最高，必须 cross_scope + unbound。",
            "incubation_is_not_ownership": "在当前项目选题、讨论或写入 plan/讨论稿，只表示孵化来源；若对象被声明为通用或独立产品，不得绑定当前项目。",
            "unbound": "对象和值明确但归属证据不足或存在跨 scope 证据时 unbound；governed_scope_id 必须留空。",
            "existing": "只有确定是同一持久对象时才匹配已有 Note 或本机候选。",
            "evidence": "只能引用 input_chunks 给出的 source_id/cursor，不能大段摘录聊天。",
            "privacy": "不输出绝对路径、密钥、思维链或内部 locator。",
        },
        payload=payload,
    )


def design_note_maintenance_json(payload: dict[str, Any]) -> dict[str, Any]:
    return request_design_json(
        system=(
            "你是 shared-context 本机 Design Route 的 Change Proposal Pass。Admission Pass 已经给出通过对象粒度、长期价值和归属闸门的 bound 上层对象。"
            "你不能新增对象、改变 design_domain/object_key/governed_scope、猜测新的项目归属或匹配未提供的资源。"
            "只为 admitted_objects 生成有界的候选摘要与演进变化，作为中央 canonical Note 的 Proposal：当前摘要说明本次证据支持的现状、主要组成和边界；"
            "演进过程说明本次证据支持的形成原因、旧方向替代和模块变化。保留明确模块名、变化动作和原因，"
            "忽略普通实现流水和机械 diff。不要输出隐藏思维链，不要决定权限、发布或 revision。只能输出严格 JSON。"
        ),
        task="maintain_bound_design_notes",
        schema={
            "notes": [
                {
                    "object_key": "exact admitted object_key",
                    "subject": "readable stable title",
                    "matched_resource_id": "exact admitted matched_resource_id or empty",
                    "summary": "current solution natural language",
                    "evolution_text": "how and why it changed",
                    "artifact_refs": ["allowed relative path"],
                    "evidence_ranges": [{"source_id": "string", "cursor_from": "integer", "cursor_to": "integer"}],
                    "tags": ["string"],
                    "intents": ["string"],
                    "module_terms": ["string"],
                    "confidence": "number 0..1",
                }
            ]
        },
        rules={
            "closed_world": "每个 admitted object 恰好输出一个 Note；不能输出其它 object_key。",
            "existing_note": "matched_resource_id 必须与 admitted object 完全一致。",
            "summary": "回答当前方案是什么，不写执行日志。",
            "evolution_text": "回答设计原因和有意义的模块变化，不写逐行 diff。",
            "evidence": "只能引用 input_chunks 给出的 source_id 和 cursor 范围。",
            "artifacts": "只能引用 allowed_artifact_refs。",
            "privacy": "不要输出绝对路径、聊天原文大段摘抄、密钥、思维链或内部 locator。",
        },
        payload=payload,
    )


def repair_design_artifact_json(payload: dict[str, Any]) -> dict[str, Any]:
    return request_design_json(
        system=(
            "你是 shared-context 本机 Design Artifact 批量分类结果的单项修复器。输入包含一个批量结果中的无效项、"
            "对应文档和明确 validation_error；你只修复这一项的 schema，不重新运行旧的单文档分类流程。"
            "修复后仍需判断它是值得独立发现的上层方案、父对象内的 child artifact member，还是应拒绝。"
            "普通 README、会议记录、分享稿、汇报、执行日志、开发过程记录、临时 TODO 和仅描述代码改动的文档必须拒绝。"
            "Codex/Cursor/Claude skill、开发守门 Agent、代码审查或测试评测工具、个人开发工作流默认拒绝；除非文档明确证明它本身是面向最终用户的产品能力。"
            "单个路由、组件、动画、图标加载和已经收束的边缘功能默认是 parent_member；只有产品/主要能力、系统/框架/跨模块约束或整体风格才是 standalone_resource。"
            "通过时，summary 必须描述文档当前实际定义的方案、组成和边界；不能写成文件修改日志。"
            "设计对象是文档所描述的长期对象，不是文档文件名本身。不要决定权限或 official 状态，不输出正文摘录、绝对路径或思维链。只能输出严格 JSON。"
        ),
        task="repair_invalid_batched_design_artifact_classification",
        schema={
            "artifact_disposition": "standalone_resource|parent_member|reject",
            "reason": "short string",
            "confidence": "number 0..1",
            "design_domain": "product|technology|art or empty",
            "object_kind": "product|feature|system|framework|module|protocol|data_model|visual_style|asset_system or empty",
            "object_level": "product|capability|system|framework|cross_cutting_contract|visual_system|child_detail or empty",
            "standalone_value": "high|insufficient",
            "parent_object_key": "stable parent key for parent_member or empty",
            "parent_canonical_name": "readable parent name for parent_member or empty",
            "design_object_key": "stable semantic object key or empty",
            "canonical_name": "persistent object name or empty",
            "object_aliases": ["string"],
            "covered_object_keys": ["string"],
            "summary": "current solution summary without change log",
            "module_terms": ["string"],
            "tags": ["string"],
            "intents": ["string"],
            "examples": ["string"],
            "document_role": "current_spec|subsystem_spec|implementation_plan|decision_record|unknown",
            "lifecycle_state": "current|candidate|superseded|unknown",
            "scope_relation": "current_scope|cross_scope|unspecified",
        },
        rules={
            "admission": "只有上层长期对象可以 standalone；局部设计产物进入 parent_member；一次性内容和普通实现过程拒绝。",
            "single_outcome": "artifact_disposition 是唯一分类结论，不要额外输出 is_design_artifact 等平行布尔字段。",
            "current_state": "summary 说明当前文档实际定义了什么，不描述 AI 做了哪些编辑。",
            "identity": "design_object_key 和 canonical_name 指向被设计对象；版本号和方案/设计/文档等后缀不应主导 identity。",
            "modules": "保留用户未来可能查询的明确框架、模块、协议和功能名称。",
            "scope": "文档明确为通用、跨项目或另一产品时用 cross_scope；不能仅因文件位于当前 workspace 就覆盖反向证据。",
            "privacy": "不输出绝对路径、长正文摘录、密钥或思维链。",
        },
        payload=payload,
    )


def design_artifact_batch_json(payload: dict[str, Any]) -> dict[str, Any]:
    return request_design_json(
        system=(
            "你是 shared-context 本机 Design Artifact 批量分类与父对象分组器。输入是一批由 Agent 实际创建、修改或删除的 Markdown 候选。"
            "对每个 observation_id 恰好输出一个结果。先在整批文档和 known_parent_objects 中识别共同上层对象，再决定 standalone_resource、parent_member 或 reject。"
            "产品/主要能力、系统/框架/跨模块约束、稳定高影响契约和整体视觉系统可以 standalone；单个路由、页面、组件、动画、图标、局部维护方案默认 parent_member。"
            "普通 README、会议记录、分享/汇报、执行日志、临时 TODO、仅描述代码改动的文档 reject。"
            "Codex/Cursor/Claude skill、开发守门 Agent、代码审查或测试评测工具、个人开发工作流也默认 reject；只有文档明确证明其本身是最终用户产品能力时才重新判断。"
            "parent_member 必须给出稳定 parent_object_key、父对象名称和局部摘要；standalone 必须 standalone_value=high；不得决定权限或 official 状态。"
            "不输出正文摘录、绝对路径或思维链，只输出严格 JSON。"
        ),
        task="batch_classify_and_group_agent_modified_design_artifacts",
        schema={
            "results": [
                {
                    "observation_id": "exact input observation_id",
                    "artifact_disposition": "standalone_resource|parent_member|reject",
                    "reason": "short string",
                    "confidence": "number 0..1",
                    "design_domain": "product|technology|art or empty",
                    "object_kind": "product|feature|system|framework|module|protocol|data_model|visual_style|asset_system or empty",
                    "object_level": "product|capability|system|framework|cross_cutting_contract|visual_system|child_detail or empty",
                    "standalone_value": "high|insufficient",
                    "design_object_key": "stable object key or empty",
                    "canonical_name": "object name or empty",
                    "parent_object_key": "stable parent key for parent_member or empty",
                    "parent_canonical_name": "parent name for parent_member or empty",
                    "object_aliases": ["string"],
                    "covered_object_keys": ["string"],
                    "summary": "current solution/member summary without change log",
                    "module_terms": ["string"],
                    "tags": ["string"],
                    "intents": ["string"],
                    "examples": ["string"],
                    "document_role": "current_spec|subsystem_spec|implementation_plan|decision_record|unknown",
                    "lifecycle_state": "current|candidate|superseded|unknown",
                    "scope_relation": "current_scope|cross_scope|unspecified",
                }
            ]
        },
        rules={
            "closed_world": "results 必须覆盖 documents 中每个 observation_id，不能新增 id。",
            "single_outcome": "artifact_disposition 是唯一分类结论，不要额外输出 is_design_artifact 等平行布尔字段。",
            "group_first": "同一框架下的多个具体路由/能力文档应共享 parent_object_key，不各自提升成上层对象。",
            "half_life": "开发完成后查询价值低且不约束上层边界的局部功能不能 standalone。",
            "current_state": "summary 描述实际方案，不描述 AI 编辑过程。",
            "scope": "明确为通用、跨项目或另一产品时 cross_scope，不能仅凭当前 workspace 覆盖。",
            "privacy": "不输出绝对路径、长正文、密钥或思维链。",
        },
        payload=payload,
    )


def request_design_json(
    *,
    system: str,
    task: str,
    schema: dict[str, Any],
    rules: dict[str, Any],
    payload: dict[str, Any],
) -> dict[str, Any]:
    config = load_plugin_llm_config()
    if not config.should_try:
        raise DesignThinkingLLMError("plugin_llm_disabled_or_missing_api_key")
    configured_timeout = design_llm_timeout_seconds(config.timeout_seconds)
    assert_llm_start_window(configured_timeout + 5.0)
    charge_active_llm_call(task, str(payload.get("operation_id", "")))
    request_timeout = active_llm_timeout(configured_timeout)
    body = {
        "model": config.model,
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": json.dumps(
                    {"task": task, "allowed_schema": schema, "rules": rules, "payload": payload},
                    ensure_ascii=False,
                ),
            },
        ],
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
    }
    req = request.Request(
        chat_completions_url(config.endpoint),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {config.api_key}"},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=request_timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    except HTTPError as exc:
        raise DesignThinkingLLMError(f"design_llm_request_failed:HTTPError:{exc.code}") from exc
    except URLError as exc:
        reason = type(exc.reason).__name__ if getattr(exc, "reason", None) is not None else "unknown"
        raise DesignThinkingLLMError(f"design_llm_request_failed:URLError:{reason}") from exc
    except (LLMQuotaExceeded, LLMDeadlineExceeded):
        raise
    except Exception as exc:
        raise DesignThinkingLLMError(f"design_llm_request_failed:{type(exc).__name__}") from exc
    parsed = parse_json_content(content)
    if parsed is None:
        raise DesignThinkingLLMError(f"{task}_json_object_required")
    return parsed


def design_llm_defer_reason(error: Exception) -> str:
    """Return a durable, low-cardinality reason for retryable Design work."""

    if isinstance(error, LLMQuotaExceeded):
        return "llm_quota_exceeded"
    if isinstance(error, LLMDeadlineExceeded):
        return "llm_deadline_exceeded"
    if isinstance(error, LLMStartWindowInsufficient):
        return "llm_start_window_insufficient"
    return f"{type(error).__name__}:{error}"


def design_llm_timeout_seconds(plugin_timeout_seconds: float = 8.0) -> float:
    """Design governance is background work and must not inherit the interactive LLM timeout."""

    configured = os.environ.get("SHARED_CONTEXT_DESIGN_LLM_TIMEOUT_SECONDS", "").strip()
    if configured:
        try:
            value = float(configured)
        except ValueError:
            value = DESIGN_LLM_TIMEOUT_DEFAULT_SECONDS
    else:
        value = max(DESIGN_LLM_TIMEOUT_DEFAULT_SECONDS, float(plugin_timeout_seconds or 0.0))
    return max(20.0, min(DESIGN_LLM_TIMEOUT_MAX_SECONDS, value))


def material_payload(
    materials: DesignMaterialBundle,
    *,
    task: str = "admit_persistent_design_objects",
    include_note_content: bool = False,
) -> dict[str, Any]:
    existing_notes: list[dict[str, Any]] = []
    for note in materials.existing_notes[:12]:
        item = {
            "resource_id": str(note.get("resource_id", "")),
            "subject": str(note.get("subject", ""))[:300],
            "summary": str(note.get("summary", ""))[:1500],
            "revision": int(note.get("revision", 0) or 0),
            "design_domain": str(note.get("design_domain", "")),
            "object_kind": str(note.get("object_kind", "")),
            "object_level": str(note.get("object_level", "")),
            "standalone_value": str(note.get("standalone_value", "")),
            "parent_object_key": str(note.get("parent_object_key", "")),
            "object_key": str(note.get("object_key", ""))[:300],
            "canonical_name": str(note.get("canonical_name", ""))[:300],
            "aliases": string_list(note.get("aliases"), 12, 120),
            "governed_scope_type": str(note.get("governed_scope_type", "")),
            "governed_scope_id": str(note.get("governed_scope_id", ""))[:300],
            "scope_relation": str(note.get("scope_relation", "existing_scope")),
            "binding_basis": string_list(note.get("binding_basis", ["existing_note"]), 8, 120),
            "binding_status": str(note.get("binding_status", "")),
        }
        if include_note_content:
            item["evolution_text"] = str(note.get("evolution_text", ""))[:6000]
        existing_notes.append(item)
    chunks: list[dict[str, Any]] = []
    for chunk in materials.chunks[:8]:
        chunks.append(
            {
                "source_id": chunk.source.source_id,
                "agent_name": chunk.source.agent_name,
                "cursor_from": chunk.cursor_from,
                "cursor_to": chunk.cursor_to,
                "content_hash": chunk.content_hash,
                "messages": [
                    {"cursor": item.cursor, "role": item.role, "text": item.text}
                    for item in chunk.messages
                ],
                "coverage": chunk.coverage,
            }
        )
    artifact_refs = sorted(
        {
            str(item.get("relative_path", ""))
            for item in materials.artifact_hints
            if item.get("relative_path")
        }
    )[:50]
    return {
        "task": task,
        "source_workspace_id": materials.workspace_id,
        "source_binding": materials.source_binding,
        "allowed_governed_scopes": materials.governed_scope_candidates[:20],
        "allowed_binding_evidence_refs": allowed_binding_evidence_refs(materials),
        "existing_notes": existing_notes,
        "pending_candidates": [compact_pending_candidate(item) for item in materials.pending_candidates[:20]],
        "input_chunks": chunks,
        "allowed_artifact_refs": artifact_refs,
        "binding_policy": {
            "source_workspace_is_provenance_only": True,
            "session_cwd_is_provenance_only": True,
            "repo_fingerprint_is_provenance_only": True,
            "temporary_plan_document_is_not_ownership": True,
            "explicit_cross_scope_statement_forces_unbound": True,
            "unsafe_bound_output_is_downgraded_locally": True,
        },
        "coverage": materials.coverage,
        "raw_transcript_will_not_be_published_centrally": True,
        "local_hook_inbox_retention": any(
            chunk.source.metadata.get("source_kind") == "hook_inbox" for chunk in materials.chunks
        ),
    }


def note_maintenance_payload(
    materials: DesignMaterialBundle,
    admitted_objects: list[DesignObjectCandidate],
) -> dict[str, Any]:
    payload = material_payload(materials, task="maintain_bound_design_notes", include_note_content=True)
    admitted_ids = {item.matched_resource_id for item in admitted_objects if item.matched_resource_id}
    admitted_keys = {item.object_key for item in admitted_objects}
    payload["existing_notes"] = [
        item
        for item in payload["existing_notes"]
        if item.get("resource_id") in admitted_ids or item.get("object_key") in admitted_keys
    ]
    payload["admitted_objects"] = [
        {
            "design_domain": item.design_domain,
            "object_kind": item.object_kind,
            "object_key": item.object_key,
            "canonical_name": item.canonical_name,
            "aliases": item.aliases,
            "persistence_reason": item.persistence_reason,
            "design_value_summary": item.design_value_summary,
            "governed_scope_type": item.governed_scope_type,
            "governed_scope_id": item.governed_scope_id,
            "scope_relation": item.scope_relation,
            "binding_basis": item.binding_basis,
                    "matched_resource_id": item.matched_resource_id,
                    "object_level": item.object_level,
                    "standalone_value": item.standalone_value,
                    "parent_object_key": item.parent_object_key,
            "matched_candidate_id": item.matched_candidate_id,
            "binding_evidence_refs": item.binding_evidence_refs,
            "artifact_refs": item.artifact_refs,
            "evidence_ranges": item.evidence_ranges,
            "confidence": item.confidence,
        }
        for item in admitted_objects
    ]
    return payload


def allowed_binding_evidence_refs(materials: DesignMaterialBundle) -> list[str]:
    refs: set[str] = set()
    for note in materials.existing_notes:
        resource_id = clean_string(note.get("resource_id"))
        if resource_id and str(note.get("binding_status", "")) == "bound":
            refs.add(f"existing_note:{resource_id}")
    for chunk in materials.chunks:
        refs.add(f"source:{chunk.source.source_id}:{chunk.cursor_from}:{chunk.cursor_to}")
    for hint in materials.artifact_hints:
        relative_path = clean_string(hint.get("relative_path"))
        if relative_path:
            refs.add(f"artifact:{relative_path}")
    for scope in materials.governed_scope_candidates:
        for value in string_list(scope.get("binding_evidence_refs"), 20, 500):
            refs.add(value)
    return sorted(refs)[:200]


def compact_pending_candidate(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidate_id": str(item.get("candidate_id", "")),
        "binding_status": str(item.get("binding_status", item.get("status", ""))),
        "scope_relation": str(item.get("scope_relation", "unspecified")),
        "design_domain": str(item.get("design_domain", "")),
        "object_kind": str(item.get("object_kind", "")),
        "object_level": str(item.get("object_level", "")),
        "standalone_value": str(item.get("standalone_value", "")),
        "parent_object_key": str(item.get("parent_object_key", ""))[:300],
        "object_key": str(item.get("object_key", ""))[:300],
        "canonical_name": str(item.get("canonical_name", item.get("subject", "")))[:300],
        "aliases": string_list(item.get("aliases"), 12, 120),
        "persistence_reason": str(item.get("persistence_reason", ""))[:1000],
        "design_value_summary": str(item.get("design_value_summary", item.get("summary", "")))[:1500],
        "missing_binding_evidence": str(item.get("missing_binding_evidence", ""))[:800],
        "confidence": bounded_float(item.get("confidence")),
        "input_hash": str(item.get("input_hash", "")),
        "last_seen_at": str(item.get("last_seen_at", item.get("updated_at", ""))),
    }


def validate_design_admission(raw: dict[str, Any], materials: DesignMaterialBundle) -> DesignAdmission:
    decision = clean_string(raw.get("decision"))
    if decision not in DESIGN_ADMISSION_DECISIONS:
        raise DesignThinkingLLMError("design_admission_decision_required")
    confidence = bounded_float(raw.get("confidence"))
    reason = clean_string(raw.get("reason"))[:500]
    raw_objects = raw.get("objects", [])
    if not isinstance(raw_objects, list):
        raise DesignThinkingLLMError("design_admission_objects_array_required")
    if decision != "rejected" and not raw_objects:
        raise DesignThinkingLLMError("design_admission_objects_required")

    known_notes = {str(item.get("resource_id", "")): item for item in materials.existing_notes}
    known_candidates = {
        str(item.get("candidate_id", "")): item
        for item in materials.pending_candidates
        if item.get("candidate_id")
    }
    allowed_artifacts = {
        str(item.get("relative_path", ""))
        for item in materials.artifact_hints
        if item.get("relative_path")
    }
    ranges = {chunk.source.source_id: (chunk.cursor_from, chunk.cursor_to) for chunk in materials.chunks}
    allowed_refs = set(allowed_binding_evidence_refs(materials))
    allowed_scopes = {
        (str(item.get("scope_type", "")), str(item.get("scope_id", ""))): item
        for item in materials.governed_scope_candidates
        if item.get("scope_type") and item.get("scope_id")
    }
    objects: list[DesignObjectCandidate] = []
    seen_keys: set[str] = set()
    safety_downgraded = False
    for item in raw_objects[:8]:
        if not isinstance(item, dict):
            continue
        status = clean_string(item.get("binding_status"))
        if status not in DESIGN_BINDING_STATES:
            raise DesignThinkingLLMError("design_binding_status_invalid")
        domain = clean_string(item.get("design_domain"))
        kind = clean_string(item.get("object_kind"))
        object_level = clean_string(item.get("object_level"))
        standalone_value = clean_string(item.get("standalone_value"))
        parent_object_key = normalize_design_object_key(item.get("parent_object_key"))
        canonical_name = clean_string(item.get("canonical_name"))[:300]
        raw_object_key = clean_string(item.get("object_key"))
        object_key = normalize_design_object_key(raw_object_key)
        persistence_reason = clean_multiline(item.get("persistence_reason"))[:1500]
        design_value_summary = clean_multiline(item.get("design_value_summary"))[:2000]
        rejection_reason = clean_multiline(item.get("rejection_reason"))[:1000]
        missing_binding = clean_multiline(item.get("missing_binding_evidence"))[:1000]
        matched_resource_id = clean_string(item.get("matched_resource_id"))
        matched_candidate_id = clean_string(item.get("matched_candidate_id"))
        if matched_resource_id and matched_resource_id not in known_notes:
            raise DesignThinkingLLMError("matched_resource_not_in_candidates")
        if matched_candidate_id and matched_candidate_id not in known_candidates:
            raise DesignThinkingLLMError("matched_unbound_candidate_not_in_candidates")
        evidence = validate_evidence_ranges(item.get("evidence_ranges"), ranges)
        artifacts = [value for value in string_list(item.get("artifact_refs"), 50, 500) if value in allowed_artifacts]
        binding_refs = string_list(item.get("binding_evidence_refs"), 30, 700)
        invalid_binding_refs = [value for value in binding_refs if value not in allowed_refs]
        if invalid_binding_refs and status != "bound":
            raise DesignThinkingLLMError("binding_evidence_not_in_materials")
        binding_refs = [value for value in binding_refs if value in allowed_refs]

        scope_type = clean_string(item.get("governed_scope_type"))
        scope_id = clean_string(item.get("governed_scope_id"))[:300]
        scope_record = allowed_scopes.get((scope_type, scope_id), {})
        scope_ref = ""
        scope_acl_version = 0
        scope_lifecycle_epoch = 0
        scope_relation = clean_string(item.get("scope_relation"))
        binding_basis = string_list(item.get("binding_basis"), 8, 120)
        if status == "rejected":
            if not rejection_reason:
                raise DesignThinkingLLMError("design_rejection_reason_required")
            scope_type = ""
            scope_id = ""
            scope_relation = ""
            binding_basis = []
            matched_resource_id = ""
        else:
            if domain not in DESIGN_DOMAINS:
                raise DesignThinkingLLMError("design_domain_invalid")
            if kind not in DESIGN_OBJECT_KINDS:
                raise DesignThinkingLLMError("design_object_kind_invalid")
            if kind not in DESIGN_DOMAIN_OBJECT_KINDS[domain]:
                raise DesignThinkingLLMError("design_domain_object_kind_mismatch")
            if object_level not in DESIGN_OBJECT_LEVELS:
                raise DesignThinkingLLMError("design_object_level_invalid")
            if standalone_value not in DESIGN_STANDALONE_VALUES:
                raise DesignThinkingLLMError("design_standalone_value_invalid")
            if object_level == "child_detail" or standalone_value != "high":
                raise DesignThinkingLLMError("non_standalone_design_object_must_be_rejected")
            if not canonical_name or not raw_object_key or not object_key or not persistence_reason or not design_value_summary:
                raise DesignThinkingLLMError("persistent_design_object_fields_required")
            if object_key in seen_keys:
                raise DesignThinkingLLMError("duplicate_design_object_key")
            seen_keys.add(object_key)
            if matched_candidate_id:
                pending = known_candidates[matched_candidate_id]
                pending_key = normalize_design_object_key(pending.get("object_key"))
                pending_domain = clean_string(pending.get("design_domain"))
                if pending_key != object_key or pending_domain != domain:
                    raise DesignThinkingLLMError("matched_unbound_candidate_identity_mismatch")

        if status == "unbound":
            if scope_type or scope_id or matched_resource_id:
                raise DesignThinkingLLMError("unbound_design_object_must_not_have_scope")
            if not missing_binding:
                raise DesignThinkingLLMError("unbound_missing_binding_evidence_required")
            if scope_relation and scope_relation not in {"cross_scope", "unspecified"}:
                raise DesignThinkingLLMError("unbound_scope_relation_invalid")
            scope_relation = scope_relation or "unspecified"
            binding_basis = []
        elif status == "bound":
            if scope_type not in DESIGN_SCOPE_TYPES or (scope_type, scope_id) not in allowed_scopes:
                raise DesignThinkingLLMError("governed_scope_not_allowed")
            scope_record = allowed_scopes[(scope_type, scope_id)]
            scope_ref = str(scope_record.get("scope_ref", ""))
            scope_acl_version = int(scope_record.get("acl_version", 0) or 0)
            scope_lifecycle_epoch = int(scope_record.get("lifecycle_epoch", 0) or 0)
            if not scope_ref or scope_acl_version < 1 or scope_lifecycle_epoch < 1:
                raise DesignThinkingLLMError("governed_scope_attestation_incomplete")
            if binding_refs and not invalid_binding_refs:
                if matched_resource_id:
                    existing = known_notes[matched_resource_id]
                    if str(existing.get("binding_status", "")) != "bound":
                        raise DesignThinkingLLMError("matched_resource_not_bound")
                    expected = (
                        str(existing.get("design_domain", "")),
                        str(existing.get("object_kind", "")),
                        str(existing.get("object_key", "")),
                        str(existing.get("governed_scope_type", "")),
                        str(existing.get("governed_scope_id", "")),
                    )
                    actual = (domain, kind, object_key, scope_type, scope_id)
                    if actual != expected or f"existing_note:{matched_resource_id}" not in binding_refs:
                        raise DesignThinkingLLMError("matched_resource_identity_mismatch")
                elif not (
                    bool(scope_record.get("current_workspace"))
                    or bool(scope_record.get("owner_private"))
                ):
                    raise DesignThinkingLLMError("new_design_object_cannot_bind_to_unobserved_scope")

            if invalid_binding_refs or not validate_object_binding_contract(
                scope_relation=scope_relation,
                binding_basis=binding_basis,
                binding_refs=binding_refs,
                artifact_refs=artifacts,
                matched_resource_id=matched_resource_id,
            ):
                status, scope_type, scope_id, scope_relation, binding_basis, binding_refs, matched_resource_id, missing_binding = unsafe_binding_downgrade(
                    "材料来源与对象归属没有分离，缺少明确产品、artifact 或模块 identity，已在本机降级。"
                )
                scope_ref = ""
                scope_acl_version = 0
                scope_lifecycle_epoch = 0
                safety_downgraded = True

        objects.append(
            DesignObjectCandidate(
                binding_status=status,
                design_domain=domain,
                object_kind=kind,
                object_key=object_key,
                canonical_name=canonical_name,
                aliases=string_list(item.get("aliases"), 12, 120),
                persistence_reason=persistence_reason,
                design_value_summary=design_value_summary,
                object_level=object_level,
                standalone_value=standalone_value,
                parent_object_key=parent_object_key,
                governed_scope_type=scope_type,
                governed_scope_id=scope_id,
                governed_scope_ref=scope_ref,
                scope_acl_version=scope_acl_version,
                scope_lifecycle_epoch=scope_lifecycle_epoch,
                scope_relation=scope_relation,
                binding_basis=binding_basis,
                matched_resource_id=matched_resource_id,
                matched_candidate_id=matched_candidate_id,
                binding_evidence_refs=binding_refs,
                artifact_refs=artifacts,
                evidence_ranges=evidence,
                missing_binding_evidence=missing_binding,
                rejection_reason=rejection_reason,
                confidence=bounded_float(item.get("confidence")),
            )
        )
    if not safety_downgraded:
        validate_admission_decision_consistency(decision, objects)
    elif "本机安全降级" not in reason:
        reason = f"{reason}；本机安全降级了缺少对象级归属证据的 bound 结果".strip("；")
    return DesignAdmission(confidence=confidence, objects=objects, reason=reason)


def validate_object_binding_contract(
    *,
    scope_relation: str,
    binding_basis: list[str],
    binding_refs: list[str],
    artifact_refs: list[str],
    matched_resource_id: str,
) -> bool:
    if scope_relation not in DESIGN_SCOPE_RELATIONS or any(item not in DESIGN_BINDING_BASES for item in binding_basis):
        return False
    if any(item.startswith("repo:") for item in binding_refs):
        return False
    if matched_resource_id:
        return (
            scope_relation == "existing_scope"
            and "existing_note" in binding_basis
            and f"existing_note:{matched_resource_id}" in binding_refs
        )
    if scope_relation != "current_scope" or not binding_basis:
        return False
    has_source_ref = any(item.startswith("source:") for item in binding_refs)
    has_artifact_ref = any(item.startswith("artifact:") for item in binding_refs)
    return bool(
        ({"explicit_scope_statement", "stable_module_identity"} & set(binding_basis) and has_source_ref)
        or ("governed_artifact" in binding_basis and has_artifact_ref and artifact_refs)
    )


def unsafe_binding_downgrade(reason: str) -> tuple[str, str, str, str, list[str], list[str], str, str]:
    return "unbound", "", "", "unspecified", [], [], "", reason


def validate_admission_decision_consistency(decision: str, objects: list[DesignObjectCandidate]) -> None:
    states = {item.binding_status for item in objects}
    if decision == "formal_note_candidate" and states != {"bound"}:
        raise DesignThinkingLLMError("formal_admission_requires_only_bound_objects")
    if decision == "unbound_design_candidate" and states != {"unbound"}:
        raise DesignThinkingLLMError("unbound_admission_requires_only_unbound_objects")
    if decision == "rejected" and any(state != "rejected" for state in states):
        raise DesignThinkingLLMError("rejected_admission_contains_accepted_object")
    if decision == "mixed" and len(states) < 2:
        raise DesignThinkingLLMError("mixed_admission_requires_multiple_states")


def validate_note_maintenance(
    raw: dict[str, Any],
    materials: DesignMaterialBundle,
    admitted_objects: list[DesignObjectCandidate],
) -> list[DesignNoteCandidate]:
    raw_notes = raw.get("notes", [])
    if not isinstance(raw_notes, list):
        raise DesignThinkingLLMError("design_notes_array_required")
    admitted = {item.object_key: item for item in admitted_objects}
    if len(raw_notes) != len(admitted):
        raise DesignThinkingLLMError("design_note_required_for_each_admitted_object")
    allowed_artifacts = {
        str(item.get("relative_path", ""))
        for item in materials.artifact_hints
        if item.get("relative_path")
    }
    ranges = {chunk.source.source_id: (chunk.cursor_from, chunk.cursor_to) for chunk in materials.chunks}
    notes: list[DesignNoteCandidate] = []
    seen: set[str] = set()
    for item in raw_notes:
        if not isinstance(item, dict):
            raise DesignThinkingLLMError("design_note_object_required")
        object_key = normalize_design_object_key(item.get("object_key"))
        if object_key not in admitted or object_key in seen:
            raise DesignThinkingLLMError("design_note_object_not_admitted")
        seen.add(object_key)
        admission = admitted[object_key]
        subject = clean_string(item.get("subject"))[:300]
        summary = clean_multiline(item.get("summary"))[:12000]
        evolution = clean_multiline(item.get("evolution_text"))[:30000]
        if not subject or not summary or not evolution:
            raise DesignThinkingLLMError("design_note_content_required")
        matched = clean_string(item.get("matched_resource_id"))
        if matched != admission.matched_resource_id:
            raise DesignThinkingLLMError("design_note_matched_resource_mismatch")
        evidence = validate_evidence_ranges(item.get("evidence_ranges"), ranges)
        artifacts = [value for value in string_list(item.get("artifact_refs"), 50, 500) if value in allowed_artifacts]
        notes.append(
            DesignNoteCandidate(
                subject=subject,
                summary=summary,
                evolution_text=evolution,
                matched_resource_id=matched,
                artifact_refs=dedupe_strings([*admission.artifact_refs, *artifacts], 50),
                evidence_ranges=evidence or admission.evidence_ranges,
                tags=string_list(item.get("tags"), 12, 80),
                intents=string_list(item.get("intents"), 8, 120),
                module_terms=string_list(item.get("module_terms"), 30, 120),
                confidence=bounded_float(item.get("confidence")),
                design_domain=admission.design_domain,
                object_kind=admission.object_kind,
                object_key=admission.object_key,
                canonical_name=admission.canonical_name,
                aliases=admission.aliases,
                governed_scope_type=admission.governed_scope_type,
                governed_scope_id=admission.governed_scope_id,
                governed_scope_ref=admission.governed_scope_ref,
                scope_acl_version=admission.scope_acl_version,
                scope_lifecycle_epoch=admission.scope_lifecycle_epoch,
                scope_relation=admission.scope_relation,
                binding_basis=admission.binding_basis,
                binding_status="bound",
                binding_evidence_refs=admission.binding_evidence_refs,
                persistence_reason=admission.persistence_reason,
                design_value_summary=admission.design_value_summary,
                matched_candidate_id=admission.matched_candidate_id,
                object_level=admission.object_level,
                standalone_value=admission.standalone_value,
                parent_object_key=admission.parent_object_key,
            )
        )
    return notes


def allowed_source_binding_refs(materials: DesignMaterialBundle) -> list[str]:
    return [
        f"source:{chunk.source.source_id}:{chunk.cursor_from}:{chunk.cursor_to}"
        for chunk in materials.chunks
    ]


def validate_evidence_ranges(value: Any, allowed: dict[str, tuple[int, int]]) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value[:30]:
        if not isinstance(item, dict):
            continue
        source_id = clean_string(item.get("source_id"))
        if source_id not in allowed:
            raise DesignThinkingLLMError("evidence_source_not_in_materials")
        lower, upper = allowed[source_id]
        try:
            cursor_from = int(item.get("cursor_from", lower) or lower)
            cursor_to = int(item.get("cursor_to", upper) or upper)
        except (TypeError, ValueError) as exc:
            raise DesignThinkingLLMError("evidence_cursor_integer_required") from exc
        if cursor_from < lower or cursor_to > upper or cursor_to < cursor_from:
            raise DesignThinkingLLMError("evidence_cursor_out_of_range")
        result.append({"source_id": source_id, "cursor_from": cursor_from, "cursor_to": cursor_to})
    return result


def normalize_design_object_key(value: Any) -> str:
    normalized = re.sub(r"[^\w\u4e00-\u9fff]+", "-", clean_string(value).casefold()).strip("-_")
    return normalized[:240]


def bounded_float(value: Any) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def clean_string(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def clean_multiline(value: Any) -> str:
    lines = [" ".join(line.strip().split()) for line in str(value or "").splitlines()]
    return "\n".join(line for line in lines if line).strip()


def string_list(value: Any, limit: int, width: int) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        cleaned = clean_string(item)[:width]
        if not cleaned or cleaned.casefold() in seen:
            continue
        seen.add(cleaned.casefold())
        result.append(cleaned)
        if len(result) >= limit:
            break
    return result


def dedupe_strings(values: list[Any], limit: int) -> list[str]:
    return string_list(list(values), limit, 500)
