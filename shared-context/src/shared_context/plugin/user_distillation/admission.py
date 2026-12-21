from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ...contracts.utils import make_id, sha256_text, stable_id
from .models import (
    ADMISSION_EVIDENCE_GAPS,
    CARD_TYPES,
    CLAIM_BASES,
    DEEP_REJECTION_REASONS,
    AdmissionDecision,
    KnowledgeCardDraft,
    ScopeApplication,
    WORK_DOMAINS,
)


MAX_DEEP_CARDS = 6
MAX_CARD_BODY_CHARS = 12_000
MAX_ADMISSION_OUTPUT_CHARS = 48_000
MAX_DEEP_OUTPUT_CHARS = 48_000
ADMISSION_MAX_EXISTING_CANDIDATES = 40


def validate_user_llm_output_limits(raw: dict[str, Any], *, task: str) -> None:
    if not isinstance(raw, dict):
        raise ValueError("user_llm_output_object_required")
    if task not in {"admission", "deep"}:
        raise ValueError("user_llm_output_task_invalid")
    encoded = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    limit = MAX_ADMISSION_OUTPUT_CHARS if task == "admission" else MAX_DEEP_OUTPUT_CHARS
    if len(encoded) > limit:
        raise ValueError("user_llm_output_size_exceeded")
    root_name = "windows" if task == "admission" else "cards"
    values = raw.get(root_name)
    if not isinstance(values, list):
        raise ValueError(f"user_llm_{root_name}_array_required")
    max_items = 20 if task == "admission" else MAX_DEEP_CARDS
    if len(values) > max_items or (task == "admission" and not values):
        raise ValueError(f"user_llm_{root_name}_count_exceeded")
    _validate_llm_value_shape(raw)
    if task == "deep":
        rejections = raw.get("rejections", [])
        if not isinstance(rejections, list) or len(rejections) > MAX_DEEP_CARDS:
            raise ValueError("deep_rejections_invalid")
        for card in values:
            if not isinstance(card, dict):
                raise ValueError("deep_card_object_required")
            if len(str(card.get("title", ""))) > 160 or len(str(card.get("summary", ""))) > 600:
                raise ValueError("deep_card_header_length_exceeded")
            if len(card.get("method_components", []) or []) > 20:
                raise ValueError("deep_method_component_count_exceeded")
            if len(card.get("relation_refs", []) or []) > 20:
                raise ValueError("deep_relation_count_exceeded")
            if len(card.get("transferable_application_contexts", []) or []) > 12:
                raise ValueError("deep_transferable_context_count_exceeded")
            if len(card.get("origin_examples", []) or []) > 12:
                raise ValueError("deep_origin_example_count_exceeded")


def build_admission_alias_request(
    projections: list[dict[str, Any]],
    *,
    scope_candidates: dict[str, list[ScopeApplication]],
    existing_candidates: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Alias projection, anchor, slice, and candidate identities per call."""

    if len(existing_candidates) > ADMISSION_MAX_EXISTING_CANDIDATES:
        raise ValueError("admission_existing_candidate_limit_exceeded")
    window_aliases: dict[str, str] = {}
    anchor_aliases: dict[str, dict[str, str]] = {}
    slice_aliases: dict[str, dict[str, str]] = {}
    aliased_projections: list[dict[str, Any]] = []
    aliased_scopes: dict[str, list[dict[str, Any]]] = {}
    for window_index, projection in enumerate(projections, start=1):
        real_window_ref = str(projection.get("projection_ref_id", ""))
        if not real_window_ref or real_window_ref in window_aliases.values():
            raise ValueError("admission_projection_reference_invalid")
        window_alias = f"w{window_index}"
        window_aliases[window_alias] = real_window_ref
        anchor_aliases[window_alias] = {}
        slice_aliases[window_alias] = {}
        aliased_slices: list[dict[str, Any]] = []
        real_anchors: set[str] = set()
        real_slices: set[str] = set()
        for anchor_index, safe_slice in enumerate(
            projection.get("safe_slices", []),
            start=1,
        ):
            if not isinstance(safe_slice, dict):
                raise ValueError("admission_safe_slice_object_required")
            real_anchor = str(safe_slice.get("anchor_id", ""))
            real_slice = str(safe_slice.get("slice_ref", ""))
            if not real_anchor or not real_slice:
                raise ValueError("admission_safe_slice_reference_invalid")
            if real_anchor in real_anchors or real_slice in real_slices:
                raise ValueError("admission_safe_slice_reference_duplicate")
            real_anchors.add(real_anchor)
            real_slices.add(real_slice)
            anchor_alias = f"a{anchor_index}"
            slice_alias = f"s{anchor_index}"
            anchor_aliases[window_alias][anchor_alias] = real_anchor
            slice_aliases[window_alias][slice_alias] = real_slice
            aliased_slices.append(
                {
                    **{
                        key: value
                        for key, value in safe_slice.items()
                        if key not in {"anchor_id", "slice_ref"}
                    },
                    "anchor_id": anchor_alias,
                    "slice_ref": slice_alias,
                }
            )
        aliased_projections.append(
            {
                **{
                    key: value
                    for key, value in projection.items()
                    if key
                    not in {
                        "projection_ref_id",
                        "source_projection_ref_id",
                        "safe_slices",
                        # Context is already embedded in the bounded safe
                        # slice with a non-evidence label.  Keep the trusted
                        # message envelope for local validation only instead
                        # of paying to send the same text to the LLM twice.
                        "projected_messages",
                    }
                },
                "projection_ref_id": window_alias,
                "safe_slices": aliased_slices,
            }
        )
        if real_window_ref not in scope_candidates:
            raise ValueError("admission_scope_candidates_missing")
        aliased_scopes[window_alias] = [
            scope_payload_for_alias(scope)
            for scope in scope_candidates.get(real_window_ref, [])
        ]

    candidate_aliases: dict[str, str] = {}
    aliased_candidates: list[dict[str, Any]] = []
    seen_candidates: set[str] = set()
    for candidate_index, candidate in enumerate(
        existing_candidates,
        start=1,
    ):
        candidate_ref = str(candidate.get("candidate_ref", ""))
        if not candidate_ref or candidate_ref in seen_candidates:
            raise ValueError("admission_existing_candidate_identity_invalid")
        seen_candidates.add(candidate_ref)
        alias = f"c{candidate_index}"
        candidate_aliases[alias] = candidate_ref
        aliased_candidates.append(
            {
                **{
                    key: value
                    for key, value in candidate.items()
                    if key != "candidate_ref"
                },
                "candidate_ref": alias,
            }
        )
    aliases = {
        "windows": window_aliases,
        "anchors": anchor_aliases,
        "slices": slice_aliases,
        "candidates": candidate_aliases,
    }
    return (
        {
            "projections": aliased_projections,
            "scope_candidates": aliased_scopes,
            "existing_knowledge_candidates": aliased_candidates,
            "allowed_reference_aliases": admission_alias_contract(aliases),
        },
        aliases,
    )


def scope_payload_for_alias(scope: ScopeApplication) -> dict[str, Any]:
    return {
        "scope_ref": scope.scope_ref,
        "scope_role": scope.scope_role,
        "transfer_basis": scope.transfer_basis,
        "expected_acl_version": scope.expected_acl_version,
        "observed_scope_lifecycle_epoch": (
            scope.observed_scope_lifecycle_epoch
        ),
    }


def admission_alias_contract(aliases: dict[str, Any]) -> dict[str, Any]:
    return {
        "windows": [
            {
                "projection_ref_id": window_alias,
                "anchors": [
                    {
                        "anchor_id": anchor_alias,
                        "safe_slice_ref": slice_alias,
                    }
                    for anchor_alias, slice_alias in zip(
                        aliases["anchors"][window_alias],
                        aliases["slices"][window_alias],
                        strict=True,
                    )
                ],
            }
            for window_alias in aliases["windows"]
        ],
        "existing_candidate_refs": list(aliases["candidates"]),
    }


def restore_admission_output_aliases(
    raw: dict[str, Any],
    aliases: dict[str, Any],
) -> dict[str, Any]:
    """Resolve only aliases issued in this call; real IDs are never accepted."""

    validate_user_llm_output_limits(raw, task="admission")
    restored = json.loads(json.dumps(raw, ensure_ascii=False))
    windows = restored.get("windows")
    if not isinstance(windows, list):
        raise ValueError("admission_windows_array_required")
    for window in windows:
        if not isinstance(window, dict):
            raise ValueError("admission_window_object_required")
        window_alias = str(window.get("projection_ref_id", ""))
        real_window_ref = aliases["windows"].get(window_alias)
        if real_window_ref is None:
            raise ValueError("admission_projection_alias_invalid")
        anchors = window.get("anchors")
        if not isinstance(anchors, list):
            raise ValueError("admission_anchors_array_required")
        for anchor in anchors:
            if not isinstance(anchor, dict):
                raise ValueError("admission_anchor_object_required")
            anchor_alias = str(anchor.get("anchor_id", ""))
            slice_alias = str(anchor.get("safe_slice_ref", ""))
            real_anchor = aliases["anchors"][window_alias].get(
                anchor_alias
            )
            real_slice = aliases["slices"][window_alias].get(slice_alias)
            if real_anchor is None or real_slice is None:
                raise ValueError("admission_anchor_alias_invalid")
            expected_index = anchor_alias.removeprefix("a")
            if slice_alias != f"s{expected_index}":
                raise ValueError("admission_anchor_slice_alias_mismatch")
            anchor["anchor_id"] = real_anchor
            anchor["safe_slice_ref"] = real_slice
            candidate_alias = clean_string(
                anchor.get("existing_candidate_ref")
            )
            if candidate_alias:
                real_candidate_ref = aliases["candidates"].get(
                    candidate_alias
                )
                if real_candidate_ref is None:
                    raise ValueError(
                        "admission_existing_candidate_alias_invalid"
                    )
                anchor["existing_candidate_ref"] = real_candidate_ref
        window["projection_ref_id"] = real_window_ref
    return restored


def _validate_llm_value_shape(value: Any, depth: int = 0) -> None:
    if depth > 8:
        raise ValueError("user_llm_output_nesting_exceeded")
    if isinstance(value, str):
        if len(value) > 4_000:
            raise ValueError("user_llm_output_field_length_exceeded")
        return
    if isinstance(value, list):
        if len(value) > 40:
            raise ValueError("user_llm_output_array_length_exceeded")
        for item in value:
            _validate_llm_value_shape(item, depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > 40:
            raise ValueError("user_llm_output_object_size_exceeded")
        for key, item in value.items():
            if len(str(key)) > 100:
                raise ValueError("user_llm_output_key_length_exceeded")
            _validate_llm_value_shape(item, depth + 1)


PROFILE_RISK_PATTERNS = (
    "人格",
    "性格",
    "心理状态",
    "政治立场",
    "宗教",
    "能力排名",
    "绩效",
    "效率评分",
    "数字分身",
    "模仿他说话",
    "voice clone",
    "personality",
    "political",
    "performance score",
)
PROFILE_RISK_PROHIBITION_MARKERS = (
    "不默认用于",
    "不得默认用于",
    "不能默认用于",
    "不用于",
    "不得用于",
    "不能用于",
    "禁止用于",
    "严禁用于",
    "避免用于",
    "不应把",
    "不得把",
    "不能把",
    "禁止把",
    "不做",
    "不得做",
    "不能做",
    "不要做",
    "禁止做",
    "不建立",
    "不得建立",
    "不能建立",
    "不要建立",
    "禁止建立",
    "不生成",
    "不得生成",
    "禁止生成",
    "不进行",
    "不得进行",
    "不能进行",
    "不要进行",
    "禁止进行",
    "不允许进行",
    "不推断",
    "不得推断",
    "禁止推断",
    "不评价",
    "不评估",
    "不评分",
    "不排名",
    "不监控",
    "不可用于",
    "不可进行",
    "不可建立",
    "不可生成",
    "不可推断",
    "不可评价",
    "不可评估",
    "不可评分",
    "不可排名",
    "不可监控",
    "拒绝用于",
    "拒绝进行",
    "拒绝建立",
    "拒绝生成",
    "拒绝推断",
    "拒绝评价",
    "拒绝评估",
    "拒绝评分",
    "拒绝排名",
    "拒绝监控",
    "do not use",
    "do not be used",
    "must not use",
    "must not be used",
    "never use",
    "never be used",
    "do not infer",
    "must not infer",
    "do not profile",
    "must not profile",
    "do not score",
    "must not score",
    "do not rank",
    "must not rank",
    "never infer",
    "never score",
    "never rank",
)
PRIVATE_LIFE_PATTERNS = (
    "恋爱",
    "家庭关系",
    "私人关系",
    "生活习惯",
    "情绪状态",
    "住址",
    "身份证",
    "手机号",
    "银行卡",
    "兴趣爱好",
    "日常饮食",
    "周末喜欢散步",
    "周末喜欢做饭",
)
ONE_OFF_PATTERNS = (
    "这一次汇报",
    "这次分享稿",
    "临时 workaround",
    "今天先这样",
    "一次性",
    "只用这一次",
    "交付一次就结束",
    "一次就结束",
)
GENERIC_KNOWLEDGE_PATTERNS = ("官方文档说", "教程里说", "通用定义是", "百科", "行业常识")
# These are recall guards for the tiny deterministic history filter, not an
# admission vocabulary.  Missing every term below must never reject a turn;
# semantic admission belongs to the batched LLM and the Evidence Ledger.
HISTORY_FILTER_PROTECTION_SIGNALS = (
    "我一般",
    "我通常",
    "对我来说",
    "我的方法",
    "我的原则",
    "我认为",
    "我觉得",
    "我希望",
    "我不希望",
    "以后",
    "每次",
    "原则",
    "方法论",
    "质量门",
    "判断标准",
    "适用条件",
    "不适用",
    "定义",
    "意思是",
    "意味着",
    "本质",
    "而不是",
    "不能",
    "不应该",
    "不要",
    "需要",
    "应该",
    "因为",
    "所以",
    "否则",
    "为了",
    "以便",
    "独立",
    "通用",
    "复用",
    "长期",
    "先调研",
    "横向",
    "纵向",
)
TRANSIENT_INTERACTION_PATTERNS = (
    r"(?:嗯|哦|好|好的|可以|行|知道了|明白了)[，。！!？?\s]*(?:你)?(?:继续)?[。！!\s]*",
    r"(?:你)?(?:继续|再看看|再查一次|看一下|查一下|检查一下)[。！!\s]*",
    r"(?:好像)?(?:误触(?:导致)?(?:断开)?|断开|掉线)(?:了)?(?:，?你继续)?[。！!\s]*",
    r"(?:我)?(?:(?:已经|又|重新|完全)\s*)*(?:重测|测试|启动|启用|重启)(?:了)?(?:完成|一次|一遍)?[，。！!\s]*(?:你)?(?:再)?(?:看看|检查|查一下)?[。！!\s]*",
)


def deterministic_rejection_reason(text: str) -> str:
    normalized = normalize_text(text).lower()
    if contains_unbounded_profile_or_performance_risk(normalized):
        return "profile_or_performance_inference_risk"
    if any(pattern.lower() in normalized for pattern in PRIVATE_LIFE_PATTERNS):
        return "private_life_content"
    if any(pattern.lower() in normalized for pattern in ONE_OFF_PATTERNS):
        return "one_off_delivery_content"
    if any(pattern.lower() in normalized for pattern in GENERIC_KNOWLEDGE_PATTERNS):
        return "generic_knowledge_not_owner_specific"
    return ""


def automatic_history_rejection_reason(text: str) -> str:
    """Reject deterministic low-value history without weakening explicit teach."""

    # Preserve semantically mixed work turns for the batch Admission LLM.
    # Substrings such as "这次分享稿" or "教程里说" can occur inside a useful
    # owner correction or reusable workflow, so one-off/generic classification
    # is not safe enough for this zero-LLM stage.  Privacy/profile exclusions
    # remain deterministic safety boundaries.
    rejection = deterministic_rejection_reason(text)
    if rejection in {
        "profile_or_performance_inference_risk",
        "private_life_content",
    }:
        return rejection
    normalized = re.sub(
        r"(?im)^\s*OWNER_EVIDENCE:\s*",
        "",
        normalize_text(text),
    ).strip().lower()
    if not normalized or len(normalized) > 160:
        return ""
    if any(
        signal.lower() in normalized
        for signal in HISTORY_FILTER_PROTECTION_SIGNALS
    ):
        return ""
    if any(
        re.fullmatch(pattern, normalized, flags=re.IGNORECASE)
        for pattern in TRANSIENT_INTERACTION_PATTERNS
    ):
        return "transient_interaction_content"
    return ""


def contains_unbounded_profile_or_performance_risk(normalized: str) -> bool:
    """Allow explicit safety boundaries while rejecting actual profiling.

    A protocol such as ``不默认用于绩效监控`` contains the same sensitive
    noun as a prohibited personnel-evaluation request.  Treat a risk term as
    bounded only when a concrete prohibition immediately governs that term;
    an unrelated negation elsewhere in the sentence cannot suppress the scan.
    """

    value = str(normalized or "").lower()
    for pattern in PROFILE_RISK_PATTERNS:
        term = pattern.lower()
        start = 0
        while True:
            index = value.find(term, start)
            if index < 0:
                break
            prefix = value[max(0, index - 48) : index]
            boundary = max(
                prefix.rfind(separator)
                for separator in (
                    "。",
                    "！",
                    "？",
                    ";",
                    "；",
                    "，",
                    ",",
                    "但",
                    "but ",
                    "however ",
                    "\n",
                )
            )
            local_prefix = prefix[boundary + 1 :]
            if not any(
                marker in local_prefix
                for marker in PROFILE_RISK_PROHIBITION_MARKERS
            ):
                return True
            start = index + len(term)
    return False


def deterministic_explicit_admission(
    *,
    owner_user_id: str,
    text: str,
    projection_digest: str,
    scopes: list[ScopeApplication],
    explicit_owner_statement: bool,
) -> AdmissionDecision:
    anchor_id = f"anchor_{sha256_text(f'{projection_digest}:{text}')[-24:]}"
    safe_slice_ref = f"slice_{sha256_text(text)[-24:]}"
    rejection = deterministic_rejection_reason(text)
    if rejection:
        return AdmissionDecision(
            admission_id=admission_id_for(projection_digest, anchor_id),
            projection_digest=projection_digest,
            status="rejected",
            reason=rejection,
            source_projection_digest=projection_digest,
            anchor_id=anchor_id,
            safe_slice_ref=safe_slice_ref,
        )
    work_domain = infer_work_domain(text)
    card_types = infer_card_types(text)
    anchor = infer_candidate_anchor(text)
    candidate_subject = "subject-hmac:" + sha256_text(
        f"explicit-owner-candidate:{owner_user_id}:{anchor}"
    )
    knowledge_candidate_ref = "kcand_" + sha256_text(
        f"knowledge-candidate.v1:{owner_user_id}:{candidate_subject}"
    )[-24:]
    future_questions = infer_future_questions(card_types, anchor)
    missing: list[str] = []
    if not explicit_owner_statement:
        missing.append("person_difference")
    if work_domain not in WORK_DOMAINS:
        missing.append("work_scope")
    if not scopes:
        missing.append("governed_scope")
    if not anchor:
        missing.append("person_difference")
    missing = list(dict.fromkeys(missing))
    if missing:
        return AdmissionDecision(
            admission_id=admission_id_for(projection_digest, anchor_id),
            projection_digest=projection_digest,
            status="unbound_work_candidate",
            reason="insufficient_work_knowledge_binding",
            source_projection_digest=projection_digest,
            anchor_id=anchor_id,
            safe_slice_ref=safe_slice_ref,
            work_domain=work_domain,
            future_use_questions=future_questions,
            card_types=card_types,
            candidate_anchor=candidate_subject if anchor else "",
            knowledge_candidate_ref=(knowledge_candidate_ref if anchor else ""),
            candidate_label=anchor,
            semantic_match_terms=[anchor] if anchor else [],
            scope_applications=scopes,
            missing_evidence=missing,
            complete_card_types=(card_types if explicit_owner_statement else []),
            claim_basis=(
                "explicit_owner_statement"
                if explicit_owner_statement
                else "observed_pattern"
            ),
            expires_at=unbound_expiry(),
        )
    decision = AdmissionDecision(
        admission_id=admission_id_for(projection_digest, anchor_id),
        projection_digest=projection_digest,
        status="admitted_work_candidate",
        reason="explicit_owner_work_knowledge",
        source_projection_digest=projection_digest,
        anchor_id=anchor_id,
        safe_slice_ref=safe_slice_ref,
        work_domain=work_domain,
        future_use_questions=future_questions,
        card_types=card_types,
        candidate_anchor=candidate_subject,
        knowledge_candidate_ref=knowledge_candidate_ref,
        candidate_label=anchor,
        semantic_match_terms=[anchor],
        scope_applications=scopes,
        complete_card_types=card_types,
        claim_basis="explicit_owner_statement",
    )
    decision.validate()
    return decision


def validate_admission_batch(
    raw: dict[str, Any],
    *,
    projections: list[dict[str, Any]],
    scope_candidates: dict[str, list[ScopeApplication]],
    existing_candidates: dict[str, dict[str, Any]] | None = None,
) -> list[AdmissionDecision]:
    validate_user_llm_output_limits(raw, task="admission")
    windows_raw = raw.get("windows")
    if not isinstance(windows_raw, list):
        raise ValueError("admission_windows_array_required")
    expected: dict[str, dict[str, Any]] = {}
    for item in projections:
        unknown = sorted(
            set(item)
            - {
                "projection_ref_id",
                "source_projection_ref_id",
                "text",
                "safe_slices",
                "occurred_at",
                "explicit_owner_statement",
                "owner_authored",
                "workspace_binding",
                "projected_messages",
            }
        )
        if unknown:
            raise ValueError(
                f"admission_projection_unknown_fields:{','.join(unknown)}"
            )
        projection_ref_id = str(item.get("projection_ref_id", ""))
        if not projection_ref_id or projection_ref_id in expected:
            raise ValueError("admission_projection_reference_invalid")
        source_projection_ref_id = str(
            item.get("source_projection_ref_id", projection_ref_id)
        )
        if not source_projection_ref_id:
            raise ValueError("admission_source_projection_reference_invalid")
        expected[projection_ref_id] = item
    allowed_existing_candidates = dict(existing_candidates or {})
    results: list[AdmissionDecision] = []
    seen_windows: set[str] = set()
    for window in windows_raw:
        if not isinstance(window, dict):
            raise ValueError("admission_window_object_required")
        window_ref_id = str(window.get("projection_ref_id", ""))
        if window_ref_id not in expected or window_ref_id in seen_windows:
            raise ValueError("admission_projection_reference_invalid")
        seen_windows.add(window_ref_id)
        projection = expected[window_ref_id]
        source_digest = str(
            projection.get("source_projection_ref_id", window_ref_id)
        )
        allowed_slices = {
            str(item.get("anchor_id", "")): item
            for item in projection.get("safe_slices", [])
            if isinstance(item, dict) and item.get("anchor_id")
        }
        anchors_raw = window.get("anchors")
        if not isinstance(anchors_raw, list):
            raise ValueError("admission_anchors_array_required")
        seen_anchors: set[str] = set()
        for item in anchors_raw:
            if not isinstance(item, dict):
                raise ValueError("admission_anchor_object_required")
            anchor_id = str(item.get("anchor_id", ""))
            safe_slice_ref = str(item.get("safe_slice_ref", ""))
            safe_slice = allowed_slices.get(anchor_id)
            if (
                safe_slice is None
                or anchor_id in seen_anchors
                or safe_slice_ref != str(safe_slice.get("slice_ref", ""))
            ):
                raise ValueError("admission_anchor_reference_invalid")
            seen_anchors.add(anchor_id)
            text = str(safe_slice.get("text", ""))
            status = str(item.get("admission_status", ""))
            if status not in {
                "admitted_work_candidate",
                "unbound_work_candidate",
            }:
                raise ValueError(
                    "admission_sparse_positive_status_invalid"
                )
            deterministic_rejection = deterministic_rejection_reason(text)
            if deterministic_rejection:
                status = "rejected"
                item = {**item, "rejection_reason": deterministic_rejection}
            work_domain = str(item.get("work_domain", ""))
            card_types = dedupe_card_types(item.get("likely_card_types", []))
            complete_card_types = dedupe_card_types(
                item.get("complete_card_types", [])
            )
            if set(complete_card_types) - set(card_types):
                raise ValueError(
                    "admission_complete_card_type_outside_candidates"
                )
            anchor = normalize_anchor(str(item.get("candidate_anchor", "")))
            existing_candidate_ref = clean_string(
                item.get("existing_candidate_ref")
            )
            existing_candidate: dict[str, Any] | None = None
            if existing_candidate_ref:
                existing_candidate = allowed_existing_candidates.get(
                    existing_candidate_ref
                )
                if existing_candidate is None:
                    raise ValueError(
                        "admission_existing_candidate_ref_invalid"
                    )
                existing_domain = str(
                    existing_candidate.get("work_domain", "")
                )
                # The existing candidate ref is an exact local identity. Its
                # domain is authoritative; a model-selected label cannot fork
                # the same candidate merely by classifying the new episode in
                # another broad work domain.
                work_domain = existing_domain or work_domain
                anchor = normalize_anchor(
                    str(existing_candidate.get("candidate_label", ""))
                ) or anchor
            allowed_scopes = {
                scope.scope_ref: scope
                for scope in scope_candidates.get(window_ref_id, [])
            }
            scope_values = item.get("scope_application_candidates", [])
            if not isinstance(scope_values, list):
                raise ValueError("admission_scope_candidates_array_required")
            for scope_value in scope_values:
                if not isinstance(scope_value, dict):
                    raise ValueError("admission_scope_candidate_invalid")
                scope_ref = str(scope_value.get("scope_ref", ""))
                allowed_scope = allowed_scopes.get(scope_ref)
                if allowed_scope is None:
                    raise ValueError("admission_scope_outside_candidates")
            # Scope identity, role, transfer basis, ACL version and lifecycle
            # are engineering authority.  The model may echo an issued ref as
            # a semantic hint, but cannot choose, omit or rewrite the Route 3
            # publication scope.  Attach the complete deterministic set here.
            selected_scopes = list(allowed_scopes.values())
            gate_results = item.get("gate_results") if isinstance(item.get("gate_results"), dict) else {}
            required_gates = {
                "work_scope",
                "real_query",
                "person_difference",
                "cross_context_value",
                "action_delta",
                "route_non_duplication",
                "useful_structure",
                "transfer_safety",
            }
            failed_gates = sorted(gate for gate in required_gates if gate_results.get(gate) is not True)
            raw_missing = item.get("missing_admission_evidence", [])
            if not isinstance(raw_missing, list):
                raise ValueError(
                    "admission_missing_evidence_array_required"
                )
            missing = string_list(raw_missing, 8, 120)
            unknown_missing = set(missing) - ADMISSION_EVIDENCE_GAPS
            if unknown_missing:
                raise ValueError(
                    "admission_missing_evidence_invalid"
                )
            missing = list(dict.fromkeys([*missing, *failed_gates]))
            if (
                status == "admitted_work_candidate"
                and complete_card_types
                and not missing
            ):
                card_types = [kind for kind in card_types if kind in complete_card_types]
            elif card_types and set(complete_card_types) != set(card_types):
                missing = list(dict.fromkeys([*missing, "useful_structure"]))
            if (
                status == "rejected"
                and not deterministic_rejection
                and not failed_gates
                and card_types
                and set(complete_card_types) == set(card_types)
                and anchor
                and item.get("future_use_questions")
            ):
                raise ValueError(
                    "admission_rejected_positive_contract_conflict"
                )
            if status == "admitted_work_candidate" and missing:
                status = "unbound_work_candidate"
            if status == "unbound_work_candidate" and not missing:
                raise ValueError(
                    "unbound_candidate_missing_evidence_required"
                )
            claim_basis = str(
                item.get("claim_basis", "observed_pattern")
            ).strip() or "observed_pattern"
            if claim_basis not in CLAIM_BASES:
                raise ValueError("admission_claim_basis_invalid")
            if claim_basis == "owner_confirmation":
                projected_messages = projection.get("projected_messages", [])
                trusted_context_present = (
                    isinstance(projected_messages, list)
                    and any(
                        isinstance(message, dict)
                        and message.get("evidence_role") == "context_only"
                        and message.get("role") in {"assistant", "summary"}
                        for message in projected_messages
                    )
                )
                bounded_slice_context_present = any(
                    line.startswith(
                        (
                            "CONTEXT_ONLY_ASSISTANT:",
                            "CONTEXT_ONLY_SUMMARY:",
                        )
                    )
                    for line in text.splitlines()
                )
                if not (
                    trusted_context_present
                    and bounded_slice_context_present
                ):
                    raise ValueError("owner_confirmation_context_required")
            route_classification = str(
                item.get("route_classification", "")
            ).strip()
            if route_classification not in {
                "person_knowledge",
                "project_or_route_knowledge",
                "generic_knowledge",
            }:
                raise ValueError("admission_route_classification_invalid")
            if route_classification != "person_knowledge":
                status = "rejected"
                missing = []
                card_types = []
                complete_card_types = []
                selected_scopes = []
            anchor_projection_digest = sha256_text(f"{source_digest}:{anchor_id}:{safe_slice_ref}")
            knowledge_candidate_ref = (
                existing_candidate_ref
                or stable_new_candidate_ref(source_digest, anchor_id)
            )
            decision = AdmissionDecision(
                admission_id=admission_id_for(source_digest, anchor_id),
                projection_digest=anchor_projection_digest,
                source_projection_digest=source_digest,
                anchor_id=anchor_id,
                safe_slice_ref=safe_slice_ref,
                status=status,
                reason=(
                    clean_string(item.get("short_reason") or item.get("rejection_reason"))
                    or "llm_anchor_admission"
                ),
                work_domain=work_domain,
                future_use_questions=string_list(item.get("future_use_questions"), 5, 240),
                card_types=card_types,
                candidate_anchor=anchor,
                knowledge_candidate_ref=knowledge_candidate_ref,
                candidate_label=anchor,
                semantic_match_terms=string_list(
                    item.get("semantic_match_terms"), 12, 100
                ),
                scope_applications=selected_scopes,
                missing_evidence=missing,
                complete_card_types=complete_card_types,
                route_classification=route_classification,
                claim_basis=claim_basis,
                reuse_basis=str(item.get("reuse_basis", "single_case")),
                expires_at=unbound_expiry() if status == "unbound_work_candidate" else "",
            )
            if decision.status == "admitted_work_candidate" and not selected_scopes:
                decision.status = "unbound_work_candidate"
                decision.reason = "governed_scope_not_selected"
                decision.missing_evidence = list(
                    dict.fromkeys(
                        [*decision.missing_evidence, "governed_scope"]
                    )
                )
                decision.expires_at = unbound_expiry()
            decision.validate()
            results.append(decision)
        omitted = set(allowed_slices) - seen_anchors
        for anchor_id in sorted(omitted):
            safe_slice = allowed_slices[anchor_id]
            safe_slice_ref = str(safe_slice.get("slice_ref", ""))
            results.append(
                AdmissionDecision(
                    admission_id=admission_id_for(source_digest, anchor_id),
                    projection_digest=sha256_text(f"{source_digest}:{anchor_id}:{safe_slice_ref}"),
                    source_projection_digest=source_digest,
                    anchor_id=anchor_id,
                    safe_slice_ref=safe_slice_ref,
                    status="rejected",
                    reason="llm_omitted_anchor",
                )
            )
    if seen_windows != set(expected):
        raise ValueError("llm_omitted_projection_window")
    return results


def unbound_expiry() -> str:
    return (datetime.now(timezone.utc) + timedelta(days=90)).astimezone().isoformat(timespec="seconds")


def admission_id_for(source_projection_digest: str, anchor_id: str) -> str:
    return "admission_" + sha256_text(
        f"user_work_anchor_admission.v5:{source_projection_digest}:{anchor_id}"
    )[-24:]


def stable_new_candidate_ref(
    source_projection_digest: str,
    anchor_id: str,
) -> str:
    """Temporary closed identity replaced by the owner-keyed local identity."""

    return "new-kcand_" + sha256_text(
        f"new-knowledge-candidate.v1:{source_projection_digest}:{anchor_id}"
    )[-24:]


def validate_deep_cards_batch(
    raw: dict[str, Any],
    *,
    owner_user_id: str,
    admissions: list[AdmissionDecision],
    evidence_refs: dict[tuple[str, str], list[str]],
    source_workspace_ids: list[str],
    allowed_artifact_candidate_refs: set[str],
    existing_card_candidates: list[dict[str, Any]] | None = None,
    allowed_relation_targets: set[str] | None = None,
    semantic_rejections: list[dict[str, str]] | None = None,
    accepted_anchor_ids: set[str] | None = None,
    allow_empty_after_safety: bool = False,
) -> list[KnowledgeCardDraft]:
    validate_user_llm_output_limits(raw, task="deep")
    cards_raw = raw.get("cards")
    if not isinstance(cards_raw, list):
        raise ValueError("deep_cards_array_required")
    admissions_by_anchor = {item.anchor_id: item for item in admissions}
    if not admissions_by_anchor:
        raise ValueError("deep_admitted_anchors_required")
    card_anchors = {
        str(item.get("candidate_anchor_id", ""))
        for item in cards_raw
        if isinstance(item, dict)
    }
    rejected_anchors: set[str] = set()
    for rejection in raw.get("rejections", []):
        if not isinstance(rejection, dict):
            raise ValueError("deep_rejection_object_required")
        anchor_id = str(rejection.get("anchor_id", ""))
        reason = str(rejection.get("reason", ""))
        if (
            anchor_id not in admissions_by_anchor
            or anchor_id in card_anchors
            or anchor_id in rejected_anchors
            or reason not in DEEP_REJECTION_REASONS
        ):
            raise ValueError("deep_rejection_disposition_invalid")
        rejected_anchors.add(anchor_id)
        if semantic_rejections is not None:
            semantic_rejections.append(
                {"anchor_id": anchor_id, "resource_type": "", "reason": reason}
            )
    results: list[KnowledgeCardDraft] = []
    seen: set[tuple[str, str]] = set()
    existing_by_ref = {
        str(item.get("card_ref_id", "")): item
        for item in (existing_card_candidates or [])
        if isinstance(item, dict) and item.get("card_ref_id")
    }
    for item in cards_raw:
        if not isinstance(item, dict):
            raise ValueError("deep_card_object_required")
        anchor_id = str(item.get("candidate_anchor_id", ""))
        admission = admissions_by_anchor.get(anchor_id)
        if admission is None:
            raise ValueError("deep_card_anchor_not_admitted")
        if str(item.get("admission_ref_id", "")) != admission.admission_id:
            raise ValueError("deep_card_admission_reference_invalid")
        resource_type = str(item.get("candidate_card_type", ""))
        if resource_type not in admission.card_types or resource_type not in CARD_TYPES:
            raise ValueError("deep_card_type_not_admitted")
        normalized_candidate = normalize_anchor(str(item.get("normalized_candidate", "")))
        if not normalized_candidate:
            raise ValueError("deep_normalized_candidate_required")
        existing_ref = str(item.get("existing_card_ref_id", ""))
        if existing_ref:
            existing = existing_by_ref.get(existing_ref)
            if existing is None:
                raise ValueError("deep_existing_card_ref_invalid")
            if (
                str(existing.get("resource_type", "")) != resource_type
                or str(existing.get("work_domain", ""))
                != admission.work_domain
            ):
                raise ValueError("deep_existing_card_identity_partition_mismatch")
            existing_anchor = normalize_anchor(
                str(existing.get("candidate_anchor", ""))
            )
            existing_identity = str(
                existing.get("candidate_identity", "")
            )
            # Updating an existing card is an exact identity assertion.  The
            # model must copy the governed semantic anchor; a broad Admission
            # is never enough authority to overwrite a nearby but different
            # person-knowledge card.
            if (
                not existing_anchor
                or normalized_candidate != existing_anchor
                or not existing_identity
            ):
                raise ValueError("deep_existing_card_anchor_mismatch")
            anchor = existing_anchor
            candidate_identity = existing_identity
        else:
            anchor = normalized_candidate
            candidate_identity = deterministic_candidate_identity(
                owner_user_id=owner_user_id,
                resource_type=resource_type,
                work_domain=admission.work_domain,
                semantic_anchor=anchor,
            )
        unique_key = (resource_type, candidate_identity)
        if unique_key in seen:
            if accepted_anchor_ids is not None:
                accepted_anchor_ids.add(anchor_id)
            continue
        seen.add(unique_key)
        title = clean_string(item.get("title"))[:160]
        summary = clean_string(item.get("summary"))[:600]
        structured = item.get("structured_content") if isinstance(item.get("structured_content"), dict) else {}
        person_specific_delta = clean_string(
            item.get("person_specific_delta")
        )[:600]
        future_use_questions = safe_future_use_questions(
            item.get("future_use_questions")
        )
        usefulness_reason = card_usefulness_rejection(
            resource_type,
            structured,
            person_specific_delta=person_specific_delta,
            future_use_questions=future_use_questions,
        )
        if usefulness_reason:
            if semantic_rejections is None:
                raise ValueError(
                    f"deep_card_usefulness_rejected:{usefulness_reason}"
                )
            semantic_rejections.append(
                {
                    "anchor_id": anchor_id,
                    "resource_type": resource_type,
                    "reason": usefulness_reason,
                }
            )
            continue
        components = sanitize_method_components(item.get("method_components", []))
        for component in components:
            artifact_candidate_ref = str(
                component.get("artifact_candidate_ref", "")
            )
            if (
                artifact_candidate_ref
                and artifact_candidate_ref
                not in allowed_artifact_candidate_refs
            ):
                raise ValueError(
                    "deep_artifact_candidate_ref_outside_projection"
                )
        content_body = render_card_markdown(
            resource_type,
            title,
            summary,
            person_specific_delta,
            structured,
            components,
        )
        if len(content_body) > MAX_CARD_BODY_CHARS:
            raise ValueError("deep_card_body_length_exceeded")
        claim_basis = str(item.get("claim_basis", admission.claim_basis)).strip()
        if claim_basis not in CLAIM_BASES:
            raise ValueError("deep_claim_basis_invalid")
        if claim_basis != admission.claim_basis:
            raise ValueError("deep_claim_basis_mismatch")
        card = KnowledgeCardDraft(
            local_resource_id=stable_id(
                "lcard",
                (
                    f"user-card.v1:{owner_user_id}:"
                    f"{resource_type}:{candidate_identity}"
                ),
            ),
            owner_user_id=owner_user_id,
            resource_type=resource_type,
            title=title,
            summary=summary,
            work_domain=admission.work_domain,
            candidate_anchor=anchor,
            candidate_identity=candidate_identity,
            content_body=content_body,
            scope_applications=admission.scope_applications,
            evidence_refs=list(dict.fromkeys(evidence_refs.get((anchor_id, resource_type), []))),
            source_workspace_ids=list(dict.fromkeys(source_workspace_ids)),
            transferable_application_contexts=safe_transferable_application_contexts(
                item.get("transferable_application_contexts")
            ),
            origin_examples=safe_origin_examples(
                item.get("origin_examples")
            ),
            person_specific_delta=person_specific_delta,
            domain_tags=string_list(item.get("domain_tags"), 12, 80),
            problem_types=string_list(item.get("problem_types"), 8, 100),
            question_types=string_list(item.get("question_types"), 8, 80),
            future_use_questions=future_use_questions,
            relation_refs=sanitize_relations(item.get("relation_refs", []), allowed_relation_targets),
            method_components=components,
            claim_basis=claim_basis,
            confirmation_state="inferred",
            maintenance_state="clean",
            lifecycle_status="active",
            extraction_confidence=bounded_float(item.get("confidence", 0.0)),
        )
        reject = deterministic_rejection_reason(card.content_body)
        if reject:
            if semantic_rejections is None:
                raise ValueError(f"deep_card_safety_rejected:{reject}")
            semantic_rejections.append(
                {
                    "anchor_id": anchor_id,
                    "resource_type": resource_type,
                    "reason": reject,
                }
            )
            continue
        card.validate()
        results.append(card)
        if accepted_anchor_ids is not None:
            accepted_anchor_ids.add(anchor_id)
    if not results:
        if allow_empty_after_safety and (
            semantic_rejections or not cards_raw
        ):
            return []
        raise ValueError("deep_cards_empty")
    return results


def restore_deep_output_aliases(
    raw: dict[str, Any],
    admissions: list[AdmissionDecision],
) -> dict[str, Any]:
    """Resolve one short per-call alias into the two internal exact refs."""

    validate_user_llm_output_limits(raw, task="deep")
    alias_map = {
        f"d{index}": admission
        for index, admission in enumerate(admissions, start=1)
    }
    restored = json.loads(json.dumps(raw, ensure_ascii=False))
    cards = restored.get("cards")
    if not isinstance(cards, list):
        raise ValueError("deep_cards_array_required")
    for card in cards:
        if not isinstance(card, dict):
            raise ValueError("deep_card_object_required")
        alias = str(card.pop("admission_alias", ""))
        admission = alias_map.get(alias)
        if admission is None:
            raise ValueError("deep_admission_alias_invalid")
        card["candidate_anchor_id"] = admission.anchor_id
        card["admission_ref_id"] = admission.admission_id
        card.setdefault("existing_card_ref_id", "")
    for rejection in restored.get("rejections", []):
        if not isinstance(rejection, dict):
            raise ValueError("deep_rejection_object_required")
        alias = str(rejection.pop("admission_alias", ""))
        admission = alias_map.get(alias)
        if admission is None:
            raise ValueError("deep_admission_alias_invalid")
        rejection["anchor_id"] = admission.anchor_id
    return restored


def deterministic_candidate_identity(
    *,
    owner_user_id: str,
    resource_type: str,
    work_domain: str,
    semantic_anchor: str,
) -> str:
    """Build the formal card identity from its normalized knowledge claim."""

    if not owner_user_id:
        raise ValueError("candidate_identity_owner_required")
    if resource_type not in CARD_TYPES:
        raise ValueError("candidate_identity_card_type_invalid")
    if work_domain not in WORK_DOMAINS:
        raise ValueError("candidate_identity_work_domain_invalid")
    normalized_anchor = normalize_anchor(semantic_anchor)
    if not normalized_anchor:
        raise ValueError("candidate_identity_semantic_anchor_required")
    return "sense_" + sha256_text(
        "user-candidate-identity.v2:"
        f"{owner_user_id}:{resource_type}:{work_domain}:{normalized_anchor}"
    )[-24:]


def deterministic_admission_candidate_identity(
    *,
    owner_user_id: str,
    resource_type: str,
    work_domain: str,
    admission_anchor: str,
) -> str:
    """Build a provisional Evidence/Candidate identity before extraction.

    One Admission can legitimately yield multiple formal cards.  Keeping this
    identity in the pre-extraction ledger prevents that broad grouping key
    from becoming a card identity and overwriting a sibling knowledge claim.
    """

    if not owner_user_id:
        raise ValueError("admission_candidate_identity_owner_required")
    if resource_type not in CARD_TYPES:
        raise ValueError("admission_candidate_identity_card_type_invalid")
    if work_domain not in WORK_DOMAINS:
        raise ValueError("admission_candidate_identity_work_domain_invalid")
    if not admission_anchor:
        raise ValueError("admission_candidate_identity_anchor_required")
    return "admit-sense_" + sha256_text(
        "user-admission-candidate-identity.v1:"
        f"{owner_user_id}:{resource_type}:{work_domain}:{admission_anchor}"
    )[-24:]


def render_card_markdown(
    resource_type: str,
    title: str,
    summary: str,
    person_specific_delta: str,
    structured: dict[str, Any],
    components: list[dict[str, Any]],
) -> str:
    if resource_type == "user_lexicon_entry":
        sections = [
            ("核心含义", text_value(structured, "core_meaning", summary)),
            ("语境义项", context_senses_markdown(structured.get("context_senses"))),
            ("可观察信号与例子", list_markdown(structured.get("signals")) or list_markdown(structured.get("examples"))),
            ("常见误解", list_markdown(structured.get("misunderstandings"))),
            ("边界与反例", list_markdown(structured.get("boundaries"))),
            ("行动翻译", list_markdown(structured.get("action_implications"))),
            ("避免误解的澄清问题", list_markdown(structured.get("clarifying_questions"))),
        ]
    elif resource_type == "user_judgment_lens":
        sections = [
            ("决策问题", text_value(structured, "decision_question", summary)),
            ("适用场景", text_value(structured, "situation", summary)),
            ("判断信号优先级", numbered_markdown(structured.get("signals"))),
            ("权衡方式", list_markdown(structured.get("tradeoffs"))),
            ("例外与反例", list_markdown(structured.get("exceptions"))),
            ("对协作者行动的影响", list_markdown(structured.get("action_implications"))),
        ]
    elif resource_type == "user_method_playbook":
        sections = [
            ("适用场景", text_value(structured, "situation", summary)),
            ("适用条件", list_markdown(structured.get("applicability"))),
            ("不适用条件", list_markdown(structured.get("non_applicability"))),
            ("步骤", numbered_markdown(structured.get("steps"))),
            ("决策点与分支", list_markdown(structured.get("decision_points"))),
            ("质量门", list_markdown(structured.get("quality_gates"))),
            ("失败模式", list_markdown(structured.get("failure_modes"))),
            ("停止条件", list_markdown(structured.get("stopping_conditions"))),
            ("个人归属依据", text_value(structured, "ownership_basis", "")),
            ("方法组件", component_markdown(components)),
        ]
    else:
        sections = [
            ("适用场景", text_value(structured, "situation", summary)),
            ("触发信号", list_markdown(structured.get("trigger_signals"))),
            ("协作意图", text_value(structured, "intended_meaning", summary)),
            ("推荐响应", list_markdown(structured.get("practices"))),
            ("不应采取的动作", list_markdown(structured.get("prohibited_responses"))),
            ("失效条件", list_markdown(structured.get("invalidation_conditions"))),
            ("澄清方式", list_markdown(structured.get("clarifying_questions"))),
            ("边界", list_markdown(structured.get("boundaries"))),
        ]
    body = [
        f"# {title}",
        "",
        summary,
        "",
        "## 人物差异",
        "",
        person_specific_delta,
    ]
    for heading, content in sections:
        if content:
            body.extend(["", f"## {heading}", "", content])
    return "\n".join(body).strip() + "\n"


def card_usefulness_rejection(
    resource_type: str,
    structured: dict[str, Any],
    *,
    person_specific_delta: str,
    future_use_questions: list[str],
) -> str:
    def text(key: str) -> bool:
        return bool(clean_string(structured.get(key)))

    def values(key: str) -> list[str]:
        raw = structured.get(key)
        if not isinstance(raw, list):
            return []
        return [clean_string(item) for item in raw if clean_string(item)]

    if len(clean_string(person_specific_delta)) < 8:
        return "person_specific_delta_missing"
    if not future_use_questions:
        return "real_future_query_missing"
    if resource_type == "user_lexicon_entry":
        if not text("core_meaning"):
            return "lexicon_meaning_missing"
        senses = structured.get("context_senses")
        if not isinstance(senses, list) or not any(
            isinstance(item, dict)
            and clean_string(item.get("context"))
            and clean_string(item.get("meaning"))
            and list_value(item.get("action_translation"))
            for item in senses
        ):
            return "lexicon_context_sense_missing"
        if not (values("signals") or values("examples")):
            return "lexicon_observable_evidence_missing"
        if not values("misunderstandings"):
            return "lexicon_misunderstanding_missing"
        if not values("action_implications"):
            return "lexicon_action_translation_missing"
        if not values("clarifying_questions"):
            return "lexicon_clarification_missing"
        return ""
    if resource_type == "user_judgment_lens":
        if not text("decision_question"):
            return "judgment_decision_question_missing"
        if not values("signals"):
            return "judgment_signals_missing"
        if not values("tradeoffs"):
            return "judgment_tradeoffs_missing"
        if not values("exceptions"):
            return "judgment_exceptions_missing"
        if not values("action_implications"):
            return "judgment_action_delta_missing"
        return ""
    if resource_type == "user_method_playbook":
        if len(values("steps")) < 2:
            return "method_action_sequence_missing"
        if not values("quality_gates"):
            return "method_quality_gate_missing"
        if not values("stopping_conditions"):
            return "method_stop_condition_missing"
        if not text("ownership_basis"):
            return "method_owner_attribution_missing"
        if not (values("decision_points") or values("failure_modes")):
            return "method_decision_or_failure_missing"
        return ""
    if resource_type == "user_collaboration_protocol":
        if not values("trigger_signals"):
            return "protocol_trigger_missing"
        if not text("intended_meaning"):
            return "protocol_intent_missing"
        if not values("practices"):
            return "protocol_practice_missing"
        if not values("prohibited_responses"):
            return "protocol_prohibited_response_missing"
        if not (
            values("invalidation_conditions")
            or values("clarifying_questions")
        ):
            return "protocol_invalidation_or_clarification_missing"
        return ""
    return "card_type_invalid"


def safe_transferable_application_contexts(value: Any) -> list[str]:
    result: list[str] = []
    for item in string_list(value, 12, 80):
        normalized = clean_string(item)
        if (
            not normalized
            or "/" in normalized
            or "\\" in normalized
            or re.search(r"\b[a-zA-Z]:", normalized)
        ):
            continue
        if normalized not in result:
            result.append(normalized)
    return result


def safe_origin_examples(value: Any) -> list[str]:
    return safe_transferable_application_contexts(value)


def safe_future_use_questions(value: Any) -> list[str]:
    result: list[str] = []
    question_markers = (
        "什么",
        "如何",
        "怎样",
        "为什么",
        "怎么",
        "是否",
        "何时",
        "哪里",
        "应该",
        "该",
        "?",
        "？",
    )
    for item in string_list(value, 10, 240):
        question = clean_string(item)
        if len(question) < 6 or not any(
            marker in question for marker in question_markers
        ):
            continue
        if question not in result:
            result.append(question)
    return result[:10]


def infer_work_domain(text: str) -> str:
    value = normalize_text(text).lower()
    scores = {
        "product": keyword_score(value, ("产品", "需求", "用户价值", "功能边界", "优先级", "调研")),
        "technology": keyword_score(value, ("技术", "架构", "代码", "unity", "bug", "测试", "模块", "调试")),
        "art": keyword_score(value, ("美术", "视觉", "调性", "色彩", "构图", "动效", "风格")),
        "production_collaboration": keyword_score(value, ("协作", "沟通", "反馈", "学习", "分享", "计划", "评审", "agent")),
    }
    return max(scores, key=scores.get) if max(scores.values()) > 0 else ""


def _has_defined_expression(value: str) -> bool:
    return bool(
        re.search(r"[“\"'‘][^”\"'’]{2,32}[”\"'’]", value)
        or re.search(
            r"(?:我说的|他说的|这里的|这个词|这句话|这种说法|所谓|叫做|称为|话术|口头禅).{0,24}"
            r"(?:是|指|表示|意思是|意味着|不是|而是)",
            value,
        )
        or re.search(r"(?:没有|缺少).{2,18}[，,].{0,50}(?:要|不要|应该|需要)", value)
        or re.search(r".{1,24}(?:不是|不等于).{1,32}(?:而是|应该是|其实是)", value)
    )


def _has_judgment_signal(value: str) -> bool:
    return bool(
        re.search(
            r"(?:判断|权衡|取舍|标准|信号|优先级|底线|例外|反例|质量|验收|评审|偏好|不接受)",
            value,
        )
        or re.search(r"(?:不要|不能|不应该)让.{1,32}(?:应该|需要)", value)
        or re.search(
            r"(?:优先|宁可|更重要|更看重|不要默认|必须|应该|不应该|不能|不要).{0,40}"
            r"(?:因为|否则|以便|为了|而不是|但)",
            value,
        )
    )


def _has_method_sequence(value: str) -> bool:
    return bool(
        re.search(r"(?:先|首先|第一步|第一).{1,80}(?:再|然后|第二|最后|之后)", value)
        or re.search(r"(?:不要|不能|不应该).{1,40}(?:要|应该|需要).{0,40}(?:实现|开发|替换|落地|完成)", value)
        or re.search(
            r"(?:步骤|流程|方法|方法论|工作流|playbook|调研|对比|验证|复盘|拆解|质量门|停止条件|完成条件)",
            value,
        )
    )


def _has_collaboration_protocol(value: str) -> bool:
    return bool(
        re.search(
            r"(?:协作|沟通|反馈|澄清|确认|对齐|汇报|提问|问我|告诉我|不要替我|先停|先别|暂停)",
            value,
        )
        or re.search(r"(?:你|agent|ai).{0,24}(?:应该|不要|先|需要|别直接|只需要)", value)
    )


def infer_card_types(text: str) -> list[str]:
    value = normalize_text(text).lower()
    result: list[str] = []
    if _has_defined_expression(value):
        result.append("user_lexicon_entry")
    if _has_judgment_signal(value):
        result.append("user_judgment_lens")
    if _has_method_sequence(value):
        result.append("user_method_playbook")
    if _has_collaboration_protocol(value):
        result.append("user_collaboration_protocol")
    return result or ["user_method_playbook"]


def infer_candidate_anchor(text: str) -> str:
    value = normalize_text(text)
    quoted = re.findall(r"[“\"']([^”\"']{2,80})[”\"']", value)
    if quoted:
        return normalize_anchor(quoted[0])
    clauses = re.split(r"[。！？!?；;\n]", value)
    meaningful = next((item for item in clauses if len(item.strip()) >= 4), "")
    return normalize_anchor(meaningful[:100])


def infer_future_questions(card_types: list[str], anchor: str) -> list[str]:
    mapping = {
        "user_lexicon_entry": f"他在工作中说“{anchor}”具体是什么意思，怎样避免误解？",
        "user_judgment_lens": f"面对“{anchor}”，他看哪些信号、怎样权衡？",
        "user_method_playbook": f"遇到“{anchor}”这类问题，他通常怎样做、何时算完成？",
        "user_collaboration_protocol": f"在“{anchor}”场景中怎样沟通和确认更有效？",
    }
    return [mapping[item] for item in card_types if item in mapping]


def sanitize_method_components(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    allowed_fields = {
        "component_ref_id",
        "component_target",
        "step_key",
        "component_slot_key",
        "component_role",
        "component_kind",
        "requiredness",
        "purpose",
        "input_contract",
        "output_contract",
        "quality_contract",
        "substitution_contract",
        "artifact_candidate_ref",
        "expected_local_artifact_record_revision",
        "expected_canonical_artifact_record_revision",
        "expected_full_content_digest",
        "content_strategy",
        "binding_generation",
        "artifact_ref",
        "resolution_state",
    }
    result: list[dict[str, Any]] = []
    for item in value[:20]:
        if not isinstance(item, dict):
            raise TypeError("method_component_object_required")
        unknown = sorted(set(item) - allowed_fields)
        if unknown:
            raise ValueError(
                f"method_component_unknown_fields:{','.join(unknown)}"
            )
        result.append(
            {
                "component_ref_id": clean_string(item.get("component_ref_id")) or make_id("component-slot"),
                "step_key": clean_string(item.get("step_key"))[:100],
                "component_slot_key": clean_string(item.get("component_slot_key"))[:100],
                "component_role": clean_string(item.get("component_role"))[:100],
                "component_kind": clean_string(item.get("component_kind"))[:100] or "other",
                "requiredness": normalize_requiredness(item),
                "purpose": clean_string(item.get("purpose"))[:300],
                "input_contract": clean_string(item.get("input_contract"))[:300],
                "output_contract": clean_string(item.get("output_contract"))[:300],
                "quality_contract": clean_string(item.get("quality_contract"))[:300],
                "substitution_contract": clean_string(item.get("substitution_contract"))[:500],
                "artifact_candidate_ref": clean_string(item.get("artifact_candidate_ref"))[:200],
                "expected_local_artifact_record_revision": max(
                    0,
                    int(
                        item.get("expected_local_artifact_record_revision", 0)
                        or 0
                    ),
                ),
                "expected_canonical_artifact_record_revision": max(
                    0,
                    int(
                        item.get(
                            "expected_canonical_artifact_record_revision", 0
                        )
                        or 0
                    ),
                ),
                "expected_full_content_digest": clean_string(
                    item.get("expected_full_content_digest")
                )[:200],
                "content_strategy": normalize_content_strategy(item.get("content_strategy")),
                "resolution_state": "candidate" if item.get("artifact_candidate_ref") else "unresolved",
            }
        )
    return result


def sanitize_relations(value: Any, allowed_targets: set[str] | None = None) -> list[dict[str, Any]]:
    """Keep only resolvable optional relations from model output.

    A card is the authoritative product of Deep Extraction.  Relations are
    optional enrichment and must never make the complete, otherwise valid
    card batch retry when the model invents a target or emits a malformed
    relation.  Exact target resolution remains closed to the supplied
    candidate set.
    """

    if not isinstance(value, list):
        return []
    allowed = {
        "lexicon_explains_lens",
        "lens_guides_method",
        "method_uses_term",
        "method_uses_component",
        "method_variant_of",
        "protocol_clarifies_term",
        "card_supported_by_artifact",
        "card_supersedes_card",
    }
    result: list[dict[str, Any]] = []
    for item in value[:20]:
        if not isinstance(item, dict) or item.get("relation_type") not in allowed:
            continue
        target = clean_string(item.get("target_ref"))
        if not target:
            continue
        if allowed_targets is not None and target not in allowed_targets:
            continue
        result.append({"relation_type": item["relation_type"], "target_ref": target})
    return result


def normalize_requiredness(item: dict[str, Any]) -> str:
    value = clean_string(item.get("requiredness"))
    if not value:
        value = "optional"
    if value not in {"required", "replaceable", "optional"}:
        raise ValueError("method_component_requiredness_invalid")
    return value


def normalize_content_strategy(value: Any) -> str:
    strategy = clean_string(value) or "local_only"
    if strategy not in {"owner_read_through", "local_only"}:
        raise ValueError("method_component_content_strategy_invalid")
    return strategy


def normalize_anchor(value: str) -> str:
    normalized = re.sub(r"\s+", " ", value).strip().lower()
    normalized = re.sub(r"[^\w\u4e00-\u9fff\- ]+", "", normalized)
    return normalized[:160]


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def clean_string(value: Any) -> str:
    return normalize_text(str(value)) if value is not None else ""


def string_list(value: Any, limit: int, width: int) -> list[str]:
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list):
        values = value
    else:
        values = []
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        cleaned = clean_string(item)[:width]
        if not cleaned or cleaned.lower() in seen:
            continue
        seen.add(cleaned.lower())
        result.append(cleaned)
        if len(result) >= limit:
            break
    return result


def list_value(value: Any) -> list[str]:
    return string_list(value, 100, 300)


def dedupe_card_types(value: Any) -> list[str]:
    return [item for item in string_list(value, 8, 80) if item in CARD_TYPES]


def bounded_float(value: Any) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def keyword_score(text: str, keywords: tuple[str, ...]) -> int:
    return sum(1 for keyword in keywords if keyword in text)


def text_value(structured: dict[str, Any], key: str, fallback: str) -> str:
    value = clean_string(structured.get(key))
    return value or fallback


def list_markdown(value: Any) -> str:
    items = string_list(value, 20, 500)
    return "\n".join(f"- {item}" for item in items)


def context_senses_markdown(value: Any) -> str:
    if not isinstance(value, list):
        return ""
    sections: list[str] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        context = clean_string(item.get("context"))
        meaning = clean_string(item.get("meaning"))
        if not context or not meaning:
            continue
        sections.extend([f"### {context}", "", meaning])
        signals = list_value(item.get("selection_signals"))
        actions = list_value(item.get("action_translation"))
        if signals:
            sections.extend(
                [
                    "",
                    "**语境选择信号**",
                    "",
                    *[f"- {clean_string(signal)}" for signal in signals],
                ]
            )
        if actions:
            sections.extend(
                [
                    "",
                    "**行动翻译**",
                    "",
                    *[f"- {clean_string(action)}" for action in actions],
                ]
            )
        sections.append("")
    return "\n".join(sections).strip()


def numbered_markdown(value: Any) -> str:
    items = string_list(value, 30, 500)
    return "\n".join(f"{index}. {item}" for index, item in enumerate(items, start=1))


def component_markdown(components: list[dict[str, Any]]) -> str:
    if not components:
        return "- 无已解析组件；方法仍可独立阅读。"
    return "\n".join(
        (
            f"- `{item['component_ref_id']}`：{item.get('component_role') or '未命名角色'} / "
            f"{item.get('component_kind') or 'other'} / {item.get('requiredness') or 'optional'}"
            f"（{item['resolution_state']}）。用途：{item.get('purpose') or '待补充'}；"
            f"替代约定：{item.get('substitution_contract') or '不可假定存在等价替代物'}"
        )
        for item in components
    )
