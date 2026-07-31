from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable, Mapping

import pytest

from shared_context.contracts.utils import sha256_text
from shared_context.plugin.assist_runtime.application.consumption_kernel import (
    ConsumptionKernel,
)
from shared_context.plugin.assist_runtime.application.assist_orchestrator import (
    AssistOrchestrator,
)
from shared_context.plugin.assist_runtime.application.contracts import (
    CheckpointDeclaration,
)
from shared_context.plugin.assist_runtime.application.completion_verification import (
    evaluate_completion_verification,
)
from shared_context.plugin.assist_runtime.application.evidence_composer import (
    EvidenceComposer,
)
from shared_context.plugin.assist_runtime.application.task_scope import (
    declaration_applicability_scope,
)
from shared_context.plugin.assist_runtime.domain import (
    AssistDomainError,
    AssistTaskAggregate,
    BindingSourceApplicability,
    ConsumptionEnvelope,
    ContextLease,
    EvidenceBinding,
    EvidenceClaim,
    EvidenceClaimsPayload,
    ModeInstance,
    ModeTargets,
    ProfessionalLensModePayload,
    ProfessionalLensViewPayload,
    VerificationOutcome,
)
from shared_context.plugin.assist_runtime.domain.mode_instance import (
    PROFESSIONAL_LENS_FORBIDDEN_USES,
)
from shared_context.plugin.assist_runtime.ports.consumption import (
    RecallResponse,
    UsagePorts,
)
from shared_context.plugin.assist_runtime.profiles.consumption_profiles import (
    DEFAULT_PROFILES,
    DESIGN_DECISION_PROFILE,
    PROFESSIONAL_LENS_PROFILE,
    PROJECT_CONTEXT_PROFILE,
    PUBLIC_WORK_PROFILE,
    ConsumptionProfile,
)
from shared_context.plugin.assist_runtime.route_adapters.base import (
    AdapterInput,
    AdapterResult,
    BaseRouteAdapter,
    MatchResult,
    QueryPlan,
)
from shared_context.plugin.assist_runtime.route_adapters.design_decision import (
    DesignDecisionAdapter,
)
from shared_context.plugin.assist_runtime.route_adapters.professional_lens import (
    UserProfessionalLensAdapter,
)
from shared_context.plugin.assist_runtime.route_adapters.project_context import (
    ProjectContextAdapter,
)
from shared_context.plugin.assist_runtime.route_adapters.shared import (
    make_binding,
)


NOW = "2026-07-30T10:00:00+08:00"
OFFICIAL_DESIGN = "Retries require an idempotency key."


def _declaration(
    request_id: str,
    *,
    checkpoint_type: str = "plan",
    task_phase: str = "plan",
    goal: str = "Implement safe retries",
    files: tuple[str, ...] = (),
    modules: tuple[str, ...] = (),
    features: tuple[str, ...] = (),
    users: tuple[str, ...] = (),
    context_needs: tuple[str, ...] = (),
    capabilities: tuple[str, ...] = ("apply",),
    mode_commands: tuple[dict[str, Any], ...] = (),
    reported_conflicts: tuple[dict[str, Any], ...] = (),
    max_context_tokens: int = 8000,
) -> CheckpointDeclaration:
    return CheckpointDeclaration.from_dict(
        {
            "schema": "assist_checkpoint.v2",
            "request_id": request_id,
            "checkpoint_type": checkpoint_type,
            "task_id": "task_contract",
            "task_generation": 1,
            "expected_task_revision": 1,
            "directive_nonce": "nonce_contract",
            "workspace_ref": {
                "workspace_id": "workspace_contract",
                "project_id": "project_contract",
                "workspace_path": "D:/project",
            },
            "task_understanding": {
                "goal": goal,
                "task_phase": task_phase,
                "files": list(files),
                "modules": list(modules),
                "features": list(features),
                "users": list(users),
            },
            "planned_actions": ["Implement", "Verify"],
            "uncertainties": [],
            "known_evidence": [],
            "reported_conflicts": list(reported_conflicts),
            "context_needs": list(context_needs),
            "consumption_request": {
                "capabilities": list(capabilities),
                "output_target": "implementation_plan",
                "mode_commands": list(mode_commands),
                "work_focus_selectors": [],
            },
            "conversation_coverage": {
                "window_ref": "window_contract",
                "compaction_generation": 0,
                "memory_status": "active",
            },
            "limits": {
                "max_candidates": 8,
                "max_context_tokens": max_context_tokens,
            },
            "completion_claims": (
                ["The requested implementation is complete."]
                if checkpoint_type == "verify"
                else []
            ),
        }
    )


def _aggregate() -> AssistTaskAggregate:
    return AssistTaskAggregate.new(
        task_id="task_contract",
        agent_name="codex",
        session_ref="session_contract",
        window_ref="window_contract",
        workspace_id="workspace_contract",
        workspace_path_fingerprint=sha256_text("D:/project"),
        project_id="project_contract",
        task_phase="plan",
        now=NOW,
    )


class RecallRecorder:
    def __init__(self, candidates: tuple[dict[str, Any], ...] = ()) -> None:
        self.candidates = candidates
        self.requests: list[Any] = []

    def recall(self, request: Any) -> RecallResponse:
        self.requests.append(request)
        return RecallResponse("ok", self.candidates, "current")


class ExactRecorder:
    def __init__(
        self,
        callback: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    ) -> None:
        self.callback = callback or (
            lambda _call: {"status": "ok", "summary": "Use the project rule."}
        )
        self.calls: list[dict[str, Any]] = []

    def read(self, **kwargs: Any) -> dict[str, Any]:
        selected = dict(kwargs)
        selected["exact_selector"] = dict(kwargs["exact_selector"])
        self.calls.append(selected)
        return dict(self.callback(selected))


class UnusedHandbook:
    def consume(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError(f"unexpected handbook consume: {kwargs}")


class UnusedProgress:
    def query_delta(self, request: Any) -> Any:
        raise AssertionError(f"unexpected progress query: {request}")

    def read_exact(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError(f"unexpected progress exact read: {kwargs}")


def _ports(recall: RecallRecorder, exact: ExactRecorder) -> UsagePorts:
    return UsagePorts(
        recall=recall,
        exact_read=exact,
        handbook=UnusedHandbook(),
        progress=UnusedProgress(),
    )


def _project_candidate(**changes: Any) -> dict[str, Any]:
    value = {
        "resource_id": "rule_retry",
        "resource_kind": "project_rule",
        "route_scope": "project_context_assets",
        "title": "Retry rule",
        "covered_context_types": ["module_constraints"],
        "exact_selector": {"resource_id": "rule_retry", "revision": 1},
    }
    value.update(changes)
    return value


def _design_candidate(revision: int) -> dict[str, Any]:
    return {
        "resource_id": "design_retry",
        "resource_kind": "design_artifact",
        "route_scope": "design_thinking",
        "title": "Retry design",
        "exact_selector": {
            "resource_id": "design_retry",
            "canonical_revision": revision,
            "acl_version": 1,
            "lifecycle_epoch": 1,
        },
    }


def _design_binding(revision: int = 1) -> EvidenceBinding:
    return EvidenceBinding(
        binding_id=f"binding_design_revision_{revision}",
        coverage_key="retry:design_artifact:design_retry",
        route_scope=DESIGN_DECISION_PROFILE.route_scope,
        resource_kind="design_artifact",
        resource_id="design_retry",
        covered_context_types=("current_design",),
        applicability_scope=declaration_applicability_scope(
            _declaration("binding_scope_design")
        ),
        source_applicability=BindingSourceApplicability(),
        exact_selector=_design_candidate(revision)["exact_selector"],
        fragment_locator="design:exact_summary",
        usage_role="must_follow",
        content_fence=sha256_text(f"design:{revision}"),
        permission_fence="permission:design",
        lifecycle_fence="lifecycle:design",
        invalidation_keys=DESIGN_DECISION_PROFILE.invalidation,
    )


def _project_binding(resource_id: str) -> EvidenceBinding:
    return EvidenceBinding(
        binding_id=f"binding_project_{resource_id}",
        coverage_key=f"auth:project_rule:{resource_id}",
        route_scope=PROJECT_CONTEXT_PROFILE.route_scope,
        resource_kind="project_rule",
        resource_id=resource_id,
        covered_context_types=("module_constraints",),
        applicability_scope=declaration_applicability_scope(
            _declaration("binding_scope_project")
        ),
        source_applicability=BindingSourceApplicability(),
        exact_selector={"resource_id": resource_id, "revision": 1},
        fragment_locator="exact:summary",
        usage_role="must_follow",
        content_fence=sha256_text(f"project:{resource_id}"),
        permission_fence=f"permission:{resource_id}",
        lifecycle_fence=f"lifecycle:{resource_id}",
        invalidation_keys=PROJECT_CONTEXT_PROFILE.invalidation,
    )


def _with_binding(binding: EvidenceBinding) -> AssistTaskAggregate:
    base = _aggregate()
    return base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=base.context_lease.replace_bindings((binding,)),
    )


def test_route1_recall_query_includes_current_files() -> None:
    recall = RecallRecorder()
    kernel = ConsumptionKernel(_ports(recall, ExactRecorder()))

    kernel.evaluate(
        _declaration(
            "route1_files_query",
            files=("src/auth/retry.py", "tests/test_retry.py"),
        ),
        _aggregate(),
    )

    assert len(recall.requests) == 1
    assert "src/auth/retry.py" in recall.requests[0].query
    assert "tests/test_retry.py" in recall.requests[0].query


def test_context_lease_covers_only_routes_that_produced_authorized_state() -> None:
    decision = ConsumptionKernel(
        _ports(
            RecallRecorder((_project_candidate(),)),
            ExactRecorder(),
        )
    ).evaluate(
        _declaration(
            "mixed_route_coverage",
            modules=("auth.retry",),
            context_needs=("module_constraints", "current_design"),
        ),
        _aggregate(),
    )

    assert decision.lease.covered_context_types == ("module_constraints",)
    assert "current_design" not in decision.lease.covered_context_types


def test_same_route_binding_covers_only_its_explicit_context_facet() -> None:
    candidate = _project_candidate(
        covered_context_types=["project_rules"],
    )
    decision = ConsumptionKernel(
        _ports(RecallRecorder((candidate,)), ExactRecorder())
    ).evaluate(
        _declaration(
            "same_route_partial_coverage",
            modules=("auth.retry",),
            context_needs=("project_rules", "workflow"),
        ),
        _aggregate(),
    )

    assert decision.lease.covered_context_types == ("project_rules",)
    assert decision.new_bindings[0].covered_context_types == (
        "project_rules",
    )


def test_design_binding_uses_only_the_closed_resource_kind_facet() -> None:
    decision = ConsumptionKernel(
        _ports(
            RecallRecorder((_design_candidate(1),)),
            ExactRecorder(
                lambda _call: {
                    "status": "ok",
                    "summary": OFFICIAL_DESIGN,
                    "lifecycle_state": "current",
                    "document_role": "current_spec",
                }
            ),
        )
    ).evaluate(
        _declaration(
            "design_source_bound_coverage",
            context_needs=("current_design", "design_rationale"),
        ),
        _aggregate(),
    )

    assert decision.lease.covered_context_types == ("current_design",)
    assert decision.new_bindings[0].covered_context_types == (
        "current_design",
    )


@pytest.mark.parametrize(
    "exact_classification",
    (
        {"lifecycle_state": "current"},
        {"document_role": "current_spec"},
        {},
    ),
)
def test_design_current_classification_requires_the_complete_exact_read_pair(
    exact_classification: dict[str, Any],
) -> None:
    candidate = {
        **_design_candidate(1),
        "lifecycle_state": "current",
        "document_role": "current_spec",
    }
    decision = ConsumptionKernel(
        _ports(
            RecallRecorder((candidate,)),
            ExactRecorder(
                lambda _call: {
                    "status": "ok",
                    "summary": OFFICIAL_DESIGN,
                    **exact_classification,
                }
            ),
        )
    ).evaluate(
        _declaration(
            "design_exact_classification_required",
            context_needs=("current_design",),
        ),
        _aggregate(),
    )

    assert decision.lease.covered_context_types == ()
    assert decision.new_bindings[0].usage_role == "unverified"
    assert decision.new_bindings[0].covered_context_types == ()


def test_design_candidate_classification_conflict_with_exact_read_fails_closed() -> None:
    candidate = {
        **_design_candidate(1),
        "lifecycle_state": "candidate",
        "document_role": "current_spec",
    }
    decision = ConsumptionKernel(
        _ports(
            RecallRecorder((candidate,)),
            ExactRecorder(
                lambda _call: {
                    "status": "ok",
                    "summary": OFFICIAL_DESIGN,
                    "lifecycle_state": "current",
                    "document_role": "current_spec",
                }
            ),
        )
    ).evaluate(
        _declaration(
            "design_candidate_exact_classification_conflict",
            context_needs=("current_design",),
        ),
        _aggregate(),
    )

    assert decision.lease.covered_context_types == ()
    assert decision.new_bindings[0].usage_role == "unverified"
    assert any(
        item["reason"] == "design_authority_classification_conflict"
        for item in decision.skipped
    )


def test_design_revalidation_does_not_inherit_current_from_existing_binding() -> None:
    existing = _design_binding(1)
    decision = ConsumptionKernel(
        _ports(
            RecallRecorder(),
            ExactRecorder(
                lambda _call: {
                    "status": "ok",
                    "summary": OFFICIAL_DESIGN,
                }
            ),
        )
    ).evaluate(
        _declaration(
            "design_existing_classification_not_authority",
            checkpoint_type="replan",
            context_needs=("current_design",),
        ),
        _with_binding(existing),
    )

    assert decision.lease.covered_context_types == ()
    assert all(
        binding.usage_role != "must_follow"
        or binding.state != "valid"
        for binding in decision.lease.bindings
    )


def test_context_coverage_tracks_each_valid_source_not_route_liveness() -> None:
    project = _project_binding("coverage_project")
    workflow = EvidenceBinding(
        **{
            **_project_binding("coverage_workflow").__dict__,
            "binding_id": "binding_project_coverage_workflow",
            "coverage_key": "auth:workflow:coverage_workflow",
            "resource_kind": "workflow",
            "covered_context_types": ("workflow",),
        }
    )
    base = _aggregate().context_lease
    complete = base.replace_bindings((project, workflow))

    assert complete.covered_context_types == (
        "module_constraints",
        "workflow",
    )
    assert complete.replace_bindings(
        (project, workflow.transition("dirty"))
    ).covered_context_types == ("module_constraints",)
    assert complete.replace_bindings(
        (project, workflow.transition("invalid"))
    ).covered_context_types == ("module_constraints",)


def test_one_of_multiple_valid_sources_preserves_the_same_context_facet() -> None:
    first = _project_binding("coverage_source_a")
    second = _project_binding("coverage_source_b")
    lease = _aggregate().context_lease.replace_bindings(
        (first.transition("invalid"), second)
    )

    assert lease.covered_context_types == ("module_constraints",)


def test_verify_cannot_pass_when_one_same_route_context_need_has_no_source() -> None:
    kernel = ConsumptionKernel(
        _ports(
            RecallRecorder(
                (
                    _project_candidate(
                        covered_context_types=["project_rules"],
                    ),
                )
            ),
            ExactRecorder(),
        )
    )
    base = _aggregate()
    planned = kernel.evaluate(
        _declaration(
            "same_route_missing_plan",
            modules=("auth.retry",),
            context_needs=("project_rules", "workflow"),
        ),
        base,
    )
    active = base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=planned.lease,
        mode_instances=planned.modes,
        application_cursors=planned.cursors,
    )

    verified = kernel.evaluate(
        _declaration(
            "same_route_missing_verify",
            checkpoint_type="verify",
            task_phase="verify",
            modules=("auth.retry",),
            context_needs=("project_rules", "workflow"),
        ),
        active,
    )

    assert verified.lease.covered_context_types == ("project_rules",)
    assert verified.verification_outcome.status == "incomplete"
    assert "checkpoint.context_need_not_leased" in (
        verified.verification_outcome.reasons
    )


def test_context_lease_drops_coverage_when_its_only_route_binding_is_invalid() -> None:
    project = _project_binding("coverage_project")
    design = _design_binding(1).transition("invalid")
    base = _aggregate()
    active = base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=base.context_lease.replace_bindings(
            (project, design),
        ),
    )

    decision = ConsumptionKernel(
        _ports(RecallRecorder(), ExactRecorder())
    ).evaluate(_declaration("coverage_invalid_route"), active)

    assert decision.lease.covered_context_types == ("module_constraints",)


def test_partial_reads_never_create_authoritative_context() -> None:
    partial_exact = ExactRecorder(
        lambda _call: {
            "status": "partial",
            "summary": "This incomplete response must not become evidence.",
        }
    )
    project = ProjectContextAdapter(partial_exact).consume(
        AdapterInput(
            declaration=_declaration(
                "project_partial_read",
                modules=("auth.retry",),
                context_needs=("module_constraints",),
            ),
            aggregate=_aggregate(),
            candidates=(_project_candidate(),),
        )
    )
    design = DesignDecisionAdapter(partial_exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_partial_read",
                context_needs=("current_design",),
            ),
            aggregate=_aggregate(),
            candidates=(_design_candidate(1),),
        )
    )

    class PartialHandbook:
        def consume(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "status": "partial",
                "selected_card": {
                    "resource_id": "card_user_a",
                    "resource_type": "user_method_playbook",
                    "handbook_read_selector": {
                        "canonical_resource_id": "card_user_a",
                        "canonical_revision": 1,
                        "grant_id": "grant_user_a",
                    },
                },
                "answer": {"steps": ["Apply the incomplete method."]},
            }

    lens = UserProfessionalLensAdapter(PartialHandbook()).consume(
        AdapterInput(
            declaration=_declaration(
                "lens_partial_read",
                mode_commands=(
                    {
                        "operation": "activate",
                        "mode_kind": "professional_lens",
                        "subject_user_id": "user_a",
                        "allowed_uses": ["plan", "review"],
                        "activation_source": "explicit_user_request",
                        "activation_evidence_ref": "request_user_a",
                    },
                ),
            ),
            aggregate=_aggregate(),
        )
    )

    for result in (project, design, lens):
        assert result.bindings == ()
        assert result.envelopes == ()
    assert lens.modes == ()


def test_recall_summary_cannot_replace_missing_project_exact_evidence() -> None:
    result = ProjectContextAdapter(
        ExactRecorder(lambda _call: {"status": "ok"})
    ).consume(
        AdapterInput(
            declaration=_declaration(
                "project_exact_evidence_required",
                checkpoint_type="verify",
                modules=("auth.retry",),
                context_needs=("module_constraints",),
            ),
            aggregate=_with_binding(_project_binding("rule_retry")),
            candidates=(
                _project_candidate(
                    summary="Recall text is not exact evidence.",
                    _assist_binding_id="binding_project_rule_retry",
                    _assist_revalidation=True,
                ),
            ),
        )
    )

    assert result.envelopes == ()
    assert not any(item.state == "valid" for item in result.bindings)
    assert result.verification_outcome.status != "passed"


def test_recall_summary_cannot_replace_missing_design_exact_evidence() -> None:
    result = DesignDecisionAdapter(
        ExactRecorder(
            lambda _call: {
                "status": "ok",
                "lifecycle_state": "current",
                "document_role": "current_spec",
            }
        )
    ).consume(
        AdapterInput(
            declaration=_declaration(
                "design_exact_evidence_required",
                checkpoint_type="verify",
                context_needs=("current_design",),
            ),
            aggregate=_with_binding(_design_binding(1)),
            candidates=(
                {
                    **_design_candidate(1),
                    "summary": "Recall text is not exact evidence.",
                    "_assist_binding_id": "binding_design_revision_1",
                    "_assist_revalidation": True,
                },
            ),
        )
    )

    assert result.envelopes == ()
    assert not any(item.state == "valid" for item in result.bindings)
    assert result.verification_outcome.status != "passed"


def test_completion_scope_uses_current_decision_lease_coverage() -> None:
    aggregate = _aggregate()
    declaration = _declaration(
        "completion_current_coverage",
        checkpoint_type="verify",
        task_phase="verify",
        context_needs=("module_constraints",),
    )
    current_coverage = aggregate.context_lease.replace_bindings(
        (_project_binding("completion_current_coverage"),)
    )
    decision = SimpleNamespace(
        lease=current_coverage,
        envelopes=(),
        modes=(),
        cursors=(),
        verification_outcome=VerificationOutcome(
            "passed", ("project_context.revalidated",)
        ),
    )

    current = evaluate_completion_verification(
        declaration,
        aggregate,
        decision,
    )

    assert current.outcome.status == "passed"
    assert "checkpoint.context_need_not_leased" not in current.outcome.reasons

    aggregate_with_old_coverage = aggregate.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=current_coverage,
    )
    decision_without_coverage = SimpleNamespace(
        lease=ContextLease.empty(current_coverage.lease_id),
        envelopes=(),
        modes=(),
        cursors=(),
        verification_outcome=VerificationOutcome(
            "passed", ("project_context.revalidated",)
        ),
    )

    missing = evaluate_completion_verification(
        declaration,
        aggregate_with_old_coverage,
        decision_without_coverage,
    )

    assert missing.outcome.status == "incomplete"
    assert "checkpoint.context_need_not_leased" in missing.outcome.reasons


@pytest.mark.parametrize(
    ("candidate_changes", "declaration_changes", "reason"),
    (
        (
            {"applicable_modules": ["billing"]},
            {"modules": ("auth.retry",)},
            "module_not_applicable",
        ),
        (
            {"applicable_modules": ["auth.retry"]},
            {},
            "module_not_applicable",
        ),
        (
            {"file_patterns": ["src/billing/**"]},
            {"files": ("src/auth/retry.py",)},
            "file_not_applicable",
        ),
        (
            {"task_phases": ["review"]},
            {"task_phase": "plan"},
            "task_phase_not_applicable",
        ),
        (
            {"anti_applicability": ["legacy migration"]},
            {"goal": "Implement a legacy migration safely"},
            "anti_applicability_matched",
        ),
    ),
)
def test_route1_explicit_applicability_fences_fail_closed(
    candidate_changes: dict[str, Any],
    declaration_changes: dict[str, Any],
    reason: str,
) -> None:
    candidate = _project_candidate(**candidate_changes)
    recall = RecallRecorder((candidate,))
    exact = ExactRecorder()
    decision = ConsumptionKernel(_ports(recall, exact)).evaluate(
        _declaration(
            f"route1_fence_{reason}",
            context_needs=("module_constraints",),
            **declaration_changes,
        ),
        _aggregate(),
    )

    assert decision.envelopes == ()
    assert decision.intervention.intervention == "no_op"
    assert exact.calls == []
    assert any(item["reason"] == reason for item in decision.skipped)


def test_route_candidates_reject_foreign_route_and_ambiguous_current_selectors() -> None:
    project_foreign_exact = ExactRecorder()
    project_foreign = ProjectContextAdapter(project_foreign_exact).consume(
        AdapterInput(
            declaration=_declaration(
                "project_foreign_route",
                modules=("auth.retry",),
                context_needs=("module_constraints",),
            ),
            aggregate=_aggregate(),
            candidates=(
                _project_candidate(route_scope="public_project_work_progress"),
            ),
        )
    )
    assert project_foreign.bindings == ()
    assert project_foreign.envelopes == ()
    assert project_foreign_exact.calls == []

    design_foreign_exact = ExactRecorder()
    foreign_design = _design_candidate(1)
    foreign_design["route_scope"] = "project_context_assets"
    wrong_design_kind = _design_candidate(1)
    wrong_design_kind["resource_kind"] = "project_rule"
    design_foreign = DesignDecisionAdapter(design_foreign_exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_foreign_route",
                context_needs=("current_design",),
            ),
            aggregate=_aggregate(),
            candidates=(foreign_design, wrong_design_kind),
        )
    )
    assert design_foreign.bindings == ()
    assert design_foreign.envelopes == ()
    assert design_foreign_exact.calls == []

    project_ambiguous_exact = ExactRecorder()
    project_ambiguous = ProjectContextAdapter(
        project_ambiguous_exact
    ).consume(
        AdapterInput(
            declaration=_declaration(
                "project_ambiguous_selector",
                modules=("auth.retry",),
                context_needs=("module_constraints",),
            ),
            aggregate=_aggregate(),
            candidates=(
                _project_candidate(),
                _project_candidate(
                    exact_selector={"resource_id": "rule_retry", "revision": 2}
                ),
            ),
        )
    )
    assert project_ambiguous.bindings == ()
    assert project_ambiguous.envelopes == ()
    assert project_ambiguous_exact.calls == []
    assert any(
        item["reason"] == "multiple_current_selectors"
        for item in project_ambiguous.skipped
    )

    design_ambiguous_exact = ExactRecorder()
    design_ambiguous = DesignDecisionAdapter(design_ambiguous_exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_ambiguous_selector",
                context_needs=("current_design",),
            ),
            aggregate=_aggregate(),
            candidates=(_design_candidate(1), _design_candidate(2)),
        )
    )
    assert design_ambiguous.bindings == ()
    assert design_ambiguous.envelopes == ()
    assert design_ambiguous_exact.calls == []
    assert any(
        item["reason"] == "multiple_current_selectors"
        for item in design_ambiguous.skipped
    )


def test_route1_skill_and_workflow_compile_typed_action_guidance() -> None:
    skill = _project_candidate(
        resource_id="skill_retry",
        resource_kind="codex_skill",
        title="Retry implementation skill",
        exact_selector={"resource_id": "skill_retry", "revision": 4},
        action_guidance={
            "preconditions": ["The caller owns the retry boundary."],
        },
    )
    workflow = _project_candidate(
        resource_id="workflow_release",
        resource_kind="workflow",
        title="Release workflow",
        exact_selector={"resource_id": "workflow_release", "revision": 2},
        action_guidance={
            "steps": ["Prepare the release candidate."],
            "checks": ["Confirm the changelog is complete."],
        },
    )

    def exact_result(call: dict[str, Any]) -> Mapping[str, Any]:
        if call["resource_id"] == "skill_retry":
            return {
                "status": "ok",
                "summary": "Implement retry handling with bounded attempts.",
                "action_guidance": {
                    "steps": ["Add the idempotency boundary."],
                    "checks": ["Run the retry contract tests."],
                },
            }
        return {
            "status": "ok",
            "summary": "Use the release workflow before publishing.",
            "action_guidance": {
                "preconditions": ["All verification gates are green."],
            },
        }

    decision = ConsumptionKernel(
        _ports(RecallRecorder((skill, workflow)), ExactRecorder(exact_result))
    ).evaluate(
        _declaration(
            "route1_guidance",
            modules=("auth.retry",),
            context_needs=("workflow", "module_constraints"),
        ),
        _aggregate(),
    )

    guidance = {
        item.payload.action_guidance[0].guidance_kind:
        item.payload.action_guidance[0]
        for item in decision.envelopes
    }
    assert guidance["skill"].steps == ("Add the idempotency boundary.",)
    assert guidance["skill"].preconditions == (
        "The caller owns the retry boundary.",
    )
    assert guidance["skill"].checks == ("Run the retry contract tests.",)
    assert guidance["workflow"].steps == ("Prepare the release candidate.",)
    assert guidance["workflow"].preconditions == (
        "All verification gates are green.",
    )
    assert guidance["workflow"].checks == (
        "Confirm the changelog is complete.",
    )


def test_route1_selector_advance_retires_old_binding_and_updates_guard() -> None:
    revision_1 = _project_candidate()
    revision_2 = _project_candidate(
        exact_selector={"resource_id": "rule_retry", "revision": 2}
    )
    recall = RecallRecorder((revision_1,))
    exact = ExactRecorder(
        lambda call: {
            "status": "ok",
            "summary": (
                f"Retry rule revision {call['exact_selector']['revision']}."
            ),
        }
    )
    kernel = ConsumptionKernel(_ports(recall, exact))
    base = _aggregate()
    first = kernel.evaluate(
        _declaration(
            "route1_selector_initial",
            modules=("auth.retry",),
            context_needs=("module_constraints",),
        ),
        base,
    )
    old_binding = first.new_bindings[0]
    active = base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
    )
    recall.candidates = (revision_2,)

    second = kernel.evaluate(
        _declaration(
            "route1_selector_advance",
            checkpoint_type="replan",
            modules=("auth.retry",),
            context_needs=("module_constraints",),
        ),
        active,
    )

    assert [call["exact_selector"]["revision"] for call in exact.calls] == [1, 2]
    assert len(second.envelopes) == 1
    valid = [item for item in second.lease.bindings if item.state == "valid"]
    assert len(valid) == 1
    assert valid[0].exact_selector["revision"] == 2
    retired = second.lease.binding(old_binding.binding_id)
    assert retired is not None and retired.state == "invalid"
    guard = next(
        item for item in second.modes
        if item.mode_kind == "project_context_guard"
    )
    assert guard.state == "active"
    assert guard.evidence_binding_ids == (valid[0].binding_id,)
    assert any(
        item["reason"] == "selector_superseded_by_recall"
        for item in second.skipped
    )


def test_route1_same_selector_new_module_retires_old_scope_binding() -> None:
    recall = RecallRecorder((_project_candidate(),))
    exact = ExactRecorder()
    kernel = ConsumptionKernel(_ports(recall, exact))
    base = _aggregate()
    first = kernel.evaluate(
        _declaration(
            "route1_module_initial",
            modules=("src/auth",),
            context_needs=("module_constraints",),
        ),
        base,
    )
    original = first.new_bindings[0]
    active = base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
    )
    dirty = active.mark_dirty(
        ("module_changed",),
        updated_at="2026-07-30T10:02:00+08:00",
    )

    decision = kernel.evaluate(
        _declaration(
            "route1_module_revalidation",
            checkpoint_type="replan",
            modules=("src/orders",),
            context_needs=("module_constraints",),
        ),
        dirty,
    )

    refreshed = decision.lease.binding(original.binding_id)
    assert refreshed is not None
    assert refreshed.state == "invalid"
    replacements = tuple(
        item
        for item in decision.lease.bindings
        if item.state == "valid"
        and item.resource_id == original.resource_id
    )
    assert len(replacements) == 1
    assert replacements[0].binding_id != original.binding_id
    assert replacements[0].coverage_key == original.coverage_key
    assert replacements[0].applicability_scope != original.applicability_scope
    assert len(exact.calls) == 2

    committed = dirty.evolve(
        updated_at="2026-07-30T10:03:00+08:00",
        context_lease=decision.lease,
        mode_instances=decision.modes,
        application_cursors=decision.cursors,
    )
    guard = next(
        item
        for item in committed.mode_instances
        if item.mode_kind == "project_context_guard"
    )
    assert guard.state == "active"
    assert set(guard.targets.modules) == {"src/auth", "src/orders"}


def test_replan_old_and_recalled_same_selector_still_detects_recall_ambiguity() -> None:
    recall = RecallRecorder((_project_candidate(),))
    exact = ExactRecorder()
    kernel = ConsumptionKernel(_ports(recall, exact))
    base = _aggregate()
    first = kernel.evaluate(
        _declaration(
            "route1_ambiguity_initial",
            modules=("auth.retry",),
            context_needs=("module_constraints",),
        ),
        base,
    )
    original = first.new_bindings[0]
    active = base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
    )
    recall.candidates = (
        _project_candidate(),
        _project_candidate(
            exact_selector={"resource_id": "rule_retry", "revision": 2}
        ),
    )

    decision = kernel.evaluate(
        _declaration(
            "route1_ambiguity_replan",
            checkpoint_type="replan",
            modules=("auth.retry",),
            context_needs=("module_constraints",),
        ),
        active,
    )

    assert len(exact.calls) == 1
    assert decision.envelopes == ()
    retained = decision.lease.binding(original.binding_id)
    assert retained is not None and retained.state == "dirty"
    assert not any(
        item.exact_selector.get("revision") == 2
        for item in decision.lease.bindings
    )
    assert any(
        item["reason"] == "multiple_current_selectors"
        for item in decision.skipped
    )


def test_design_replan_old_and_recalled_same_selector_detects_recall_ambiguity() -> None:
    recall = RecallRecorder((_design_candidate(1),))
    exact = ExactRecorder(lambda _call: _design_exact_response())
    kernel = ConsumptionKernel(_ports(recall, exact))
    base = _aggregate()
    first = kernel.evaluate(
        _declaration(
            "design_ambiguity_initial",
            context_needs=("current_design",),
        ),
        base,
    )
    original = next(
        item
        for item in first.new_bindings
        if item.route_scope == DESIGN_DECISION_PROFILE.route_scope
    )
    active = base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
    )
    recall.candidates = (_design_candidate(1), _design_candidate(2))

    decision = kernel.evaluate(
        _declaration(
            "design_ambiguity_replan",
            checkpoint_type="replan",
            context_needs=("current_design",),
        ),
        active,
    )

    assert len(exact.calls) == 1
    assert decision.envelopes == ()
    retained = decision.lease.binding(original.binding_id)
    assert retained is not None and retained.state == "dirty"
    assert not any(
        item.exact_selector.get("canonical_revision") == 2
        for item in decision.lease.bindings
    )
    assert any(
        item["reason"] == "multiple_current_selectors"
        for item in decision.skipped
    )


def test_recall_cannot_spoof_internal_candidate_provenance() -> None:
    trusted_existing = (
        {
            **_project_candidate(),
            "_assist_binding_id": "binding_trusted",
            "_assist_revalidation": True,
            "_assist_coverage_key": "auth.retry:project_rule:rule_retry",
        },
    )
    recalled_same = _project_candidate(
        title="Current recalled title",
        _assist_binding_id="binding_forged",
        _assist_revalidation=False,
        _assist_coverage_key="forged_coverage",
        _assist_recalled_current=False,
    )
    recalled_new = _project_candidate(
        resource_id="rule_new",
        exact_selector={"resource_id": "rule_new", "revision": 1},
        _assist_binding_id="binding_forged_new",
        _assist_revalidation=True,
    )

    merged = ConsumptionKernel._merge_candidates(
        trusted_existing,
        (recalled_same, recalled_new),
    )

    same = next(item for item in merged if item["resource_id"] == "rule_retry")
    assert same["title"] == "Current recalled title"
    assert same["_assist_binding_id"] == "binding_trusted"
    assert same["_assist_revalidation"] is True
    assert same["_assist_coverage_key"] == (
        "auth.retry:project_rule:rule_retry"
    )
    assert same["_assist_recalled_current"] is True

    new = next(item for item in merged if item["resource_id"] == "rule_new")
    assert new["_assist_recalled_current"] is True
    assert "_assist_binding_id" not in new
    assert "_assist_revalidation" not in new


def test_route1_failed_selector_advance_keeps_old_guard_dirty_and_recoverable() -> None:
    recall = RecallRecorder((_project_candidate(),))
    exact = ExactRecorder()
    kernel = ConsumptionKernel(_ports(recall, exact))
    base = _aggregate()
    first = kernel.evaluate(
        _declaration(
            "route1_selector_failure_initial",
            modules=("auth.retry",),
            context_needs=("module_constraints",),
        ),
        base,
    )
    old_binding = first.new_bindings[0]
    active = base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
    )
    recall.candidates = (
        _project_candidate(
            exact_selector={"resource_id": "rule_retry", "revision": 2}
        ),
    )
    exact.callback = lambda _call: {
        "status": "unavailable",
        "reason": "central_timeout",
    }

    decision = kernel.evaluate(
        _declaration(
            "route1_selector_failure",
            checkpoint_type="replan",
            modules=("auth.retry",),
            context_needs=("module_constraints",),
        ),
        active,
    )

    retained = decision.lease.binding(old_binding.binding_id)
    assert retained is not None and retained.state == "dirty"
    assert not any(
        item.exact_selector.get("revision") == 2
        for item in decision.lease.bindings
    )
    guard = next(
        item for item in decision.modes
        if item.mode_kind == "project_context_guard"
    )
    assert guard.state == "dirty"
    assert guard.evidence_binding_ids == (old_binding.binding_id,)


def test_context_lease_rejects_two_usable_bindings_for_one_route_coverage() -> None:
    first = _design_binding(1)
    second = EvidenceBinding(
        **{
            **_design_binding(2).__dict__,
            "coverage_key": first.coverage_key,
        }
    )

    with pytest.raises(
        AssistDomainError,
        match="context_lease_usable_coverage_duplicate",
    ):
        _aggregate().context_lease.replace_bindings((first, second))


def test_route1_verify_exact_read_budget_cannot_report_passed() -> None:
    declaration = _declaration(
        "route1_verify_read_budget",
        checkpoint_type="verify",
        task_phase="verify",
    )
    bindings = tuple(
        make_binding(
            declaration=declaration,
            route_scope=PROJECT_CONTEXT_PROFILE.route_scope,
            resource_kind="project_rule",
            resource_id=f"rule_{index}",
            covered_context_types=("module_constraints",),
            source_applicability=BindingSourceApplicability(),
            exact_selector={
                "resource_id": f"rule_{index}",
                "revision": 1,
            },
            fragment_locator="exact:summary",
            usage_role="must_follow",
            invalidation_keys=PROJECT_CONTEXT_PROFILE.invalidation,
        )
        for index in range(3)
    )
    base = _aggregate()
    active = base.evolve(
        updated_at="2026-07-30T10:02:00+08:00",
        context_lease=base.context_lease.replace_bindings(bindings),
    )
    exact = ExactRecorder()

    decision = ConsumptionKernel(
        _ports(RecallRecorder(), exact)
    ).evaluate(declaration, active)

    assert len(exact.calls) == PROJECT_CONTEXT_PROFILE.max_exact_reads == 2
    assert decision.verification_outcome.status == "incomplete"
    sweep = next(
        item
        for item in decision.cursors
        if item.cursor_kind == "verification_sweep"
    )
    assert len(sweep.payload.pending_target_keys) == 1


def test_design_watch_reads_old_and_new_selectors_without_candidate_baseline() -> None:
    exact = ExactRecorder(
        lambda call: {
            "status": "ok",
            "summary": (
                "Use an idempotency key. Set retry cap to 2."
                if call["exact_selector"]["canonical_revision"] == 1
                else "Use an idempotency key. Set retry cap to 3."
            ),
        }
    )
    adapter = DesignDecisionAdapter(exact)
    result = adapter.consume(
        AdapterInput(
            declaration=_declaration(
                "design_watch_new_only",
                checkpoint_type="replan",
                capabilities=("watch_delta",),
            ),
            aggregate=_with_binding(_design_binding(1)),
            candidates=(_design_candidate(2),),
        )
    )

    assert len(exact.calls) == DESIGN_DECISION_PROFILE.max_exact_reads == 2
    assert {
        call["exact_selector"]["canonical_revision"] for call in exact.calls
    } == {1, 2}
    assert len(result.envelopes) == 1
    claims = tuple(item.claim for item in result.envelopes[0].payload.claims)
    assert "Use an idempotency key" not in claims
    assert "Set retry cap to 3" in claims
    assert any("Set retry cap to 2" in item for item in claims)


def test_design_non_watch_selector_advance_delivers_only_current_revision() -> None:
    recall = RecallRecorder((_design_candidate(1),))
    exact = ExactRecorder(
        lambda call: {
            **_design_exact_response(),
            "summary": (
                f"Design revision "
                f"{call['exact_selector']['canonical_revision']}."
            ),
        }
    )
    kernel = ConsumptionKernel(_ports(recall, exact))
    base = _aggregate()
    first = kernel.evaluate(
        _declaration(
            "design_selector_initial",
            context_needs=("current_design",),
        ),
        base,
    )
    old_binding = next(
        item for item in first.new_bindings
        if item.route_scope == DESIGN_DECISION_PROFILE.route_scope
    )
    active = base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
    )
    recall.candidates = (_design_candidate(2),)

    second = kernel.evaluate(
        _declaration(
            "design_selector_advance",
            checkpoint_type="replan",
            context_needs=("current_design",),
        ),
        active,
    )

    assert [
        call["exact_selector"]["canonical_revision"] for call in exact.calls
    ] == [1, 2]
    design_envelopes = [
        item for item in second.envelopes
        if item.profile_id == DESIGN_DECISION_PROFILE.profile_id
        and item.payload_type == "evidence_claims"
    ]
    assert len(design_envelopes) == 1
    valid = [
        item for item in second.lease.bindings
        if item.route_scope == DESIGN_DECISION_PROFILE.route_scope
        and item.state == "valid"
    ]
    assert len(valid) == 1
    assert valid[0].exact_selector["canonical_revision"] == 2
    retired = second.lease.binding(old_binding.binding_id)
    assert retired is not None and retired.state == "invalid"


def test_design_verify_exact_read_budget_cannot_report_passed() -> None:
    declaration = _declaration(
        "design_verify_read_budget",
        checkpoint_type="verify",
        task_phase="verify",
    )
    bindings = tuple(
        make_binding(
            declaration=declaration,
            route_scope=DESIGN_DECISION_PROFILE.route_scope,
            resource_kind="design_artifact",
            resource_id=f"design_{index}",
            covered_context_types=("current_design",),
            source_applicability=BindingSourceApplicability(),
            exact_selector={
                "resource_id": f"design_{index}",
                "canonical_revision": 1,
            },
            fragment_locator="design:exact_summary",
            usage_role="must_follow",
            invalidation_keys=DESIGN_DECISION_PROFILE.invalidation,
        )
        for index in range(3)
    )
    base = _aggregate()
    active = base.evolve(
        updated_at="2026-07-30T10:02:00+08:00",
        context_lease=base.context_lease.replace_bindings(bindings),
    )
    exact = ExactRecorder(
        lambda _call: {
            **_design_exact_response(),
            "lifecycle_state": "current",
            "document_role": "current_spec",
        }
    )

    decision = ConsumptionKernel(
        _ports(RecallRecorder(), exact)
    ).evaluate(declaration, active)

    assert len(exact.calls) == DESIGN_DECISION_PROFILE.max_exact_reads == 2
    assert decision.verification_outcome.status == "incomplete"
    sweep = next(
        item
        for item in decision.cursors
        if item.cursor_kind == "verification_sweep"
    )
    assert len(sweep.payload.pending_target_keys) == 1


def test_professional_lens_total_activation_reads_are_deduplicated_and_capped() -> None:
    class HandbookRecorder:
        def __init__(self) -> None:
            self.subjects: list[str] = []

        def consume(self, **kwargs: Any) -> dict[str, Any]:
            subject = str(kwargs["subject_user_id"])
            self.subjects.append(subject)
            return {
                "status": "ok",
                "selected_card": {
                    "resource_id": f"card_{subject}",
                    "resource_type": "user_method_playbook",
                    "handbook_read_selector": {
                        "canonical_resource_id": f"card_{subject}",
                        "canonical_revision": 1,
                        "grant_id": f"grant_{subject}",
                    },
                },
                "answer": {"steps": [f"Apply {subject}'s method."]},
            }

    handbook = HandbookRecorder()
    commands = tuple(
        {
            "operation": "activate",
            "mode_kind": "professional_lens",
            "subject_user_id": subject,
            "allowed_uses": ["plan", "review"],
            "activation_source": "explicit_user_request",
            "activation_evidence_ref": f"request_{subject}",
        }
        for subject in ("user_a", "user_a", "user_b", "user_c", "user_d", "user_e")
    )

    result = UserProfessionalLensAdapter(handbook).consume(
        AdapterInput(
            declaration=_declaration(
                "lens_read_budget",
                mode_commands=commands,
            ),
            aggregate=_aggregate(),
        )
    )

    assert handbook.subjects == ["user_a", "user_b", "user_c", "user_d"]
    assert len(handbook.subjects) == PROFESSIONAL_LENS_PROFILE.max_exact_reads
    assert any(
        item["reason"] == "professional_lens_activation_duplicate"
        for item in result.skipped
    )
    assert any(
        item["reason"] == "exact_read_budget_exceeded"
        and item["subject_user_id"] == "user_e"
        for item in result.skipped
    )
    assert result.bindings
    assert all(not item.covered_context_types for item in result.bindings)


def test_design_watch_same_semantics_advances_binding_without_false_delta() -> None:
    exact = ExactRecorder(
        lambda _call: {
            "status": "ok",
            "summary": "Use an idempotency key. Set retry cap to 2.",
        }
    )
    result = DesignDecisionAdapter(exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_watch_same_semantics",
                checkpoint_type="replan",
                capabilities=("watch_delta",),
            ),
            aggregate=_with_binding(_design_binding(1)),
            candidates=(_design_candidate(2),),
        )
    )

    assert len(exact.calls) == 2
    assert result.envelopes == ()
    assert any(
        item["reason"] == "design_watch_semantically_not_modified"
        for item in result.skipped
    )
    assert any(
        item.exact_selector.get("canonical_revision") == 2
        and item.state == "valid"
        for item in result.bindings
    )


def test_design_watch_does_not_advance_when_exact_baseline_is_unavailable() -> None:
    exact = ExactRecorder(
        lambda call: (
            {"status": "unavailable", "reason": "central_timeout"}
            if call["exact_selector"]["canonical_revision"] == 1
            else {
                "status": "ok",
                "summary": "Use an idempotency key. Set retry cap to 3.",
            }
        )
    )
    result = DesignDecisionAdapter(exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_watch_missing_baseline",
                checkpoint_type="replan",
                capabilities=("watch_delta",),
            ),
            aggregate=_with_binding(_design_binding(1)),
            candidates=(_design_candidate(2),),
        )
    )

    assert len(exact.calls) == 2
    assert result.envelopes == ()
    assert any(
        item["reason"] == "design_watch_baseline_unavailable"
        for item in result.skipped
    )
    assert not any(
        item.exact_selector.get("canonical_revision") == 2
        for item in result.bindings
    )
    assert result.bindings == (_design_binding(1).transition("dirty"),)


def _design_exact_response() -> dict[str, Any]:
    return {
        "status": "ok",
        "summary": OFFICIAL_DESIGN,
        "comparison_key": "retry.idempotency_requirement",
        "semantic_value": "required",
    }


def _reported_conflict(
    binding: EvidenceBinding,
    claim: EvidenceClaim,
) -> dict[str, Any]:
    return {
        "conflict_type": "code_vs_official_design",
        "conflict_key": "code.retry.idempotency",
        "current_fact": {
            "source_ref": "src/retry.py:42",
            "claim": "The current retry path accepts requests without a key.",
            "content_digest": sha256_text("retry-path-without-key"),
        },
        "authoritative_binding_id": binding.binding_id,
        "authoritative_evidence_claim_ref": claim.evidence_claim_ref,
        "authoritative_claim": claim.claim,
        "impact": "Retries can duplicate side effects.",
        "options": [
            "Change the code to require the key.",
            "Ask the design owner to revise the official decision.",
        ],
    }


def _initial_design_decision() -> tuple[
    ConsumptionKernel,
    RecallRecorder,
    ExactRecorder,
    AssistTaskAggregate,
    EvidenceBinding,
    EvidenceClaim,
]:
    recall = RecallRecorder((_design_candidate(1),))
    exact = ExactRecorder(lambda _call: _design_exact_response())
    kernel = ConsumptionKernel(_ports(recall, exact))
    base = _aggregate()
    first = kernel.evaluate(
        _declaration(
            "design_conflict_initial",
            context_needs=("current_design",),
        ),
        base,
    )
    design_envelope = next(
        item for item in first.envelopes
        if item.profile_id == DESIGN_DECISION_PROFILE.profile_id
    )
    binding = next(
        item for item in first.new_bindings
        if item.binding_id in design_envelope.evidence_binding_ids
    )
    claim = design_envelope.payload.claims[0]
    active = base.evolve(
        updated_at="2026-07-30T10:02:00+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
    )
    return kernel, recall, exact, active, binding, claim


def test_agent_reported_code_conflict_revalidates_delivered_design_claim_ref() -> None:
    kernel, recall, exact, active, binding, claim = _initial_design_decision()
    assert claim.comparison_key == "retry.idempotency_requirement"
    assert claim.semantic_value == "required"
    recall.candidates = ()

    decision = kernel.evaluate(
        _declaration(
            "design_conflict_reported",
            checkpoint_type="replan",
            reported_conflicts=(_reported_conflict(binding, claim),),
        ),
        active,
    )

    conflict_envelope = next(
        item for item in decision.envelopes
        if item.payload_type == "conflict_view"
    )
    conflict = conflict_envelope.payload.conflicts[0]
    assert len(exact.calls) == 2
    assert exact.calls[-1]["exact_selector"] == binding.exact_selector
    assert conflict.conflict_type == "code_vs_official_design"
    assert conflict.authoritative_fact.evidence_claim_ref == claim.evidence_claim_ref
    assert conflict.authoritative_fact.exact_selector == binding.exact_selector
    assert conflict.current_fact.source_kind == "agent_observation"
    assert decision.intervention.intervention == "ask_user"
    ledger = AssistOrchestrator._ledger_entries(
        None,  # type: ignore[arg-type]
        active,
        decision,
        _declaration("design_conflict_ledger"),
        decision_id="decision_design_conflict",
        committed_revision=2,
        delivered_at="2026-07-30T10:03:00+08:00",
    )
    assert len(ledger) == 2
    assert {item.evidence_claim_ref for item in ledger} == {
        claim.evidence_claim_ref
    }
    assert conflict.current_fact.evidence_claim_ref not in {
        item.evidence_claim_ref for item in ledger
    }


@pytest.mark.parametrize(
    ("invalid_case", "expected_reason"),
    (
        ("binding", "reported_conflict_binding_unavailable"),
        ("claim_ref", "reported_conflict_authority_mismatch"),
        ("selector_changed", "reported_conflict_binding_unavailable"),
    ),
)
def test_agent_reported_conflict_rejects_unverifiable_authority(
    invalid_case: str,
    expected_reason: str,
) -> None:
    kernel, recall, exact, active, binding, claim = _initial_design_decision()
    report = _reported_conflict(binding, claim)
    if invalid_case == "binding":
        report["authoritative_binding_id"] = "binding_not_delivered"
        recall.candidates = ()
    elif invalid_case == "claim_ref":
        report["authoritative_evidence_claim_ref"] = "claim_not_delivered"
        recall.candidates = ()
    else:
        recall.candidates = (_design_candidate(2),)

        def changed_response(call: dict[str, Any]) -> Mapping[str, Any]:
            revision = call["exact_selector"]["canonical_revision"]
            if revision == 1:
                return {"status": "stale", "reason": "selector_stale"}
            return {
                **_design_exact_response(),
                "summary": "Retries now use a server-issued operation token.",
                "semantic_value": "server_token_required",
            }

        exact.callback = changed_response

    decision = kernel.evaluate(
        _declaration(
            f"design_conflict_invalid_{invalid_case}",
            checkpoint_type="replan",
            reported_conflicts=(report,),
        ),
        active,
    )

    assert not any(
        item.payload_type == "conflict_view" for item in decision.envelopes
    )
    assert any(item["reason"] == expected_reason for item in decision.skipped)


class ComposeOnlyAdapter(BaseRouteAdapter):
    def __init__(self, profile: ConsumptionProfile) -> None:
        self.profile = profile


class StaticResultAdapter(BaseRouteAdapter):
    query_kind = "none"

    def __init__(self, profile: ConsumptionProfile, result: AdapterResult) -> None:
        self.profile = profile
        self.result = result

    def match(self, declaration: Any, aggregate: Any) -> MatchResult:
        del declaration, aggregate
        matched = bool(
            self.result.bindings
            or self.result.envelopes
            or self.result.modes
            or self.result.cursors
        )
        return MatchResult(matched, (("typed_result",) if matched else ()))

    def plan_query(self, match: MatchResult) -> QueryPlan:
        return QueryPlan("none", False, match.reasons[0] if match.reasons else "no_op")

    def consume(self, value: AdapterInput) -> AdapterResult:
        del value
        return self.result


def _claim_envelope(
    profile: ConsumptionProfile,
    token: str,
    *,
    claim_text: str,
    comparison_key: str = "retry.policy",
    semantic_value: str = "required",
    freshness: str = "current",
    role: str = "must_follow",
    lens: bool = False,
) -> tuple[EvidenceBinding, ConsumptionEnvelope]:
    selector = {"resource_id": f"resource_{token}", "revision": 1}
    fragment = "exact:summary"
    binding = EvidenceBinding(
        binding_id=f"binding_{token}",
        coverage_key=f"retry:{profile.route_scope}:{token}",
        route_scope=profile.route_scope,
        resource_kind=("user_method_playbook" if lens else "context_asset"),
        resource_id=f"resource_{token}",
        covered_context_types=(),
        applicability_scope=declaration_applicability_scope(
            _declaration(f"binding_scope_{token}")
        ),
        source_applicability=BindingSourceApplicability(),
        exact_selector=selector,
        fragment_locator=fragment,
        usage_role=role,
        content_fence=sha256_text(f"content:{token}"),
        permission_fence=f"permission:{token}",
        lifecycle_fence=f"lifecycle:{token}",
        invalidation_keys=profile.invalidation,
    )
    claim = EvidenceClaim.from_evidence(
        exact_selector=selector,
        fragment_locator=fragment,
        claim=claim_text,
        role=role,
        comparison_key=comparison_key,
        semantic_value=semantic_value,
    )
    if lens:
        payload: Any = ProfessionalLensViewPayload(
            subject_user_id="user_a",
            allowed_uses=("plan", "review"),
            forbidden_uses=tuple(sorted(PROFESSIONAL_LENS_FORBIDDEN_USES)),
            method_claims=(claim,),
        )
        payload_type = "professional_lens_view"
        capability = "activate_lens"
    else:
        payload = EvidenceClaimsPayload((claim,))
        payload_type = "evidence_claims"
        capability = "apply"
    envelope = ConsumptionEnvelope(
        envelope_id=f"envelope_{token}",
        profile_id=profile.profile_id,
        payload_type=payload_type,
        evidence_binding_ids=(binding.binding_id,),
        capability=capability,
        output_target="implementation_plan",
        authority_domain=profile.authority_domain,
        freshness=freshness,
        confidence="high",
        applies_to=("module:retry",),
        action_delta=f"Apply {token}.",
        must_not_claim=(),
        conflict_keys=(),
        invalidation_keys=profile.invalidation,
        payload=payload,
    )
    return binding, envelope


def _precedence_policy() -> dict[str, Any]:
    return {
        "groups": (
            "must_follow",
            "current_decisions",
            "task_and_completion_boundaries",
            "active_professional_methods",
            "supporting_or_historical",
            "conflicts",
            "must_not_claim",
        ),
        "profile_order": {
            "project_context.v1": 10,
            "design_decision.v1": 20,
            "public_work.v1": 30,
            "user_professional_lens.v1": 40,
        },
    }


def _compose(
    values: tuple[tuple[EvidenceBinding, ConsumptionEnvelope], ...],
) -> Any:
    profiles = tuple(
        dict.fromkeys(item[1].profile_id for item in values)
    )
    profile_by_id = {item.profile_id: item for item in DEFAULT_PROFILES}
    return EvidenceComposer().compose(
        adapters=tuple(
            ComposeOnlyAdapter(profile_by_id[profile_id])
            for profile_id in profiles
        ),
        envelopes=tuple(item[1] for item in values),
        bindings={item[0].binding_id: item[0] for item in values},
        precedence_policy=_precedence_policy(),
    )


def test_cross_route_current_official_conflict_preserves_both_and_asks_user() -> None:
    project = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "official_rule",
        claim_text="Retries must require a caller idempotency key.",
        semantic_value="caller_key_required",
    )
    design = _claim_envelope(
        DESIGN_DECISION_PROFILE,
        "official_design",
        claim_text="Retries must use a server-issued operation token.",
        semantic_value="server_token_required",
    )

    result = _compose((project, design))

    assert result.envelopes[0].payload_type == "conflict_view"
    assert {item.envelope_id for item in result.envelopes[1:]} == {
        project[1].envelope_id,
        design[1].envelope_id,
    }
    assert result.conflicts == (
        {
            "route_scope": "cross_route_composer",
            "conflict_key": "retry.policy",
            "conflict_type": "official_fact_conflict",
            "resolution_required": "user_direction",
            "message": "发现两个可比较的 current 正式事实冲突，需要用户确认。",
        },
    )
    conflict = result.envelopes[0].payload.conflicts[0]
    assert conflict.resolution_required == "user_direction"
    assert set(result.envelopes[0].evidence_binding_ids) == {
        project[0].binding_id,
        design[0].binding_id,
    }


def test_cross_route_lens_conflict_suppresses_envelope_binding_and_mode() -> None:
    official = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "official_for_lens",
        claim_text="Retries must require a caller idempotency key.",
        semantic_value="caller_key_required",
    )
    lens = _claim_envelope(
        PROFESSIONAL_LENS_PROFILE,
        "lens_conflict",
        claim_text="Prefer a server-issued token instead of caller keys.",
        semantic_value="server_token_preferred",
        role="reference",
        lens=True,
    )
    lens_mode = ModeInstance(
        mode_instance_id="mode_lens_conflict",
        mode_kind="professional_lens",
        profile_id=PROFESSIONAL_LENS_PROFILE.profile_id,
        targets=ModeTargets(member_ids=("user_a",)),
        evidence_binding_ids=(lens[0].binding_id,),
        activation_source="explicit_user_request",
        allowed_outputs=("plan", "review"),
        expires_on=("task_changed", "permission_changed"),
        state="active",
        payload=ProfessionalLensModePayload(
            subject_user_id="user_a",
            allowed_uses=("plan", "review"),
        ),
    )
    results = {
        PROJECT_CONTEXT_PROFILE.profile_id: AdapterResult(
            bindings=(official[0],), envelopes=(official[1],)
        ),
        PROFESSIONAL_LENS_PROFILE.profile_id: AdapterResult(
            bindings=(lens[0],), envelopes=(lens[1],), modes=(lens_mode,)
        ),
    }
    adapters = tuple(
        StaticResultAdapter(profile, results.get(profile.profile_id, AdapterResult()))
        for profile in DEFAULT_PROFILES
    )

    decision = ConsumptionKernel(
        _ports(RecallRecorder(), ExactRecorder()),
        adapters=adapters,
    ).evaluate(_declaration("composer_lens_suppression"), _aggregate())

    assert [item.envelope_id for item in decision.envelopes if item.payload_type != "conflict_view"] == [
        official[1].envelope_id
    ]
    conflict = next(
        item.payload.conflicts[0]
        for item in decision.envelopes
        if item.payload_type == "conflict_view"
    )
    assert conflict.resolution_required == "automatic_precedence"
    assert decision.intervention.intervention == "suggest"
    assert decision.intervention.reason == "lower_authority_context_suppressed"
    assert lens[0].binding_id not in {
        item.binding_id for item in decision.new_bindings
    }
    assert lens[0].binding_id not in {
        item.binding_id for item in decision.lease.bindings
    }
    assert all(item.mode_instance_id != lens_mode.mode_instance_id for item in decision.modes)
    instruction = AssistOrchestrator._agent_instruction(decision, "plan")
    assert "等待用户" not in instruction
    assert "停用本轮冲突 Lens" in instruction
    assert official[1].action_delta in instruction


def test_cross_route_suppression_pauses_existing_lens_without_advancing_selector() -> None:
    official = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "official_existing_lens",
        claim_text="Retries must require a caller idempotency key.",
        semantic_value="caller_key_required",
    )
    old_lens = _claim_envelope(
        PROFESSIONAL_LENS_PROFILE,
        "old_lens_binding",
        claim_text="Previously prefer explicit retry review.",
        comparison_key="",
        semantic_value="",
        role="reference",
        lens=True,
    )
    new_lens = _claim_envelope(
        PROFESSIONAL_LENS_PROFILE,
        "new_lens_binding",
        claim_text="Prefer a server-issued token instead of caller keys.",
        semantic_value="server_token_preferred",
        role="reference",
        lens=True,
    )
    old_mode = ModeInstance(
        mode_instance_id="mode_existing_lens",
        mode_kind="professional_lens",
        profile_id=PROFESSIONAL_LENS_PROFILE.profile_id,
        targets=ModeTargets(member_ids=("user_a",)),
        evidence_binding_ids=(old_lens[0].binding_id,),
        activation_source="explicit_user_request",
        allowed_outputs=("plan", "review"),
        expires_on=("task_changed", "permission_changed"),
        state="active",
        payload=ProfessionalLensModePayload(
            subject_user_id="user_a",
            allowed_uses=("plan", "review"),
        ),
    )
    revalidated_mode = ModeInstance(
        **{
            **old_mode.__dict__,
            "evidence_binding_ids": (new_lens[0].binding_id,),
        }
    )
    results = {
        PROJECT_CONTEXT_PROFILE.profile_id: AdapterResult(
            bindings=(official[0],), envelopes=(official[1],)
        ),
        PROFESSIONAL_LENS_PROFILE.profile_id: AdapterResult(
            bindings=(new_lens[0],),
            envelopes=(new_lens[1],),
            modes=(revalidated_mode,),
        ),
    }
    adapters = tuple(
        StaticResultAdapter(profile, results.get(profile.profile_id, AdapterResult()))
        for profile in DEFAULT_PROFILES
    )
    base = _aggregate()
    active = base.evolve(
        updated_at="2026-07-30T10:04:00+08:00",
        context_lease=base.context_lease.replace_bindings((old_lens[0],)),
        mode_instances=(old_mode,),
    )

    decision = ConsumptionKernel(
        _ports(RecallRecorder(), ExactRecorder()),
        adapters=adapters,
    ).evaluate(_declaration("composer_existing_lens_suppression"), active)

    assert new_lens[0].binding_id not in {
        item.binding_id for item in decision.lease.bindings
    }
    assert old_lens[0].binding_id in {
        item.binding_id for item in decision.lease.bindings
    }
    mode = next(
        item for item in decision.modes
        if item.mode_instance_id == old_mode.mode_instance_id
    )
    assert mode.state == "paused"
    assert mode.evidence_binding_ids == (old_lens[0].binding_id,)


def test_cross_route_historical_and_untyped_prose_do_not_create_conflicts() -> None:
    current = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "current_fact",
        claim_text="Use the current retry policy.",
        semantic_value="current_policy",
    )
    historical = _claim_envelope(
        DESIGN_DECISION_PROFILE,
        "historical_fact",
        claim_text="The old system used a legacy retry policy.",
        semantic_value="legacy_policy",
        freshness="historical",
        role="historical",
    )
    untyped_a = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "untyped_a",
        claim_text="Always use retries.",
        comparison_key="",
        semantic_value="",
    )
    untyped_b = _claim_envelope(
        DESIGN_DECISION_PROFILE,
        "untyped_b",
        claim_text="Never use retries.",
        comparison_key="",
        semantic_value="",
    )

    historical_result = _compose((current, historical))
    untyped_result = _compose((untyped_a, untyped_b))

    assert historical_result.conflicts == ()
    assert not any(
        item.payload_type == "conflict_view"
        for item in historical_result.envelopes
    )
    assert untyped_result.conflicts == ()
    assert not any(
        item.payload_type == "conflict_view"
        for item in untyped_result.envelopes
    )


def test_cross_route_claim_cannot_borrow_an_unrelated_binding_authority() -> None:
    valid = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "valid_binding",
        claim_text="Use caller keys.",
        semantic_value="caller_key",
    )
    malformed_binding, malformed_envelope = _claim_envelope(
        DESIGN_DECISION_PROFILE,
        "malformed_binding",
        claim_text="Use server tokens.",
        semantic_value="server_token",
    )
    foreign_claim = EvidenceClaim.from_evidence(
        exact_selector={"resource_id": "different_resource", "revision": 9},
        fragment_locator="different:fragment",
        claim=malformed_envelope.payload.claims[0].claim,
        role="must_follow",
        comparison_key="retry.policy",
        semantic_value="server_token",
    )
    malformed_envelope = ConsumptionEnvelope(
        **{
            **malformed_envelope.__dict__,
            "payload": EvidenceClaimsPayload((foreign_claim,)),
        }
    )

    result = EvidenceComposer().compose(
        adapters=(
            ComposeOnlyAdapter(PROJECT_CONTEXT_PROFILE),
            ComposeOnlyAdapter(DESIGN_DECISION_PROFILE),
        ),
        envelopes=(valid[1], malformed_envelope),
        bindings={
            valid[0].binding_id: valid[0],
            malformed_binding.binding_id: malformed_binding,
        },
        precedence_policy=_precedence_policy(),
    )

    assert result.conflicts == ()
    assert not any(
        item.payload_type == "conflict_view" for item in result.envelopes
    )


def test_cross_route_claim_cannot_borrow_a_foreign_route_binding() -> None:
    project = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "route_owned_binding",
        claim_text="Use caller keys.",
        semantic_value="caller_key",
    )
    _, design_envelope = _claim_envelope(
        DESIGN_DECISION_PROFILE,
        "foreign_route_claim",
        claim_text="Use server tokens.",
        semantic_value="server_token",
    )
    borrowed_claim = EvidenceClaim.from_evidence(
        exact_selector=project[0].exact_selector,
        fragment_locator=project[0].fragment_locator,
        claim=design_envelope.payload.claims[0].claim,
        role="must_follow",
        comparison_key="retry.policy",
        semantic_value="server_token",
    )
    borrowed_envelope = ConsumptionEnvelope(
        **{
            **design_envelope.__dict__,
            "evidence_binding_ids": (project[0].binding_id,),
            "payload": EvidenceClaimsPayload((borrowed_claim,)),
        }
    )

    result = EvidenceComposer().compose(
        adapters=(
            ComposeOnlyAdapter(PROJECT_CONTEXT_PROFILE),
            ComposeOnlyAdapter(DESIGN_DECISION_PROFILE),
        ),
        envelopes=(project[1], borrowed_envelope),
        bindings={project[0].binding_id: project[0]},
        precedence_policy=_precedence_policy(),
    )

    assert result.conflicts == ()
    assert not any(
        item.payload_type == "conflict_view" for item in result.envelopes
    )


@pytest.mark.parametrize("binding_state", ("dirty", "invalid"))
def test_cross_route_claim_requires_a_valid_binding(binding_state: str) -> None:
    project = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "valid_comparison_source",
        claim_text="Use caller keys.",
        semantic_value="caller_key",
    )
    design = _claim_envelope(
        DESIGN_DECISION_PROFILE,
        "unusable_comparison_source",
        claim_text="Use server tokens.",
        semantic_value="server_token",
    )
    unusable_design_binding = design[0].transition(binding_state)

    result = EvidenceComposer().compose(
        adapters=(
            ComposeOnlyAdapter(PROJECT_CONTEXT_PROFILE),
            ComposeOnlyAdapter(DESIGN_DECISION_PROFILE),
        ),
        envelopes=(project[1], design[1]),
        bindings={
            project[0].binding_id: project[0],
            unusable_design_binding.binding_id: unusable_design_binding,
        },
        precedence_policy=_precedence_policy(),
    )

    assert result.conflicts == ()
    assert not any(
        item.payload_type == "conflict_view" for item in result.envelopes
    )


def test_cross_route_conflict_ledger_associates_each_fact_with_its_binding() -> None:
    project = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "ledger_project",
        claim_text="Require caller keys.",
        semantic_value="caller_key",
    )
    design = _claim_envelope(
        DESIGN_DECISION_PROFILE,
        "ledger_design",
        claim_text="Require server tokens.",
        semantic_value="server_token",
    )
    composition = _compose((project, design))
    base = _aggregate()
    lease = base.context_lease.replace_bindings((project[0], design[0]))
    decision = type(
        "LedgerDecision",
        (),
        {"lease": lease, "envelopes": composition.envelopes},
    )()

    entries = AssistOrchestrator._ledger_entries(
        None,  # type: ignore[arg-type]
        base,
        decision,
        _declaration("cross_route_ledger"),
        decision_id="decision_cross_route_ledger",
        committed_revision=2,
        delivered_at="2026-07-30T10:05:00+08:00",
    )

    assert len(entries) == 4
    project_ref = project[1].payload.claims[0].evidence_claim_ref
    design_ref = design[1].payload.claims[0].evidence_claim_ref
    assert {
        item.evidence_claim_ref
        for item in entries
        if item.evidence_binding_id == project[0].binding_id
    } == {project_ref}
    assert {
        item.evidence_claim_ref
        for item in entries
        if item.evidence_binding_id == design[0].binding_id
    } == {design_ref}
    assert {
        (item.evidence_binding_id, item.consumption_capability)
        for item in entries
    } == {
        (project[0].binding_id, "apply"),
        (project[0].binding_id, "compose"),
        (design[0].binding_id, "apply"),
        (design[0].binding_id, "compose"),
    }


def test_conflict_view_that_exceeds_context_budget_fails_closed_without_state_advance() -> None:
    project = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "budget_project",
        claim_text="Project rule: " + ("A" * 1800),
        semantic_value="caller_key",
    )
    design = _claim_envelope(
        DESIGN_DECISION_PROFILE,
        "budget_design",
        claim_text="Design rule: " + ("B" * 1800),
        semantic_value="server_token",
    )
    results = {
        PROJECT_CONTEXT_PROFILE.profile_id: AdapterResult(
            bindings=(project[0],), envelopes=(project[1],)
        ),
        DESIGN_DECISION_PROFILE.profile_id: AdapterResult(
            bindings=(design[0],), envelopes=(design[1],)
        ),
    }
    adapters = tuple(
        StaticResultAdapter(profile, results.get(profile.profile_id, AdapterResult()))
        for profile in DEFAULT_PROFILES
    )

    decision = ConsumptionKernel(
        _ports(RecallRecorder(), ExactRecorder()),
        adapters=adapters,
    ).evaluate(
        _declaration(
            "conflict_context_budget",
            max_context_tokens=256,
        ),
        _aggregate(),
    )

    assert decision.envelopes == ()
    assert decision.new_bindings == ()
    assert decision.lease.bindings == ()
    assert decision.intervention.intervention == "ask_user"
    assert any(
        item["conflict_type"] == "conflict_context_budget_exceeded"
        for item in decision.conflicts
    )
    assert any(
        item["reason"] == "conflict_context_budget_fail_closed"
        for item in decision.skipped
    )
    instruction = AssistOrchestrator._agent_instruction(decision, "plan")
    assert "提高 max_context_tokens 后重试" in instruction
    assert "盲选" in instruction
