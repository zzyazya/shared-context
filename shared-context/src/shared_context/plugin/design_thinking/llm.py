from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Mapping
from urllib import request
from urllib.error import HTTPError, URLError

from ...contracts.llm_transport import (
    codex_cli_failure_code,
    compact_json,
    compose_cached_system_prompt,
    http_llm_headers,
    invoke_codex_cli_structured_json,
    maybe_attach_prompt_cache_key,
    request_structured_json,
)
from ...contracts.structured_outputs import (
    StructuredOutputError,
    prepare_structured_body,
    array_schema,
    strict_object,
    strict_response_format,
    string_array_schema,
    string_schema,
    structured_api_url,
)
from ...contracts.utils import sha256_text
from ..plugin_llm import load_plugin_llm_config
from ..sidecar_maintenance import resolve_claimed_history_triage
from ..unified_history_triage import compact_cli_triage_payload
from ..llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
    active_llm_timeout,
    assert_llm_start_window,
    charge_active_llm_call,
    llm_provider_slot,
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


def normalize_design_domain_and_kind(
    domain: str,
    kind: str,
    *,
    object_level: str = "",
) -> tuple[str, str]:
    """Normalize valid cross-domain (design_domain, object_kind) slips.

    Unknown domains or unknown kinds are returned unchanged so contract
    validation still fails closed on hallucinated enum values.
    """

    if domain not in DESIGN_DOMAINS or kind not in DESIGN_OBJECT_KINDS:
        return domain, kind
    if kind in DESIGN_DOMAIN_OBJECT_KINDS[domain]:
        return domain, kind
    if domain == "product":
        return domain, "product" if object_level == "product" else "feature"
    if domain == "technology":
        if object_level == "framework":
            return domain, "framework"
        if object_level == "child_detail":
            return domain, "module"
        return domain, "system"
    if domain == "art":
        return (
            domain,
            "visual_style" if object_level == "visual_system" else "asset_system",
        )
    return domain, kind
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
    def uses_cli(self) -> bool:
        return self.analyzer is None and load_plugin_llm_config().api_protocol == "codex_cli"

    def __init__(self, analyzer: Analyzer | None = None):
        self.analyzer = analyzer

    def analyze(self, materials: DesignMaterialBundle) -> DesignDetection:
        return self.maintain(materials, self.admit(materials))

    def admit(self, materials: DesignMaterialBundle) -> DesignAdmission:
        admission_payload = material_payload(materials)
        raw_admission = (
            self._analyze(admission_payload)
            if self.analyzer is not None
            else design_admission_json(admission_payload)
        )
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
        raw_notes = (
            self._analyze(note_payload)
            if self.analyzer is not None
            else design_note_maintenance_json(note_payload)
        )
        notes, unchanged_object_keys = validate_note_maintenance(
            raw_notes, materials, bound
        )
        return DesignDetection(
            is_design_activity=True,
            confidence=admission.confidence,
            notes=notes,
            reason=admission.reason,
            admissions=admission.objects,
            unchanged_object_keys=unchanged_object_keys,
        )

    def triage_history_windows(
        self,
        windows: list[dict[str, Any]],
    ) -> list[dict[str, str]]:
        if not windows:
            return []
        selected = windows[:32]
        shortcuts: dict[str, dict[str, str]] = {}
        remaining = selected
        if self.analyzer is None:
            shortcuts, remaining = resolve_claimed_history_triage(
                "design_thinking",
                selected,
            )
            if not remaining:
                return [
                    shortcuts[str(item.get("binding_id", ""))]
                    for item in selected
                ]
        payload = {
            "task": "triage_design_history_windows",
            "operation_id": sha256_text(
                "\n".join(
                    sorted(str(item.get("preview_digest", "")) for item in remaining)
                )
            ),
            "windows": [
                {
                    "binding_id": str(item.get("binding_id", "")),
                    "preview_digest": str(item.get("preview_digest", "")),
                    "preview": item.get("preview", {}),
                }
                for item in remaining
            ],
        }
        raw = (
            self._analyze(payload)
            if self.analyzer is not None
            else design_history_triage_json(payload)
        )
        validated = validate_design_history_triage(raw, remaining)
        if not shortcuts:
            return validated
        by_id = {item["binding_id"]: item for item in validated}
        by_id.update(shortcuts)
        return [by_id[str(item.get("binding_id", ""))] for item in selected]

    def _analyze(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.analyzer is None:
            raise DesignThinkingLLMError("design_analyzer_required")
        timeout = design_llm_timeout_seconds()
        with llm_provider_slot(timeout + 5.0):
            return self.analyzer(payload)


def design_history_triage_json(payload: dict[str, Any]) -> dict[str, Any]:
    return request_design_json(
        system=(
            "你是 shared-context Design Route 的历史窗口筛选器。输入不是完整聊天，而是多个窗口的原生摘要、"
            "首尾少量 user/final 消息和 artifact hints。你的任务只是判断每个窗口是否值得进入昂贵的设计演进深化治理。"
            "relevant：明确讨论产品主要能力、技术系统/框架/跨模块契约或整体美术体系的当前设计、取舍或方向变化；"
            "rejected：可以明确判断为普通问答、一次性任务、机械实现/测试流水、用户画像或与设计演进无关；"
            "uncertain：预览不足但可能包含持久设计对象。误拒绝的代价高，所以不能确认无关时必须 uncertain。"
            "不要总结完整方案，不要推断归属，不要输出隐藏思维链。"
            "将全部输入窗口的结果合在唯一一份 JSON 对象的 results 数组中，禁止追加第二份 JSON 对象。"
        ),
        task="triage_design_history_windows",
        schema=design_history_triage_response_schema(payload),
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
            "临时草稿（如标有 [WIP]/[临时]/[草稿]/status: draft、或策划仍在频繁推翻的未定稿头脑风暴）以及仅表达“某未落地想法取消/不要了”的零碎对话必须 rejected，不得为废稿创建持久设计对象。"
            "面向开发者的 Codex/Cursor/Claude skill、开发守门 Agent、代码审查或测试评测工具、个人开发工作流也默认 rejected；"
            "只有材料明确证明该对象本身是交付给最终用户使用的产品能力时，才可按其产品设计重新判断，不能因为它服务当前项目开发就准入。"
            "单个路由、页面、组件、动画、图标加载或已经收束的边缘功能也不能仅因长期存在而独立准入；"
            "应给出 parent_object_key 并作为父对象证据，只有改变主要能力、跨模块边界或高影响稳定契约时 standalone_value 才能为 high。"
            "必须严格区分「组成型子功能（Part-Of）」与「基于通用框架构建的独立玩法/业务功能（Built-On-Framework）」："
            "如果父对象本身是一个具体功能（如沙场交互、衣柜躲藏），其内部子交互/子步骤是组成该功能的一部分，应归入父对象，不另建顶层对象；"
            "但如果父对象是一个通用底层框架、规则引擎或词缀容器（如无限流规则系统/词缀框架），它承载各种独立业务而不由这些具体业务组建而成，"
            "则运行在该框架之上的独立玩法模式、独立事件或独立产品功能（拥有自身完整玩法规则、体验目标、状态流转或独立落地方案/OpenSpec 规格）"
            "必须作为独立设计对象准入（standalone_value=high，object_level=capability 或 system，优先 product/feature 或 technology/system），"
            "可用 parent_object_key 指向底层框架，严禁因为复用了通用框架就驳回为局部细节（child_detail）或拒绝准入。"
            "同一产品下允许同时存在不同层级的正式对象：产品对象回答价值与产品闭环，架构对象回答整体实现边界，"
            "子系统对象回答局部职责与稳定接口。它们应通过 parent_object_key 建立 Product→Architecture→Subsystem 层级，"
            "不能因为共享产品名或共同提到若干模块就合并；反过来，同一层级、同一未来问题且没有独立边界的近义对象必须匹配既有对象。"
            "先判断对象是否在本次任务结束后仍会被维护，再判断其独立检索价值、信息半衰期和上层设计影响。"
            "source workspace、session cwd、repo fingerprint 和讨论稿保存路径只说明材料从哪里读取或在哪里孵化，不能单独证明对象属于该 workspace；"
            "只有材料中明确的产品/项目归属陈述、已有 Note、真实受治理 artifact 或稳定模块 identity（如讨论当前项目特有的具体业务模块/类名/玩法系统/双端状态机与协议边界，且无通用/跨项目反向声明）才能 bound；主题相似不能建立归属。"
            "如果材料明确说对象是通用能力、适用于任何项目、不要求具体项目、属于另一个产品，必须输出 cross_scope + unbound；"
            "当前 workspace、repo 或临时 plan 文档不能覆盖这种反向证据。"
            "归属不明但对象和设计价值明确时输出 unbound，不要猜 project。不要生成完整 Note，不要输出隐藏思维链。只能输出严格 JSON。"
        ),
        task="admit_persistent_design_objects",
        schema=design_admission_response_schema(),
        rules={
            "persistent_object": "X 必须是产品/主要能力、技术系统/框架/跨模块约束或整体美术风格，不是本次要产出的文档。",
            "future_question": "应能支持当前 X 怎么设计、为什么这么设计、X 中 Y 为什么改动至少一个未来问题。",
            "standalone_gate": "bound/unbound 正式候选必须 object_level 不是 child_detail 且 standalone_value=high；组成型子功能（构成同一具体功能的内部子步骤/局部细节）返回 rejected + insufficient + parent_object_key；基于通用框架/规则容器构建的独立玩法或独立产品功能（有自身完整规则、体验目标或落地方案/OpenSpec 规格）必须独立准入（standalone_value=high），不可因复用通用框架而被驳回。",
            "value_half_life": "低频但跨模块且高影响的稳定契约可通过；开发完成后查询价值很低的边缘功能拒绝。热门的一次性内容仍应拒绝。",
            "binding": "bound 必须选择 allowed_governed_scopes，给出 current_scope 或 existing_scope，并引用对象级 allowed_binding_evidence_refs；cwd/repo/source workspace 本身不是证据。",
            "binding_basis": "新对象只有 explicit_scope_statement、governed_artifact、stable_module_identity 可建立当前 scope；当材料明确涉及当前项目具体业务模块/类/玩法规则/双端状态机且无通用或跨项目反向声明时，应使用 stable_module_identity + source 引用正常 bound，不要无故打入 unbound；已有对象只能以 existing_note 延续原 scope。",
            "domain_kind_contract": "product 只允许 product/feature；technology 只允许 system/framework/module/protocol/data_model；art 只允许 visual_style/asset_system。无法满足时直接 rejected。",
            "new_cross_scope_object": "没有 existing_note 的新对象不能直接绑定非当前且非 owner-private 的 scope；对象有价值时必须 unbound，等待对象级归属证据。",
            "negative_scope_evidence": "通用、跨项目、任何项目均可用、不属于当前项目等明确表述优先级最高，必须 cross_scope + unbound。",
            "incubation_is_not_ownership": "在当前项目选题、讨论或写入 plan/讨论稿，只表示孵化来源；若对象被声明为通用或独立产品，不得绑定当前项目。",
            "unbound": "对象和值明确但归属证据不足或存在跨 scope 证据时 unbound；governed_scope_id 必须留空。",
            "existing": "只有确定是同一持久对象时才匹配已有 Note 或本机候选。",
            "object_hierarchy": "产品、整体架构和子系统可以是三个不同对象；父对象负责上层闭环，子对象摘要必须写清独有职责和不覆盖的边界，并用 parent_object_key 连接。",
            "topic_boundary": "同一讨论可能同时涉及基础能力/通用框架、使用该能力的对象和独立玩法。先分清谁维护通用机制、谁消费能力、谁定义独立玩法。共享底层框架、共享环境、同名目录或别名重合均不足以把独立玩法吞并进通用框架。独立且长期成立的主要能力或具体玩法（Built-On-Framework）必须分别独立准入（可用 parent_object_key 标记所依托的框架）；仅当某部分是单一具体功能的组成部分（Part-Of，如同一功能的内部子步骤或局部参数调整）时，才留在父对象的不同主题下。",
            "same_level_dedup": "同 scope、同层级且回答同一未来问题的近义名称必须复用 existing note/candidate；不得仅换标题创建新对象。",
            "artifact_identity": "若对象由 artifact_identity_candidates 中某个 current governed Artifact 直接承载，必须引用其 relative_path，并原样复用该 Artifact 的 design_domain、object_kind、object_level、standalone_value、parent_object_key、design_object_key 和 canonical_name；聊天只能补充演进，不能给同一当前规范另造对象 key。",
            "pending_candidate_identity": "匹配 pending candidate 时必须原样复制其 design_domain、object_kind、object_level、standalone_value、parent_object_key、object_key 和 canonical_name；新材料只能补充 scope、binding evidence、摘要和别名，不能重命名或重分类既有候选。",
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
            "先找本次材料明确支持的设计结论或新出现的历史依据，再生成 Proposal。把待定提议、讨论中的选项、已经采纳的决定分清；"
            "助手单独建议、实现流水、机械 diff、频繁推翻的临时草稿试探和对已知事实的复述都不足以改变当前方案。若新材料仅表示某功能已取消/废弃/不要了，禁止生成空洞的“该功能不要了”流水账，若无实质替代方案应放入 unchanged_object_keys 或仅以一行简洁标注「状态：已取消/建议归档（原因）」；若没有可追溯的设计增量，"
            "只将该 object_key 放入 unchanged_object_keys。现状未变但出现新的取舍依据时，保留当前设计并补充演进原因。"
            "当前摘要先写该对象独有职责和边界，演进过程保留具体模块、改变之前和之后的行为以及有证据的原因。避免产品、架构和子系统摘要"
            "都重复整套全局组件清单。不要输出隐藏思维链，不要决定权限、发布或 revision。只能输出严格 JSON。"
        ),
        task="maintain_bound_design_notes",
        schema=design_note_response_schema(),
        rules={
            "closed_world": "每个 admitted object 恰好出现在 notes 或 unchanged_object_keys 之一，禁止遗漏、重复或添加其它 key。",
            "existing_note": "只输出已准入的 object_key。工程按此键定位原笔记，禁止指定或修改资源 ID。",
            "summary": "回答当前方案是什么，不写执行日志。",
            "object_boundary": "summary 只保留该对象自身能力、输入输出和稳定边界；上层产品闭环或下层模块只作为关系提及，不展开成重复摘要。",
            "evolution_text": "按稳定职责分组，每组用一行 Markdown 三级标题「### 主题名」。每项一行「- 变更对象｜原方案 → 新方案｜原因或取舍」。缺少旧方案时标注新增或沿用，缺少原因时说明未记录。仅在有明确承接证据时把同一规则的变化按前后排列，跨主题依赖只简述一次。区分生效、试验、撤销和待定，去掉本轮、随后等无依据的时序词，不重复已知结论。",
            "evidence_ordering": "同一 source 的 cursor 是硬顺序；不同窗口的时间只作提示。较旧材料晚到时可以补充演进，但不能无明确替代或恢复语义回退 existing Note 的当前摘要；无法判断先后时保留并行或冲突，不按任务领取顺序覆盖。",
            "evidence": "只能引用 input_chunks 给出的 source_id 和 cursor 范围。",
            "artifacts": "只能引用 allowed_artifact_refs。",
            "privacy": "不要输出绝对路径、聊天原文大段摘抄、密钥、思维链或内部 locator。",
        },
        payload=payload,
    )


def design_artifact_batch_json(payload: dict[str, Any]) -> dict[str, Any]:
    return request_design_json(
        system=(
            "你是 shared-context 本机 Design Artifact 批量分类与父对象分组器。输入是一批由 Agent 实际创建、修改或删除的 Markdown 候选。"
            "对每个 observation_id 恰好输出一个结果。先在整批文档和 known_parent_objects 中识别共同上层对象，再决定 standalone_resource、parent_member 或 reject。"
            "known_evolution_objects 是此前从聊天中形成的设计演进对象；只有当前文档与其中某项确定描述同一个设计对象时，"
            "才原样填写 matched_evolution_resource_id，否则必须留空。不能只凭共同产品名、标题前缀或少量词重合绑定。"
            "产品/主要能力、独立玩法模式、系统/框架/跨模块约束、稳定高影响契约和整体视觉系统可以 standalone；"
            "同一具体功能内部的组成型子文档（如某功能的 01-需求对齐/02-技术方案/03-任务拆解、或某个独立玩法的配套 proposal/sub-spec）、"
            "单个路由、页面、组件、动画、图标、局部维护方案默认 parent_member。"
            "注意区分「组成型子文档（Part-Of）」与「挂载在通用框架上的独立玩法/功能（Built-On-Framework）」："
            "基于通用规则框架/词缀容器开发的独立玩法或独立事件功能，应将每个独立玩法自身作为独立设计对象（其主落地方案或主设计文档为 standalone_resource，"
            "该玩法自身其余配套文档作为 parent_member 指向该玩法自身的 parent_object_key），严禁把多个互不相同的独立玩法全部折叠为底层通用框架的 parent_member。"
            "普通 README、会议记录、分享/汇报、执行日志、临时 TODO、仅描述代码改动的文档 reject。"
            "Codex/Cursor/Claude skill、开发守门 Agent、代码审查或测试评测工具、个人开发工作流也默认 reject；只有文档明确证明其本身是最终用户产品能力时才重新判断。"
            "parent_member 必须给出稳定 parent_object_key、父对象名称和局部摘要；standalone 必须 standalone_value=high；不得决定权限或 official 状态。"
            "不输出正文摘录、绝对路径或思维链，只输出严格 JSON。"
        ),
        task="batch_classify_and_group_agent_modified_design_artifacts",
        schema=strict_object(
            {
                "results": array_schema(
                    design_artifact_item_response_schema(
                        include_observation_id=True,
                    )
                )
            }
        ),
        rules={
            "closed_world": "results 必须覆盖 documents 中每个 observation_id，不能新增 id。",
            "single_outcome": "artifact_disposition 是唯一分类结论，不要额外输出 is_design_artifact 等平行布尔字段。",
            "domain_kind_contract": "必须严格遵守域与类型配对：product 只能配 product 或 feature；technology 只能配 system/framework/module/protocol/data_model；art 只能配 visual_style/asset_system。严禁跨领域混配（如 product 配 system 或 technology 配 feature）。",
            "group_first": "同一具体功能或同一独立玩法内部的多个拆分文档（如 README + 01/02/03 方案拆解，或某个玩法的 01-落地方案 + proposal/design/specs 子文档）应以该功能/玩法自身作为父对象归组（主方案 standalone_resource，其余拆分文档 parent_member 指向该功能/玩法自身的 parent_object_key）；但基于同一通用底层框架/规则容器的多个彼此独立的业务玩法，不得全部折叠到通用框架下，每个独立玩法应各自作为独立 standalone_resource。",
            "half_life": "开发完成后查询价值低且不约束上层边界的局部功能不能 standalone。",
            "current_state": "summary 描述实际方案，不描述 AI 编辑过程。",
            "evolution_binding": "matched_evolution_resource_id 只能从 known_evolution_objects.resource_id 精确选择；parent_member 和 reject 必须留空。",
            "scope": "明确为通用、跨项目或另一产品时 cross_scope，不能仅凭当前 workspace 覆盖。",
            "privacy": "不输出绝对路径、长正文、密钥或思维链。",
        },
        payload=payload,
    )


def design_history_triage_response_schema(
    payload: dict[str, Any],
) -> dict[str, Any]:
    del payload
    return strict_object(
        {
            "results": array_schema(
                strict_object(
                    {
                        "binding_id": string_schema(),
                        "preview_digest": string_schema(),
                        "decision": string_schema(
                            enum=["relevant", "rejected", "uncertain"]
                        ),
                        "reason": string_schema(),
                    }
                )
            )
        }
    )


def design_evidence_range_response_schema() -> dict[str, Any]:
    return strict_object(
        {
            "source_id": string_schema(),
            "cursor_from": {"type": "integer"},
            "cursor_to": {"type": "integer"},
        }
    )


def design_admission_response_schema() -> dict[str, Any]:
    return strict_object(
        {
            "confidence": {"type": "number"},
            "reason": string_schema(),
            "objects": array_schema(
                strict_object(
                    {
                        "binding_status": string_schema(
                            enum=sorted(DESIGN_BINDING_STATES)
                        ),
                        "design_domain": string_schema(
                            enum=sorted(DESIGN_DOMAINS)
                        ),
                        "object_kind": string_schema(
                            enum=sorted(DESIGN_OBJECT_KINDS)
                        ),
                        "object_level": string_schema(
                            enum=sorted(DESIGN_OBJECT_LEVELS)
                        ),
                        "standalone_value": string_schema(
                            enum=sorted(DESIGN_STANDALONE_VALUES)
                        ),
                        "parent_object_key": string_schema(),
                        "object_key": string_schema(),
                        "canonical_name": string_schema(),
                        "aliases": string_array_schema(),
                        "persistence_reason": string_schema(),
                        "design_value_summary": string_schema(),
                        "governed_scope_type": string_schema(
                            enum=["", *sorted(DESIGN_SCOPE_TYPES)]
                        ),
                        "governed_scope_id": string_schema(),
                        "scope_relation": string_schema(
                            enum=sorted(DESIGN_SCOPE_RELATIONS)
                        ),
                        "binding_basis": array_schema(
                            string_schema(
                                enum=sorted(DESIGN_BINDING_BASES)
                            )
                        ),
                        "matched_resource_id": string_schema(),
                        "matched_candidate_id": string_schema(),
                        "binding_evidence_refs": string_array_schema(),
                        "artifact_refs": string_array_schema(),
                        "evidence_ranges": array_schema(
                            design_evidence_range_response_schema()
                        ),
                        "missing_binding_evidence": string_schema(),
                        "rejection_reason": string_schema(),
                        "confidence": {"type": "number"},
                    }
                )
            ),
        }
    )


def design_note_response_schema() -> dict[str, Any]:
    return strict_object(
        {
            "unchanged_object_keys": string_array_schema(),
            "notes": array_schema(
                strict_object(
                    {
                        "object_key": string_schema(),
                        "subject": string_schema(),
                        "summary": string_schema(),
                        "evolution_text": string_schema(),
                        "artifact_refs": string_array_schema(),
                        "evidence_ranges": array_schema(
                            design_evidence_range_response_schema()
                        ),
                        "tags": string_array_schema(),
                        "intents": string_array_schema(),
                        "module_terms": string_array_schema(),
                        "confidence": {"type": "number"},
                    }
                )
            )
        }
    )


def design_artifact_item_response_schema(
    *,
    include_observation_id: bool = False,
) -> dict[str, Any]:
    properties: dict[str, dict[str, Any]] = {
        "artifact_disposition": string_schema(
            enum=["standalone_resource", "parent_member", "reject"]
        ),
        "reason": string_schema(),
        "confidence": {"type": "number"},
        "design_domain": string_schema(enum=["", *sorted(DESIGN_DOMAINS)]),
        "object_kind": string_schema(
            enum=["", *sorted(DESIGN_OBJECT_KINDS)]
        ),
        "object_level": string_schema(
            enum=["", *sorted(DESIGN_OBJECT_LEVELS)]
        ),
        "standalone_value": string_schema(
            enum=sorted(DESIGN_STANDALONE_VALUES)
        ),
        "parent_object_key": string_schema(),
        "parent_canonical_name": string_schema(),
        "design_object_key": string_schema(),
        "canonical_name": string_schema(),
        "object_aliases": string_array_schema(),
        "covered_object_keys": string_array_schema(),
        "summary": string_schema(),
        "module_terms": string_array_schema(),
        "tags": string_array_schema(),
        "intents": string_array_schema(),
        "examples": string_array_schema(),
        "document_role": string_schema(
            enum=[
                "current_spec",
                "subsystem_spec",
                "implementation_plan",
                "decision_record",
                "unknown",
            ]
        ),
        "lifecycle_state": string_schema(
            enum=["current", "candidate", "superseded", "unknown"]
        ),
        "scope_relation": string_schema(
            enum=["current_scope", "cross_scope", "unspecified"]
        ),
        "matched_evolution_resource_id": string_schema(),
    }
    if include_observation_id:
        properties = {
            "observation_id": string_schema(),
            **properties,
        }
    return strict_object(properties)


_DESIGN_FAST_TASKS = frozenset(
    {
        "triage_design_history_windows",
        "batch_classify_and_group_agent_modified_design_artifacts",
    }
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
    configured_timeout = design_llm_timeout_seconds(
        config.timeout_seconds,
        cli=config.api_protocol == "codex_cli",
        triage=task == "triage_design_history_windows",
    )
    assert_llm_start_window(configured_timeout + 5.0)
    tier = "fast" if task in _DESIGN_FAST_TASKS else "main"
    model = config.model_for(tier)
    if config.api_protocol == "codex_cli" and task == "triage_design_history_windows":
        payload = compact_cli_triage_payload(payload)
    cached_system = compose_cached_system_prompt(system, rules)
    messages = [
        {"role": "system", "content": cached_system},
        {
            "role": "user",
            "content": compact_json(
                {
                    "task": task,
                    "output_schema_enforced_by_provider": True,
                    "payload": {key: value for key, value in payload.items() if key != "operation_id"},
                }
            ),
        },
    ]
    operation_id = str(payload.get("operation_id", ""))
    if config.api_protocol == "codex_cli":
        try:
            with llm_provider_slot(configured_timeout + 5.0):
                charge_active_llm_call(task, operation_id)
                request_timeout = active_llm_timeout(configured_timeout)
                return invoke_codex_cli_structured_json(
                    task=task,
                    messages=messages,
                    schema=schema,
                    model=model,
                    timeout_seconds=request_timeout,
                    side="plugin",
                    tier=tier,
                )
        except (
            LLMQuotaExceeded,
            LLMDeadlineExceeded,
            LLMStartWindowInsufficient,
        ):
            raise
        except StructuredOutputError as exc:
            raise DesignThinkingLLMError(
                f"{task}_structured_output_invalid:{exc}"
            ) from exc
        except Exception as exc:
            raise DesignThinkingLLMError(
                f"design_llm_request_failed:{codex_cli_failure_code(exc)}"
            ) from exc

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "response_format": strict_response_format(task, schema),
    }
    workspace_hint = str(payload.get("source_workspace_id", "") or "")
    body = maybe_attach_prompt_cache_key(
        body,
        endpoint=config.endpoint,
        cache_key=f"design:{task}:{workspace_hint}" if workspace_hint else f"design:{task}",
    )
    body = prepare_structured_body(config.endpoint, body, config.api_protocol)
    req = request.Request(
        structured_api_url(config.endpoint, config.api_protocol),
        data=compact_json(body).encode("utf-8"),
        headers=http_llm_headers(config.api_key),
        method="POST",
    )
    try:
        with llm_provider_slot(configured_timeout + 5.0):
            charge_active_llm_call(
                task,
                operation_id,
            )
            request_timeout = active_llm_timeout(configured_timeout)
            return request_structured_json(
                req, body, request_timeout, task=task, tier=tier, model=model, transport=config.api_protocol,
                expected_schema=schema if config.api_protocol == "codemaker_hub" else None,
            )
    except HTTPError as exc:
        raise DesignThinkingLLMError(f"design_llm_request_failed:HTTPError:{exc.code}") from exc
    except URLError as exc:
        reason = type(exc.reason).__name__ if getattr(exc, "reason", None) is not None else "unknown"
        raise DesignThinkingLLMError(f"design_llm_request_failed:URLError:{reason}") from exc
    except (
        LLMQuotaExceeded,
        LLMDeadlineExceeded,
        LLMStartWindowInsufficient,
    ):
        raise
    except StructuredOutputError as exc:
        raise DesignThinkingLLMError(
            f"{task}_structured_output_invalid:{exc}"
        ) from exc
    except Exception as exc:
        raise DesignThinkingLLMError(f"design_llm_request_failed:{type(exc).__name__}") from exc


def design_llm_defer_reason(error: Exception) -> str:
    """Return a durable, low-cardinality reason for retryable Design work."""

    if isinstance(error, LLMQuotaExceeded):
        return "llm_quota_exceeded"
    if isinstance(error, LLMDeadlineExceeded):
        return "llm_deadline_exceeded"
    if isinstance(error, LLMStartWindowInsufficient):
        return "llm_start_window_insufficient"
    return f"{type(error).__name__}:{error}"


def design_llm_timeout_seconds(
    plugin_timeout_seconds: float = 8.0, *, cli: bool = False, triage: bool = False,
) -> float:
    """Design governance is background work and must not inherit the interactive LLM timeout."""

    configured = os.environ.get("SHARED_CONTEXT_DESIGN_LLM_TIMEOUT_SECONDS", "").strip()
    if configured:
        try:
            value = float(configured)
        except ValueError:
            value = DESIGN_LLM_TIMEOUT_DEFAULT_SECONDS
    elif cli:
        value = 180.0 if triage else 200.0
    else:
        value = max(DESIGN_LLM_TIMEOUT_DEFAULT_SECONDS, float(plugin_timeout_seconds or 0.0))
    return max(20.0, min(DESIGN_LLM_TIMEOUT_MAX_SECONDS, value))


def material_payload(
    materials: DesignMaterialBundle,
    *,
    task: str = "admit_persistent_design_objects",
    matched_resource_ids: set[str] | None = None,
) -> dict[str, Any]:
    maintaining = matched_resource_ids is not None
    if matched_resource_ids is None:
        note_sources = rank_existing_design_notes(materials, limit=12)
        artifact_sources = rank_artifact_identity_candidates(materials, limit=12)
        pending_candidates = [
            compact_pending_candidate(item) for item in materials.pending_candidates[:20]
        ]
    else:
        note_sources = [
            note for note in materials.existing_notes
            if note.get("resource_id") in matched_resource_ids
        ]
        artifact_sources = []
        pending_candidates = []
    existing_notes: list[dict[str, Any]] = []
    for note in note_sources:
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
            "last_evidence_at": str(note.get("last_evidence_at", "")),
            "evidence_window_start": str(
                note.get("evidence_window_start", "")
            ),
            "evidence_window_end": str(
                note.get("evidence_window_end", "")
            ),
        }
        if maintaining:
            history = str(note.get("evolution_text", ""))
            item["evolution_text"] = history if len(history) <= 6000 else (
                history[:2950] + "\n[中段省略，勿据此推断方案已撤销]\n" + history[-2950:]
            )
            item["evolution_complete"] = len(history) <= 6000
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
    artifact_identity_candidates = [
        {
            "relative_path": str(item.get("relative_path", ""))[:500],
            "design_domain": str(item.get("design_domain", "")),
            "object_kind": str(item.get("object_kind", "")),
            "object_level": str(item.get("object_level", "")),
            "standalone_value": str(item.get("standalone_value", "")),
            "parent_object_key": str(item.get("parent_object_key", ""))[:300],
            "design_object_key": str(item.get("design_object_key", ""))[:300],
            "canonical_name": str(item.get("canonical_name", ""))[:300],
            "object_aliases": string_list(
                item.get("object_aliases"), 12, 120
            ),
            "document_role": str(item.get("document_role", "unknown")),
            "lifecycle_state": str(item.get("lifecycle_state", "unknown")),
            "artifact_member": bool(item.get("artifact_member", False)),
        }
        for item in artifact_sources
        if item.get("relative_path") and item.get("design_object_key")
    ]
    existing_notes.sort(key=lambda item: str(item.get("resource_id", "")))
    artifact_identity_candidates.sort(
        key=lambda item: (str(item.get("relative_path", "")), str(item.get("design_object_key", "")))
    )
    # Place static policy and workspace-stable catalogs BEFORE per-window
    # dynamic chunks so consecutive windows maximize KV prefix cache hits.
    return {
        "task": task,
        "binding_policy": {
            "source_workspace_is_provenance_only": True,
            "session_cwd_is_provenance_only": True,
            "repo_fingerprint_is_provenance_only": True,
            "temporary_plan_document_is_not_ownership": True,
            "explicit_cross_scope_statement_forces_unbound": True,
            "unsafe_bound_output_is_downgraded_locally": True,
        },
        "raw_transcript_will_not_be_published_centrally": True,
        "source_workspace_id": materials.workspace_id,
        "allowed_governed_scopes": materials.governed_scope_candidates[:20],
        "existing_notes": existing_notes,
        "artifact_identity_candidates": artifact_identity_candidates,
        "pending_candidates": pending_candidates,
        "allowed_artifact_refs": artifact_refs,
        "source_binding": materials.source_binding,
        "allowed_binding_evidence_refs": allowed_binding_evidence_refs(materials),
        "local_hook_inbox_retention": any(
            chunk.source.metadata.get("source_kind") == "hook_inbox" for chunk in materials.chunks
        ),
        "coverage": materials.coverage,
        "input_chunks": chunks,
    }


def rank_existing_design_notes(
    materials: DesignMaterialBundle,
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Select semantically relevant Notes instead of truncating storage order.

    The Admission model must see the closest existing identity even after a
    workspace accumulates many objects.  This bounded deterministic ranker is
    intentionally recall-oriented: exact names/keys dominate, token overlap is
    secondary, and workspace locality/revision only break semantic ties.
    """

    query_text = "\n".join(
        item.text
        for chunk in materials.chunks
        for item in chunk.messages
    ).casefold()
    query_units = design_identity_units(query_text)
    ranked: list[tuple[tuple[int, int, float, int, int], int, dict[str, Any]]] = []
    for index, note in enumerate(materials.existing_notes):
        identities = [
            str(note.get("object_key", "")),
            str(note.get("canonical_name", "")),
            str(note.get("subject", "")),
            *[str(item) for item in note.get("aliases", []) if str(item)],
        ]
        normalized_identities = [
            normalize_design_identity_text(item)
            for item in identities
            if normalize_design_identity_text(item)
        ]
        exact_hits = sum(
            1 for item in normalized_identities if len(item) >= 2 and item in normalize_design_identity_text(query_text)
        )
        note_units = design_identity_units(" ".join(identities))
        shared = len(query_units & note_units)
        overlap = shared / max(1, len(note_units))
        current_workspace = int(
            materials.workspace_id
            in {
                str(item)
                for item in note.get("source_workspace_ids", [])
            }
        )
        ranked.append(
            (
                (
                    int(exact_hits > 0),
                    exact_hits,
                    overlap,
                    current_workspace,
                    int(note.get("revision", 0) or 0),
                ),
                -index,
                note,
            )
        )
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in ranked[: max(0, int(limit))]]


def rank_artifact_identity_candidates(
    materials: DesignMaterialBundle,
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Bound current Artifact identities by relevance to this evidence chunk."""

    query_text = "\n".join(
        message.text
        for chunk in materials.chunks
        for message in chunk.messages
    )
    normalized_query = normalize_design_identity_text(query_text)
    query_units = design_identity_units(query_text)
    ranked: list[
        tuple[tuple[int, int, float, int], int, dict[str, Any]]
    ] = []
    for index, value in enumerate(materials.artifact_hints):
        identities = [
            str(value.get("canonical_name", "")),
            str(value.get("design_object_key", "")),
            *[
                str(item)
                for item in value.get("object_aliases", [])
                if str(item)
            ],
            *[
                str(item)
                for item in value.get("module_terms", [])
                if str(item)
            ],
        ]
        normalized = [
            normalize_design_identity_text(item)
            for item in identities
            if normalize_design_identity_text(item)
        ]
        exact = sum(
            1
            for item in normalized
            if len(item) >= 4 and item in normalized_query
        )
        units = design_identity_units(" ".join(identities))
        shared = len(query_units & units)
        overlap = shared / max(1, len(units))
        current = int(
            str(value.get("lifecycle_state", "")) == "current"
            or str(value.get("document_role", "")) == "current_spec"
        )
        ranked.append(
            ((exact, shared, overlap, current), -index, dict(value))
        )
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in ranked[: max(0, int(limit))]]


def normalize_design_identity_text(value: Any) -> str:
    return re.sub(
        r"[^0-9a-z\u3400-\u9fff]+",
        "",
        str(value).casefold(),
    )


def design_identity_units(value: Any) -> set[str]:
    text = str(value).casefold()
    units = set(re.findall(r"[a-z0-9_+#.-]{2,}", text))
    for segment in re.findall(r"[\u3400-\u9fff]+", text):
        if len(segment) == 1:
            units.add(segment)
            continue
        units.update(
            segment[index : index + 2]
            for index in range(len(segment) - 1)
        )
    return units


def note_maintenance_payload(
    materials: DesignMaterialBundle,
    admitted_objects: list[DesignObjectCandidate],
) -> dict[str, Any]:
    admitted_ids = {
        item.matched_resource_id
        for item in admitted_objects
        if item.matched_resource_id
    }
    payload = material_payload(
        materials,
        task="maintain_bound_design_notes",
        matched_resource_ids=admitted_ids,
    )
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
    confidence = bounded_float(raw.get("confidence"))
    reason = clean_string(raw.get("reason"))[:500]
    raw_objects = raw.get("objects", [])
    if not isinstance(raw_objects, list):
        raise DesignThinkingLLMError("design_admission_objects_array_required")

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
    artifact_hints_by_path = {
        str(item.get("relative_path", "")): item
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
    deterministically_downgraded = False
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
        aliases = string_list(item.get("aliases"), 12, 120)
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
        if matched_candidate_id and status != "rejected":
            # A matched durable candidate is an exact identity reference, not
            # a suggestion that the model may rename or reclassify.  New
            # evidence may promote its binding and enrich its description,
            # while the locally persisted object identity remains canonical.
            pending = known_candidates[matched_candidate_id]
            pending_domain = clean_string(pending.get("design_domain"))
            pending_kind = clean_string(pending.get("object_kind"))
            pending_object_level = clean_string(
                pending.get("object_level")
            )
            pending_standalone_value = clean_string(
                pending.get("standalone_value")
            )
            pending_parent_object_key = normalize_design_object_key(
                pending.get("parent_object_key")
            )
            pending_raw_object_key = clean_string(
                pending.get("object_key")
            )
            pending_object_key = normalize_design_object_key(
                pending_raw_object_key
            )
            pending_canonical_name = clean_string(
                pending.get("canonical_name")
            )[:300]
            if (
                pending_domain not in DESIGN_DOMAINS
                or pending_kind not in DESIGN_OBJECT_KINDS
                or pending_kind not in DESIGN_DOMAIN_OBJECT_KINDS[
                    pending_domain
                ]
                or pending_object_level not in DESIGN_OBJECT_LEVELS
                or pending_standalone_value not in DESIGN_STANDALONE_VALUES
                or not pending_raw_object_key
                or not pending_object_key
            ):
                raise DesignThinkingLLMError(
                    "matched_unbound_candidate_identity_invalid"
                )
            domain = pending_domain
            kind = pending_kind
            object_level = pending_object_level
            standalone_value = pending_standalone_value
            parent_object_key = pending_parent_object_key
            raw_object_key = pending_raw_object_key
            object_key = pending_object_key
            aliases = list(
                dict.fromkeys(
                    [
                        *string_list(pending.get("aliases"), 12, 120),
                        *aliases,
                        *(
                            [canonical_name]
                            if canonical_name
                            and canonical_name != pending_canonical_name
                            else []
                        ),
                    ]
                )
            )[:12]
            canonical_name = pending_canonical_name or canonical_name
        evidence = validate_evidence_ranges(item.get("evidence_ranges"), ranges)
        artifacts = [value for value in string_list(item.get("artifact_refs"), 50, 500) if value in allowed_artifacts]
        authoritative_artifact = authoritative_artifact_identity(
            artifacts,
            artifact_hints_by_path,
        )
        if (
            authoritative_artifact is not None
            and status != "rejected"
            and not matched_resource_id
            and not matched_candidate_id
        ):
            # A current governed design document is authoritative for the
            # object it specifies.  The conversation contributes rationale
            # and evolution evidence, but cannot mint a second identity for
            # the same current specification.
            domain = str(authoritative_artifact["design_domain"])
            kind = str(authoritative_artifact["object_kind"])
            object_level = str(authoritative_artifact["object_level"])
            standalone_value = str(
                authoritative_artifact["standalone_value"]
            )
            parent_object_key = normalize_design_object_key(
                authoritative_artifact.get("parent_object_key")
            )
            raw_object_key = str(
                authoritative_artifact["design_object_key"]
            )
            object_key = normalize_design_object_key(raw_object_key)
            artifact_name = clean_string(
                authoritative_artifact.get("canonical_name")
            )[:300]
            aliases = list(
                dict.fromkeys(
                    [
                        *string_list(
                            authoritative_artifact.get(
                                "object_aliases"
                            ),
                            12,
                            120,
                        ),
                        *aliases,
                        *(
                            [canonical_name]
                            if canonical_name
                            and canonical_name != artifact_name
                            else []
                        ),
                    ]
                )
            )[:12]
            canonical_name = artifact_name or canonical_name
        binding_refs = string_list(item.get("binding_evidence_refs"), 30, 700)
        invalid_binding_refs = [value for value in binding_refs if value not in allowed_refs]
        if invalid_binding_refs and status != "bound":
            raise DesignThinkingLLMError("binding_evidence_not_in_materials")
        binding_refs = [value for value in binding_refs if value in allowed_refs]

        if status != "rejected":
            if domain not in DESIGN_DOMAINS:
                raise DesignThinkingLLMError("design_domain_invalid")
            if kind not in DESIGN_OBJECT_KINDS:
                raise DesignThinkingLLMError("design_object_kind_invalid")
            if kind not in DESIGN_DOMAIN_OBJECT_KINDS[domain]:
                # The provider schema can constrain each enum independently,
                # but this cross-field relation is an engineering invariant.
                # A mismatched pair has no safe canonical identity, so reject
                # this object deterministically instead of retrying the same
                # model output for days.
                status = "rejected"
                rejection_reason = (
                    rejection_reason
                    or "design_domain 与 object_kind 不符合确定性映射，已拒绝进入设计治理。"
                )
                binding_refs = []
                artifacts = []
                matched_resource_id = ""
                matched_candidate_id = ""
                deterministically_downgraded = True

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
                    (
                        status,
                        scope_type,
                        scope_id,
                        scope_relation,
                        binding_basis,
                        binding_refs,
                        matched_resource_id,
                        missing_binding,
                    ) = unsafe_binding_downgrade(
                        "新对象缺少当前 workspace、owner-private 或 existing Note 的归属证据，已在本机降级。"
                    )
                    scope_ref = ""
                    scope_acl_version = 0
                    scope_lifecycle_epoch = 0
                    deterministically_downgraded = True

            if status == "bound" and (
                invalid_binding_refs
                or not validate_object_binding_contract(
                    scope_relation=scope_relation,
                    binding_basis=binding_basis,
                    binding_refs=binding_refs,
                    artifact_refs=artifacts,
                    matched_resource_id=matched_resource_id,
                )
            ):
                status, scope_type, scope_id, scope_relation, binding_basis, binding_refs, matched_resource_id, missing_binding = unsafe_binding_downgrade(
                    "材料来源与对象归属没有分离，缺少明确产品、artifact 或模块 identity，已在本机降级。"
                )
                scope_ref = ""
                scope_acl_version = 0
                scope_lifecycle_epoch = 0
                deterministically_downgraded = True

        objects.append(
            DesignObjectCandidate(
                binding_status=status,
                design_domain=domain,
                object_kind=kind,
                object_key=object_key,
                canonical_name=canonical_name,
                aliases=aliases,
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
    if deterministically_downgraded and "本机确定性降级" not in reason:
        reason = f"{reason}；本机确定性降级了不满足对象级准入契约的结果".strip("；")
    return DesignAdmission(confidence=confidence, objects=objects, reason=reason)


def authoritative_artifact_identity(
    artifact_refs: list[str],
    artifact_hints_by_path: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Return one unambiguous standalone current Artifact identity."""

    candidates: dict[tuple[str, str, str], dict[str, Any]] = {}
    for artifact_ref in artifact_refs:
        value = artifact_hints_by_path.get(artifact_ref)
        if not isinstance(value, Mapping):
            continue
        if bool(value.get("artifact_member", False)):
            continue
        key = normalize_design_object_key(
            value.get("design_object_key")
        )
        domain = clean_string(value.get("design_domain"))
        kind = clean_string(value.get("object_kind"))
        object_level = clean_string(value.get("object_level"))
        standalone_value = clean_string(value.get("standalone_value"))
        lifecycle_state = clean_string(value.get("lifecycle_state"))
        document_role = clean_string(value.get("document_role"))
        if (
            not key
            or domain not in DESIGN_DOMAINS
            or kind not in DESIGN_OBJECT_KINDS
            or kind not in DESIGN_DOMAIN_OBJECT_KINDS[domain]
            or object_level not in DESIGN_OBJECT_LEVELS
            or object_level == "child_detail"
            or standalone_value != "high"
            or lifecycle_state not in {"current", "unknown"}
            or document_role
            not in {
                "current_spec",
                "subsystem_spec",
                "decision_record",
                "unknown",
            }
        ):
            continue
        candidates[(domain, kind, key)] = dict(value)
    if len(candidates) != 1:
        return None
    return next(iter(candidates.values()))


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


def validate_note_maintenance(
    raw: dict[str, Any],
    materials: DesignMaterialBundle,
    admitted_objects: list[DesignObjectCandidate],
) -> tuple[list[DesignNoteCandidate], frozenset[str]]:
    raw_notes = raw.get("notes", [])
    if not isinstance(raw_notes, list):
        raise DesignThinkingLLMError("design_notes_array_required")
    admitted = {item.object_key: item for item in admitted_objects}
    raw_unchanged = raw.get("unchanged_object_keys", [])
    if not isinstance(raw_unchanged, list):
        raise DesignThinkingLLMError("design_unchanged_objects_array_required")
    unchanged: set[str] = set()
    for object_key in raw_unchanged:
        if (
            not isinstance(object_key, str)
            or object_key not in admitted
            or object_key in unchanged
        ):
            raise DesignThinkingLLMError("design_unchanged_object_not_admitted")
        unchanged.add(object_key)
    allowed_artifacts = {
        str(item.get("relative_path", ""))
        for item in materials.artifact_hints
        if item.get("relative_path")
    }
    ranges = {chunk.source.source_id: (chunk.cursor_from, chunk.cursor_to) for chunk in materials.chunks}
    notes: list[DesignNoteCandidate] = []
    seen = set(unchanged)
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
        evidence = validate_evidence_ranges(item.get("evidence_ranges"), ranges)
        artifacts = [value for value in string_list(item.get("artifact_refs"), 50, 500) if value in allowed_artifacts]
        notes.append(
            DesignNoteCandidate(
                subject=subject,
                summary=summary,
                evolution_text=evolution,
                matched_resource_id=admission.matched_resource_id,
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
    if seen != set(admitted):
        raise DesignThinkingLLMError("design_outcome_required_for_each_admitted_object")
    return notes, frozenset(unchanged)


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
