from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Callable
from urllib import request

from ..plugin_llm import PluginLLMError, chat_completions_url, load_plugin_llm_config, parse_json_content
from ..llm_budget import active_llm_timeout, charge_active_llm_call


UserLLMCallable = Callable[[str, dict[str, Any], int], dict[str, Any]]
OWNER_DRAFT_MAX_COMPLETION_TOKENS = 4_000
USER_DISTILLATION_LLM_TIMEOUT_DEFAULT_SECONDS = 120.0
USER_DISTILLATION_LLM_TIMEOUT_MAX_SECONDS = 900.0
USER_DISTILLATION_SYSTEM_PROMPT = (
    "你是 shared-context 的用户工作知识治理器。只处理当前设备已授权的工作材料。"
    "目标是降低协作摩擦，抽取个人术语、判断框架、方法 Playbook 和协作约定。"
    "必须拒绝生活/私人内容、人格心理画像、敏感属性、绩效能力评价、模仿本人、"
    "一次性交付过程、通用知识和没有迁移依据的外部项目细节。"
    "只能引用输入中的 scope_ref、evidence_ref、artifact_candidate_ref 和 card_ref；不能发明 ID、权限或路径。"
    "同一材料可以输出多个不同 card type，但不得输出重复的同类卡。只输出严格 JSON。"
)


@dataclass
class UserDistillationLLM:
    callable: UserLLMCallable | None = None

    def admission_batch(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        return self._call(
            "user_work_knowledge_admission_batch.v1",
            payload,
            admission_schema(),
            max_completion_tokens=max_completion_tokens,
        )

    def repair_admission_batch(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        return self._call(
            "user_work_knowledge_admission_schema_repair.v1",
            payload,
            admission_schema(),
            max_completion_tokens=max_completion_tokens,
        )

    def deep_extract(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        return self._call(
            "user_knowledge_deep_extraction.v1",
            payload,
            deep_schema(),
            max_completion_tokens=max_completion_tokens,
        )

    def owner_draft(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._call(
            "explicit_owner_knowledge_draft.v1",
            payload,
            owner_draft_schema(),
            max_completion_tokens=OWNER_DRAFT_MAX_COMPLETION_TOKENS,
        )

    def _call(
        self,
        task: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        completion_limit = _completion_token_limit(max_completion_tokens)
        if self.callable:
            value = self.callable(task, payload, completion_limit)
            if not isinstance(value, dict):
                raise PluginLLMError("user_distillation_json_object_required")
            return value
        return user_distillation_json(
            task,
            payload,
            schema,
            max_completion_tokens=completion_limit,
        )


def user_distillation_json(
    task: str,
    payload: dict[str, Any],
    schema: dict[str, Any],
    *,
    max_completion_tokens: int,
) -> dict[str, Any]:
    config = load_plugin_llm_config()
    if not config.should_try:
        raise PluginLLMError("user_distillation_llm_unavailable")
    operation_id = str(payload.get("operation_id", "")).strip()
    charge_active_llm_call(task, operation_id)
    request_timeout = active_llm_timeout(
        user_distillation_llm_timeout_seconds(config.timeout_seconds)
    )
    completion_limit = _completion_token_limit(max_completion_tokens)
    body = {
        "model": config.model,
        "messages": user_distillation_messages(task, payload, schema),
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "max_completion_tokens": completion_limit,
    }
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {config.api_key}"}
    if operation_id:
        headers["Idempotency-Key"] = operation_id
    req = request.Request(
        chat_completions_url(config.endpoint),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=request_timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    except Exception as exc:
        raise PluginLLMError(f"user_distillation_llm_request_failed:{type(exc).__name__}") from exc
    parsed = parse_json_content(content)
    if parsed is None:
        raise PluginLLMError("user_distillation_json_object_required")
    return parsed


def _completion_token_limit(value: int) -> int:
    limit = int(value)
    if limit <= 0:
        raise ValueError("user_distillation_completion_token_limit_required")
    return limit


def user_distillation_llm_timeout_seconds(
    plugin_timeout_seconds: float = 8.0,
) -> float:
    """User governance is background work and must not inherit an interactive timeout."""

    configured = os.environ.get(
        "SHARED_CONTEXT_USER_DISTILLATION_LLM_TIMEOUT_SECONDS",
        "",
    ).strip()
    if configured:
        try:
            value = float(configured)
        except ValueError:
            value = USER_DISTILLATION_LLM_TIMEOUT_DEFAULT_SECONDS
    else:
        value = max(
            USER_DISTILLATION_LLM_TIMEOUT_DEFAULT_SECONDS,
            float(plugin_timeout_seconds or 0.0),
        )
    return max(20.0, min(USER_DISTILLATION_LLM_TIMEOUT_MAX_SECONDS, value))


def user_distillation_messages(
    task: str,
    payload: dict[str, Any],
    schema: dict[str, Any],
) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": USER_DISTILLATION_SYSTEM_PROMPT,
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "task": task,
                    "allowed_schema": schema,
                    "privacy_rules": {
                        "raw_chat_must_not_be_repeated": True,
                        "no_profile_or_performance_inference": True,
                        "scope_refs_must_come_from_candidates": True,
                        "artifact_refs_must_come_from_candidates": True,
                    },
                    "payload": payload,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        },
    ]


def user_distillation_input_token_upper_bound(
    task: str,
    payload: dict[str, Any],
    schema: dict[str, Any],
) -> int:
    """Conservatively reserve the complete message body before dispatch.

    UTF-8 byte length is an intentional upper bound for tokenizer units.  It
    includes the system prompt, schema, privacy contract, and operation
    payload, so owner text cannot bypass the input budget through envelope
    overhead that was omitted from material-only estimates.
    """

    serialized = json.dumps(
        user_distillation_messages(task, payload, schema),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return max(1, len(serialized))


def admission_schema() -> dict[str, Any]:
    return {
        "windows": [
            {
                "projection_ref_id": "projection_ref_id from input",
                "anchors": [
                    {
                        "anchor_id": "anchor_id from an input safe slice",
                        "safe_slice_ref": "copy the matching slice_ref from the referenced input safe_slices item exactly",
                        "admission_status": "admitted_work_candidate|unbound_work_candidate|rejected",
                        "rejection_reason": "life_or_private|unrelated_external_context|one_off_content_production|generic_knowledge|project_fact_or_progress|transient_state|no_future_use|not_actionable|privacy_or_scope_risk|none",
                        "work_domain": "product|technology|art|production_collaboration|none",
                        "candidate_anchor": "normalized owner-specific work concept",
                        "existing_candidate_ref": "candidate_ref from input existing_knowledge_candidates when this is the same concept despite wording differences; otherwise empty",
                        "future_use_questions": ["specific future question"],
                        "likely_card_types": [
                            "user_lexicon_entry|user_judgment_lens|user_method_playbook|user_collaboration_protocol"
                        ],
                        "scope_application_candidates": [
                            {
                                "scope_ref": "scope_ref from input",
                                "scope_role": "primary|applicable",
                                "transfer_basis": "current_work_application|repeated_cross_task|explicit_owner_transfer",
                            }
                        ],
                        "missing_admission_evidence": [
                            "work_scope|owner_specific|future_use|reuse_horizon|actionability|transfer_safety|governed_scope"
                        ],
                        "disposition": "deep_extract|accumulate_evidence|negative",
                        "short_reason": "closed concise reason",
                        "risk_flags": ["string"],
                        "gate_results": {
                            "work_scope": True,
                            "owner_specific": True,
                            "future_use": True,
                            "reuse_horizon": True,
                            "actionability": True,
                            "transfer_safety": True,
                        },
                    }
                ],
                "window_risk_flags": ["string"],
            }
        ]
    }


def deep_schema() -> dict[str, Any]:
    return {
        "cards": [
            {
                "candidate_card_type": "one card type allowed by the referenced admission",
                "candidate_anchor_id": "anchor_id from an admitted input",
                "admission_ref_id": "matching admission_ref_id from input",
                "normalized_candidate": "dedupe key",
                "title": "owner-specific work knowledge title",
                "summary": "safe concise summary",
                "domain_tags": ["string"],
                "problem_types": ["string"],
                "question_types": ["explain_term|understand_judgment|apply_method|collaborate_with"],
                "structured_content": {
                    "meaning|situation": "string",
                    "signals|examples|boundaries|clarifying_questions": ["string"],
                    "tradeoffs|exceptions": ["string"],
                    "steps|decision_points|quality_gates|failure_modes": ["string"],
                    "practices|confirmation_steps": ["string"],
                },
                "method_components": [
                    {
                        "component_ref_id": "stable semantic slot id",
                        "step_key": "playbook step key",
                        "component_slot_key": "stable slot key",
                        "component_role": "exploration_agent|research_source|learning_plan_template|execution_workflow|review_checklist|sharing_workflow|presentation_template|supporting_tool|other",
                        "component_kind": "markdown|agent|workflow|skill|template|checklist|tool|external_service|other",
                        "requiredness": "required|replaceable|optional",
                        "purpose": "why the step needs this component",
                        "input_contract": "string",
                        "output_contract": "string",
                        "quality_contract": "string",
                        "substitution_contract": "how to replace, request access, or stop",
                        "content_strategy": "owner_read_through|local_only",
                        "artifact_candidate_ref": "input candidate ref or empty",
                    }
                ],
                "relation_refs": [
                    {
                        "relation_type": "lexicon_explains_lens|lens_guides_method|method_uses_term|method_uses_component|method_variant_of|protocol_clarifies_term|card_supported_by_artifact|card_supersedes_card",
                        "target_ref": "input card_ref_id only",
                    }
                ],
                "claim_basis": "explicit_owner_statement|owner_authored|observed_pattern",
                "confidence": 0.0,
            }
        ]
    }


def owner_draft_schema() -> dict[str, Any]:
    return {
        "draft_card": {
            "resource_type": "user_lexicon_entry|user_judgment_lens|user_method_playbook|user_collaboration_protocol; must equal requested_resource_type",
            "title": "specific owner work-knowledge title",
            "summary": "concise professional summary, not a personality claim",
            "work_domain": "product|technology|art|production_collaboration",
            "candidate_anchor": "stable normalized owner-specific work concept; preserve base candidate when correcting",
            "candidate_identity": "preserve the supplied base candidate_identity when correcting; omit for teach",
            "content_body": "complete Markdown matching the selected card type and its required sections",
            "structured_content": {
                "meaning|situation": "string",
                "signals|examples|boundaries|clarifying_questions": ["string"],
                "tradeoffs|exceptions": ["string"],
                "steps|decision_points|quality_gates|failure_modes": ["string"],
                "practices|confirmation_steps": ["string"],
            },
            "future_use_questions": ["specific future collaboration question"],
            "domain_tags": ["string"],
            "problem_types": ["string"],
            "question_types": [
                "explain_term|understand_judgment|apply_method|collaborate_with"
            ],
            "method_components": [
                {
                    "component_ref_id": "stable semantic slot id",
                    "step_key": "playbook step key",
                    "component_slot_key": "stable slot key",
                    "component_role": "exploration_agent|research_source|learning_plan_template|execution_workflow|review_checklist|sharing_workflow|presentation_template|supporting_tool|other",
                    "component_kind": "markdown|agent|workflow|skill|template|checklist|tool|external_service|other",
                    "requiredness": "required|replaceable|optional",
                    "purpose": "string",
                    "input_contract": "string",
                    "output_contract": "string",
                    "quality_contract": "string",
                    "substitution_contract": "string",
                    "content_strategy": "owner_read_through|local_only",
                    "artifact_candidate_ref": "only a supplied candidate ref or empty",
                }
            ],
            "relation_refs": [],
            "extraction_confidence": 0.0,
            "change_kind": "create|correct",
        }
    }
