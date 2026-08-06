from __future__ import annotations

from dataclasses import replace
import json

import pytest

from shared_context.contracts.assist_public_work import public_work_focus_digest
from shared_context.contracts.utils import sha256_text, stable_id
from shared_context.plugin.assist_runtime.domain import (
    ApplicationCursor,
    AssistDomainError,
    AssistTaskAggregate,
    AssistTicket,
    BindingApplicabilityScope,
    BindingSourceApplicability,
    ConflictFact,
    ConflictItem,
    ConflictViewPayload,
    ConsumptionEnvelope,
    ContextLease,
    EvidenceBinding,
    EvidenceSubjectCoverage,
    EvidenceClaim,
    EvidenceClaimsPayload,
    ModeInstance,
    ModeTargets,
    PROFESSIONAL_LENS_ALLOWED_USES,
    ProfessionalLensModePayload,
    ProfessionalLensViewPayload,
    PublicWorkPulseCursorPayload,
    VerificationOutcome,
    WorkApplicationItem,
    WorkApplicationViewPayload,
    WorkViewToken,
    evidence_claim_ref,
    merge_verification_outcomes,
    non_named_design_identity_fence_digests,
)
from shared_context.plugin.assist_runtime.domain.application_cursor import (
    PublicWorkQueryBaseline,
)


NOW = "2026-07-29T10:00:00+08:00"
LATER = "2026-07-29T10:01:00+08:00"


def _work_query_baseline() -> PublicWorkQueryBaseline:
    query = "wp_1"
    focus_workstream_ids: tuple[str, ...] = ()
    focus_feature_ids: tuple[str, ...] = ()
    focus_work_package_ids = ("wp_1",)
    return PublicWorkQueryBaseline(
        query=query,
        analysis_kind="none",
        result_extent="bounded",
        max_total_items=3,
        page_size=3,
        focus_workstream_ids=focus_workstream_ids,
        focus_feature_ids=focus_feature_ids,
        focus_work_package_ids=focus_work_package_ids,
        focus_digest=public_work_focus_digest(
            query=query,
            max_total_items=3,
            result_extent="bounded",
            focus={
                "workstream_ids": focus_workstream_ids,
                "feature_ids": focus_feature_ids,
                "work_package_ids": focus_work_package_ids,
            },
            analysis_kind="none",
        ),
    )


def _binding(binding_id: str = "binding_design") -> EvidenceBinding:
    return EvidenceBinding(
        binding_id=binding_id,
        coverage_key="module:auth.login:design_rationale",
        route_scope="design_thinking",
        resource_kind="design_evolution",
        resource_id="design_1",
        covered_context_types=("design_rationale",),
        applicability_scope=BindingApplicabilityScope(
            workspace_id="workspace_1",
            project_id="project_1",
            entity_fingerprint=sha256_text("entities"),
            goal_fingerprint=sha256_text("goal"),
            planned_actions_fingerprint=sha256_text("actions"),
            output_target_fingerprint=sha256_text("output"),
            required_subjects_fingerprint=sha256_text("[]"),
            task_phase="implement",
        ),
        source_applicability=BindingSourceApplicability(),
        exact_selector={
            "route_scope": "design_thinking",
            "resource_id": "design_1",
            "revision": 4,
        },
        fragment_locator="claim:rationale-2",
        usage_role="must_follow",
        content_fence=sha256_text("design revision 4"),
        permission_fence="grant:design_1:revision:2",
        lifecycle_fence="scope:project_1:epoch:3",
        invalidation_keys=(
            "selector_stale",
            "module_changed",
            "permission_changed",
        ),
    )


def _non_named_design_coverage(
    binding: EvidenceBinding,
) -> EvidenceSubjectCoverage:
    canonical_name = "Retry policy"
    canonical_object_key = "retry-policy"
    subject_ref = stable_id(
        "design_subject",
        "design_decision:design_object:retry policy",
    )
    selector_digest = sha256_text(
        json.dumps(
            binding.exact_selector,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    identity_digest = sha256_text("governed retry policy identity")
    snapshot_fence, frontier_fence = non_named_design_identity_fence_digests(
        subject_ref=subject_ref,
        resource_id=binding.resource_id,
        canonical_object_key=canonical_object_key,
        canonical_name=canonical_name,
        exact_selector_digest=selector_digest,
        identity_digest=identity_digest,
    )
    return EvidenceSubjectCoverage(
        authority_domain="design_decision",
        subject_kind="design_object",
        subject_ref=subject_ref,
        identity_value=canonical_name,
        canonical_object_key=canonical_object_key,
        canonical_name=canonical_name,
        matched_identity=canonical_object_key,
        match_basis="bound_canonical_object",
        resource_id=binding.resource_id,
        exact_selector_digest=selector_digest,
        identity_digest=identity_digest,
        identity_snapshot_fence_digest=snapshot_fence,
        identity_frontier_digest=frontier_fence,
    )


def _token() -> WorkViewToken:
    baseline = _work_query_baseline()
    return WorkViewToken(
        project_id="project_1",
        principal_fingerprint=sha256_text("principal:user_1"),
        scope_lifecycle_epoch=3,
        acl_version=4,
        catalog_revision=12,
        source_generation=31,
        query_view_generation=30,
        focus_digest=baseline.focus_digest,
        visible_object_digest=sha256_text("wp_1:revision:7"),
    )


def _aggregate_with_children() -> AssistTaskAggregate:
    binding = _binding()
    lens_binding = EvidenceBinding(
        **{
            **binding.__dict__,
            "binding_id": "binding_lens",
            "coverage_key": "user:user_a:method",
            "route_scope": "user_distillation",
            "resource_kind": "user_method_playbook",
            "covered_context_types": (),
            "exact_selector": {
                "canonical_resource_id": "card_user_a",
                "canonical_revision": 1,
            },
            "fragment_locator": "handbook_projection:turn_1",
            "invalidation_keys": (
                "selector_stale",
                "task_changed",
                "permission_changed",
            ),
        }
    )
    work_binding = EvidenceBinding(
        **{
            **binding.__dict__,
            "binding_id": "binding_work",
            "coverage_key": "wp_1:work_package:wp_1",
            "route_scope": "public_project_work_progress",
            "resource_kind": "work_package",
            "covered_context_types": ("work_progress",),
            "exact_selector": {
                "project_id": "project_1",
                "work_package_id": "wp_1",
                "catalog_revision": 12,
            },
            "fragment_locator": "public_work:exact_summary",
            "invalidation_keys": (
                "work_view_token_changed",
                "permission_changed",
                "scope_changed",
            ),
        }
    )
    lease = ContextLease(
        lease_id="lease_1",
        state="valid",
        covered_context_types=("design_rationale", "work_progress"),
        bindings=(binding, lens_binding, work_binding),
    )
    aggregate = AssistTaskAggregate.new(
        task_id="task_parent",
        agent_name="codex",
        session_ref="session_parent",
        window_ref="window_parent",
        workspace_id="workspace_1",
        workspace_path_fingerprint=sha256_text("D:/project"),
        project_id="project_1",
        task_phase="implement",
        context_lease=lease,
        now=NOW,
    )
    mode = ModeInstance(
        mode_instance_id="mode_lens_1",
        mode_kind="professional_lens",
        profile_id="user_professional_lens.v1",
        targets=ModeTargets(member_ids=("user_a",), modules=("auth.login",)),
        evidence_binding_ids=(lens_binding.binding_id,),
        activation_source="explicit_user_request",
        allowed_outputs=("plan", "review", "question_ordering"),
        expires_on=("task_changed", "user_disabled", "permission_changed"),
        state="active",
        payload=ProfessionalLensModePayload(
            subject_user_id="user_a",
            focus_identity="Boundary Review Method",
            allowed_uses=("plan", "review", "question_ordering"),
        ),
    )
    cursor = ApplicationCursor(
        cursor_id="cursor_work_1",
        cursor_kind="public_work_pulse",
        state="active",
        payload=PublicWorkPulseCursorPayload(
            project_id="project_1",
            role_view="member",
            query_baseline=_work_query_baseline(),
            known_work_view_token=_token(),
            last_delivered_fingerprint=sha256_text("work delta 1"),
            work_item_binding_ids=(work_binding.binding_id,),
        ),
    )
    return aggregate.evolve(
        updated_at=LATER,
        mode_instances=(mode,),
        application_cursors=(cursor,),
    )


def test_subject_coverage_fences_are_closed_and_source_bound() -> None:
    base_binding = _binding("binding_subject_coverage")
    coverage = _non_named_design_coverage(base_binding)
    binding = replace(base_binding, subject_coverage=(coverage,))
    lease = ContextLease.empty("lease_subject_coverage").replace_bindings(
        (binding,)
    )

    serialized = lease.to_dict()
    serialized_binding = serialized["bindings"][0]
    serialized_coverage = serialized_binding["subject_coverage"][0]
    assert serialized["schema"] == "assist_context_lease.v5"
    assert serialized_binding["schema"] == "assist_evidence_binding.v6"
    assert serialized_coverage["schema"] == (
        "assist_evidence_subject_coverage.v2"
    )
    assert serialized_coverage["identity_snapshot_fence_digest"] == (
        coverage.identity_snapshot_fence_digest
    )
    assert serialized_coverage["identity_frontier_digest"] == (
        coverage.identity_frontier_digest
    )
    assert ContextLease.from_dict(serialized) == lease

    missing_fence = coverage.to_dict()
    missing_fence.pop("identity_frontier_digest")
    with pytest.raises(AssistDomainError):
        EvidenceSubjectCoverage.from_dict(missing_fence)

    legacy = coverage.to_dict()
    legacy["schema"] = "assist_evidence_subject_coverage.v1"
    with pytest.raises(
        AssistDomainError,
        match="evidence_subject_coverage_schema_invalid",
    ):
        EvidenceSubjectCoverage.from_dict(legacy)

    forged_non_named_fence = coverage.to_dict()
    forged_non_named_fence["identity_frontier_digest"] = sha256_text(
        "uncontrolled broad identity fence"
    )
    with pytest.raises(
        AssistDomainError,
        match="evidence_subject_coverage_non_named_fence_mismatch",
    ):
        EvidenceSubjectCoverage.from_dict(forged_non_named_fence)


def test_final_domain_models_are_closed_round_trip_contracts() -> None:
    aggregate = _aggregate_with_children()
    serialized = aggregate.to_dict()
    assert serialized["schema"] == "assist_task_aggregate.v8"
    assert serialized["attention_policy"]["schema"] == (
        "assist_task_attention_policy.v1"
    )
    assert not {
        "parent_task_id",
        "parent_task_generation",
        "parent_task_revision",
    }.intersection(serialized)
    serialized_binding = serialized["context_lease"]["bindings"][0]
    assert serialized_binding["schema"] == "assist_evidence_binding.v6"
    assert serialized["context_lease"]["schema"] == "assist_context_lease.v5"
    assert serialized_binding["applicability_scope"]["schema"] == (
        "assist_binding_applicability_scope.v2"
    )
    assert "inherited_from" not in serialized_binding
    restored = AssistTaskAggregate.from_dict(serialized)
    assert restored == aggregate

    legacy_aggregate = aggregate.to_dict()
    legacy_aggregate["schema"] = "assist_task_aggregate.v7"
    with pytest.raises(
        AssistDomainError,
        match="assist_task_aggregate_schema_invalid",
    ):
        AssistTaskAggregate.from_dict(legacy_aggregate)

    legacy_lease = aggregate.to_dict()
    legacy_lease["context_lease"]["schema"] = "assist_context_lease.v4"
    with pytest.raises(AssistDomainError, match="context_lease_schema_invalid"):
        AssistTaskAggregate.from_dict(legacy_lease)

    legacy_binding = aggregate.to_dict()
    legacy_binding["context_lease"]["bindings"][0]["schema"] = (
        "assist_evidence_binding.v5"
    )
    with pytest.raises(AssistDomainError, match="evidence_binding_schema_invalid"):
        AssistTaskAggregate.from_dict(legacy_binding)

    legacy_applicability = aggregate.to_dict()
    legacy_applicability["context_lease"]["bindings"][0][
        "applicability_scope"
    ]["schema"] = "assist_binding_applicability_scope.v1"
    with pytest.raises(
        AssistDomainError,
        match="binding_applicability_scope_schema_invalid",
    ):
        AssistTaskAggregate.from_dict(legacy_applicability)
    serialized_cursor = serialized["application_cursors"][0]["payload"]
    assert serialized_cursor["schema"] == "public_work_pulse_cursor_payload.v5"
    assert serialized_cursor["query_baseline"]["schema"] == (
        "public_work_query_baseline.v1"
    )

    missing_baseline = aggregate.to_dict()
    missing_baseline["application_cursors"][0]["payload"].pop(
        "query_baseline"
    )
    with pytest.raises(AssistDomainError, match="fields_invalid"):
        AssistTaskAggregate.from_dict(missing_baseline)

    legacy_cursor = aggregate.to_dict()
    legacy_cursor["application_cursors"][0]["payload"]["schema"] = (
        "public_work_pulse_cursor_payload.v4"
    )
    with pytest.raises(
        AssistDomainError,
        match="public_work_pulse_cursor_schema_invalid",
    ):
        AssistTaskAggregate.from_dict(legacy_cursor)

    ticket = aggregate.ticket(
        directive_nonce="nonce_1",
        checkpoint_required=True,
    )
    assert AssistTicket.from_dict(ticket.to_dict()) == ticket

    token = _token()
    assert WorkViewToken.from_dict(token.to_dict()) == token

    invalid = aggregate.to_dict()
    invalid["legacy_catalog_version"] = 4
    with pytest.raises(AssistDomainError, match="fields_invalid"):
        AssistTaskAggregate.from_dict(invalid)


def test_aggregate_rejects_duplicate_nonclosed_mode_semantic_identity() -> None:
    aggregate = _aggregate_with_children()
    mode = aggregate.mode_instances[0]

    with pytest.raises(
        AssistDomainError,
        match="mode_semantic_identity_duplicate",
    ):
        replace(
            aggregate,
            mode_instances=(
                mode,
                replace(mode, mode_instance_id="mode_lens_2"),
            ),
        )


def test_work_view_token_accepts_progress_unicode_project_id() -> None:
    project_id = "共享上下文能力推荐插件"
    baseline = _work_query_baseline()
    token = WorkViewToken(
        project_id=project_id,
        principal_fingerprint=sha256_text("principal:user_1"),
        scope_lifecycle_epoch=1,
        acl_version=1,
        catalog_revision=0,
        source_generation=1,
        query_view_generation=1,
        focus_digest=baseline.focus_digest,
        visible_object_digest=sha256_text("empty-view"),
    )

    assert WorkViewToken.from_dict(token.to_dict()) == token
    cursor = ApplicationCursor(
        cursor_id="cursor_unicode_project",
        cursor_kind="public_work_pulse",
        state="active",
        payload=PublicWorkPulseCursorPayload(
            project_id=project_id,
            role_view="maintainer",
            query_baseline=baseline,
            known_work_view_token=token,
            last_delivered_fingerprint=sha256_text("unicode-project-view"),
            work_item_binding_ids=(),
        ),
    )
    assert ApplicationCursor.from_dict(cursor.to_dict()) == cursor

    item = WorkApplicationItem(
        item_id="work_item_unicode_project",
        item_kind="work_brief",
        title="中文项目任务",
        summary="使用 Progress 的合法 Unicode project_id。",
        facts={
            "schema": "work_object_facts.v1",
            "object_kind": "work_package",
            "formal_status": "in_progress",
            "verification_status": "missing",
        },
        exact_selector={"project_id": project_id, "work_package_id": "wp_1"},
        allowed_actions=("read_exact_work_item",),
        boundaries=("respect current role",),
    )
    payload = WorkApplicationViewPayload(
        project_id=project_id,
        work_view_token=token,
        items=(item,),
        last_delivered_fingerprint=sha256_text("unicode-project-payload"),
        query_closure={},
    )
    assert WorkApplicationViewPayload.from_dict(payload.to_dict()) == payload

    aggregate = replace(
        _aggregate_with_children(),
        project_id=project_id,
        application_cursors=(cursor,),
    )
    assert AssistTaskAggregate.from_dict(aggregate.to_dict()) == aggregate


def test_evidence_claim_ref_is_deterministic_at_claim_granularity() -> None:
    selector = _binding().exact_selector
    first = evidence_claim_ref(
        selector,
        "claim:rationale-2",
        "Retries  require an idempotency key.",
    )
    equivalent = evidence_claim_ref(
        selector,
        "claim:rationale-2",
        "Retries require an idempotency key.",
    )
    changed_fragment = evidence_claim_ref(
        selector,
        "claim:rationale-3",
        "Retries require an idempotency key.",
    )
    assert first == equivalent
    assert first != changed_fragment


def test_consumption_envelope_preserves_typed_payloads() -> None:
    binding = _binding()
    claim = EvidenceClaim.from_evidence(
        exact_selector=binding.exact_selector,
        fragment_locator=binding.fragment_locator,
        claim="Automatic retries must carry an idempotency key.",
        role="must_follow",
        boundaries=("applies_to:auth.login",),
        must_not_claim=("the endpoint is already idempotent",),
    )
    evidence = ConsumptionEnvelope(
        envelope_id="envelope_1",
        profile_id="design_decision.v1",
        payload_type="evidence_claims",
        evidence_binding_ids=(binding.binding_id,),
        capability="review_against",
        output_target="针对当前重试方案的代码评审",
        authority_domain="design_decision",
        freshness="current",
        confidence="high",
        applies_to=("module:auth.login",),
        action_delta="Add an explicit idempotency-key review check.",
        must_not_claim=("the endpoint is already idempotent",),
        conflict_keys=(),
        invalidation_keys=("selector_stale", "module_changed"),
        payload=EvidenceClaimsPayload(claims=(claim,)),
    )
    assert ConsumptionEnvelope.from_dict(evidence.to_dict()) == evidence

    work_item = WorkApplicationItem(
        item_id="work_item_1",
        item_kind="completion_gate",
        title="Retry implementation verification",
        summary="A tester attestation is required after implementation.",
        facts={
            "schema": "work_object_facts.v1",
            "object_kind": "work_package",
            "formal_status": "ready_for_verification",
            "verification_status": "missing",
        },
        exact_selector={"project_id": "project_1", "work_package_id": "wp_1"},
        allowed_actions=("verify",),
        boundaries=("developer completion does not imply done",),
    )
    work = replace(
        evidence,
        envelope_id="envelope_work_1",
        profile_id="public_work.v1",
        payload_type="work_application_view",
        capability="watch_delta",
        authority_domain="public_project_work",
        payload=WorkApplicationViewPayload(
            project_id="project_1",
            work_view_token=_token(),
            items=(work_item,),
            last_delivered_fingerprint=sha256_text("completion gate"),
            query_closure={},
        ),
    )
    assert ConsumptionEnvelope.from_dict(work.to_dict()) == work

    legacy_item = work_item.to_dict()
    legacy_item["schema"] = "work_application_item.v1"
    with pytest.raises(AssistDomainError, match="work_application_item_schema_invalid"):
        WorkApplicationItem.from_dict(legacy_item)

    with pytest.raises(AssistDomainError, match="work_application_facts_schema_invalid"):
        WorkApplicationItem(
            item_id="work_item_unknown_facts",
            item_kind="work_brief",
            title="Unknown facts",
            summary="Unknown facts must not cross the consumption boundary.",
            facts={"schema": "unknown_work_facts.v1"},
            exact_selector=None,
            allowed_actions=(),
            boundaries=("bounded",),
        )

    with pytest.raises(AssistDomainError, match="observed_stage_ids"):
        WorkApplicationItem(
            item_id="work_item_oversized_facts",
            item_kind="work_brief",
            title="Oversized facts",
            summary="Typed facts remain bounded.",
            facts={
                "schema": "work_package_delivery_facts.v1",
                "object_kind": "work_package",
                "work_package_id": "wp_oversized",
                "formal_status": "in_progress",
                "implementation_status": "in_progress",
                "implementation_reported_complete": False,
                "completion_claim_provenance": "none",
                "verification_status": "missing",
                "latest_progress": "",
                "current_blocker": "",
                "next_action": "",
                "catalog_planned_stage_id": "implementation",
                "observed_stage_ids": [f"stage_{index}" for index in range(17)],
                "blocked_reason_types": [],
                "declared_dependencies": [],
                "blocking_dependencies": [],
            },
            exact_selector=None,
            allowed_actions=(),
            boundaries=("bounded",),
        )

    conflict_item = ConflictItem(
        conflict_type="official_fact_conflict",
        conflict_key="module:auth.login:retry_policy",
        summary="Two official retry policies disagree.",
        current_fact=ConflictFact(
            source_kind="agent_observation",
            source_ref="src/auth/login.py:10",
            claim="The code retries without an idempotency key.",
            evidence_claim_ref="claim_other",
            content_digest=sha256_text("current code fact"),
        ),
        authoritative_fact=ConflictFact(
            source_kind="evidence_claim",
            source_ref="design_1",
            claim=claim.claim,
            evidence_claim_ref=claim.evidence_claim_ref,
            exact_selector=dict(binding.exact_selector),
            content_digest=binding.content_fence,
        ),
        impact="Retry behavior may duplicate side effects.",
        options=("Follow the design", "Revise the design"),
        resolution_required="user_direction",
        user_question="Which official retry policy is current?",
    )
    conflict = replace(
        evidence,
        envelope_id="envelope_conflict_1",
        payload_type="conflict_view",
        capability="compare",
        conflict_keys=(conflict_item.conflict_key,),
        payload=ConflictViewPayload(conflicts=(conflict_item,)),
    )
    assert ConsumptionEnvelope.from_dict(conflict.to_dict()) == conflict


def test_closed_aggregate_closes_all_substate_and_cannot_reopen() -> None:
    aggregate = _aggregate_with_children()
    closed = aggregate.close(updated_at="2026-07-29T10:04:00+08:00")
    assert closed.status == "closed"
    assert closed.context_lease.state == "closed"
    assert {item.state for item in closed.mode_instances} == {"closed"}
    assert {item.state for item in closed.application_cursors} == {"closed"}

    with pytest.raises(AssistDomainError, match="task_status_transition_invalid"):
        closed.evolve(
            updated_at="2026-07-29T10:05:00+08:00",
            status="active",
        )


def test_hook_dirty_keys_only_touch_related_bindings_and_application_cursor() -> None:
    aggregate = _aggregate_with_children()
    module_dirty = aggregate.mark_dirty(
        ("module_changed",),
        updated_at="2026-07-29T10:03:00+08:00",
    )
    assert module_dirty.context_lease.state == "dirty"
    assert module_dirty.application_cursors[0].state == "active"

    work_dirty = module_dirty.mark_dirty(
        ("work_view_token_changed",),
        updated_at="2026-07-29T10:04:00+08:00",
    )
    assert work_dirty.application_cursors[0].state == "dirty"


def test_active_mode_requires_valid_same_route_evidence() -> None:
    aggregate = _aggregate_with_children()
    mode = aggregate.mode_instances[0]
    bindings = tuple(
        item.transition("dirty")
        if item.binding_id in mode.evidence_binding_ids
        else item
        for item in aggregate.context_lease.bindings
    )

    with pytest.raises(
        AssistDomainError,
        match="active_mode_requires_valid_evidence",
    ):
        replace(
            aggregate,
            context_lease=aggregate.context_lease.replace_bindings(bindings),
        )

    with pytest.raises(
        AssistDomainError,
        match="mode_evidence_route_mismatch",
    ):
        replace(
            aggregate,
            mode_instances=(
                replace(
                    mode,
                    evidence_binding_ids=(
                        aggregate.context_lease.bindings[0].binding_id,
                    ),
                ),
            ),
        )


def test_active_cursor_requires_valid_public_work_evidence() -> None:
    aggregate = _aggregate_with_children()
    cursor = aggregate.application_cursors[0]
    work_binding_ids = set(cursor.payload.work_item_binding_ids)
    bindings = tuple(
        item.transition("invalid")
        if item.binding_id in work_binding_ids
        else item
        for item in aggregate.context_lease.bindings
    )

    with pytest.raises(
        AssistDomainError,
        match="active_cursor_requires_valid_evidence",
    ):
        replace(
            aggregate,
            context_lease=aggregate.context_lease.replace_bindings(bindings),
        )

    with pytest.raises(
        AssistDomainError,
        match="cursor_evidence_route_mismatch",
    ):
        replace(
            aggregate,
            application_cursors=(
                replace(
                    cursor,
                    payload=replace(
                        cursor.payload,
                        work_item_binding_ids=(
                            aggregate.context_lease.bindings[0].binding_id,
                        ),
                    ),
                ),
            ),
        )


def test_professional_lens_cannot_drop_safety_boundaries() -> None:
    with pytest.raises(
        AssistDomainError,
        match="professional_lens_forbidden_uses_incomplete",
    ):
        ProfessionalLensModePayload(
            subject_user_id="user_a",
            focus_identity="Boundary Review Method",
            allowed_uses=("plan",),
            forbidden_uses=("identity_impersonation",),
        )


@pytest.mark.parametrize(
    "focus_identity",
    ("", " Boundary Review Method", "Boundary Review Method ", "A\nB", "A\tB"),
)
def test_professional_lens_focus_identity_is_closed(
    focus_identity: str,
) -> None:
    with pytest.raises(
        AssistDomainError,
        match="professional_lens_focus_identity_invalid",
    ):
        ProfessionalLensModePayload(
            subject_user_id="user_a",
            focus_identity=focus_identity,
            allowed_uses=("review",),
        )


def test_same_member_lens_identity_uses_normalized_focus() -> None:
    aggregate = _aggregate_with_children()
    original = aggregate.mode_instances[0]
    equivalent = replace(
        original,
        mode_instance_id="mode_lens_equivalent_focus",
        payload=replace(
            original.payload,
            focus_identity="boundary   review method",
        ),
    )
    with pytest.raises(
        AssistDomainError,
        match="mode_semantic_identity_duplicate",
    ):
        replace(
            aggregate,
            mode_instances=(original, equivalent),
        )

    distinct = replace(
        equivalent,
        mode_instance_id="mode_lens_distinct_focus",
        payload=replace(
            equivalent.payload,
            focus_identity="Alternative Review Method",
        ),
    )
    combined = replace(
        aggregate,
        mode_instances=(original, distinct),
    )
    assert len(combined.mode_instances) == 2


def test_professional_lens_mode_identity_cannot_change_in_place() -> None:
    aggregate = _aggregate_with_children()
    original = aggregate.mode_instances[0]
    mutated = replace(
        original,
        payload=replace(
            original.payload,
            focus_identity="Alternative Review Method",
        ),
    )

    with pytest.raises(
        AssistDomainError,
        match="mode_instance_identity_changed",
    ):
        aggregate.evolve(
            updated_at="2026-07-29T10:02:00+08:00",
            mode_instances=(mutated,),
        )


@pytest.mark.parametrize(
    "allowed_use",
    tuple(sorted(PROFESSIONAL_LENS_ALLOWED_USES)),
)
def test_professional_lens_mode_payload_accepts_every_allowed_use(
    allowed_use: str,
) -> None:
    payload = ProfessionalLensModePayload(
        subject_user_id="user_a",
        focus_identity="Boundary Review Method",
        allowed_uses=(allowed_use,),
    )

    assert ProfessionalLensModePayload.from_dict(payload.to_dict()) == payload


@pytest.mark.parametrize(
    ("allowed_uses", "reason"),
    (
        (("unknown",), "professional_lens_allowed_use_invalid"),
        ((), "professional_lens_allowed_uses_required"),
        (
            ("review", "review"),
            "professional_lens_allowed_uses_duplicates_forbidden",
        ),
    ),
)
def test_professional_lens_mode_payload_rejects_invalid_allowed_uses(
    allowed_uses: tuple[str, ...],
    reason: str,
) -> None:
    with pytest.raises(AssistDomainError, match=reason):
        ProfessionalLensModePayload(
            subject_user_id="user_a",
            focus_identity="Boundary Review Method",
            allowed_uses=allowed_uses,
        )


@pytest.mark.parametrize(
    ("allowed_outputs", "payload_allowed_uses"),
    (
        (("plan",), ("review",)),
        (("plan", "review"), ("review", "plan")),
    ),
)
def test_professional_lens_mode_has_one_allowed_use_boundary(
    allowed_outputs: tuple[str, ...],
    payload_allowed_uses: tuple[str, ...],
) -> None:
    with pytest.raises(
        AssistDomainError,
        match="professional_lens_allowed_uses_mismatch",
    ):
        ModeInstance(
            mode_instance_id="mode_lens_boundary",
            mode_kind="professional_lens",
            profile_id="user_professional_lens.v1",
            targets=ModeTargets(member_ids=("user_a",)),
            evidence_binding_ids=("binding_lens_boundary",),
            activation_source="explicit_user_request",
            allowed_outputs=allowed_outputs,
            expires_on=("task_changed", "user_disabled"),
            state="active",
            payload=ProfessionalLensModePayload(
                subject_user_id="user_a",
                focus_identity="Boundary Review Method",
                allowed_uses=payload_allowed_uses,
            ),
        )


@pytest.mark.parametrize(
    "allowed_use",
    tuple(sorted(PROFESSIONAL_LENS_ALLOWED_USES)),
)
def test_professional_lens_persistent_view_accepts_output_use_boundary(
    allowed_use: str,
) -> None:
    binding = _binding(f"binding_lens_view_{allowed_use}")
    claim = EvidenceClaim.from_evidence(
        exact_selector=binding.exact_selector,
        fragment_locator=binding.fragment_locator,
        claim="Use this shared method only within its persistent boundary.",
        role="reference",
        boundaries=("persistent Lens only",),
        must_not_claim=("the member approved the implementation",),
    )
    mode_payload = ProfessionalLensModePayload(
        subject_user_id="user_a",
        focus_identity="Boundary Review Method",
        allowed_uses=(allowed_use,),
    )
    view = ProfessionalLensViewPayload(
        subject_user_id="user_a",
        focus_identity="Boundary Review Method",
        use_contract_kind="persistent_output",
        allowed_uses=(allowed_use,),
        forbidden_uses=mode_payload.forbidden_uses,
        method_claims=(claim,),
    )

    assert ProfessionalLensViewPayload.from_dict(view.to_dict()) == view


@pytest.mark.parametrize(
    "capability",
    ("explain", "apply", "review_against", "generate_from"),
)
def test_professional_lens_one_shot_view_keeps_capability_token_boundary(
    capability: str,
) -> None:
    binding = _binding("binding_lens_one_shot")
    claim = EvidenceClaim.from_evidence(
        exact_selector=binding.exact_selector,
        fragment_locator=binding.fragment_locator,
        claim="Review the boundary before changing the implementation.",
        role="reference",
        boundaries=("one-shot only",),
        must_not_claim=("the member approved the implementation",),
    )
    persistent_payload = ProfessionalLensModePayload(
        subject_user_id="user_a",
        focus_identity="Boundary Review Method",
        allowed_uses=("review",),
    )
    one_shot = ProfessionalLensViewPayload(
        subject_user_id="user_a",
        focus_identity="Boundary Review Method",
        use_contract_kind="one_shot_capability",
        allowed_uses=(capability,),
        forbidden_uses=persistent_payload.forbidden_uses,
        method_claims=(claim,),
    )

    assert capability not in PROFESSIONAL_LENS_ALLOWED_USES
    assert ProfessionalLensViewPayload.from_dict(one_shot.to_dict()) == one_shot


def test_professional_lens_one_shot_view_rejects_unknown_capability() -> None:
    binding = _binding("binding_lens_unknown_one_shot")
    claim = EvidenceClaim.from_evidence(
        exact_selector=binding.exact_selector,
        fragment_locator=binding.fragment_locator,
        claim="Use only a closed one-shot capability.",
        role="reference",
        boundaries=("one-shot only",),
        must_not_claim=("unknown capabilities are supported",),
    )
    forbidden_uses = ProfessionalLensModePayload(
        subject_user_id="user_a",
        focus_identity="Boundary Review Method",
        allowed_uses=("review",),
    ).forbidden_uses

    with pytest.raises(
        AssistDomainError,
        match="professional_lens_view_allowed_use_invalid",
    ):
        ProfessionalLensViewPayload(
            subject_user_id="user_a",
            focus_identity="Boundary Review Method",
            use_contract_kind="one_shot_capability",
            allowed_uses=("unknown",),
            forbidden_uses=forbidden_uses,
            method_claims=(claim,),
        )


@pytest.mark.parametrize(
    "status",
    ("not_applicable", "passed", "blocked", "incomplete", "unavailable"),
)
def test_verification_outcome_is_a_closed_round_trip_contract(status: str) -> None:
    outcome = VerificationOutcome(status, (f"test.{status}",))
    assert VerificationOutcome.from_dict(outcome.to_dict()) == outcome

    unknown = outcome.to_dict()
    unknown["legacy_success"] = True
    with pytest.raises(AssistDomainError, match="fields_invalid"):
        VerificationOutcome.from_dict(unknown)


def test_verification_outcome_merge_uses_authority_safety_precedence() -> None:
    merged = merge_verification_outcomes(
        (
            VerificationOutcome("passed", ("route.exact_passed",)),
            VerificationOutcome("incomplete", ("route.gate_missing",)),
            VerificationOutcome("unavailable", ("route.authority_pending",)),
            VerificationOutcome("blocked", ("route.authority_conflict",)),
        )
    )
    assert merged.status == "blocked"
    assert merged.reasons == (
        "route.exact_passed",
        "route.gate_missing",
        "route.authority_pending",
        "route.authority_conflict",
    )


def test_mode_instance_dirty_state_is_durable_and_recoverable() -> None:
    mode = _aggregate_with_children().mode_instances[0]
    dirty = mode.transition("dirty")
    assert ModeInstance.from_dict(dirty.to_dict()) == dirty
    assert dirty.transition("active").state == "active"
    assert dirty.transition("closed").state == "closed"


def test_mode_instance_pending_delivery_has_a_closed_lifecycle_contract() -> None:
    mode = _aggregate_with_children().mode_instances[0]
    pending = replace(mode, state="pending_delivery")
    serialized = pending.to_dict()

    assert serialized["schema"] == "assist_mode_instance.v2"
    assert ModeInstance.from_dict(serialized) == pending
    assert {
        target: pending.transition(target).state
        for target in (
            "pending_delivery",
            "active",
            "dirty",
            "paused",
            "closed",
        )
    } == {
        "pending_delivery": "pending_delivery",
        "active": "active",
        "dirty": "dirty",
        "paused": "paused",
        "closed": "closed",
    }
    assert mode.transition("paused").transition("pending_delivery").state == (
        "pending_delivery"
    )

    with pytest.raises(
        AssistDomainError,
        match="mode_state_transition_invalid:active:pending_delivery",
    ):
        mode.transition("pending_delivery")

    legacy = dict(serialized, schema="assist_mode_instance.v1")
    with pytest.raises(AssistDomainError, match="mode_instance_schema_invalid"):
        ModeInstance.from_dict(legacy)
