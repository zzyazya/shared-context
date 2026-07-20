from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ...contracts.utils import make_id, sha256_text
from .models import (
    ADMISSION_EVIDENCE_GAPS,
    CARD_TYPES,
    CLAIM_BASES,
    AdmissionDecision,
    KnowledgeCardDraft,
    ScopeApplication,
    WORK_DOMAINS,
)


MAX_DEEP_CARDS = 6
MAX_CARD_BODY_CHARS = 12_000
MAX_ADMISSION_OUTPUT_CHARS = 24_000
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
    if not values or len(values) > max_items:
        raise ValueError(f"user_llm_{root_name}_count_exceeded")
    _validate_llm_value_shape(raw)
    if task == "deep":
        for card in values:
            if not isinstance(card, dict):
                raise ValueError("deep_card_object_required")
            if len(str(card.get("title", ""))) > 160 or len(str(card.get("summary", ""))) > 600:
                raise ValueError("deep_card_header_length_exceeded")
            if len(card.get("method_components", []) or []) > 20:
                raise ValueError("deep_method_component_count_exceeded")
            if len(card.get("relation_refs", []) or []) > 20:
                raise ValueError("deep_relation_count_exceeded")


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
        missing.append("owner_specific")
    if work_domain not in WORK_DOMAINS:
        missing.append("work_scope")
    if not scopes:
        missing.append("governed_scope")
    if not anchor:
        missing.append("owner_specific")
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
                if (
                    existing_domain
                    and work_domain
                    and existing_domain != work_domain
                ):
                    raise ValueError(
                        "admission_existing_candidate_domain_conflict"
                    )
                anchor = normalize_anchor(
                    str(existing_candidate.get("candidate_label", ""))
                ) or anchor
            allowed_scopes = {
                scope.scope_ref: scope
                for scope in scope_candidates.get(window_ref_id, [])
            }
            selected_scopes: list[ScopeApplication] = []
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
                role = str(scope_value.get("scope_role", allowed_scope.scope_role))
                transfer = str(scope_value.get("transfer_basis", allowed_scope.transfer_basis))
                if role != allowed_scope.scope_role or transfer != allowed_scope.transfer_basis:
                    raise ValueError("admission_scope_attestation_mismatch")
                selected_scopes.append(allowed_scope)
            gate_results = item.get("gate_results") if isinstance(item.get("gate_results"), dict) else {}
            required_gates = {
                "work_scope",
                "owner_specific",
                "future_use",
                "reuse_horizon",
                "actionability",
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
            if card_types and set(complete_card_types) != set(card_types):
                missing = list(dict.fromkeys([*missing, "actionability"]))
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
                scope_applications=selected_scopes,
                missing_evidence=missing,
                complete_card_types=complete_card_types,
                claim_basis=claim_basis,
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
    allowed_relation_targets: set[str] | None = None,
) -> list[KnowledgeCardDraft]:
    validate_user_llm_output_limits(raw, task="deep")
    cards_raw = raw.get("cards")
    if not isinstance(cards_raw, list):
        raise ValueError("deep_cards_array_required")
    admissions_by_anchor = {item.anchor_id: item for item in admissions}
    if not admissions_by_anchor:
        raise ValueError("deep_admitted_anchors_required")
    results: list[KnowledgeCardDraft] = []
    seen: set[tuple[str, str]] = set()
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
        anchor = normalized_candidate
        candidate_identity = deterministic_candidate_identity(
            owner_user_id=owner_user_id,
            resource_type=resource_type,
            work_domain=admission.work_domain,
            admission_anchor=admission.candidate_anchor,
        )
        unique_key = (resource_type, candidate_identity)
        if unique_key in seen:
            continue
        seen.add(unique_key)
        title = clean_string(item.get("title"))[:160]
        summary = clean_string(item.get("summary"))[:600]
        structured = item.get("structured_content") if isinstance(item.get("structured_content"), dict) else {}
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
        content_body = render_card_markdown(resource_type, title, summary, structured, components)
        if len(content_body) > MAX_CARD_BODY_CHARS:
            raise ValueError("deep_card_body_length_exceeded")
        claim_basis = str(item.get("claim_basis", admission.claim_basis)).strip()
        if claim_basis not in CLAIM_BASES:
            raise ValueError("deep_claim_basis_invalid")
        if claim_basis != admission.claim_basis:
            raise ValueError("deep_claim_basis_mismatch")
        card = KnowledgeCardDraft(
            local_resource_id=make_id("lcard"),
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
            domain_tags=string_list(item.get("domain_tags"), 12, 80),
            problem_types=string_list(item.get("problem_types"), 8, 100),
            question_types=string_list(item.get("question_types"), 8, 80),
            future_use_questions=admission.future_use_questions,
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
            raise ValueError(f"deep_card_safety_rejected:{reject}")
        card.validate()
        results.append(card)
    if not results:
        raise ValueError("deep_cards_empty")
    return results


def deterministic_candidate_identity(
    *,
    owner_user_id: str,
    resource_type: str,
    work_domain: str,
    admission_anchor: str,
) -> str:
    """Build semantic identity only from facts fixed before deep extraction."""

    if not owner_user_id:
        raise ValueError("candidate_identity_owner_required")
    if resource_type not in CARD_TYPES:
        raise ValueError("candidate_identity_card_type_invalid")
    if work_domain not in WORK_DOMAINS:
        raise ValueError("candidate_identity_work_domain_invalid")
    if not admission_anchor:
        raise ValueError("candidate_identity_admission_anchor_required")
    return "sense_" + sha256_text(
        "user-candidate-identity.v1:"
        f"{owner_user_id}:{resource_type}:{work_domain}:{admission_anchor}"
    )[-24:]


def render_card_markdown(
    resource_type: str,
    title: str,
    summary: str,
    structured: dict[str, Any],
    components: list[dict[str, Any]],
) -> str:
    if resource_type == "user_lexicon_entry":
        sections = [
            ("含义", text_value(structured, "meaning", summary)),
            ("可观察信号与例子", list_markdown(structured.get("signals")) or list_markdown(structured.get("examples"))),
            ("边界与反例", list_markdown(structured.get("boundaries")) or text_value(structured, "boundary", "需要 owner 进一步限定。")),
            ("避免误解的澄清问题", list_markdown(structured.get("clarifying_questions"))),
        ]
    elif resource_type == "user_judgment_lens":
        sections = [
            ("适用场景", text_value(structured, "situation", summary)),
            ("判断信号", list_markdown(structured.get("signals"))),
            ("权衡方式", list_markdown(structured.get("tradeoffs")) or text_value(structured, "tradeoff", "需要 owner 进一步解释。")),
            ("例外与反例", list_markdown(structured.get("exceptions"))),
        ]
    elif resource_type == "user_method_playbook":
        sections = [
            ("适用场景", text_value(structured, "situation", summary)),
            ("步骤", numbered_markdown(structured.get("steps"))),
            ("决策点与分支", list_markdown(structured.get("decision_points"))),
            ("质量门", list_markdown(structured.get("quality_gates")) or "- 需要 owner 明确完成标准。"),
            ("失败模式与停止条件", list_markdown(structured.get("failure_modes"))),
            ("方法组件", component_markdown(components)),
        ]
    else:
        sections = [
            ("适用场景", text_value(structured, "situation", summary)),
            ("推荐做法", list_markdown(structured.get("practices"))),
            ("确认方式", list_markdown(structured.get("confirmation_steps")) or "- 对关键含义复述并请 owner 确认。"),
            ("边界", list_markdown(structured.get("boundaries"))),
        ]
    body = [f"# {title}", "", summary]
    for heading, content in sections:
        body.extend(["", f"## {heading}", "", content or "- 暂无；等待更多证据。"])
    return "\n".join(body).strip() + "\n"


def infer_work_domain(text: str) -> str:
    value = normalize_text(text).lower()
    scores = {
        "product": keyword_score(value, ("产品", "需求", "用户价值", "功能边界", "优先级", "调研")),
        "technology": keyword_score(value, ("技术", "架构", "代码", "unity", "bug", "测试", "模块", "调试")),
        "art": keyword_score(value, ("美术", "视觉", "调性", "色彩", "构图", "动效", "风格")),
        "production_collaboration": keyword_score(value, ("协作", "沟通", "反馈", "学习", "分享", "计划", "评审", "agent")),
    }
    return max(scores, key=scores.get) if max(scores.values()) > 0 else ""


def infer_card_types(text: str) -> list[str]:
    value = normalize_text(text).lower()
    result: list[str] = []
    if any(key in value for key in ("这个词", "意思是", "术语", "所谓", "心流", "调性")):
        result.append("user_lexicon_entry")
    if any(key in value for key in ("判断", "权衡", "看哪些", "标准", "为什么偏好", "信号")):
        result.append("user_judgment_lens")
    if any(key in value for key in ("步骤", "流程", "方法", "先", "质量门", "停止条件", "工作流")):
        result.append("user_method_playbook")
    if any(key in value for key in ("协作", "沟通", "反馈", "澄清", "确认", "怎么和我")):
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
            raise ValueError("deep_relation_type_invalid")
        target = clean_string(item.get("target_ref"))
        if not target:
            raise ValueError("deep_relation_target_required")
        if allowed_targets is not None and target not in allowed_targets:
            raise ValueError("deep_relation_target_outside_candidates")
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
