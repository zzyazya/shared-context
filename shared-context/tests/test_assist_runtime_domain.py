from __future__ import annotations

from dataclasses import replace

import pytest

from shared_context.contracts.utils import sha256_text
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
    EvidenceClaim,
    EvidenceClaimsPayload,
    ModeInstance,
    ModeTargets,
    ProfessionalLensModePayload,
    PublicWorkPulseCursorPayload,
    VerificationOutcome,
    WorkApplicationItem,
    WorkApplicationViewPayload,
    WorkViewToken,
    evidence_claim_ref,
    merge_verification_outcomes,
)


NOW = "2026-07-29T10:00:00+08:00"
LATER = "2026-07-29T10:01:00+08:00"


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


def _token() -> WorkViewToken:
    return WorkViewToken(
        project_id="project_1",
        principal_fingerprint=sha256_text("principal:user_1"),
        scope_lifecycle_epoch=3,
        acl_version=4,
        catalog_revision=12,
        source_generation=31,
        query_view_generation=30,
        focus_digest=sha256_text("wp_1"),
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
        allowed_outputs=("plan", "review", "explanation"),
        expires_on=("task_changed", "user_disabled", "permission_changed"),
        state="active",
        payload=ProfessionalLensModePayload(
            subject_user_id="user_a",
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
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=("wp_1",),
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


def test_final_domain_models_are_closed_round_trip_contracts() -> None:
    aggregate = _aggregate_with_children()
    serialized = aggregate.to_dict()
    assert serialized["schema"] == "assist_task_aggregate.v6"
    assert serialized["attention_policy"]["schema"] == (
        "assist_task_attention_policy.v1"
    )
    assert not {
        "parent_task_id",
        "parent_task_generation",
        "parent_task_revision",
    }.intersection(serialized)
    serialized_binding = serialized["context_lease"]["bindings"][0]
    assert serialized_binding["schema"] == "assist_evidence_binding.v4"
    assert serialized["context_lease"]["schema"] == "assist_context_lease.v3"
    assert "inherited_from" not in serialized_binding
    restored = AssistTaskAggregate.from_dict(serialized)
    assert restored == aggregate
    legacy_cursor = serialized["application_cursors"][0]["payload"]
    legacy_cursor.pop("focus_feature_ids")
    legacy_cursor.pop("focus_workstream_ids")
    with pytest.raises(AssistDomainError, match="fields_invalid"):
        AssistTaskAggregate.from_dict(serialized)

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


def test_work_view_token_accepts_progress_unicode_project_id() -> None:
    project_id = "共享上下文能力推荐插件"
    token = WorkViewToken(
        project_id=project_id,
        principal_fingerprint=sha256_text("principal:user_1"),
        scope_lifecycle_epoch=1,
        acl_version=1,
        catalog_revision=0,
        source_generation=1,
        query_view_generation=1,
        focus_digest=sha256_text("role-query"),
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
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=("wp_1",),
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
        exact_selector={"project_id": project_id, "work_package_id": "wp_1"},
        allowed_actions=("read_exact_work_item",),
        boundaries=("respect current role",),
    )
    payload = WorkApplicationViewPayload(
        project_id=project_id,
        work_view_token=token,
        items=(item,),
        last_delivered_fingerprint=sha256_text("unicode-project-payload"),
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
        output_target="code_review",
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
        ),
    )
    assert ConsumptionEnvelope.from_dict(work.to_dict()) == work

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
            allowed_uses=("plan",),
            forbidden_uses=("identity_impersonation",),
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
