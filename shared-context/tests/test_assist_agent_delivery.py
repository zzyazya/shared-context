from __future__ import annotations

import json
import pytest

from shared_context.plugin.assist_runtime.domain._validation import (
    AssistDomainError,
)
from shared_context.plugin.assist_runtime.application.agent_delivery import (
    project_active_mode,
    project_agent_diagnostics,
    project_consumption_envelope,
    project_mode_update,
    project_work_application_view,
)
from shared_context.plugin.assist_runtime.domain.consumption_envelope import (
    EvidenceClaim,
    EvidenceClaimsPayload,
    ConflictFact,
    ConflictItem,
    ConflictViewPayload,
    ConsumptionEnvelope,
    ProfessionalLensViewPayload,
    WorkApplicationItem,
    WorkApplicationViewPayload,
)
from shared_context.plugin.assist_runtime.domain.mode_instance import (
    ModeInstance,
    ModeTargets,
    PROFESSIONAL_LENS_FORBIDDEN_USES,
    ProfessionalLensModePayload,
)
from shared_context.plugin.assist_runtime.domain.work_view_token import (
    WorkViewToken,
)


_DIGEST = "sha256:" + "1" * 64


def _token() -> WorkViewToken:
    return WorkViewToken(
        project_id="project_agent_delivery",
        principal_fingerprint=_DIGEST,
        scope_lifecycle_epoch=2,
        acl_version=3,
        catalog_revision=4,
        source_generation=6,
        query_view_generation=6,
        focus_digest=_DIGEST,
        visible_object_digest=_DIGEST,
    )


def _work_item(*, facts: dict[str, object]) -> WorkApplicationItem:
    return WorkApplicationItem(
        item_id="work_item_delivery_1",
        item_kind="work_brief",
        title="当前入口",
        summary="这是当前唯一依赖根。",
        facts=facts,
        exact_selector={
            "schema": "public_work_query_summary_selector.v2",
            "project_id": "project_agent_delivery",
            "catalog_revision": 4,
            "focus_digest": _DIGEST,
            "query_summary_digest": _DIGEST,
        },
        allowed_actions=("inspect",),
        boundaries=("正式验证前不能声称完成。",),
    )


def _mixed_feature_summary() -> dict[str, object]:
    def reference(work_package_id: str, title: str) -> dict[str, str]:
        return {
            "work_package_id": work_package_id,
            "title": title,
            "latest_progress": "",
            "current_blocker": "",
            "next_action": "",
        }

    return {
        "feature_id": "feature_a",
        "title": "混合交付状态",
        "formal_status": "in_progress",
        "work_package_count": 5,
        "work_package_progress_counts": {
            "no_progress_observed": 2,
            "implementation_in_progress": 1,
            "implementation_reported_complete": 2,
            "verification_pending_after_completion_claim": 2,
            "reported_blocker": 1,
            "waiting_on_dependency": 1,
            "formal_done": 0,
            "verification_failed": 1,
        },
        "notable_work_packages": {
            "implementation_reported_complete": [
                reference("wp_complete", "实现完成待验证"),
                reference("wp_complete_blocked", "实现完成但有真实 blocker"),
            ],
            "implementation_in_progress": [
                reference("wp_in_progress", "实现中")
            ],
            "reported_blocker": [
                reference("wp_complete_blocked", "实现完成但有真实 blocker")
            ],
            "waiting_on_dependency": [
                reference("wp_waiting", "等待依赖")
            ],
            "verification_failed": [
                reference("wp_verification_failed", "验证失败")
            ],
        },
        "notable_work_packages_truncated": {
            "implementation_reported_complete": False,
            "implementation_in_progress": False,
            "reported_blocker": False,
            "waiting_on_dependency": False,
            "verification_failed": False,
        },
    }


def test_agent_work_view_keeps_semantics_but_hides_query_protocol() -> None:
    facts: dict[str, object] = {
        "schema": "matched_work_summary_facts.v2",
        "project_id": "project_agent_delivery",
        "scope_lifecycle_epoch": 2,
        "acl_version": 3,
        "catalog_revision": 4,
        "source_generation": 6,
        "query_view_generation": 6,
        "focus_digest": _DIGEST,
        "query_summary_digest": _DIGEST,
        "matched_total": 22,
        "target_resolution": {
            "mode": "ranked_matches",
            "is_unique": True,
            "resolved_object": {
                "object_kind": "work_package",
                "work_package_id": "wp_entry",
                "title": "当前入口",
                "feature_id": "feature_a",
            },
        },
        "object_kind_counts": {"work_package": 22},
        "formal_status_counts": {"blocked": 21, "in_progress": 1},
        "work_package_formal_status_counts": {
            "blocked": 21,
            "in_progress": 1,
        },
        "work_package_progress_counts": {
            "matched": 22,
            "no_progress_observed": 0,
            "implementation_in_progress": 1,
            "implementation_reported_complete": 0,
            "verification_pending_after_completion_claim": 0,
            "reported_blocker": 0,
            "waiting_on_dependency": 21,
            "formal_done": 0,
            "verification_failed": 0,
        },
        "latest_matched_work_update_at": "2026-08-04T10:00:00+08:00",
        "feature_count": 1,
        "feature_summaries": [_mixed_feature_summary()],
        "feature_summaries_truncated": False,
        "workstream_count": 1,
        "workstream_summaries": [],
        "workstream_summaries_truncated": False,
        "observation_coverage": {
            "covers": "central_accepted_route4_facts",
            "observed_through": "2026-08-04T10:00:00+08:00",
            "current_active_windows_fully_observed": "unknown",
            "limitations": [],
        },
    }
    payload = WorkApplicationViewPayload(
        project_id="project_agent_delivery",
        work_view_token=_token(),
        items=(_work_item(facts=facts),),
        last_delivered_fingerprint=_DIGEST,
        query_closure={
            "schema": "work_query_summary_closure.v2",
            "analysis_kind": "query_summary",
            "coverage_complete": True,
            "answer_ready": True,
            "project_id": "project_agent_delivery",
            "principal_fingerprint": _DIGEST,
            "scope_lifecycle_epoch": 2,
            "acl_version": 3,
            "catalog_revision": 4,
            "source_generation": 6,
            "query_view_generation": 6,
            "focus_digest": _DIGEST,
            "visible_object_digest": _DIGEST,
            "query_summary_digest": _DIGEST,
            "result_extent": "bounded",
            "matched_total": 22,
            "enumerated_item_count": 3,
            "enumeration_complete": False,
            "consumed_prefix_digest": _DIGEST,
            "continuation_pending": False,
            "truncation": {
                "feature_summaries": False,
                "workstream_summaries": False,
                "feature_notables": False,
            },
            "must_not_claim": [
                "代表项不是完整目录。",
                (
                    "进展计数是可重叠的正交事实维度，不得相加、当成互斥状态"
                    "或直接计算完成率。"
                ),
            ],
        },
    )

    delivered = project_work_application_view(payload)
    encoded = json.dumps(delivered, ensure_ascii=False)

    assert delivered["schema"] == "assist_work_application_view.v1"
    assert delivered["query_facts"]["matched_total"] == 22
    assert delivered["items"][0]["facts"]["matched_total"] == 22
    assert delivered["items"][0]["facts"]["target_resolution"][
        "resolved_object"
    ]["work_package_id"] == "wp_entry"
    delivered_feature = delivered["items"][0]["facts"]["feature_summaries"][0]
    assert delivered_feature["notable_work_packages"][
        "waiting_on_dependency"
    ][0]["title"] == "等待依赖"
    assert delivered_feature["notable_work_packages"]["reported_blocker"][0][
        "work_package_id"
    ] == "wp_complete_blocked"
    assert any(
        "可重叠的正交事实维度" in boundary
        for boundary in delivered["query_facts"]["must_not_claim"]
    )
    for forbidden in (
        "exact_selector",
        "work_view_token",
        "last_delivered_fingerprint",
        "principal_fingerprint",
        "scope_lifecycle_epoch",
        "acl_version",
        "catalog_revision",
        "source_generation",
        "query_view_generation",
        "focus_digest",
        "visible_object_digest",
        "query_summary_digest",
        "consumed_prefix_digest",
    ):
        assert f'"{forbidden}"' not in encoded


def test_agent_priority_query_facts_keep_actionability_without_proof() -> None:
    token = _token()
    item = _work_item(
        facts={
            "schema": "priority_entry_conclusion_facts.v1",
            "dependency_root_count": 1,
            "dependency_root_ids": ["wp_entry"],
        }
    )
    payload = WorkApplicationViewPayload(
        project_id=token.project_id,
        work_view_token=token,
        items=(item,),
        last_delivered_fingerprint=_DIGEST,
        query_closure={
            "schema": "public_work_query_closure.v2",
            "analysis_kind": "priority_entry",
            "coverage_complete": True,
            "answer_ready": True,
            "catalog_revision": 4,
            "query_view_generation": 6,
            "total_work_packages": 22,
            "unfinished_work_packages": 22,
            "formal_status_counts": {"blocked": 21, "in_progress": 1},
            "dependency_root_count": 1,
            "dependency_root_ids": ["wp_entry"],
            "unique_entry": {
                "work_package_id": "wp_entry",
                "title": "当前入口",
            },
            "direct_successors": [
                {
                    "work_package_id": "wp_next",
                    "title": "直接后继",
                    "dependency_gate_cleared_after_entry": True,
                }
            ],
            "proof_digest": _DIGEST,
            "must_not_claim": ["不代表工作已经完成。"],
            "reasons": [],
        },
    )

    query_facts = project_work_application_view(payload)["query_facts"]

    assert query_facts["schema"] == "assist_priority_entry_query_facts.v1"
    assert query_facts["unique_entry"]["work_package_id"] == "wp_entry"
    assert query_facts["direct_successors"][0]["work_package_id"] == "wp_next"
    assert "proof_digest" not in query_facts
    assert "catalog_revision" not in query_facts


def test_agent_envelope_and_conflict_hide_binding_and_exact_evidence() -> None:
    authoritative = ConflictFact(
        source_kind="evidence_claim",
        source_ref="正式设计",
        claim="重试必须携带幂等标识。",
        evidence_claim_ref="claim_authoritative",
        exact_selector={"schema": "design_selector.v1", "revision": 7},
        content_digest=_DIGEST,
    )
    observed = ConflictFact(
        source_kind="agent_observation",
        source_ref="src/auth.py",
        claim="当前重试没有幂等标识。",
        evidence_claim_ref="claim_observed",
        content_digest=_DIGEST,
    )
    payload = ConflictViewPayload(
        conflicts=(
            ConflictItem(
                conflict_type="code_vs_official_design",
                conflict_key="auth.retry",
                summary="当前实现与正式设计冲突。",
                current_fact=observed,
                authoritative_fact=authoritative,
                impact="可能重复提交请求。",
                options=("先补幂等标识", "停止本次改动"),
                resolution_required="user_direction",
                user_question="是否先补幂等能力？",
            ),
        )
    )
    envelope = ConsumptionEnvelope(
        envelope_id="envelope_conflict",
        profile_id="design_decision.v1",
        payload_type="conflict_view",
        evidence_binding_ids=("binding_design",),
        capability="compare",
        output_target="review current change",
        authority_domain="official_design",
        freshness="current",
        confidence="high",
        applies_to=("module:auth",),
        action_delta="先解决正式冲突再继续。",
        must_not_claim=("用户决定前不能继续。",),
        conflict_keys=("auth.retry",),
        invalidation_keys=("selector_stale",),
        payload=payload,
    )

    delivered = project_consumption_envelope(envelope)
    encoded = json.dumps(delivered, ensure_ascii=False)

    assert delivered["schema"] == "assist_action_context.v1"
    assert delivered["detail_ref"] == "envelope_conflict"
    assert '"evidence_binding_refs"' not in encoded
    assert delivered["payload"]["conflicts"][0]["user_question"] == (
        "是否先补幂等能力？"
    )
    for forbidden in (
        "profile_id",
        "evidence_binding_ids",
        "conflict_keys",
        "invalidation_keys",
        "exact_selector",
        "content_digest",
        "evidence_claim_ref",
    ):
        assert f'"{forbidden}"' not in encoded


def test_agent_evidence_projection_keeps_refs_needed_for_reported_conflict() -> None:
    claim = EvidenceClaim(
        evidence_claim_ref="claim_design_retry",
        claim="重试必须携带幂等标识。",
        role="must_follow",
        comparison_key="auth.retry.idempotency",
        semantic_value="required",
    )
    envelope = ConsumptionEnvelope(
        envelope_id="envelope_design",
        profile_id="design_decision.v1",
        payload_type="evidence_claims",
        evidence_binding_ids=("binding_design_retry",),
        capability="review_against",
        output_target="review retry implementation",
        authority_domain="official_design",
        freshness="current",
        confidence="high",
        applies_to=("module:auth",),
        action_delta="按正式幂等约束检查当前实现。",
        must_not_claim=(),
        conflict_keys=(),
        invalidation_keys=("selector_stale",),
        payload=EvidenceClaimsPayload(claims=(claim,)),
    )

    delivered = project_consumption_envelope(
        envelope,
        claim_binding_refs={
            claim.evidence_claim_ref: ("binding_design_retry",),
        },
    )

    assert "evidence_binding_refs" not in delivered
    delivered_claim = delivered["payload"]["claims"][0]
    assert delivered_claim["detail_ref"] == "claim_design_retry"
    assert delivered_claim["claim"] == "重试必须携带幂等标识。"
    assert delivered_claim["evidence_binding_refs"] == [
        "binding_design_retry"
    ]
    assert "exact_selector" not in json.dumps(delivered, ensure_ascii=False)

    with pytest.raises(
        ValueError,
        match="assist_agent_design_claim_binding_ambiguous",
    ):
        project_consumption_envelope(
            envelope,
            claim_binding_refs={
                claim.evidence_claim_ref: (
                    "binding_design_retry",
                    "binding_design_retry_other",
                ),
            },
        )


def test_agent_binding_refs_are_current_design_claim_only() -> None:
    claim = EvidenceClaim(
        evidence_claim_ref="claim_scope_boundary",
        claim="只能在当前正式设计边界内使用。",
        role="must_follow",
    )
    refs = {claim.evidence_claim_ref: ("binding_scope_boundary",)}

    def envelope(*, profile_id: str, freshness: str, item: EvidenceClaim) -> ConsumptionEnvelope:
        return ConsumptionEnvelope(
            envelope_id=f"envelope_{profile_id}_{freshness}_{item.role}",
            profile_id=profile_id,
            payload_type="evidence_claims",
            evidence_binding_ids=("binding_scope_boundary",),
            capability="apply",
            output_target="apply current boundary",
            authority_domain="official_design",
            freshness=freshness,
            confidence="high",
            applies_to=("module:auth",),
            action_delta="应用当前边界。",
            must_not_claim=(),
            conflict_keys=(),
            invalidation_keys=("selector_stale",),
            payload=EvidenceClaimsPayload(claims=(item,)),
        )

    non_design = project_consumption_envelope(
        envelope(
            profile_id="project_context.v1",
            freshness="current",
            item=claim,
        ),
        claim_binding_refs=refs,
    )
    historical = project_consumption_envelope(
        envelope(
            profile_id="design_decision.v1",
            freshness="historical",
            item=claim,
        ),
        claim_binding_refs=refs,
    )
    removed = EvidenceClaim(
        evidence_claim_ref="claim_removed_boundary",
        claim="旧边界已经移除。",
        role="reference",
    )
    removed_projection = project_consumption_envelope(
        envelope(
            profile_id="design_decision.v1",
            freshness="current",
            item=removed,
        ),
        claim_binding_refs={
            removed.evidence_claim_ref: ("binding_scope_boundary",),
        },
    )
    lens = ConsumptionEnvelope(
        envelope_id="envelope_professional_lens",
        profile_id="user_professional_lens.v1",
        payload_type="professional_lens_view",
        evidence_binding_ids=("binding_scope_boundary",),
        capability="activate_lens",
        output_target="apply professional method",
        authority_domain="user_shared_method",
        freshness="current",
        confidence="high",
        applies_to=("module:auth",),
        action_delta="应用已分享的方法。",
        must_not_claim=(),
        conflict_keys=(),
        invalidation_keys=("selector_stale",),
        payload=ProfessionalLensViewPayload(
            subject_user_id="gz1234",
            focus_identity="Boundary Review Method",
            use_contract_kind="persistent_output",
            allowed_uses=("review",),
            forbidden_uses=tuple(sorted(PROFESSIONAL_LENS_FORBIDDEN_USES)),
            method_claims=(claim,),
        ),
    )
    lens_projection = project_consumption_envelope(
        lens,
        claim_binding_refs=refs,
    )
    assert lens_projection["payload"]["schema"] == "assist_professional_lens.v3"
    assert lens_projection["payload"]["focus_identity"] == (
        "Boundary Review Method"
    )

    for projected in (
        non_design,
        historical,
        removed_projection,
        lens_projection,
    ):
        assert "evidence_binding_refs" not in json.dumps(
            projected,
            ensure_ascii=False,
        )


def test_agent_active_mode_exposes_boundaries_without_binding_ids() -> None:
    mode = ModeInstance(
        mode_instance_id="mode_professional_lens",
        mode_kind="professional_lens",
        profile_id="user_professional_lens.v1",
        targets=ModeTargets(
            member_ids=("gz1234",),
            modules=("auth",),
        ),
        evidence_binding_ids=("binding_method",),
        activation_source="explicit_user_request",
        allowed_outputs=("plan", "review"),
        expires_on=("task_closed", "permission_changed"),
        state="active",
        payload=ProfessionalLensModePayload(
            subject_user_id="gz1234",
            focus_identity="Boundary Review Method",
            allowed_uses=("plan", "review"),
        ),
    )

    delivered = project_active_mode(mode)

    assert delivered["schema"] == "assist_active_mode.v3"
    assert delivered["state"] == "active"
    assert delivered["payload"]["subject_user_id"] == "gz1234"
    assert delivered["payload"]["focus_identity"] == "Boundary Review Method"
    assert "mode_instance_id" not in delivered
    assert "profile_id" not in delivered
    assert "evidence_binding_ids" not in delivered

    paused = mode.transition("paused")
    update = project_mode_update(
        paused,
        operation="pause",
        output_use="review",
    )
    assert update == {
        "schema": "assist_mode_update.v2",
        "mode_kind": "professional_lens",
        "operation": "pause",
        "outcome": "paused",
        "state": "paused",
        "current_output_applicable": False,
        "boundary": {
            "subject_user_id": "gz1234",
            "focus_identity": "Boundary Review Method",
            "allowed_uses": ["plan", "review"],
            "forbidden_uses": list(
                paused.payload.forbidden_uses
            ),
            "precedence": "below_official_project_facts",
        },
    }
    with pytest.raises(
        AssistDomainError,
        match="assist_agent_delivery_mode_not_active",
    ):
        project_active_mode(paused)


def test_agent_diagnostics_hide_internal_evidence_and_delivery_ids() -> None:
    delivered = project_agent_diagnostics(
        (
            {
                "route_scope": "consumption_kernel",
                "reason": "binding_applicability_scope_changed",
                "binding_id": "binding_internal",
                "envelope_id": "envelope_internal",
                "resource_id": "resource_internal",
                "proof_digest": _DIGEST,
                "scope_dimension": "module",
            },
            {
                "route_scope": "design_thinking",
                "conflict_type": "official_fact_conflict",
                "resolution_required": "user_direction",
                "conflict_key": "internal.key",
                "message": "需要用户选择。",
            },
        )
    )

    assert delivered == [
        {
            "route_scope": "consumption_kernel",
            "reason": "binding_applicability_scope_changed",
            "scope_dimension": "module",
        },
        {
            "route_scope": "design_thinking",
            "conflict_type": "official_fact_conflict",
            "resolution_required": "user_direction",
            "message": "需要用户选择。",
        },
    ]
