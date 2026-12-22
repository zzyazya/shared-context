from __future__ import annotations

import json
import os
from typing import Any, Callable, Mapping, Sequence
from urllib import request
from urllib.error import HTTPError, URLError

from ...contracts.llm_transport import (
    compact_json,
    invoke_codex_cli_structured_json,
    maybe_attach_prompt_cache_key,
    request_structured_json,
)
from ...contracts.public_project_work import (
    catalog_patch_allowed_fields,
    catalog_proposal_formal_missing_fields,
    catalog_proposal_missing_fact,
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
from ..llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
    active_llm_timeout,
    assert_llm_start_window,
    charge_active_llm_call,
    llm_provider_slot,
)
from ..plugin_llm import load_plugin_llm_config
from ..unified_history_triage import resolve_local_triage_shortcuts


Analyzer = Callable[[dict[str, Any]], dict[str, Any]]
PROGRESS_LLM_TIMEOUT_DEFAULT_SECONDS = 110.0
PROGRESS_LLM_TIMEOUT_MAX_SECONDS = 110.0
PROGRESS_LLM_MAX_INPUT_BYTES = 64 * 1024
PROGRESS_TRIAGE_MAX_COMPLETION_TOKENS = 4_000
PROGRESS_EFFECT_MAX_COMPLETION_TOKENS = 8_000
MAX_CATALOG_EFFECTS = 16
MAX_WORK_EFFECTS = 24
MAX_HISTORY_WORK_PACKAGE_AFFINITIES = 24

_HISTORY_TRIAGE_TASK = "triage_public_project_work_history"
_CATALOG_ANALYSIS_TASK = "extract_public_project_work_catalog_proposal"
_WORK_ANALYSIS_TASK = "extract_public_project_work_package_contribution"

_HISTORY_TRIAGE_SYSTEM = (
    "你是公共项目工作进度 Route 的历史窗口筛选器。输入只有安全预览和当前成员获权的 Work Package 候选。"
    "你必须先判断窗口实际在做什么，再与候选的 title、aliases、Feature 边界和 goal_and_boundary 对照；"
    "主题词相似、使用相同基础设施、位于同一代码仓库，都不能证明属于同一任务。"
    "Work Package 进度路径的 relevant/uncertain 必须绑定至少一个具体候选；"
    "只有输入 catalog_proposal_authorized=true 且 owner 本人明确表达 Feature/Work Package 的规划、范围、分工或生命周期变化时，"
    "才可用 catalog_proposal_candidate=true 表示仅进入负责人 Catalog Proposal 深化，而且不要求绑定现有 Work Package。"
    "明确讨论另一个 Route、另一个产品或候选外工作的实现进度时不得取得任务 affinity；若同时没有 owner 明确 Catalog 变化则必须 rejected。"
    "assistant final 可作为带 Agent 来源的实施进度报告，"
    "但不能提供 Catalog 授权或正式验证；summary、引用和转述只能提供上下文。"
    "不得输出原始聊天、路径或隐藏思维链。"
)
_HISTORY_TRIAGE_RULES = {
    "closed_world": "每个输入 binding_id 恰好返回一项。",
    "evidence_roles": "owner turn 可提供成员表达；assistant turn 可提示 Agent 实施进度；summary/context-only 不能单独提供事实。",
    "task_binding": "任务进度 relevant/uncertain 必须返回至少一个逐字来自 work_package_candidates 的 matched_work_package_id；不得因 no-op、revision、权限、性能等通用词相似而绑定。",
    "catalog_boundary": "catalog_proposal_candidate 只允许在 catalog_proposal_authorized=true 且 owner_statement 明确表达 Catalog 变化时为 true；Agent 报告、实现细节、候选外任务进度和普通成员表达都不能触发。",
    "closed_result": "rejected 必须同时返回空 matched_work_package_ids 和 catalog_proposal_candidate=false；relevant/uncertain 必须至少闭合一个任务 affinity 或负责人 Catalog Proposal 候选。",
    "other_route": "窗口明确说明正在处理候选外 Route、产品或任务的实现进度时不得绑定现有候选；只有获权 maintainer 的 owner_statement 明确要把它建立或变更为公共 Work Catalog 对象时，才可走 Catalog Proposal 通道，否则必须 rejected。",
}
_CATALOG_ANALYSIS_SYSTEM = (
    "你是公共项目 Work Catalog 的后台 Proposal 抽取器。输入已由工程确认属于当前 public project 且 actor 是 maintainer。"
    "只有 user-authored owner_statement 能提供变更表达；agent_progress_report、summary、引用、粘贴和转述都不能授权 Catalog 变化。"
    "你的输出永远只是 inferred 或 ambiguous Proposal，绝不能声称前台 explicit command。"
    "现有对象 ID 只能从 catalog_candidates 选择；新对象只描述 target_kind 与安全字段，稳定 ID 由工程生成。"
    "模糊时只给一个真正阻塞当前动作的 missing_fact。不要输出聊天原文或思维链。"
)
_CATALOG_ANALYSIS_RULES = {
    "proposal_only": "explicitness 只能 inferred 或 ambiguous。",
    "candidate_bound": "已有对象 ID 必须逐字来自候选集。",
    "closed_patch": "每个 effect 的 set_fields_json 必须是单个 JSON object，只能使用输入 catalog_patch_allowed_fields 中对应 target_kind 的字段。角色必须分别写入 participant_user_ids、coordinator_user_ids、contributor_user_ids、reviewer_user_ids、tester_user_ids 或 acceptance_owner_user_ids，绝不能输出 participant_roles。",
    "formal_catalog_gate": "新 Feature 必须有 goal_and_boundary 和 verification_policy，active Feature 还必须有 primary_owner_user_id；新 Work Package 必须有 goal_and_boundary 和 primary_owner_user_id。缺少任一事实时必须 explicitness=ambiguous，并只输出一个 missing_fact。",
    "complete_set": "同一材料可产生多个互不重复的对象 effect；不得只返回第一项。无安全变化时 effects 为空。",
    "catalog_authority": "agent_progress_report 与 context_only 内容都不能单独触发 contains_project_work_change。",
}
_WORK_ANALYSIS_SYSTEM = (
    "你是公共项目 Work Package 内容增量抽取器。只能在工程提供的 hot Attention 候选内绑定。"
    "候选包含 Work Package 与父 Feature 的目标边界；通用技术词相似不构成任务归属。"
    "material.work_package_affinity_ids 是历史窗口筛选后固定的任务边界；存在时不得绑定边界外对象。"
    "若材料明确在处理另一个 Route、另一个产品或候选目标外工作，必须不输出 effect。"
    "主 text 是认证 user-authored 内容；projected_messages 中 evidence_role=agent_progress_report 的 assistant final "
    "可以独立形成带 Agent 来源标记的实施进度、阻塞、下一步和 completion_claim，"
    "但不能形成 Catalog 变化或 verification_claim；evidence_role=context_only 不能独立形成任何事实。"
    "Agent 声称测试通过时写入 progress_delta，并保留待正式验证语义。不要根据工具、文件数、消息数、耗时或静默推断进度。"
    "开发者完成声明只能 completion_claim=true，中央最高推进 ready_for_verification；你不能输出 done。"
    "若当前 hot contribute 工作暴露真实责任边界变化，promotion 只能是："
    "scope_change_candidate（只建议当前 Work Package 的 goal_and_boundary），或"
    "new_work_package_candidate（只建议同 Feature 的新 title 与 goal_and_boundary）。"
    "不得建议人员、日期、lifecycle、dependency 或 verification 分配。"
    "同一材料可同时命中多个 Work Package，必须完整返回互不重复的 effects；无法明确绑定的对象不输出。"
    "不得输出原始聊天、绝对路径或思维链。"
)
_WORK_ANALYSIS_RULES = {
    "candidate_bound": "feature_id/work_package_id 必须来自同一个候选。",
    "stage_bound": "observed_stage 只能来自候选 planned_stage_ids，无法确认则空字符串。",
    "verification": "owner_statement 或绑定文档中的自然语言测试声称只能放 verification_claim，不能伪造 attestation。",
    "agent_verification": "agent_progress_report 中的测试或验收声称只能作为 progress_delta，verification_claim 必须仅引用 owner_statement 或绑定文档证据。",
    "evidence_binding": "conversation_window 的每个 effect 必须在 evidence_ref_ids 引用 material.evidence_refs 中实际支撑该 effect 的 owner_statement 或 agent_progress_report；context_only ref 不得作为事实依据。",
    "agent_catalog_boundary": "引用 agent_progress_report 的 effect 必须 promotion_kind=stay_in_note。",
    "effective_modes": "候选 attention_modes 已是 Attention 与本人 Participation 的交集；verify-only 只能输出 verification_claim。",
    "scope_match": "每个 effect 必须同时符合候选 goal_and_boundary 与 feature_goal_and_boundary；共享 no-op、revision、权限、性能等实现词不足以证明任务归属。",
    "source_affinity": "material.work_package_affinity_ids 非空时只能输出其中对象；为空时只应使用材料明确点名的候选，不能选择语义最接近项。",
    "promotion": "promotion_title/promotion_goal_and_boundary 只服务受限成员 Catalog Proposal；stay_in_note 时两者必须为空。",
    "complete_set": "不得只返回第一个匹配；没有安全增量时 effects 为空。",
}


class PublicProjectWorkProgressLLMError(RuntimeError):
    pass


def progress_triage_completion_tokens(window_count: int) -> int:
    count = int(window_count)
    if count <= 0:
        raise ValueError("progress_history_triage_window_count_required")
    return min(
        PROGRESS_TRIAGE_MAX_COMPLETION_TOKENS,
        240 + 180 * count,
    )


def progress_history_triage_input_bytes(
    windows: Sequence[Mapping[str, Any]],
    work_package_candidates: Sequence[Mapping[str, Any]],
    catalog_proposal_authorized: bool,
    *,
    model: str | None = None,
) -> int:
    selected_windows = list(windows[:32])
    if not selected_windows:
        return 0
    payload = _history_triage_payload(
        selected_windows,
        work_package_candidates,
        catalog_proposal_authorized,
    )
    return len(
        _progress_request_body_bytes(
            model=(
                load_plugin_llm_config().model_for("fast")
                if model is None
                else model
            ),
            system=_HISTORY_TRIAGE_SYSTEM,
            task=_HISTORY_TRIAGE_TASK,
            schema=history_triage_schema(),
            rules=_HISTORY_TRIAGE_RULES,
            payload=payload,
            max_completion_tokens=progress_triage_completion_tokens(
                len(selected_windows)
            ),
        )
    )


def progress_analysis_input_bytes(
    task: str,
    material: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    *,
    pending_clarifications: Sequence[Mapping[str, Any]] = (),
    model: str | None = None,
) -> int:
    if task == _CATALOG_ANALYSIS_TASK:
        payload = _catalog_analysis_payload(
            material,
            candidates,
            pending_clarifications,
        )
        system = _CATALOG_ANALYSIS_SYSTEM
        schema = catalog_proposals_schema()
        rules = _CATALOG_ANALYSIS_RULES
    elif task == _WORK_ANALYSIS_TASK:
        if pending_clarifications:
            raise ValueError(
                "progress_work_analysis_pending_clarifications_invalid"
            )
        payload = _work_analysis_payload(material, candidates)
        system = _WORK_ANALYSIS_SYSTEM
        schema = work_contributions_schema()
        rules = _WORK_ANALYSIS_RULES
    else:
        raise ValueError("progress_analysis_task_unsupported")
    return len(
        _progress_request_body_bytes(
            model=(load_plugin_llm_config().model if model is None else model),
            system=system,
            task=task,
            schema=schema,
            rules=rules,
            payload=payload,
            max_completion_tokens=PROGRESS_EFFECT_MAX_COMPLETION_TOKENS,
        )
    )


def _history_triage_payload(
    windows: Sequence[Mapping[str, Any]],
    work_package_candidates: Sequence[Mapping[str, Any]],
    catalog_proposal_authorized: bool,
) -> dict[str, Any]:
    # Project-stable fields precede dynamic per-batch windows for KV cache reuse.
    return {
        "task": _HISTORY_TRIAGE_TASK,
        "catalog_proposal_authorized": bool(catalog_proposal_authorized),
        "work_package_candidates": [
            dict(item) for item in work_package_candidates
        ],
        "operation_id": sha256_text(
            "\n".join(
                sorted(
                    str(item.get("preview_digest", ""))
                    for item in windows
                )
            )
        ),
        "windows": [
            {
                "binding_id": str(item.get("binding_id", "")),
                "preview_digest": str(item.get("preview_digest", "")),
                "preview": item.get("preview", {}),
            }
            for item in windows
        ],
    }


def _catalog_analysis_payload(
    material: Mapping[str, Any],
    catalog_candidates: Sequence[Mapping[str, Any]],
    pending_clarifications: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    return {
        "task": _CATALOG_ANALYSIS_TASK,
        "catalog_candidates": [dict(item) for item in catalog_candidates],
        "pending_clarifications": [
            dict(item) for item in pending_clarifications
        ],
        "operation_id": _required_progress_operation_id(material),
        "material": dict(material),
    }


def _work_analysis_payload(
    material: Mapping[str, Any],
    attention_candidates: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    return {
        "task": _WORK_ANALYSIS_TASK,
        "attention_candidates": [
            dict(item) for item in attention_candidates
        ],
        "operation_id": _required_progress_operation_id(material),
        "material": dict(material),
    }


def _required_progress_operation_id(material: Mapping[str, Any]) -> str:
    operation_id = material.get("operation_id")
    if (
        not isinstance(operation_id, str)
        or not operation_id
        or operation_id != operation_id.strip()
    ):
        raise ValueError("progress_llm_operation_id_required")
    return operation_id


class PublicProjectWorkProgressLLM:
    def __init__(self, analyzer: Analyzer | None = None):
        self.analyzer = analyzer

    def triage_history_windows(
        self,
        windows: list[dict[str, Any]],
        work_package_candidates: Sequence[Mapping[str, Any]],
        catalog_proposal_authorized: bool,
    ) -> list[dict[str, Any]]:
        if not windows:
            return []
        selected_windows = windows[:32]
        rejected_shortcuts: dict[str, dict[str, Any]] = {}
        remaining = selected_windows
        if self.analyzer is None:
            shortcuts, leftovers = resolve_local_triage_shortcuts(
                "public_project_work_progress",
                selected_windows,
            )
            # Only short-circuit deterministic/unified rejections so relevant/uncertain
            # windows still run work_package_candidate selection.
            remaining = []
            for item in selected_windows:
                bid = str(item.get("binding_id", ""))
                hit = shortcuts.get(bid)
                if hit is not None and hit.get("decision") == "rejected":
                    rejected_shortcuts[bid] = {
                        "binding_id": bid,
                        "preview_digest": str(item.get("preview_digest", "")),
                        "decision": "rejected",
                        "candidate_work_package_ids": [],
                        "catalog_proposal_needed": False,
                        "reason": str(hit.get("reason", "unified_triage_rejected")),
                    }
                else:
                    remaining.append(item)
            if not remaining:
                return [
                    rejected_shortcuts[str(item.get("binding_id", ""))]
                    for item in selected_windows
                ]
        payload = _history_triage_payload(
            remaining,
            work_package_candidates,
            catalog_proposal_authorized,
        )
        raw = self._invoke(
            payload,
            system=_HISTORY_TRIAGE_SYSTEM,
            schema=history_triage_schema(),
            rules=_HISTORY_TRIAGE_RULES,
            max_completion_tokens=progress_triage_completion_tokens(
                len(remaining)
            ),
        )
        validated = validate_history_triage(
            raw,
            remaining,
            work_package_candidates,
            catalog_proposal_authorized,
        )
        if not rejected_shortcuts:
            return validated
        by_id = {str(item["binding_id"]): item for item in validated}
        by_id.update(rejected_shortcuts)
        return [by_id[str(item.get("binding_id", ""))] for item in selected_windows]

    def extract_catalog_proposals(
        self,
        *,
        material: Mapping[str, Any],
        catalog_candidates: Sequence[Mapping[str, Any]],
        pending_clarifications: Sequence[Mapping[str, Any]] = (),
    ) -> list[dict[str, Any]]:
        payload = _catalog_analysis_payload(
            material,
            catalog_candidates,
            pending_clarifications,
        )
        raw = self._invoke(
            payload,
            system=_CATALOG_ANALYSIS_SYSTEM,
            schema=catalog_proposals_schema(),
            rules=_CATALOG_ANALYSIS_RULES,
            max_completion_tokens=PROGRESS_EFFECT_MAX_COMPLETION_TOKENS,
        )
        return validate_catalog_extractions(raw, catalog_candidates)

    def extract_work_package_contributions(
        self,
        *,
        material: Mapping[str, Any],
        attention_candidates: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        payload = _work_analysis_payload(material, attention_candidates)
        raw = self._invoke(
            payload,
            system=_WORK_ANALYSIS_SYSTEM,
            schema=work_contributions_schema(),
            rules=_WORK_ANALYSIS_RULES,
            max_completion_tokens=PROGRESS_EFFECT_MAX_COMPLETION_TOKENS,
        )
        return validate_work_extractions(raw, attention_candidates)

    def _invoke(
        self,
        payload: dict[str, Any],
        *,
        system: str,
        schema: dict[str, Any],
        rules: Mapping[str, Any],
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        if self.analyzer is not None:
            request_bytes = _progress_request_body_bytes(
                model=load_plugin_llm_config().model,
                system=system,
                task=str(payload["task"]),
                schema=schema,
                rules=rules,
                payload=payload,
                max_completion_tokens=max_completion_tokens,
            )
            _require_progress_input_budget(request_bytes)
            timeout = progress_llm_timeout_seconds()
            assert_llm_start_window(timeout + 5.0)
            with llm_provider_slot(timeout + 5.0):
                charge_active_llm_call(
                    str(payload.get("task", "public_project_work_progress")),
                    str(payload.get("operation_id", "")),
                )
                return self.analyzer(payload)
        return request_progress_json(
            system=system,
            task=str(payload["task"]),
            schema=schema,
            rules=dict(rules),
            payload=payload,
            max_completion_tokens=max_completion_tokens,
        )


def history_triage_schema() -> dict[str, Any]:
    return strict_object(
        {
            "results": array_schema(
                strict_object(
                    {
                        "binding_id": string_schema(),
                        "preview_digest": string_schema(),
                        "decision": string_schema(
                            enum=["relevant", "uncertain", "rejected"]
                        ),
                        "matched_work_package_ids": string_array_schema(),
                        "catalog_proposal_candidate": {"type": "boolean"},
                        "reason": string_schema(),
                    }
                )
            )
        }
    )


def catalog_proposal_effect_schema() -> dict[str, Any]:
    return strict_object(
        {
            "target_kind": string_schema(
                enum=["workstream", "feature", "work_package"]
            ),
            "workstream_id": string_schema(),
            "feature_id": string_schema(),
            "work_package_id": string_schema(),
            "change_kind": string_schema(enum=["upsert", "patch"]),
            "set_fields_json": string_schema(),
            "explicitness": string_schema(enum=["inferred", "ambiguous"]),
            "missing_fact": string_schema(),
            "risk_flags": string_array_schema(),
        }
    )


def catalog_proposals_schema() -> dict[str, Any]:
    return strict_object(
        {
            "effects": {
                **array_schema(catalog_proposal_effect_schema()),
                "maxItems": MAX_CATALOG_EFFECTS,
            }
        }
    )


def work_contribution_effect_schema() -> dict[str, Any]:
    return strict_object(
        {
            "matched_feature_id": string_schema(),
            "matched_work_package_id": string_schema(),
            "observed_stage": string_schema(),
            "understanding_delta": string_schema(),
            "approach_delta": string_schema(),
            "execution_plan_delta": string_schema(),
            "progress_delta": string_schema(),
            "blocker_delta": string_schema(),
            "next_action_delta": string_schema(),
            "completion_claim": {"type": "boolean"},
            "verification_claim": string_schema(),
            "evidence_ref_ids": string_array_schema(),
            "promotion_kind": string_schema(
                enum=[
                    "stay_in_note",
                    "new_work_package_candidate",
                    "scope_change_candidate",
                ]
            ),
            "promotion_title": string_schema(),
            "promotion_goal_and_boundary": string_schema(),
            "risk_flags": string_array_schema(),
        }
    )


def work_contributions_schema() -> dict[str, Any]:
    return strict_object(
        {
            "effects": {
                **array_schema(work_contribution_effect_schema()),
                "maxItems": MAX_WORK_EFFECTS,
            }
        }
    )


def validate_history_triage(
    raw: Mapping[str, Any],
    windows: Sequence[Mapping[str, Any]],
    work_package_candidates: Sequence[Mapping[str, Any]],
    catalog_proposal_authorized: bool,
) -> list[dict[str, Any]]:
    expected = {
        str(item.get("binding_id", "")): str(item.get("preview_digest", ""))
        for item in windows
    }
    if not expected or "" in expected:
        raise PublicProjectWorkProgressLLMError("progress_history_triage_input_invalid")
    values = raw.get("results")
    if not isinstance(values, list) or len(values) != len(expected):
        raise PublicProjectWorkProgressLLMError("progress_history_triage_count_invalid")
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    allowed_work_package_ids = {
        str(item.get("work_package_id", ""))
        for item in work_package_candidates
        if str(item.get("work_package_id", ""))
    }
    for item in values:
        if not isinstance(item, Mapping):
            raise PublicProjectWorkProgressLLMError("progress_history_triage_item_invalid")
        binding_id = clean_text(item.get("binding_id"), 192)
        preview_digest = clean_text(item.get("preview_digest"), 96)
        decision = clean_text(item.get("decision"), 32).casefold()
        reason = clean_text(item.get("reason"), 1000)
        matched_work_package_ids = clean_string_list(
            item.get("matched_work_package_ids"),
            MAX_HISTORY_WORK_PACKAGE_AFFINITIES,
            192,
        )
        catalog_proposal_candidate = item.get(
            "catalog_proposal_candidate"
        )
        if not isinstance(catalog_proposal_candidate, bool):
            raise PublicProjectWorkProgressLLMError(
                "progress_history_triage_catalog_candidate_invalid"
            )
        if (
            binding_id not in expected
            or binding_id in seen
            or expected[binding_id] != preview_digest
            or decision not in {"relevant", "uncertain", "rejected"}
            or not reason
        ):
            raise PublicProjectWorkProgressLLMError(
                "progress_history_triage_contract_invalid"
            )
        if not set(matched_work_package_ids).issubset(
            allowed_work_package_ids
        ):
            raise PublicProjectWorkProgressLLMError(
                "progress_history_triage_work_package_out_of_bounds"
            )
        if decision == "rejected" and matched_work_package_ids:
            raise PublicProjectWorkProgressLLMError(
                "progress_history_triage_rejected_binding_forbidden"
            )
        if (
            catalog_proposal_candidate
            and not catalog_proposal_authorized
        ):
            raise PublicProjectWorkProgressLLMError(
                "progress_history_triage_catalog_candidate_unauthorized"
            )
        if decision == "rejected" and catalog_proposal_candidate:
            raise PublicProjectWorkProgressLLMError(
                "progress_history_triage_rejected_catalog_candidate_forbidden"
            )
        if (
            decision in {"relevant", "uncertain"}
            and not matched_work_package_ids
            and not catalog_proposal_candidate
        ):
            raise PublicProjectWorkProgressLLMError(
                "progress_history_triage_binding_required"
            )
        seen.add(binding_id)
        results.append(
            {
                "binding_id": binding_id,
                "preview_digest": preview_digest,
                "decision": decision,
                "matched_work_package_ids": matched_work_package_ids,
                "catalog_proposal_candidate": catalog_proposal_candidate,
                "reason": reason,
            }
        )
    if seen != set(expected):
        raise PublicProjectWorkProgressLLMError("progress_history_triage_missing")
    return results


def validate_catalog_extractions(
    raw: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    require_exact_fields(raw, {"effects"}, "progress_catalog_extractions")
    values = raw.get("effects")
    if not isinstance(values, list) or len(values) > MAX_CATALOG_EFFECTS:
        raise PublicProjectWorkProgressLLMError(
            "progress_catalog_effects_array_invalid"
        )
    results: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()
    for item in values:
        if not isinstance(item, Mapping):
            raise PublicProjectWorkProgressLLMError(
                "progress_catalog_effect_item_invalid"
            )
        effect = _validate_catalog_effect(item, candidates)
        stable_target_id = (
            effect["workstream_id"]
            if effect["target_kind"] == "workstream"
            else effect["feature_id"]
            if effect["target_kind"] == "feature"
            else effect["work_package_id"]
        )
        identity = (
            effect["target_kind"],
            stable_target_id,
        ) if stable_target_id else (
            effect["target_kind"],
            effect["workstream_id"],
            effect["feature_id"],
            str(effect["set_fields"].get("title", "")).casefold(),
        )
        if identity in seen:
            raise PublicProjectWorkProgressLLMError(
                "progress_catalog_effect_duplicate"
            )
        seen.add(identity)
        results.append(effect)
    return results


def _validate_catalog_effect(
    raw: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    expected = {
        "target_kind",
        "workstream_id",
        "feature_id",
        "work_package_id",
        "change_kind",
        "set_fields_json",
        "explicitness",
        "missing_fact",
        "risk_flags",
    }
    require_exact_fields(raw, expected, "progress_catalog_effect")
    kind = clean_text(raw.get("target_kind"), 32)
    workstream_id = clean_text(raw.get("workstream_id"), 192)
    feature_id = clean_text(raw.get("feature_id"), 192)
    work_package_id = clean_text(raw.get("work_package_id"), 192)
    change_kind = clean_text(raw.get("change_kind"), 32)
    explicitness = clean_text(raw.get("explicitness"), 32)
    risk_flags = clean_string_list(raw.get("risk_flags"), 20, 128)
    if explicitness not in {"inferred", "ambiguous"}:
        raise PublicProjectWorkProgressLLMError("progress_catalog_explicitness_invalid")
    if kind not in {"workstream", "feature", "work_package"}:
        raise PublicProjectWorkProgressLLMError("progress_catalog_target_kind_invalid")
    if change_kind not in {"upsert", "patch"}:
        raise PublicProjectWorkProgressLLMError("progress_catalog_change_kind_invalid")
    try:
        set_fields = json.loads(str(raw.get("set_fields_json", "")))
    except json.JSONDecodeError as exc:
        raise PublicProjectWorkProgressLLMError(
            "progress_catalog_set_fields_json_invalid"
        ) from exc
    if not isinstance(set_fields, dict) or not set_fields:
        raise PublicProjectWorkProgressLLMError("progress_catalog_set_fields_invalid")
    unknown_fields = sorted(
        set(set_fields) - catalog_patch_allowed_fields(kind)
    )
    if unknown_fields:
        raise PublicProjectWorkProgressLLMError(
            "progress_catalog_set_fields_unknown_fields:"
            + ",".join(unknown_fields)
        )
    existing = {
        (
            str(item.get("object_kind", "")),
            str(item.get("workstream_id", "")),
            str(item.get("feature_id", "")),
            str(item.get("work_package_id", "")),
        )
        for item in candidates
    }
    identity = (kind, workstream_id, feature_id, work_package_id)
    is_new = (
        (kind == "workstream" and not workstream_id and not feature_id and not work_package_id)
        or (kind == "feature" and not feature_id and not work_package_id)
        or (kind == "work_package" and feature_id and not work_package_id)
    )
    if not is_new and identity not in existing:
        raise PublicProjectWorkProgressLLMError("progress_catalog_candidate_out_of_bounds")
    if is_new and change_kind != "upsert":
        raise PublicProjectWorkProgressLLMError("progress_catalog_new_object_requires_upsert")
    if is_new and not str(set_fields.get("title", "")).strip():
        raise PublicProjectWorkProgressLLMError(
            "progress_catalog_new_object_title_required"
        )
    missing_fact = clean_text(raw.get("missing_fact"), 4000)
    missing_formal_fields = catalog_proposal_formal_missing_fields(
        proposal_kind="maintainer_catalog_change",
        target_kind=kind,
        change_kind=change_kind,
        set_fields=set_fields,
    )
    if missing_formal_fields:
        explicitness = "ambiguous"
        missing_fact = catalog_proposal_missing_fact(
            kind,
            missing_formal_fields,
        )
    existing_workstreams = {
        str(item.get("workstream_id", ""))
        for item in candidates
        if str(item.get("object_kind", "")) == "workstream"
    }
    existing_features = {
        str(item.get("feature_id", ""))
        for item in candidates
        if str(item.get("object_kind", "")) == "feature"
    }
    if is_new and kind == "feature" and workstream_id:
        if workstream_id not in existing_workstreams:
            raise PublicProjectWorkProgressLLMError(
                "progress_catalog_parent_workstream_out_of_bounds"
            )
    if is_new and kind == "work_package" and feature_id not in existing_features:
        raise PublicProjectWorkProgressLLMError(
            "progress_catalog_parent_feature_out_of_bounds"
        )
    patch_workstream = str(set_fields.get("workstream_id", "")).strip()
    if kind == "feature" and patch_workstream:
        if workstream_id and patch_workstream != workstream_id:
            raise PublicProjectWorkProgressLLMError(
                "progress_catalog_workstream_binding_conflict"
            )
        if patch_workstream not in existing_workstreams:
            raise PublicProjectWorkProgressLLMError(
                "progress_catalog_parent_workstream_out_of_bounds"
            )
    return {
        "target_kind": kind,
        "workstream_id": workstream_id,
        "feature_id": feature_id,
        "work_package_id": work_package_id,
        "change_kind": change_kind,
        "set_fields": set_fields,
        "explicitness": explicitness,
        "missing_fact": missing_fact,
        "risk_flags": risk_flags,
    }


def validate_work_extractions(
    raw: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    require_exact_fields(raw, {"effects"}, "progress_work_extractions")
    values = raw.get("effects")
    if not isinstance(values, list) or len(values) > MAX_WORK_EFFECTS:
        raise PublicProjectWorkProgressLLMError(
            "progress_work_effects_array_invalid"
        )
    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in values:
        if not isinstance(item, Mapping):
            raise PublicProjectWorkProgressLLMError(
                "progress_work_effect_item_invalid"
            )
        effect = _validate_work_effect(item, candidates)
        identity = (
            effect["matched_feature_id"],
            effect["matched_work_package_id"],
        )
        if identity in seen:
            raise PublicProjectWorkProgressLLMError(
                "progress_work_effect_duplicate"
            )
        seen.add(identity)
        results.append(effect)
    return results


def _validate_work_effect(
    raw: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    expected = {
        "matched_feature_id",
        "matched_work_package_id",
        "observed_stage",
        "understanding_delta",
        "approach_delta",
        "execution_plan_delta",
        "progress_delta",
        "blocker_delta",
        "next_action_delta",
        "completion_claim",
        "verification_claim",
        "evidence_ref_ids",
        "promotion_kind",
        "promotion_title",
        "promotion_goal_and_boundary",
        "risk_flags",
    }
    require_exact_fields(raw, expected, "progress_work_effect")
    completion_claim = raw.get("completion_claim")
    if not isinstance(completion_claim, bool):
        raise PublicProjectWorkProgressLLMError("progress_work_boolean_required")
    feature_id = clean_text(raw.get("matched_feature_id"), 192)
    work_package_id = clean_text(raw.get("matched_work_package_id"), 192)
    candidate_by_identity = {
        (str(item.get("feature_id", "")), str(item.get("work_package_id", ""))): item
        for item in candidates
    }
    candidate = candidate_by_identity.get((feature_id, work_package_id))
    if candidate is None:
        raise PublicProjectWorkProgressLLMError("progress_work_candidate_out_of_bounds")
    observed_stage = clean_text(raw.get("observed_stage"), 192)
    allowed_stages = {
        str(item) for item in candidate.get("planned_stage_ids", []) if str(item)
    }
    if observed_stage and observed_stage not in allowed_stages:
        raise PublicProjectWorkProgressLLMError("progress_work_stage_out_of_bounds")
    deltas = {
        field: clean_text(raw.get(field), 24_000)
        for field in (
            "understanding_delta",
            "approach_delta",
            "execution_plan_delta",
            "progress_delta",
            "blocker_delta",
            "next_action_delta",
            "verification_claim",
        )
    }
    promotion = clean_text(raw.get("promotion_kind"), 64)
    promotion_title = clean_text(raw.get("promotion_title"), 1000)
    promotion_goal = clean_text(
        raw.get("promotion_goal_and_boundary"), 4000
    )
    if promotion not in {
        "stay_in_note",
        "new_work_package_candidate",
        "scope_change_candidate",
    }:
        raise PublicProjectWorkProgressLLMError(
            "progress_work_promotion_invalid"
        )
    if promotion == "stay_in_note" and (promotion_title or promotion_goal):
        raise PublicProjectWorkProgressLLMError(
            "progress_work_promotion_fields_forbidden"
        )
    if promotion == "scope_change_candidate" and (
        promotion_title or not promotion_goal
    ):
        raise PublicProjectWorkProgressLLMError(
            "progress_work_scope_promotion_invalid"
        )
    if promotion == "new_work_package_candidate" and (
        not promotion_title or not promotion_goal
    ):
        raise PublicProjectWorkProgressLLMError(
            "progress_work_package_promotion_invalid"
        )
    effective_modes = {
        str(item) for item in candidate.get("attention_modes", []) if str(item)
    }
    if not effective_modes or not effective_modes.issubset({"contribute", "verify"}):
        raise PublicProjectWorkProgressLLMError(
            "progress_work_effective_modes_invalid"
        )
    has_promotion = promotion != "stay_in_note"
    if (
        not observed_stage
        and not any(deltas.values())
        and not completion_claim
        and not has_promotion
    ):
        raise PublicProjectWorkProgressLLMError(
            "progress_work_effect_empty"
        )
    non_verification_deltas = {
        key: value for key, value in deltas.items() if key != "verification_claim"
    }
    if effective_modes == {"verify"} and (
        bool(observed_stage)
        or any(non_verification_deltas.values())
        or completion_claim
        or has_promotion
    ):
        raise PublicProjectWorkProgressLLMError(
            "progress_verify_only_effect_invalid"
        )
    if "verify" not in effective_modes and deltas["verification_claim"]:
        raise PublicProjectWorkProgressLLMError(
            "progress_verification_claim_not_authorized"
        )
    if "contribute" not in effective_modes and has_promotion:
        raise PublicProjectWorkProgressLLMError(
            "progress_work_promotion_not_authorized"
        )
    return {
        "matched_feature_id": feature_id,
        "matched_work_package_id": work_package_id,
        "observed_stage": observed_stage,
        **deltas,
        "completion_claim": completion_claim,
        "evidence_ref_ids": clean_string_list(raw.get("evidence_ref_ids"), 20, 192),
        "promotion_kind": promotion,
        "promotion_title": promotion_title,
        "promotion_goal_and_boundary": promotion_goal,
        "risk_flags": clean_string_list(raw.get("risk_flags"), 20, 128),
    }


def _progress_request_body_bytes(
    *,
    model: str,
    system: str,
    task: str,
    schema: dict[str, Any],
    rules: Mapping[str, Any],
    payload: Mapping[str, Any],
    max_completion_tokens: int,
) -> bytes:
    config = load_plugin_llm_config()
    if config.api_protocol != "codex_cli" and (not isinstance(model, str) or not model.strip()):
        raise ValueError("progress_llm_model_required")
    completion_limit = int(max_completion_tokens)
    if completion_limit <= 0:
        raise ValueError("progress_llm_completion_token_limit_required")
    user_content = compact_json(
        {
            "task": task,
            "output_schema_enforced_by_provider": True,
            "rules": dict(rules),
            "payload": dict(payload),
        }
    )
    body: dict[str, Any] = {
        "model": model or "codex-cli",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.1,
        "response_format": strict_response_format(task, schema),
        "max_completion_tokens": completion_limit,
    }
    body = maybe_attach_prompt_cache_key(
        body,
        endpoint=config.endpoint,
        cache_key=f"progress:{task}",
    )
    return compact_json(
        prepare_structured_body(config.endpoint, body, config.api_protocol)
    ).encode("utf-8")


def _require_progress_input_budget(request_bytes: bytes) -> None:
    if len(request_bytes) > PROGRESS_LLM_MAX_INPUT_BYTES:
        raise PublicProjectWorkProgressLLMError(
            "progress_llm_input_contract_exceeded"
        )


def request_progress_json(
    *,
    system: str,
    task: str,
    schema: dict[str, Any],
    rules: Mapping[str, Any],
    payload: Mapping[str, Any],
    max_completion_tokens: int,
) -> dict[str, Any]:
    config = load_plugin_llm_config()
    tier = "fast" if task == _HISTORY_TRIAGE_TASK else "main"
    model = config.model_for(tier)
    request_bytes = _progress_request_body_bytes(
        model=model,
        system=system,
        task=task,
        schema=schema,
        rules=rules,
        payload=payload,
        max_completion_tokens=max_completion_tokens,
    )
    _require_progress_input_budget(request_bytes)
    if not config.should_try:
        raise PublicProjectWorkProgressLLMError("plugin_llm_disabled_or_missing_api_key")
    timeout = progress_llm_timeout_seconds(config.timeout_seconds)
    assert_llm_start_window(timeout + 5.0)

    if config.api_protocol == "codex_cli":
        parsed_body = json.loads(request_bytes)
        try:
            with llm_provider_slot(timeout + 5.0):
                charge_active_llm_call(task, str(payload.get("operation_id", "")))
                request_timeout = active_llm_timeout(timeout)
                return invoke_codex_cli_structured_json(
                    task=task,
                    messages=list(parsed_body["messages"]),
                    schema=schema,
                    model=model,
                    timeout_seconds=request_timeout,
                    side="plugin",
                    tier=tier,
                )
        except (LLMQuotaExceeded, LLMDeadlineExceeded, LLMStartWindowInsufficient):
            raise
        except StructuredOutputError as exc:
            raise PublicProjectWorkProgressLLMError(
                f"{task}_structured_output_invalid:{exc}"
            ) from exc
        except Exception as exc:
            raise PublicProjectWorkProgressLLMError(
                f"progress_llm_request_failed:{type(exc).__name__}"
            ) from exc

    req = request.Request(
        structured_api_url(config.endpoint, config.api_protocol),
        data=request_bytes,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        },
        method="POST",
    )
    try:
        with llm_provider_slot(timeout + 5.0):
            charge_active_llm_call(task, str(payload.get("operation_id", "")))
            request_timeout = active_llm_timeout(timeout)
            return request_structured_json(
                req, json.loads(request_bytes), request_timeout, task=task, tier=tier, model=model,
                transport=config.api_protocol,
            )
    except HTTPError as exc:
        raise PublicProjectWorkProgressLLMError(
            f"progress_llm_request_failed:HTTPError:{exc.code}"
        ) from exc
    except URLError as exc:
        reason = (
            type(exc.reason).__name__
            if getattr(exc, "reason", None) is not None
            else "unknown"
        )
        raise PublicProjectWorkProgressLLMError(
            f"progress_llm_request_failed:URLError:{reason}"
        ) from exc
    except (LLMQuotaExceeded, LLMDeadlineExceeded, LLMStartWindowInsufficient):
        raise
    except StructuredOutputError as exc:
        raise PublicProjectWorkProgressLLMError(
            f"{task}_structured_output_invalid:{exc}"
        ) from exc
    except Exception as exc:
        raise PublicProjectWorkProgressLLMError(
            f"progress_llm_request_failed:{type(exc).__name__}"
        ) from exc


def progress_llm_timeout_seconds(plugin_timeout_seconds: float = 8.0) -> float:
    configured = os.environ.get("SHARED_CONTEXT_PROGRESS_LLM_TIMEOUT_SECONDS", "").strip()
    if configured:
        try:
            value = float(configured)
        except ValueError:
            value = PROGRESS_LLM_TIMEOUT_DEFAULT_SECONDS
    else:
        value = max(
            PROGRESS_LLM_TIMEOUT_DEFAULT_SECONDS,
            float(plugin_timeout_seconds or 0.0),
        )
    return max(20.0, min(PROGRESS_LLM_TIMEOUT_MAX_SECONDS, value))


def progress_llm_defer_reason(error: Exception) -> str:
    if isinstance(error, LLMQuotaExceeded):
        return "llm_quota_exceeded"
    if isinstance(error, LLMDeadlineExceeded):
        return "llm_deadline_exceeded"
    if isinstance(error, LLMStartWindowInsufficient):
        return "llm_start_window_insufficient"
    return f"{type(error).__name__}:{error}"[:500]


def require_exact_fields(
    value: Mapping[str, Any],
    expected: set[str],
    label: str,
) -> None:
    if set(value) != expected:
        raise PublicProjectWorkProgressLLMError(f"{label}_fields_invalid")


def clean_text(value: Any, maximum_bytes: int) -> str:
    if not isinstance(value, str):
        raise PublicProjectWorkProgressLLMError("progress_llm_text_required")
    text = value.strip()
    if len(text.encode("utf-8")) > maximum_bytes:
        raise PublicProjectWorkProgressLLMError("progress_llm_text_too_large")
    return text


def clean_string_list(value: Any, limit: int, maximum_bytes: int) -> list[str]:
    if not isinstance(value, list) or len(value) > limit:
        raise PublicProjectWorkProgressLLMError("progress_llm_array_invalid")
    result: list[str] = []
    for item in value:
        text = clean_text(item, maximum_bytes)
        if not text or text in result:
            raise PublicProjectWorkProgressLLMError("progress_llm_array_item_invalid")
        result.append(text)
    return result


__all__ = [
    "PROGRESS_EFFECT_MAX_COMPLETION_TOKENS",
    "PROGRESS_LLM_MAX_INPUT_BYTES",
    "PROGRESS_TRIAGE_MAX_COMPLETION_TOKENS",
    "PublicProjectWorkProgressLLM",
    "PublicProjectWorkProgressLLMError",
    "progress_analysis_input_bytes",
    "progress_history_triage_input_bytes",
    "progress_llm_defer_reason",
    "progress_llm_timeout_seconds",
    "progress_triage_completion_tokens",
    "validate_catalog_extractions",
    "validate_history_triage",
    "validate_work_extractions",
]
