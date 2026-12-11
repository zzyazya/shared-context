from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable, Mapping
import json

import pytest

from shared_context.contracts.design_subject_resolution import (
    DESIGN_SUBJECT_FRONTIER_SCHEMA,
    DESIGN_SUBJECT_RESOLUTION_RESPONSE_SCHEMA,
    DESIGN_SUBJECT_RESOLUTION_SNAPSHOT_SCHEMA,
    build_design_subject_frontier_candidate,
    design_subject_frontier_digest,
    design_subject_snapshot_fence_digest,
    design_subject_unavailable_response,
    normalize_design_subject_identity,
)
from shared_context.contracts.utils import sha256_text, stable_id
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
from shared_context.plugin.assist_runtime.application.interaction_guidance import (
    InteractionGuidanceComposer,
)
from shared_context.plugin.assist_runtime.application.notification_policy import (
    NotificationPolicy,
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
    EvidenceSubjectCoverage,
    EvidenceClaim,
    EvidenceClaimsPayload,
    ModeInstance,
    ModeTargets,
    ProfessionalLensModePayload,
    ProfessionalLensViewPayload,
    VerificationOutcome,
    non_named_design_identity_fence_digests,
)
from shared_context.plugin.assist_runtime.domain.mode_instance import (
    PROFESSIONAL_LENS_FORBIDDEN_USES,
)
from shared_context.plugin.assist_runtime.ports.consumption import (
    CallableDesignSubjectResolutionPort,
    DesignSubjectResolutionResponse,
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
    make_claim,
)


NOW = "2026-07-30T10:00:00+08:00"
OFFICIAL_DESIGN = "Retries require an idempotency key."
_TEST_LENS_FOCUS = "Boundary Review Method"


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
    team_method_focus: dict[str, Any] | None = None,
    reported_conflicts: tuple[dict[str, Any], ...] = (),
    max_context_tokens: int = 8000,
    planned_actions: tuple[str, ...] = ("Implement", "Verify"),
    output_target: str = "implementation_plan",
    output_use: str = "",
    result_extent: str = "bounded",
    required_subjects: tuple[dict[str, Any], ...] = (),
    subject_mode: str = "",
    memory_status: str = "active",
) -> CheckpointDeclaration:
    resolved_output_use = output_use
    if not resolved_output_use:
        if checkpoint_type == "verify" or "verify_against" in capabilities:
            resolved_output_use = "verification"
        elif (
            "activate_lens" in capabilities
            or "review_against" in capabilities
            or any(
                item.get("mode_kind") == "professional_lens"
                for item in mode_commands
            )
        ):
            resolved_output_use = "review"
        elif "generate_from" in capabilities:
            resolved_output_use = "generation"
        elif "compare" in capabilities:
            resolved_output_use = "decision_support"
        elif "explain" in capabilities or "watch_delta" in capabilities:
            resolved_output_use = "explanation"
        else:
            resolved_output_use = "implementation"
    professional_subjects = tuple(
        dict.fromkeys(
            str(item.get("subject_user_id", ""))
            for item in mode_commands
            if item.get("mode_kind") == "professional_lens"
            and item.get("subject_user_id")
        )
    )
    resolved_users = users or professional_subjects
    resolved_team_method_focus = team_method_focus or {
        "schema": "assist_team_method_focus.v3",
        "focus_mode": "named" if professional_subjects else "none",
        "identity_value": _TEST_LENS_FOCUS if professional_subjects else "",
        "retrieval_query": "",
    }
    resolved_goal = goal
    if (
        resolved_team_method_focus["focus_mode"] == "named"
        and resolved_team_method_focus["identity_value"] not in resolved_goal
    ):
        resolved_goal = (
            f"{resolved_goal} {resolved_team_method_focus['identity_value']}"
        )
    has_professional_lens_transition = any(
        item.get("mode_kind") == "professional_lens"
        and item.get("operation") in {"pause", "close"}
        for item in mode_commands
    )
    semantic_dependencies = (
        []
        if has_professional_lens_transition
        else ["team_methods"]
        if resolved_team_method_focus["focus_mode"] != "none"
        else ["shared_resources"]
    )
    return CheckpointDeclaration.from_dict(
        {
            "schema": "assist_checkpoint.v6",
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
                "goal": resolved_goal,
                "task_phase": task_phase,
                "files": list(files),
                "modules": list(modules),
                "features": list(features),
                "users": list(resolved_users),
            },
            "planned_actions": list(planned_actions),
            "uncertainties": [],
            "known_evidence": [],
            "reported_conflicts": list(reported_conflicts),
            "context_needs": list(context_needs),
            "semantic_admission": {
                "trigger_source": "hook_directive",
                "context_dependencies": semantic_dependencies,
                "explicit_context_vetoes": [],
            },
            "consumption_request": {
                "capabilities": list(capabilities),
                "output_target": output_target,
                "output_use": (
                    "verification"
                    if checkpoint_type == "verify"
                    else resolved_output_use
                ),
                "result_extent": result_extent,
                "mode_commands": list(mode_commands),
                "work_focus_selectors": [],
                "team_method_focus": resolved_team_method_focus,
                "subject_mode": subject_mode or (
                    "named"
                    if required_subjects
                    else "broad"
                    if {
                        "design_rationale",
                        "current_design",
                        "design_history",
                        "abandoned_directions",
                        "stable_protocols",
                    }.intersection(context_needs)
                    else "none"
                ),
                "required_subjects": list(required_subjects),
            },
            "conversation_coverage": {
                "window_ref": "window_contract",
                "compaction_generation": (
                    1 if memory_status == "compacted" else 0
                ),
                "memory_status": memory_status,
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


def test_team_method_focus_rejects_legacy_list_shape() -> None:
    payload = _declaration("legacy_team_method_focus").to_dict()
    payload["consumption_request"]["team_method_focus"] = {
        "schema": "assist_team_method_focus.v1",
        "mode": "none",
        "items": [],
    }

    with pytest.raises(
        AssistDomainError,
        match="assist_team_method_focus_unknown_fields:items,mode",
    ):
        CheckpointDeclaration.from_dict(payload)


@pytest.mark.parametrize(
    ("focus_mode", "identity_value"),
    (
        ("named", " Boundary Review Method"),
        ("named", "Boundary Review Method "),
        ("named", "\nBoundary Review Method\n"),
        ("named", "Boundary\tReview Method"),
        ("broad", " "),
        ("none", "\t"),
    ),
)
def test_team_method_focus_rejects_non_verbatim_identity(
    focus_mode: str,
    identity_value: str,
) -> None:
    payload = _declaration("invalid_team_method_identity").to_dict()
    payload["task_understanding"]["goal"] = identity_value
    payload["consumption_request"]["team_method_focus"] = {
        "schema": "assist_team_method_focus.v3",
        "focus_mode": focus_mode,
        "identity_value": identity_value,
        "retrieval_query": "",
    }

    with pytest.raises(
        AssistDomainError,
        match="assist_team_method_focus_identity_",
    ):
        CheckpointDeclaration.from_dict(payload)


def test_team_method_focus_v3_requires_a_separate_broad_retrieval_query() -> None:
    payload = _declaration("team_method_broad_query").to_dict()
    payload["task_understanding"]["users"] = ["gz0777"]
    payload["semantic_admission"]["context_dependencies"] = [
        "team_methods"
    ]
    payload["consumption_request"]["capabilities"] = ["generate_from"]
    payload["consumption_request"]["output_use"] = "generation"
    payload["consumption_request"]["team_method_focus"] = {
        "schema": "assist_team_method_focus.v3",
        "focus_mode": "broad",
        "identity_value": "",
        "retrieval_query": (
            "Review 清单：目标覆盖、证据与结论对应、安全回退"
        ),
    }

    declaration = CheckpointDeclaration.from_dict(payload)

    assert declaration.consumption_request.team_method_focus.to_dict() == (
        payload["consumption_request"]["team_method_focus"]
    )


def test_team_method_focus_v2_is_not_accepted() -> None:
    payload = _declaration("team_method_v2_rejected").to_dict()
    payload["consumption_request"]["team_method_focus"]["schema"] = (
        "assist_team_method_focus.v2"
    )

    with pytest.raises(
        AssistDomainError,
        match="assist_team_method_focus_schema_invalid",
    ):
        CheckpointDeclaration.from_dict(payload)


@pytest.mark.parametrize(
    ("focus_mode", "identity_value", "retrieval_query", "reason"),
    (
        (
            "broad",
            "",
            "",
            "assist_team_method_broad_retrieval_query_required",
        ),
        (
            "none",
            "",
            "Review boundary",
            "assist_team_method_retrieval_query_mode_mismatch",
        ),
        (
            "named",
            "Boundary Review Method",
            "Review boundary",
            "assist_team_method_retrieval_query_mode_mismatch",
        ),
    ),
)
def test_team_method_focus_retrieval_query_is_closed_by_mode(
    focus_mode: str,
    identity_value: str,
    retrieval_query: str,
    reason: str,
) -> None:
    payload = _declaration("team_method_query_mode").to_dict()
    payload["consumption_request"]["team_method_focus"] = {
        "schema": "assist_team_method_focus.v3",
        "focus_mode": focus_mode,
        "identity_value": identity_value,
        "retrieval_query": retrieval_query,
    }

    with pytest.raises(AssistDomainError, match=reason):
        CheckpointDeclaration.from_dict(payload)


def test_consumption_request_result_extent_is_required_and_closed() -> None:
    bounded = _declaration("result_extent_bounded")
    exhaustive = _declaration(
        "result_extent_exhaustive",
        result_extent="exhaustive",
    )

    assert bounded.consumption_request.result_extent == "bounded"
    assert bounded.to_dict()["consumption_request"]["result_extent"] == "bounded"
    assert exhaustive.consumption_request.result_extent == "exhaustive"

    legacy = bounded.to_dict()
    legacy["schema"] = "assist_checkpoint.v3"
    with pytest.raises(AssistDomainError, match="assist_checkpoint_schema_invalid"):
        CheckpointDeclaration.from_dict(legacy)

    missing = bounded.to_dict()
    missing["consumption_request"].pop("result_extent")
    with pytest.raises(
        AssistDomainError,
        match="assist_consumption_request_required_fields_missing:result_extent",
    ):
        CheckpointDeclaration.from_dict(missing)

    invalid = bounded.to_dict()
    invalid["consumption_request"]["result_extent"] = "all_if_keywords_match"
    with pytest.raises(AssistDomainError, match="assist_result_extent_invalid"):
        CheckpointDeclaration.from_dict(invalid)


def test_design_subject_mode_is_required_and_closed() -> None:
    ordinary = _declaration("subject_mode_none")
    broad = _declaration(
        "subject_mode_broad",
        context_needs=("design_history",),
        capabilities=("explain",),
    )
    named = _declaration(
        "subject_mode_named",
        goal="解释“POLICY-7”",
        required_subjects=(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": "POLICY-7",
            },
        ),
    )

    assert ordinary.consumption_request.subject_mode == "none"
    assert broad.consumption_request.subject_mode == "broad"
    assert named.consumption_request.subject_mode == "named"

    missing = ordinary.to_dict()
    missing["consumption_request"].pop("subject_mode")
    with pytest.raises(
        AssistDomainError,
        match="assist_consumption_request_required_fields_missing:subject_mode",
    ):
        CheckpointDeclaration.from_dict(missing)

    invalid = ordinary.to_dict()
    invalid["consumption_request"]["subject_mode"] = "inferred"
    with pytest.raises(AssistDomainError, match="assist_subject_mode_invalid"):
        CheckpointDeclaration.from_dict(invalid)

    with pytest.raises(AssistDomainError, match="assist_named_subject_required"):
        _declaration("subject_mode_named_empty", subject_mode="named")
    with pytest.raises(
        AssistDomainError,
        match="assist_subject_mode_subjects_mismatch",
    ):
        _declaration(
            "subject_mode_broad_named_subject",
            goal="解释“POLICY-8”",
            subject_mode="broad",
            required_subjects=(
                {
                    "schema": "assist_required_subject.v1",
                    "authority_domain": "design_decision",
                    "subject_kind": "design_object",
                    "identity_value": "POLICY-8",
                },
            ),
        )
    with pytest.raises(
        AssistDomainError,
        match="assist_design_subject_mode_required",
    ):
        _declaration(
            "subject_mode_none_design",
            context_needs=("design_history",),
            subject_mode="none",
        )
    with pytest.raises(
        AssistDomainError,
        match="assist_broad_subject_design_domain_required",
    ):
        _declaration(
            "subject_mode_broad_without_design",
            subject_mode="broad",
        )


def _professional_lens_mode_command(operation: str = "activate") -> dict[str, Any]:
    return {
        "operation": operation,
        "mode_kind": "professional_lens",
        "subject_user_id": "gz0777",
        "allowed_uses": ["review"] if operation == "activate" else [],
        "activation_source": (
            "explicit_user_request" if operation == "activate" else ""
        ),
        "activation_evidence_ref": (
            "current_user_turn" if operation == "activate" else ""
        ),
    }


def test_professional_lens_activation_requires_closed_capability_command_pair() -> None:
    activate = _professional_lens_mode_command()

    with pytest.raises(
        AssistDomainError,
        match="assist_activate_lens_unique_activation_command_required",
    ):
        _declaration("lens_activation_without_capability", mode_commands=(activate,))

    with pytest.raises(
        AssistDomainError,
        match="assist_activate_lens_unique_activation_command_required",
    ):
        _declaration(
            "lens_capability_without_activation",
            capabilities=("activate_lens",),
        )

    with pytest.raises(
        AssistDomainError,
        match="assist_activate_lens_unique_activation_command_required",
    ):
        _declaration(
            "lens_capability_with_multiple_commands",
            capabilities=("activate_lens",),
            mode_commands=(activate, activate),
        )

    with pytest.raises(
        AssistDomainError,
        match="assist_activate_lens_unique_activation_command_required",
    ):
        _declaration(
            "lens_activation_with_ordinary_capability",
            capabilities=("activate_lens", "review_against"),
            mode_commands=(activate,),
        )

    missing_subject = {**activate, "subject_user_id": ""}
    with pytest.raises(
        AssistDomainError,
        match="professional_lens_subject_user_id_invalid",
    ):
        _declaration(
            "lens_activation_without_subject",
            capabilities=("activate_lens",),
            mode_commands=(missing_subject,),
        )


@pytest.mark.parametrize("operation", ("pause", "close"))
def test_professional_lens_transition_does_not_require_activation_capability(
    operation: str,
) -> None:
    declaration = _declaration(
        f"lens_{operation}_without_activation_capability",
        checkpoint_type="replan",
        capabilities=(),
        mode_commands=(_professional_lens_mode_command(operation),),
    )

    assert declaration.consumption_request.capabilities == ()
    assert declaration.consumption_request.mode_commands[0].operation == operation

    with pytest.raises(
        AssistDomainError,
        match="assist_professional_lens_transition_shape_invalid",
    ):
        _declaration(
            f"lens_{operation}_with_capability",
            checkpoint_type="replan",
            capabilities=("watch_delta",),
            mode_commands=(_professional_lens_mode_command(operation),),
        )

    with pytest.raises(
        AssistDomainError,
        match="assist_professional_lens_transition_ticket_required",
    ):
        _declaration(
            f"lens_{operation}_with_plan_checkpoint",
            checkpoint_type="plan",
            capabilities=(),
            mode_commands=(_professional_lens_mode_command(operation),),
        )


def test_consumption_output_target_accepts_a_concise_natural_language_goal() -> None:
    accepted = "交" * 256

    declaration = _declaration(
        "output_target_natural_language_boundary",
        output_target=accepted,
    )

    assert declaration.consumption_request.output_target == accepted
    with pytest.raises(AssistDomainError, match="assist_output_target_too_long"):
        _declaration(
            "output_target_over_boundary",
            output_target=accepted + "付",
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


_DESIGN_FRONTIER_SNAPSHOT = {
    "schema": DESIGN_SUBJECT_RESOLUTION_SNAPSHOT_SCHEMA,
    "catalog_version": "artifact:7|generated:11",
    "permission_version": "acl:3",
    "index_generation": "artifact:7|generated:g11",
}
_DESIGN_FRONTIER_SNAPSHOT["fence_digest"] = (
    design_subject_snapshot_fence_digest(
        catalog_version=_DESIGN_FRONTIER_SNAPSHOT["catalog_version"],
        permission_version=_DESIGN_FRONTIER_SNAPSHOT["permission_version"],
        index_generation=_DESIGN_FRONTIER_SNAPSHOT["index_generation"],
    )
)


def _generated_exact_selector(
    resource_id: str,
    revision: int = 1,
) -> dict[str, Any]:
    return {
        "selector_version": "exact_resource_selector.v1",
        "plane": "generated",
        "resource_id": resource_id,
        "canonical_resource_id": resource_id,
        "canonical_revision": revision,
        "content_digest": sha256_text(
            f"generated:{resource_id}:{revision}"
        ),
        "scope_ref": "project_contract",
        "grant_id": f"grant_{resource_id}",
    }


def _artifact_exact_selector(
    resource_id: str,
    revision: int = 1,
) -> dict[str, Any]:
    assert resource_id.startswith("cview_")
    return {
        "selector_version": "exact_resource_selector.v1",
        "plane": "artifact",
        "resource_id": resource_id,
        "canonical_resource_id": f"cart_{resource_id[6:]}",
        "canonical_view_id": resource_id,
        "canonical_record_revision": revision,
        "canonical_view_revision": revision,
        "content_digest": sha256_text(
            f"artifact:{resource_id}:{revision}"
        ),
        "scope_ref": "project_contract",
    }


def _frontier_candidate(
    *,
    resource_id: str,
    resource_kind: str,
    canonical_name: str,
    canonical_object_key: str,
    aliases: tuple[str, ...] = (),
    revision: int = 1,
) -> dict[str, Any]:
    selector = (
        _artifact_exact_selector(resource_id, revision)
        if resource_kind == "design_artifact"
        else _generated_exact_selector(resource_id, revision)
    )
    return build_design_subject_frontier_candidate(
        resource_id=resource_id,
        resource_kind=resource_kind,
        exact_selector=selector,
        governed_scope_ref="project_contract",
        canonical_object_key=canonical_object_key,
        canonical_name=canonical_name,
        governed_aliases=aliases,
        snapshot_fence_digest=str(
            _DESIGN_FRONTIER_SNAPSHOT["fence_digest"]
        ),
    )


def _subject_frontier(
    identity_value: str,
    *,
    status: str,
    candidates: tuple[dict[str, Any], ...] = (),
    reason: str = "",
) -> dict[str, Any]:
    canonical_object: dict[str, str] = {}
    if status == "unique":
        projection = candidates[0]["identity_projection"]
        canonical_object = {
            "governed_scope_ref": str(
                projection["governed_scope_ref"]
            ),
            "canonical_object_key": str(
                projection["canonical_object_key"]
            ),
            "canonical_name": str(projection["canonical_name"]),
        }
    frontier = {
        "schema": DESIGN_SUBJECT_FRONTIER_SCHEMA,
        "identity_value": identity_value,
        "normalized_identity": normalize_design_subject_identity(
            identity_value
        ),
        "status": status,
        "coverage_complete": status != "partial",
        "canonical_object": canonical_object,
        "candidates": list(candidates),
        "reasons": ([reason] if reason else []),
        "snapshot_fence_digest": _DESIGN_FRONTIER_SNAPSHOT[
            "fence_digest"
        ],
        "frontier_digest": "",
    }
    frontier["frontier_digest"] = design_subject_frontier_digest(
        frontier
    )
    return frontier


class FrontierRecorder:
    def __init__(self, frontiers: tuple[dict[str, Any], ...]) -> None:
        self.frontiers = frontiers
        self.requests: list[Any] = []

    def resolve(self, request: Any) -> DesignSubjectResolutionResponse:
        self.requests.append(request)
        return DesignSubjectResolutionResponse(
            status=(
                "partial"
                if any(item["status"] == "partial" for item in self.frontiers)
                else "ok"
            ),
            snapshot=dict(_DESIGN_FRONTIER_SNAPSHOT),
            frontiers=tuple(dict(item) for item in self.frontiers),
            reason=(
                "design_subject_resolution_partial"
                if any(item["status"] == "partial" for item in self.frontiers)
                else ""
            ),
            retryable=any(
                item["status"] == "partial" for item in self.frontiers
            ),
        )


def _named_adapter_input(
    declaration: CheckpointDeclaration,
    *,
    aggregate: AssistTaskAggregate | None = None,
    frontiers: tuple[dict[str, Any], ...],
    verification_pending_target_keys: frozenset[str] = frozenset(),
) -> AdapterInput:
    return AdapterInput(
        declaration=declaration,
        aggregate=aggregate or _aggregate(),
        candidates=(),
        design_subject_frontiers=frontiers,
        design_subject_snapshot=dict(_DESIGN_FRONTIER_SNAPSHOT),
        design_subject_resolution_status=(
            "partial"
            if any(item["status"] == "partial" for item in frontiers)
            else "ok"
        ),
        verification_pending_target_keys=verification_pending_target_keys,
    )


def _unavailable_frontier_port() -> Any:
    return CallableDesignSubjectResolutionPort(
        lambda *, subjects, **_kwargs: design_subject_unavailable_response(
            subjects,
            reason="unexpected_design_subject_resolution",
            retryable=False,
        )
    )


class ExactRecorder:
    def __init__(
        self,
        callback: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
        *,
        identity_projection: bool = True,
    ) -> None:
        self.callback = callback or (
            lambda _call: {"status": "ok", "summary": "Use the project rule."}
        )
        self.calls: list[dict[str, Any]] = []
        self.identity_projection = identity_projection

    def read(self, **kwargs: Any) -> dict[str, Any]:
        selected = dict(kwargs)
        selected["exact_selector"] = dict(kwargs["exact_selector"])
        self.calls.append(selected)
        result = dict(self.callback(selected))
        if (
            self.identity_projection
            and str(result.get("status", ""))
            in {"ok", "readable_now", "summary_only"}
            and "design_identity_projection" not in result
        ):
            canonical_name = str(
                result.pop("_test_canonical_name", kwargs["resource_id"])
            )
            object_key = str(
                result.pop("_test_design_object_key", kwargs["resource_id"])
            )
            aliases = list(result.pop("_test_governed_aliases", []))
            identity_material = {
                "canonical_object_key": object_key,
                "canonical_name": canonical_name,
                "governed_aliases": sorted(set(aliases)),
                "governed_scope_ref": "project_contract",
            }
            result["design_identity_projection"] = {
                "schema": "design_identity_projection.v1",
                "authority_basis": "exact_selected_governed_manifest",
                "resource_id": kwargs["resource_id"],
                "resource_kind": (
                    "design_evolution"
                    if kwargs["operation"] == "search"
                    else "design_artifact"
                ),
                **identity_material,
                "identity_digest": sha256_text(
                    json.dumps(
                        identity_material,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                ),
                "exact_selector_digest": sha256_text(
                    json.dumps(
                        dict(kwargs["exact_selector"]),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                ),
            }
        return result


class UnusedHandbook:
    def consume(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError(f"unexpected handbook consume: {kwargs}")


class UnusedProgress:
    def query_delta(self, request: Any) -> Any:
        raise AssertionError(f"unexpected progress query: {request}")

    def read_exact(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError(f"unexpected progress exact read: {kwargs}")


def _ports(
    recall: RecallRecorder,
    exact: ExactRecorder,
    *,
    design_subjects: Any | None = None,
) -> UsagePorts:
    return UsagePorts(
        recall=recall,
        design_subjects=design_subjects or _unavailable_frontier_port(),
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


def _bound_design_subject(
    resource_id: str,
    selector: Mapping[str, Any],
    *,
    canonical_name: str | None = None,
    canonical_object_key: str | None = None,
) -> EvidenceSubjectCoverage:
    name = canonical_name or resource_id
    object_key = canonical_object_key or resource_id
    identity_material = {
        "canonical_object_key": object_key,
        "canonical_name": name,
        "governed_aliases": [],
        "governed_scope_ref": "project_contract",
    }
    identity_digest = sha256_text(
        json.dumps(
            identity_material,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    subject_ref = stable_id(
        "design_subject",
        f"design_decision:design_object:{' '.join(name.split()).casefold()}",
    )
    exact_selector_digest = sha256_text(
        json.dumps(
            dict(selector),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    snapshot_fence, frontier_fence = non_named_design_identity_fence_digests(
        subject_ref=subject_ref,
        resource_id=resource_id,
        canonical_object_key=object_key,
        canonical_name=name,
        exact_selector_digest=exact_selector_digest,
        identity_digest=identity_digest,
    )
    return EvidenceSubjectCoverage(
        authority_domain="design_decision",
        subject_kind="design_object",
        subject_ref=subject_ref,
        identity_value=name,
        canonical_object_key=object_key,
        canonical_name=name,
        matched_identity=object_key,
        match_basis="bound_canonical_object",
        resource_id=resource_id,
        exact_selector_digest=exact_selector_digest,
        identity_digest=identity_digest,
        identity_snapshot_fence_digest=snapshot_fence,
        identity_frontier_digest=frontier_fence,
    )


def _design_binding(revision: int = 1) -> EvidenceBinding:
    selector = _design_candidate(revision)["exact_selector"]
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
        exact_selector=selector,
        fragment_locator="design:exact_summary",
        usage_role="must_follow",
        content_fence=sha256_text(f"design:{revision}"),
        permission_fence="permission:design",
        lifecycle_fence="lifecycle:design",
        invalidation_keys=DESIGN_DECISION_PROFILE.invalidation,
        subject_coverage=(
            _bound_design_subject("design_retry", selector),
        ),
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
            context_needs=("project_rules",),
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
                    "title": _TEST_LENS_FOCUS,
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
                capabilities=("activate_lens",),
                mode_commands=(
                    {
                        "operation": "activate",
                        "mode_kind": "professional_lens",
                        "subject_user_id": "gz0777",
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


def test_design_module_terms_are_recall_signals_not_hard_fences() -> None:
    candidate = {
        **_design_candidate(1),
        "module_terms": ["WorkspaceSourceCollector"],
    }
    exact = ExactRecorder(
        lambda _call: {
            **_design_exact_response(),
            "document_role": "current_spec",
            "lifecycle_state": "current",
        }
    )

    result = DesignDecisionAdapter(exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_module_terms_soft",
                modules=("资产治理",),
                context_needs=("design_rationale",),
                capabilities=("explain",),
            ),
            aggregate=_aggregate(),
            candidates=(candidate,),
        )
    )

    assert [call["resource_id"] for call in exact.calls] == ["design_retry"]
    assert result.envelopes
    assert not any(
        item["reason"] == "module_not_applicable"
        for item in result.skipped
    )


def test_design_explicit_module_fence_still_fails_closed() -> None:
    candidate = {
        **_design_candidate(1),
        "applicable_modules": ["billing"],
    }
    exact = ExactRecorder()

    result = DesignDecisionAdapter(exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_explicit_module_fence",
                modules=("资产治理",),
                context_needs=("design_rationale",),
                capabilities=("explain",),
            ),
            aggregate=_aggregate(),
            candidates=(candidate,),
        )
    )

    assert exact.calls == []
    assert result.envelopes == ()
    assert any(
        item["reason"] == "module_not_applicable"
        for item in result.skipped
    )


@pytest.mark.parametrize("capability", ("explain", "compare"))
def test_design_explicit_identity_group_receives_complementary_read_budget(
    capability: str,
) -> None:
    generic = {
        "resource_id": "generic_evolution",
        "resource_kind": "design_evolution",
        "route_scope": "design_thinking",
        "title": "Shared Context Product",
        "design_object_key": "shared-context-product",
        "exact_selector": {"resource_id": "generic_evolution", "revision": 1},
        "related_design_resources": [
            {
                "resource_id": "generic_current",
                "resource_kind": "design_artifact",
                "route_scope": "design_thinking",
                "title": "Shared Context Product",
                "design_object_key": "shared-context-product",
                "exact_selector": {"resource_id": "generic_current", "revision": 1},
            }
        ],
    }
    target = {
        "resource_id": "route1_current",
        "resource_kind": "design_artifact",
        "route_scope": "design_thinking",
        "title": "项目上下文资产治理 Route",
        "canonical_name": "项目上下文资产治理",
        "design_object_key": "project-context-assets-route",
        "module_terms": ["WorkspaceSourceCollector"],
        "exact_selector": {"resource_id": "route1_current", "revision": 1},
        "related_design_resources": [
            {
                "resource_id": "route1_evolution",
                "resource_kind": "design_evolution",
                "route_scope": "design_thinking",
                "title": "项目上下文资产治理 Route",
                "design_object_key": "project-context-assets-route",
                "exact_selector": {"resource_id": "route1_evolution", "revision": 7},
            }
        ],
    }
    exact = ExactRecorder(
        lambda call: {
            "status": "ok",
            "content": f"Evidence for {call['resource_id']}",
            "_test_canonical_name": "项目上下文资产治理",
            "_test_design_object_key": "project-context-assets-route",
            **(
                {
                    "document_role": "current_spec",
                    "lifecycle_state": "current",
                }
                if call["resource_id"] == "route1_current"
                else {}
            ),
        }
    )

    result = DesignDecisionAdapter(exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_identity_budget",
                goal="解释项目上下文资产治理为什么放弃旧发现方式",
                features=("项目上下文资产治理",),
                context_needs=("design_history",),
                capabilities=(capability,),
            ),
            aggregate=_aggregate(),
            candidates=(generic, target),
        )
    )

    assert [call["resource_id"] for call in exact.calls] == [
        "route1_evolution",
        "route1_current",
    ]
    assert any(
        envelope.action_delta.startswith("围绕「项目上下文资产治理」")
        for envelope in result.envelopes
    )
    assert all(
        envelope.capability == capability for envelope in result.envelopes
    )
    assert any(
        item["reason"] == "exact_read_budget_exceeded"
        and item["resource_id"] == "generic_evolution"
        for item in result.skipped
    )


def test_design_identity_normalization_only_strips_formal_route_suffix() -> None:
    formal = DesignDecisionAdapter._identity_values(
        {
            "title": "项目上下文资产治理 Route",
            "design_object_key": "project-context-assets-route",
        }
    )
    assert "项目上下文资产治理 route" in formal
    assert "项目上下文资产治理" in formal

    domain_name = DesignDecisionAdapter._identity_values(
        {
            "title": "策略路由",
            "design_object_key": "strategy-routing",
        }
    )
    assert "策略路由" in domain_name
    assert "策略" not in domain_name
    assert DesignDecisionAdapter._identity_forms("Reroute") == ("reroute",)


def test_design_named_history_fact_rejects_semantic_neighbor_without_exact_subject() -> None:
    subject = "ZETA-UNVERIFIED-POLICY-9031"
    declaration = _declaration(
        "design_named_history_false_positive",
        goal=f"这个项目以前为什么禁止“{subject}”？",
        features=(subject,),
        context_needs=("design_history",),
        capabilities=("explain",),
        required_subjects=(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": subject,
            },
        ),
    )
    exact = ExactRecorder(
        lambda _call: {
            "status": "ok",
            "content": "未验证 Host 只能使用显式传输，旧同轮注入链路已删除。",
        }
    )

    result = DesignDecisionAdapter(exact).consume(
        _named_adapter_input(
            declaration,
            frontiers=(
                _subject_frontier(subject, status="not_obtained"),
            ),
        )
    )

    # The closed frontier proves a miss without reading a semantically similar
    # resource as a possible identity proof.
    assert exact.calls == []
    assert result.query_status == "partial"
    assert result.bindings == ()
    assert result.envelopes == ()
    assert any(
        item["reason"] == "design_subject_not_obtained"
        for item in result.skipped
    )


@pytest.mark.parametrize("source", ("canonical_name", "governed_alias"))
def test_design_named_history_fact_accepts_source_bound_exact_subject(
    source: str,
) -> None:
    subject = "ZETA-VERIFIED-POLICY-9031"
    canonical_name = (
        subject if source == "canonical_name" else "Host policies"
    )
    aliases = (subject,) if source == "governed_alias" else ()
    candidate = _frontier_candidate(
        resource_id="policy_history",
        resource_kind="design_evolution",
        canonical_name=canonical_name,
        canonical_object_key="policy_history",
        aliases=aliases,
        revision=2,
    )
    exact = ExactRecorder(
        lambda _call: {
            "status": "ok",
            "content": "这项策略因缺少现场验证而被废弃。",
            "_test_canonical_name": (
                canonical_name
            ),
            "_test_governed_aliases": (
                list(aliases)
            ),
        }
    )

    result = DesignDecisionAdapter(exact).consume(
        _named_adapter_input(
            _declaration(
                f"design_named_history_{source}",
                goal=f"解释“{subject}”的历史原因",
                features=(subject,),
                context_needs=("design_history",),
                capabilities=("explain",),
                required_subjects=(
                    {
                        "schema": "assist_required_subject.v1",
                        "authority_domain": "design_decision",
                        "subject_kind": "design_object",
                        "identity_value": subject,
                    },
                ),
            ),
            frontiers=(
                _subject_frontier(
                    subject,
                    status="unique",
                    candidates=(candidate,),
                ),
            ),
        )
    )

    assert len(result.bindings) == 1
    assert len(result.envelopes) == 1


def test_design_named_subject_does_not_match_identifier_substring() -> None:
    subject = "ZETA-POLICY-9"
    exact = ExactRecorder(
            lambda _call: {
                "status": "ok",
                "content": "ZETA-POLICY-9031 was retired.",
            }
        )
    result = DesignDecisionAdapter(exact).consume(
        _named_adapter_input(
            _declaration(
                "design_named_subject_identifier_boundary",
                goal=f"解释“{subject}”的历史原因",
                features=(subject,),
                context_needs=("design_history",),
                capabilities=("explain",),
                required_subjects=(
                    {
                        "schema": "assist_required_subject.v1",
                        "authority_domain": "design_decision",
                        "subject_kind": "design_object",
                        "identity_value": subject,
                    },
                ),
            ),
            frontiers=(
                _subject_frontier(subject, status="not_obtained"),
            ),
        )
    )

    assert exact.calls == []
    assert result.envelopes == ()
    assert any(
        item["reason"] == "design_subject_not_obtained"
        for item in result.skipped
    )


def test_design_named_subject_coverage_is_per_object_and_cannot_close_partial_answer() -> None:
    alpha = _frontier_candidate(
        resource_id="alpha_history",
        resource_kind="design_evolution",
        canonical_name="ALPHA-POLICY",
        canonical_object_key="alpha-policy",
    )
    declaration = _declaration(
        "design_named_subject_partial_coverage",
        goal="比较“ALPHA-POLICY”和“BETA-POLICY”的历史原因",
        features=("ALPHA-POLICY", "BETA-POLICY"),
        context_needs=("design_history",),
        capabilities=("compare",),
        required_subjects=tuple(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": subject,
            }
            for subject in ("ALPHA-POLICY", "BETA-POLICY")
        ),
    )
    recall = RecallRecorder()
    frontier = FrontierRecorder(
        (
            _subject_frontier(
                "ALPHA-POLICY",
                status="unique",
                candidates=(alpha,),
            ),
            _subject_frontier(
                "BETA-POLICY",
                status="not_obtained",
            ),
        )
    )
    kernel = ConsumptionKernel(
        _ports(
            recall,
            ExactRecorder(
                lambda _call: {
                    "status": "ok",
                    "content": "Alpha was retired after its boundary changed.",
                    "_test_canonical_name": "ALPHA-POLICY",
                    "_test_design_object_key": "alpha-policy",
                }
            ),
            design_subjects=frontier,
        )
    )

    decision = kernel.evaluate(declaration, _aggregate())

    assert recall.requests == []
    assert len(frontier.requests) == 1
    assert len(decision.envelopes) == 1
    assert decision.envelopes[0].applies_to == (
        "design_object:ALPHA-POLICY",
    )
    design_query = next(
        item
        for item in decision.query_statuses
        if item["route_scope"] == DESIGN_DECISION_PROFILE.route_scope
        and item["channel"] != "design_subject_resolution"
    )
    assert design_query["status"] == "partial"
    assert design_query["dependency_coverage"] == "unresolved"
    notification, _attention = NotificationPolicy().decide(
        decision,
        _aggregate().attention_policy,
        observed_at=NOW,
    )
    guidance = InteractionGuidanceComposer.compose(
        declaration,
        decision,
        notification,
    )
    assert guidance.delivery_intent == "answer"
    assert guidance.confidence == "medium"
    assert "只有部分命名对象已有闭合依据" in guidance.agent_instruction
    assert "权威查询未闭合" in guidance.agent_instruction


def test_design_named_subject_partial_answer_keeps_closed_subject_when_unrelated_candidates_exceed_budget() -> None:
    subjects = ("ALPHA-POLICY", "BETA-POLICY")
    candidates = (
        _frontier_candidate(
            resource_id="alpha_history",
            resource_kind="design_evolution",
            canonical_name=subjects[0],
            canonical_object_key="alpha-policy",
            revision=3,
        ),
        _frontier_candidate(
            resource_id="cview_alpha_current",
            resource_kind="design_artifact",
            canonical_name=subjects[0],
            canonical_object_key="alpha-policy",
            revision=7,
        ),
    )
    declaration = _declaration(
        "design_named_subject_partial_budget",
        goal="比较“ALPHA-POLICY”和“BETA-POLICY”的历史原因",
        features=subjects,
        context_needs=("design_history",),
        capabilities=("compare",),
        required_subjects=tuple(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": subject,
            }
            for subject in subjects
        ),
    )
    exact = ExactRecorder(
        lambda call: {
            "status": "ok",
            "content": f"Exact governed fact for {call['resource_id']}.",
            "_test_canonical_name": "ALPHA-POLICY",
            "_test_design_object_key": "alpha-policy",
        }
    )

    result = DesignDecisionAdapter(exact).consume(
        _named_adapter_input(
            declaration,
            frontiers=(
                _subject_frontier(
                    subjects[0],
                    status="unique",
                    candidates=candidates,
                ),
                _subject_frontier(
                    subjects[1],
                    status="not_obtained",
                ),
            ),
        )
    )

    alpha_ref = declaration.consumption_request.required_subjects[0].subject_ref
    beta_ref = declaration.consumption_request.required_subjects[1].subject_ref
    assert len(exact.calls) == DESIGN_DECISION_PROFILE.max_exact_reads
    assert len(result.bindings) == 2
    assert len(result.envelopes) == 2
    assert all(item.confidence == "medium" for item in result.envelopes)
    assert all(item.applies_to == (f"design_object:{subjects[0]}",) for item in result.envelopes)
    assert {
        coverage.subject_ref
        for binding in result.bindings
        for coverage in binding.subject_coverage
    } == {alpha_ref}
    assert beta_ref not in {
        coverage.subject_ref
        for binding in result.bindings
        for coverage in binding.subject_coverage
    }
    assert result.query_status == "partial"
    assert any(
        item["reason"] == "required_subject_coverage_incomplete"
        and item["missing_subject_count"] == 1
        for item in result.skipped
    )


@pytest.mark.parametrize(
    ("checkpoint_type", "capability"),
    (
        ("plan", "apply"),
        ("plan", "review_against"),
        ("plan", "watch_delta"),
        ("verify", "verify_against"),
    ),
)
def test_design_named_subject_partial_coverage_suppresses_all_action_envelopes(
    checkpoint_type: str,
    capability: str,
) -> None:
    subjects = ("ALPHA-ACTION-POLICY", "MISSING-ACTION-POLICY")
    declaration = _declaration(
        f"design_named_subject_partial_action_{capability}",
        checkpoint_type=checkpoint_type,
        task_phase=("verify" if checkpoint_type == "verify" else "implement"),
        goal=f"同时按“{subjects[0]}”和“{subjects[1]}”完成当前动作",
        features=subjects,
        context_needs=("current_design",),
        capabilities=(capability,),
        required_subjects=tuple(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": subject,
            }
            for subject in subjects
        ),
    )
    candidate = _frontier_candidate(
        resource_id="cview_alpha_action_policy",
        resource_kind="design_artifact",
        canonical_name=subjects[0],
        canonical_object_key="alpha-action-policy",
        revision=4,
    )

    exact = ExactRecorder(
            lambda _call: {
                "status": "ok",
                "content": "The current action must preserve idempotency.",
                "lifecycle_state": "current",
                "document_role": "current_spec",
                "_test_canonical_name": subjects[0],
                "_test_design_object_key": "alpha-action-policy",
            }
        )
    result = DesignDecisionAdapter(exact).consume(
        _named_adapter_input(
            declaration,
            frontiers=(
                _subject_frontier(
                    subjects[0],
                    status="unique",
                    candidates=(candidate,),
                ),
                _subject_frontier(
                    subjects[1],
                    status="not_obtained",
                ),
            ),
        )
    )

    assert exact.calls == []
    assert result.bindings == ()
    assert result.envelopes == ()
    assert result.verification_advancements == ()
    assert result.query_status == "partial"
    assert any(
        item["reason"] == "required_subject_coverage_incomplete"
        for item in result.skipped
    )


def test_design_required_subject_is_a_closed_route_signal_without_keywords() -> None:
    declaration = _declaration(
        "design_named_subject_only_signal",
        goal="处理“OPAQUE-77”",
        context_needs=(),
        capabilities=("apply",),
        required_subjects=(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": "OPAQUE-77",
            },
        ),
    )

    match = DesignDecisionAdapter(ExactRecorder()).match(
        declaration,
        _aggregate(),
    )

    assert match.matched is True
    assert "required_design_subject" in match.reasons


@pytest.mark.parametrize(
    ("checkpoint_type", "capability"),
    (
        ("plan", "apply"),
        ("plan", "review_against"),
        ("verify", "verify_against"),
    ),
)
def test_design_partial_applicability_suppresses_action_envelope(
    checkpoint_type: str,
    capability: str,
) -> None:
    subject = "SCOPED-POLICY"
    candidate = _frontier_candidate(
        resource_id="cview_scoped_policy",
        resource_kind="design_artifact",
        canonical_name=subject,
        canonical_object_key="scoped-policy",
    )
    declaration = _declaration(
        f"design_partial_scope_{checkpoint_type}_{capability}",
        checkpoint_type=checkpoint_type,
        task_phase=("verify" if checkpoint_type == "verify" else "plan"),
        goal=f"按“{subject}”处理 FeatureA 与 FeatureB",
        features=("FeatureA", "FeatureB"),
        context_needs=("current_design",),
        capabilities=(capability,),
        required_subjects=(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": subject,
            },
        ),
    )
    result = DesignDecisionAdapter(
        ExactRecorder(
            lambda _call: {
                "status": "ok",
                "content": "This source governs FeatureA only.",
                "applicable_features": ["FeatureA"],
                "_test_canonical_name": subject,
                "_test_design_object_key": "scoped-policy",
            }
        )
    ).consume(
        _named_adapter_input(
            declaration,
            frontiers=(
                _subject_frontier(
                    subject,
                    status="unique",
                    candidates=(candidate,),
                ),
            ),
        )
    )

    assert result.bindings == ()
    assert result.envelopes == ()
    assert result.query_status == "partial"
    assert any(
        item["reason"] == "partial_applicability_scope"
        for item in result.skipped
    )


def test_design_required_subject_reuses_scope_identical_binding_without_exact_read() -> None:
    subject = "RETRY-POLICY"
    candidate = _frontier_candidate(
        resource_id="cview_retry_policy",
        resource_kind="design_artifact",
        canonical_name=subject,
        canonical_object_key="retry-policy",
        revision=3,
    )
    frontier = _subject_frontier(
        subject,
        status="unique",
        candidates=(candidate,),
    )
    declaration = _declaration(
        "design_subject_reuse",
        goal=f"按“{subject}”继续实现",
        context_needs=("current_design",),
        capabilities=("apply",),
        required_subjects=(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": subject,
            },
        ),
    )
    recall = RecallRecorder()
    design_subjects = FrontierRecorder((frontier,))
    exact = ExactRecorder(
        lambda _call: {
            "status": "ok",
            "content": "Retries require an idempotency key.",
            "_test_canonical_name": subject,
            "_test_design_object_key": "retry-policy",
        }
    )
    kernel = ConsumptionKernel(
        _ports(
            recall,
            exact,
            design_subjects=design_subjects,
        )
    )
    base = _aggregate()
    first = kernel.evaluate(declaration, base)
    assert recall.requests == []
    assert len(design_subjects.requests) == 1
    assert len(exact.calls) == 1
    active = base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
    )

    second = DesignDecisionAdapter(exact).consume(
        _named_adapter_input(
            declaration,
            aggregate=active,
            frontiers=(frontier,),
        )
    )

    assert len(exact.calls) == 1
    assert second.envelopes == ()
    assert any(
        item.state == "valid"
        and item.subject_coverage[0].identity_value == subject
        for item in second.bindings
    )
    assert any(
        item["reason"] == "exact_selector_already_covered"
        for item in second.skipped
    ), second.skipped


def test_design_named_subject_compacted_memory_requires_fresh_exact_projection() -> None:
    subject = "COMPACTED-POLICY"
    candidate = _frontier_candidate(
        resource_id="cview_compacted_policy",
        resource_kind="design_artifact",
        canonical_name=subject,
        canonical_object_key="compacted-policy",
        revision=2,
    )
    frontier = _subject_frontier(
        subject,
        status="unique",
        candidates=(candidate,),
    )
    declaration = _declaration(
        "design_compacted_initial",
        goal=f"按“{subject}”继续",
        context_needs=("current_design",),
        capabilities=("apply",),
        required_subjects=(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": subject,
            },
        ),
    )
    exact = ExactRecorder(
        lambda _call: {
            "status": "ok",
            "content": "Fresh exact governed evidence.",
            "_test_canonical_name": subject,
            "_test_design_object_key": "compacted-policy",
        }
    )
    first = DesignDecisionAdapter(exact).consume(
        _named_adapter_input(
            declaration,
            frontiers=(frontier,),
        )
    )
    base = _aggregate()
    active = base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=base.context_lease.replace_bindings(first.bindings),
    )
    compacted = _declaration(
        "design_compacted_reentry",
        goal=f"按“{subject}”继续",
        context_needs=("current_design",),
        capabilities=("apply",),
        required_subjects=(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": subject,
            },
        ),
        memory_status="compacted",
    )

    second = DesignDecisionAdapter(exact).consume(
        _named_adapter_input(
            compacted,
            aggregate=active,
            frontiers=(frontier,),
        )
    )

    assert len(exact.calls) == 2
    assert len(second.envelopes) == 1
    assert second.query_status == "consumed"


def test_evidence_subject_coverage_from_dict_rejects_forged_identity_proof() -> None:
    selector = {"resource_id": "coverage_policy", "revision": 1}
    coverage = _bound_design_subject(
        "coverage_policy",
        selector,
        canonical_name="Coverage Policy",
        canonical_object_key="coverage-policy",
    )

    forged_ref = coverage.to_dict()
    forged_ref["subject_ref"] = stable_id("design_subject", "forged")
    with pytest.raises(
        AssistDomainError,
        match="evidence_subject_coverage_ref_mismatch",
    ):
        EvidenceSubjectCoverage.from_dict(forged_ref)

    forged_basis = coverage.to_dict()
    forged_basis["match_basis"] = "canonical_name"
    with pytest.raises(
        AssistDomainError,
        match="evidence_subject_coverage_match_mismatch",
    ):
        EvidenceSubjectCoverage.from_dict(forged_basis)


def test_design_required_subject_ambiguity_dirties_prior_lease_and_emits_no_evidence() -> None:
    alias = "SHARED-POLICY"

    declaration = _declaration(
        "design_subject_alias_ambiguity",
        goal=f"按“{alias}”继续实现",
        context_needs=("current_design",),
        capabilities=("apply",),
        required_subjects=(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": alias,
            },
        ),
    )
    object_a = _frontier_candidate(
        resource_id="cview_policy_a",
        resource_kind="design_artifact",
        canonical_name="Canonical policy A",
        canonical_object_key="policy-a",
        aliases=(alias,),
    )
    object_b = _frontier_candidate(
        resource_id="cview_policy_b",
        resource_kind="design_artifact",
        canonical_name="Canonical policy B",
        canonical_object_key="policy-b",
        aliases=(alias,),
    )
    unique_frontier = _subject_frontier(
        alias,
        status="unique",
        candidates=(object_a,),
    )
    design_subjects = FrontierRecorder((unique_frontier,))
    recall = RecallRecorder()
    exact = ExactRecorder(
        lambda call: {
            "status": "ok",
            "content": f"Exact evidence for {call['resource_id']}.",
            "_test_canonical_name": (
                "Canonical policy A"
                if call["resource_id"] == "cview_policy_a"
                else "Canonical policy B"
            ),
            "_test_design_object_key": (
                "policy-a"
                if call["resource_id"] == "cview_policy_a"
                else "policy-b"
            ),
            "_test_governed_aliases": [alias],
        }
    )
    kernel = ConsumptionKernel(
        _ports(
            recall,
            exact,
            design_subjects=design_subjects,
        )
    )
    base = _aggregate()
    first = kernel.evaluate(declaration, base)
    assert recall.requests == []
    assert len(exact.calls) == 1
    prior_binding = next(
        item for item in first.lease.bindings if item.state == "valid"
    )
    active = base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
    )
    design_subjects.frontiers = (
        _subject_frontier(
            alias,
            status="ambiguous",
            candidates=(object_a, object_b),
        ),
    )

    second = kernel.evaluate(declaration, active)

    assert len(exact.calls) == 1
    assert second.envelopes == ()
    assert second.new_bindings == (prior_binding.transition("dirty"),)
    assert second.lease.binding(prior_binding.binding_id).state == "dirty"
    assert not any(
        item.state == "valid"
        and any(
            coverage.subject_ref
            == declaration.consumption_request.required_subjects[0].subject_ref
            for coverage in item.subject_coverage
        )
        for item in second.lease.bindings
    )
    assert any(
        item["reason"] == "design_subject_identity_ambiguous"
        for item in second.skipped
    )
    assert any(
        item["reason"] == "required_subject_coverage_incomplete"
        for item in second.skipped
    )


def test_design_required_subject_stays_partial_when_frontier_scan_is_incomplete() -> None:
    subject = "BOUNDED-POLICY"

    declaration = _declaration(
        "design_subject_frontier_partial",
        goal=f"按“{subject}”继续实现",
        context_needs=("current_design",),
        capabilities=("apply",),
        required_subjects=(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": subject,
            },
        ),
    )
    exact = ExactRecorder()

    result = DesignDecisionAdapter(exact).consume(
        _named_adapter_input(
            declaration,
            frontiers=(
                _subject_frontier(
                    subject,
                    status="partial",
                    reason="artifact_catalog_scan_incomplete",
                ),
            ),
        )
    )

    assert exact.calls == []
    assert result.bindings == ()
    assert result.envelopes == ()
    assert result.query_status == "partial"
    assert any(
        item["reason"] == "design_subject_frontier_partial"
        for item in result.skipped
    )


def test_design_weak_matches_preserve_object_diversity() -> None:
    def group(label: str) -> dict[str, Any]:
        return {
            "resource_id": f"{label}_evolution",
            "resource_kind": "design_evolution",
            "route_scope": "design_thinking",
            "title": label,
            "design_object_key": label.casefold(),
            "exact_selector": {"resource_id": f"{label}_evolution"},
            "related_design_resources": [
                {
                    "resource_id": f"{label}_current",
                    "resource_kind": "design_artifact",
                    "route_scope": "design_thinking",
                    "title": label,
                    "design_object_key": label.casefold(),
                    "exact_selector": {"resource_id": f"{label}_current"},
                }
            ],
        }

    declaration = _declaration(
        "design_weak_diversity",
        goal="比较 Alpha Architecture 与 Beta Architecture 的取舍",
        context_needs=("design_history",),
        capabilities=("compare",),
    )
    ordered = DesignDecisionAdapter(ExactRecorder())._design_candidates(
        (group("Alpha Architecture"), group("Beta Architecture")),
        declaration,
    )

    assert [item["resource_id"] for item in ordered[:2]] == [
        "Alpha Architecture_evolution",
        "Beta Architecture_evolution",
    ]


def test_design_current_action_prioritizes_current_projection() -> None:
    primary = {
        "resource_id": "target_evolution",
        "resource_kind": "design_evolution",
        "route_scope": "design_thinking",
        "title": "Target Design",
        "design_object_key": "target-design",
        "exact_selector": {"resource_id": "target_evolution"},
        "related_design_resources": [
            {
                "resource_id": "target_current",
                "resource_kind": "design_artifact",
                "route_scope": "design_thinking",
                "title": "Target Design",
                "design_object_key": "target-design",
                "exact_selector": {"resource_id": "target_current"},
            }
        ],
    }
    declaration = _declaration(
        "design_current_action",
        features=("Target Design",),
        context_needs=("current_design",),
        capabilities=("review_against",),
    )

    ordered = DesignDecisionAdapter(ExactRecorder())._design_candidates(
        (primary,),
        declaration,
    )

    assert [item["resource_id"] for item in ordered[:2]] == [
        "target_current",
        "target_evolution",
    ]


def test_design_new_explicit_target_precedes_unrelated_revalidation() -> None:
    old = tuple(
        {
            "resource_id": f"old_{index}",
            "resource_kind": "design_evolution",
            "route_scope": "design_thinking",
            "title": f"Old Design {index}",
            "design_object_key": f"old-design-{index}",
            "exact_selector": {"resource_id": f"old_{index}"},
            "_assist_revalidation": True,
        }
        for index in range(2)
    )
    target = {
        "resource_id": "new_current",
        "resource_kind": "design_artifact",
        "route_scope": "design_thinking",
        "title": "New Design",
        "design_object_key": "new-design",
        "exact_selector": {"resource_id": "new_current"},
        "related_design_resources": [
            {
                "resource_id": "new_evolution",
                "resource_kind": "design_evolution",
                "route_scope": "design_thinking",
                "title": "New Design",
                "design_object_key": "new-design",
                "exact_selector": {"resource_id": "new_evolution"},
            }
        ],
    }
    declaration = _declaration(
        "design_replan_new_target",
        checkpoint_type="replan",
        features=("New Design",),
        context_needs=("design_history",),
        capabilities=("explain",),
    )

    ordered = DesignDecisionAdapter(ExactRecorder())._design_candidates(
        (*old, target),
        declaration,
    )

    assert [item["resource_id"] for item in ordered[:2]] == [
        "new_evolution",
        "new_current",
    ]


def test_design_evolution_explain_uses_one_bounded_exact_search() -> None:
    candidate = {
        "resource_id": "route1_evolution",
        "resource_kind": "design_evolution",
        "route_scope": "design_thinking",
        "title": "项目上下文资产治理 Route",
        "object_aliases": ["项目上下文资产治理"],
        "design_object_key": "project-context-assets-route",
        "exact_selector": {"resource_id": "route1_evolution", "revision": 7},
    }
    exact = ExactRecorder(
        lambda _call: {
            "status": "ok",
            "content": "路径和格式只能发现候选，不能决定治理身份。",
        }
    )

    result = DesignDecisionAdapter(exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_evolution_exact_search",
                goal="解释项目上下文资产治理为何放弃按路径和格式发现",
                features=("项目上下文资产治理",),
                context_needs=("design_history",),
                capabilities=("explain",),
            ),
            aggregate=_aggregate(),
            candidates=(candidate,),
        )
    )

    assert len(exact.calls) == 1
    assert exact.calls[0]["operation"] == "search"
    assert "项目上下文资产治理" in exact.calls[0]["query"]
    assert result.envelopes[0].capability == "explain"
    assert result.bindings[0].fragment_locator == "design:exact_search"


def test_related_design_anti_applicability_cannot_bypass_compaction() -> None:
    primary = {
        **_design_candidate(1),
        "design_object_key": "retry-design",
        "related_design_resources": [
            {
                "resource_id": "design_retry_history",
                "resource_kind": "design_evolution",
                "route_scope": "design_thinking",
                "title": "Retry design history",
                "design_object_key": "retry-design",
                "central_anti_applicability": ["legacy migration"],
                "exact_selector": {
                    "resource_id": "design_retry_history",
                    "canonical_revision": 1,
                },
            }
        ],
    }
    exact = ExactRecorder(
        lambda _call: {
            **_design_exact_response(),
            "document_role": "current_spec",
            "lifecycle_state": "current",
        }
    )

    result = DesignDecisionAdapter(exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_related_anti_fence",
                goal="Implement a legacy migration safely",
                context_needs=("design_rationale",),
            ),
            aggregate=_aggregate(),
            candidates=(primary,),
        )
    )

    assert [call["resource_id"] for call in exact.calls] == ["design_retry"]
    assert any(
        item["reason"] == "anti_applicability_matched"
        and item["resource_id"] == "design_retry_history"
        for item in result.skipped
    )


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
    assert len(result.policy_signals) == 1
    assert result.policy_signals[0].notice_kind == "design_delta"
    claims = tuple(item.claim for item in result.envelopes[0].payload.claims)
    assert "Use an idempotency key" not in claims
    assert "Set retry cap to 3" in claims
    assert any("Set retry cap to 2" in item for item in claims)


def test_design_delta_added_claim_revalidates_only_while_fresh_and_current() -> None:
    def exact_response(call: dict[str, Any]) -> dict[str, Any]:
        revision = call["exact_selector"]["canonical_revision"]
        return {
            "status": "ok",
            "summary": (
                "Use an idempotency key. Set retry cap to 2."
                if revision == 1
                else "Use an idempotency key. Set retry cap to 3."
            ),
            "lifecycle_state": "current",
            "document_role": "current_spec",
        }

    watched = DesignDecisionAdapter(ExactRecorder(exact_response)).consume(
        AdapterInput(
            declaration=_declaration(
                "design_delta_reportable",
                checkpoint_type="replan",
                capabilities=("watch_delta",),
            ),
            aggregate=_with_binding(_design_binding(1)),
            candidates=(_design_candidate(2),),
        )
    )
    delta = watched.envelopes[0]
    added = next(
        item for item in delta.payload.claims
        if item.claim == "Set retry cap to 3"
    )
    removed = next(
        item for item in delta.payload.claims
        if item.role == "reference"
    )
    current_binding = next(
        item
        for item in watched.bindings
        if item.exact_selector["canonical_revision"] == 2
    )
    current = _with_binding(current_binding)
    current_candidate = ConsumptionKernel._binding_candidate(
        current_binding
    )

    fresh = DesignDecisionAdapter(ExactRecorder(exact_response)).consume(
        AdapterInput(
                declaration=_declaration(
                    "design_delta_conflict_fresh",
                    checkpoint_type="replan",
                    output_use="explanation",
                    reported_conflicts=(
                        _reported_conflict(current_binding, added),
                ),
            ),
            aggregate=current,
            candidates=(current_candidate,),
        )
    )
    conflict = next(
        item.payload.conflicts[0]
        for item in fresh.envelopes
        if item.payload_type == "conflict_view"
    )
    assert conflict.authoritative_fact.claim == added.claim
    assert (
        conflict.authoritative_fact.evidence_claim_ref
        == added.evidence_claim_ref
    )

    removed_result = DesignDecisionAdapter(
        ExactRecorder(exact_response)
    ).consume(
        AdapterInput(
                declaration=_declaration(
                    "design_delta_conflict_removed",
                    checkpoint_type="replan",
                    output_use="explanation",
                    reported_conflicts=(
                        _reported_conflict(current_binding, removed),
                ),
            ),
            aggregate=current,
            candidates=(current_candidate,),
        )
    )
    assert not any(
        item.payload_type == "conflict_view"
        for item in removed_result.envelopes
    )
    assert any(
        item["reason"] == "reported_conflict_authority_mismatch"
        for item in removed_result.skipped
    )

    stale_exact = ExactRecorder(
        lambda _call: {
            "status": "ok",
            "summary": "Use an idempotency key.",
            "lifecycle_state": "current",
            "document_role": "current_spec",
        }
    )
    no_longer_present = DesignDecisionAdapter(stale_exact).consume(
        AdapterInput(
                declaration=_declaration(
                    "design_delta_conflict_no_longer_present",
                    checkpoint_type="replan",
                    output_use="explanation",
                    reported_conflicts=(
                        _reported_conflict(current_binding, added),
                ),
            ),
            aggregate=current,
            candidates=(current_candidate,),
        )
    )
    assert not any(
        item.payload_type == "conflict_view"
        for item in no_longer_present.envelopes
    )
    assert any(
        item["reason"] == "reported_conflict_authority_mismatch"
        for item in no_longer_present.skipped
    )


def test_design_delta_notice_identity_excludes_transport_and_binding_identity() -> None:
    def consume(
        *,
        request_id: str,
        output_target: str,
        previous_binding_id: str,
    ) -> AdapterResult:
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
        previous = EvidenceBinding(
            **{
                **_design_binding(1).__dict__,
                "binding_id": previous_binding_id,
            }
        )
        return DesignDecisionAdapter(exact).consume(
            AdapterInput(
                declaration=_declaration(
                    request_id,
                    checkpoint_type="replan",
                    capabilities=("watch_delta",),
                    planned_actions=(f"Deliver {request_id}",),
                    output_target=output_target,
                ),
                aggregate=_with_binding(previous),
                candidates=(_design_candidate(2),),
            )
        )

    first = consume(
        request_id="design_delta_transport_a",
        output_target="implementation_plan",
        previous_binding_id="binding_transport_a",
    )
    repeated = consume(
        request_id="design_delta_transport_b",
        output_target="review_summary",
        previous_binding_id="binding_transport_b",
    )

    assert first.envelopes[0].envelope_id != repeated.envelopes[0].envelope_id
    assert first.policy_signals[0].notice_key == repeated.policy_signals[0].notice_key
    assert first.policy_signals[0].notice_kind == "design_delta"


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
    assert result.policy_signals == ()
    assert any(
        item["reason"] == "design_watch_semantically_not_modified"
        for item in result.skipped
    )
    assert any(
        item.exact_selector.get("canonical_revision") == 2
        and item.state == "valid"
        for item in result.bindings
    )


def test_design_watch_ignores_wording_only_change_when_comparison_pair_matches() -> None:
    """A governed semantic pair prevents prose edits becoming user noise."""

    exact = ExactRecorder(
        lambda call: {
            "status": "ok",
            "summary": (
                "Retries require an idempotency key."
                if call["exact_selector"]["canonical_revision"] == 1
                else "Every retry request must include an idempotency key."
            ),
            "comparison_key": "retry.idempotency_requirement",
            "semantic_value": "required",
        }
    )
    result = DesignDecisionAdapter(exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_watch_wording_only",
                checkpoint_type="replan",
                capabilities=("watch_delta",),
            ),
            aggregate=_with_binding(_design_binding(1)),
            candidates=(_design_candidate(2),),
        )
    )

    assert len(exact.calls) == 2
    assert result.envelopes == ()
    assert result.policy_signals == ()
    assert any(
        item["reason"] == "design_watch_semantically_not_modified"
        for item in result.skipped
    )
    assert any(
        item.exact_selector.get("canonical_revision") == 2
        and item.state == "valid"
        for item in result.bindings
    )


def test_design_watch_emits_delta_for_semantic_value_change_without_wording_change() -> None:
    """A structured semantic transition is actionable even when prose is stable."""

    exact = ExactRecorder(
        lambda _call: {
            "status": "ok",
            "summary": "Retries require an idempotency key.",
            "comparison_key": "retry.idempotency_requirement",
            "semantic_value": (
                "required"
                if _call["exact_selector"]["canonical_revision"] == 1
                else "optional"
            ),
        }
    )
    result = DesignDecisionAdapter(exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_watch_semantic_transition",
                checkpoint_type="replan",
                capabilities=("watch_delta",),
            ),
            aggregate=_with_binding(_design_binding(1)),
            candidates=(_design_candidate(2),),
        )
    )

    assert len(exact.calls) == 2
    assert len(result.envelopes) == 1
    assert len(result.policy_signals) == 1
    current_claim = result.envelopes[0].payload.claims[0]
    assert current_claim.claim == "Retries require an idempotency key."
    assert current_claim.comparison_key == "retry.idempotency_requirement"
    assert current_claim.semantic_value == "optional"
    assert "design_delta" == result.policy_signals[0].notice_kind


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


def test_reported_design_binding_is_revalidated_before_unrelated_bindings() -> None:
    def binding(index: int) -> EvidenceBinding:
        resource_id = f"design_budget_{index}"
        selector = {
            "resource_id": resource_id,
            "canonical_revision": 1,
            "acl_version": 1,
            "lifecycle_epoch": 1,
        }
        return make_binding(
            declaration=_declaration(f"binding_scope_budget_{index}"),
            route_scope=DESIGN_DECISION_PROFILE.route_scope,
            resource_kind="design_artifact",
            resource_id=resource_id,
            covered_context_types=("current_design",),
            source_applicability=BindingSourceApplicability(),
            exact_selector=selector,
            fragment_locator="design:exact_summary",
            usage_role="must_follow",
            invalidation_keys=DESIGN_DECISION_PROFILE.invalidation,
            subject_coverage=(
                _bound_design_subject(resource_id, selector),
            ),
        )

    bindings = tuple(binding(index) for index in range(3))
    reported_binding = bindings[-1]
    claim = make_claim(
        selector=reported_binding.exact_selector,
        fragment_locator=reported_binding.fragment_locator,
        claim=OFFICIAL_DESIGN,
        role="must_follow",
        boundaries=("代码现状与正式设计冲突时必须披露冲突",),
        comparison_key="retry.idempotency_requirement",
        semantic_value="required",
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

    result = DesignDecisionAdapter(exact).consume(
        AdapterInput(
            declaration=_declaration(
                "design_conflict_budget_priority",
                checkpoint_type="replan",
                reported_conflicts=(
                    _reported_conflict(reported_binding, claim),
                ),
            ),
            aggregate=active,
            candidates=tuple(
                ConsumptionKernel._binding_candidate(item)
                for item in bindings
            ),
        )
    )

    assert len(exact.calls) == DESIGN_DECISION_PROFILE.max_exact_reads
    assert exact.calls[0]["exact_selector"] == (
        reported_binding.exact_selector
    )
    conflict_envelopes = tuple(
        item
        for item in result.envelopes
        if item.payload_type == "conflict_view"
    )
    assert conflict_envelopes, result.skipped
    conflict = conflict_envelopes[0].payload.conflicts[0]
    assert conflict.authoritative_fact.evidence_claim_ref == (
        claim.evidence_claim_ref
    )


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

    def __init__(
        self,
        profile: ConsumptionProfile,
        result: AdapterResult,
        *,
        required: bool = False,
    ) -> None:
        self.profile = profile
        self.result = result
        self.required = required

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
        return QueryPlan(
            "none",
            self.required,
            match.reasons[0] if match.reasons else "no_op",
        )

    def consume(self, value: AdapterInput) -> AdapterResult:
        del value
        return self.result


def test_kernel_requires_a_required_design_query_plan_for_named_subject() -> None:
    subject = "QUERY-PLAN-POLICY"
    declaration = _declaration(
        "kernel_named_subject_query_plan",
        goal=f"按“{subject}”继续",
        required_subjects=(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": subject,
            },
        ),
    )
    adapters = tuple(
        StaticResultAdapter(
            profile,
            AdapterResult(bindings=(_design_binding(),))
            if profile.profile_id == DESIGN_DECISION_PROFILE.profile_id
            else AdapterResult(),
            required=False,
        )
        for profile in DEFAULT_PROFILES
    )

    with pytest.raises(
        RuntimeError,
        match="required_design_subject_query_plan_missing",
    ):
        ConsumptionKernel(
            _ports(RecallRecorder(), ExactRecorder()),
            adapters=adapters,
        ).evaluate(declaration, _aggregate())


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
    design_subject = (
        _bound_design_subject(f"resource_{token}", selector)
        if profile.authority_domain == "design_decision"
        else None
    )
    binding = EvidenceBinding(
        binding_id=f"binding_{token}",
        coverage_key=f"retry:{profile.route_scope}:{token}",
        route_scope=profile.route_scope,
        resource_kind=("user_method_playbook" if lens else "context_asset"),
        resource_id=f"resource_{token}",
        covered_context_types=(),
        applicability_scope=declaration_applicability_scope(
            _declaration(
                f"binding_scope_{token}",
                output_use=("review" if lens else "implementation"),
            )
        ),
        source_applicability=BindingSourceApplicability(),
        exact_selector=selector,
        fragment_locator=fragment,
        usage_role=role,
        content_fence=sha256_text(f"content:{token}"),
        permission_fence=f"permission:{token}",
        lifecycle_fence=f"lifecycle:{token}",
        invalidation_keys=profile.invalidation,
        subject_coverage=((design_subject,) if design_subject is not None else ()),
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
            focus_identity=_TEST_LENS_FOCUS,
            use_contract_kind="persistent_output",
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
        applies_to=(
            (design_subject.semantic_ref,)
            if design_subject is not None
            else ("module:retry",)
        ),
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


@pytest.mark.parametrize(
    "surface_kind",
    ("empty", "forged_target", "matching_unrelated"),
)
def test_kernel_rejects_forged_design_subject_surface_and_unrelated_binding_coverage(
    surface_kind: str,
) -> None:
    subject = "TARGET-POLICY"
    declaration = _declaration(
        "kernel_design_subject_anti_forgery",
        goal=f"按“{subject}”继续实现",
        context_needs=("current_design",),
        capabilities=("apply",),
        required_subjects=(
            {
                "schema": "assist_required_subject.v1",
                "authority_domain": "design_decision",
                "subject_kind": "design_object",
                "identity_value": subject,
            },
        ),
    )
    selector = {"resource_id": "unrelated_design", "revision": 1}
    unrelated_subject = _bound_design_subject(
        "unrelated_design",
        selector,
        canonical_name="OTHER-POLICY",
        canonical_object_key="other-policy",
    )
    binding = make_binding(
        declaration=declaration,
        route_scope=DESIGN_DECISION_PROFILE.route_scope,
        resource_kind="design_artifact",
        resource_id="unrelated_design",
        covered_context_types=("current_design",),
        source_applicability=BindingSourceApplicability(),
        exact_selector=selector,
        fragment_locator="design:exact_summary",
        usage_role="must_follow",
        invalidation_keys=DESIGN_DECISION_PROFILE.invalidation,
        subject_coverage=(unrelated_subject,),
    )
    claim = make_claim(
        selector=selector,
        fragment_locator=binding.fragment_locator,
        claim="Unrelated exact design evidence.",
        role="must_follow",
        boundaries=("Only OTHER-POLICY is covered.",),
    )
    envelope_fields = dict(
        envelope_id="envelope_design_subject_forgery",
        profile_id=DESIGN_DECISION_PROFILE.profile_id,
        payload_type=DESIGN_DECISION_PROFILE.payload_type,
        evidence_binding_ids=(binding.binding_id,),
        capability="apply",
        output_target=declaration.consumption_request.output_target,
        authority_domain=DESIGN_DECISION_PROFILE.authority_domain,
        freshness="current",
        confidence="high",
        applies_to=(
            ()
            if surface_kind == "empty"
            else (unrelated_subject.semantic_ref,)
            if surface_kind == "matching_unrelated"
            else (f"design_object:{subject}",)
        ),
        action_delta="Apply this as if it governed the named target.",
        must_not_claim=(),
        conflict_keys=(),
        invalidation_keys=DESIGN_DECISION_PROFILE.invalidation,
        payload=EvidenceClaimsPayload((claim,)),
    )
    if surface_kind == "empty":
        with pytest.raises(
            AssistDomainError,
            match="consumption_applies_to_required",
        ):
            ConsumptionEnvelope(**envelope_fields)
        return
    forged = ConsumptionEnvelope(**envelope_fields)
    results = {
        DESIGN_DECISION_PROFILE.profile_id: AdapterResult(
            bindings=(binding,),
            envelopes=(forged,),
            query_status="consumed",
        )
    }
    adapters = tuple(
        StaticResultAdapter(
            profile,
            results.get(profile.profile_id, AdapterResult()),
            required=profile.profile_id == DESIGN_DECISION_PROFILE.profile_id,
        )
        for profile in DEFAULT_PROFILES
    )
    authoritative_target = _frontier_candidate(
        resource_id="cview_target_design",
        resource_kind="design_artifact",
        canonical_name=subject,
        canonical_object_key="target-policy",
    )

    decision = ConsumptionKernel(
        _ports(
            RecallRecorder(),
            ExactRecorder(),
            design_subjects=FrontierRecorder(
                (
                    _subject_frontier(
                        subject,
                        status="unique",
                        candidates=(authoritative_target,),
                    ),
                )
            ),
        ),
        adapters=adapters,
    ).evaluate(declaration, _aggregate())

    assert decision.envelopes == ()
    assert decision.new_bindings == ()
    assert decision.lease.bindings == ()
    assert any(
        item["reason"]
        in {
            "design_envelope_subject_coverage_mismatch",
            "design_action_subject_batch_incomplete",
        }
        for item in decision.skipped
    )
    design_status = next(
        item
        for item in decision.query_statuses
        if item["route_scope"] == DESIGN_DECISION_PROFILE.route_scope
        and item["channel"] != "design_subject_resolution"
    )
    assert design_status["dependency_coverage"] == "unresolved"


def _compose(
    values: tuple[tuple[EvidenceBinding, ConsumptionEnvelope], ...],
    *,
    precedence_policy: dict[str, Any] | None = None,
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
        precedence_policy=precedence_policy or _precedence_policy(),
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


def test_cross_route_custom_profile_order_controls_authoritative_fact() -> None:
    project = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "custom_order_project",
        claim_text="Retries must require a caller idempotency key.",
        semantic_value="caller_key_required",
    )
    design = _claim_envelope(
        DESIGN_DECISION_PROFILE,
        "custom_order_design",
        claim_text="Retries must use a server-issued operation token.",
        semantic_value="server_token_required",
    )
    policy = _precedence_policy()
    policy["profile_order"] = {
        "project_context.v1": 20,
        "design_decision.v1": 10,
        "public_work.v1": 30,
        "user_professional_lens.v1": 40,
    }

    result = _compose((project, design), precedence_policy=policy)

    conflict = result.envelopes[0].payload.conflicts[0]
    assert conflict.authoritative_fact.source_ref == "design_decision.v1"
    assert conflict.current_fact.source_ref == "project_context.v1"


def test_cross_route_missing_profile_order_fails_closed() -> None:
    project = _claim_envelope(
        PROJECT_CONTEXT_PROFILE,
        "missing_order_project",
        claim_text="Use the current retry policy.",
        semantic_value="caller_key_required",
    )
    policy = _precedence_policy()
    del policy["profile_order"]

    with pytest.raises(
        ValueError,
        match="route_composition_profile_order_invalid",
    ):
        _compose((project,), precedence_policy=policy)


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
            focus_identity=_TEST_LENS_FOCUS,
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
    ).evaluate(
        _declaration("composer_lens_suppression", output_use="review"),
        _aggregate(),
    )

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
    notification, _attention = NotificationPolicy().decide(
        decision,
        _aggregate().attention_policy,
        observed_at=NOW,
    )
    guidance = InteractionGuidanceComposer.compose(
        _declaration("composer_lens_guidance", output_use="review"),
        decision,
        notification,
    )
    assert guidance.decision_required is False
    assert "等待用户" not in guidance.agent_instruction
    assert "停用较低权威的冲突 Lens" in guidance.agent_instruction
    assert official[1].action_delta not in guidance.agent_instruction


def test_cross_route_suppression_dirties_existing_lens_without_advancing_selector() -> None:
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
            focus_identity=_TEST_LENS_FOCUS,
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
    ).evaluate(
        _declaration(
            "composer_existing_lens_suppression",
            output_use="review",
        ),
        active,
    )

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
    assert mode.state == "dirty"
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
    notification, _attention = NotificationPolicy().decide(
        decision,
        _aggregate().attention_policy,
        observed_at=NOW,
    )
    guidance = InteractionGuidanceComposer.compose(
        _declaration(
            "composer_conflict_budget_guidance",
            max_context_tokens=256,
        ),
        decision,
        notification,
    )
    assert guidance.delivery_intent == "ask"
    assert "提高 max_context_tokens 后重试" in guidance.agent_instruction
    assert "盲选" in guidance.agent_instruction


@pytest.mark.parametrize("watch_delta", [False, True])
def test_explanation_discovers_authorized_other_workspace_document_as_reference(
    watch_delta: bool,
) -> None:
    recall = RecallRecorder((_project_candidate(workspace_id="workspace_source"),))
    exact = ExactRecorder()
    decision = ConsumptionKernel(_ports(recall, exact)).evaluate(
        _declaration(
            "cross_workspace_explanation",
            context_needs=("project_rules",),
            capabilities=("explain", "watch_delta") if watch_delta else ("explain",),
            checkpoint_type="replan" if watch_delta else "plan",
            goal="Explain the shared plugin introduction and usage guide",
        ),
        _aggregate(),
    )
    assert [request.scope for request in recall.requests] == ["all"]
    assert len(exact.calls) == 1
    assert len(decision.envelopes) == 1
    assert decision.new_bindings[0].usage_role == "reference"
    assert decision.new_bindings[0].covered_context_types == ()
    payload = decision.envelopes[0].payload
    assert payload.claims[0].role == "reference"
    assert "其他工作区" in payload.claims[0].boundaries[0]
    assert payload.action_guidance == ()
    assert not any(mode.mode_kind == "project_context_guard" for mode in decision.modes)


@pytest.mark.parametrize("restored_reference", [False, True])
def test_other_workspace_reference_never_becomes_current_project_rule(
    restored_reference: bool,
) -> None:
    recall = RecallRecorder(
        () if restored_reference else (_project_candidate(workspace_id="workspace_source"),)
    )
    exact = ExactRecorder()
    aggregate = _aggregate()
    if restored_reference:
        binding = _project_binding("cross_workspace_reference")
        aggregate = _with_binding(EvidenceBinding(**{
            **binding.__dict__, "usage_role": "reference", "covered_context_types": (),
        }))
    decision = ConsumptionKernel(_ports(recall, exact)).evaluate(
        _declaration(
            "cross_workspace_implementation",
            context_needs=("project_rules",),
            checkpoint_type="replan" if restored_reference else "plan",
        ),
        aggregate,
    )
    assert [request.scope for request in recall.requests] == ["workspace"]
    assert exact.calls == []
    assert decision.envelopes == ()
    assert any(
        item["reason"] == "cross_workspace_reference_not_current_rule"
        for item in decision.skipped
    )


def test_cross_workspace_explanation_still_requires_authorized_exact_read() -> None:
    exact = ExactRecorder(
        lambda _call: {"status": "forbidden", "reason": "scope_permission_denied"}
    )
    decision = ConsumptionKernel(
        _ports(RecallRecorder((_project_candidate(workspace_id="workspace_source"),)), exact)
    ).evaluate(
        _declaration(
            "cross_workspace_denied",
            context_needs=("project_rules",),
            capabilities=("explain",),
        ),
        _aggregate(),
    )
    assert decision.envelopes == ()
    assert decision.new_bindings == ()


def test_project_context_reads_subject_match_before_generic_skill_index():
    candidates = tuple(
        _project_candidate(
            resource_id=resource_id,
            title=title,
            summary=summary,
            exact_selector={"resource_id": resource_id, "revision": 1},
        )
        for resource_id, title, summary in (
            ("directory", "CodeMaker Skills", "项目共享的 Skill、Rules 和工作流索引。"),
            ("tgd", "TGD Rule 规范", "生成 TGD Rule 的规则。"),
            ("review", "AI 代码评审", "评审代码改动，按系统规则检查代码。"),
        )
    )
    exact = ExactRecorder()
    decision = ConsumptionKernel(
        _ports(RecallRecorder(candidates), exact)
    ).evaluate(
        _declaration(
            "natural_review_query",
            goal="查询项目共享里面有没有代码审查的skill或者rules",
            context_needs=("project_rules", "代码审查相关技能、代码评审规则和工作流"),
            capabilities=("explain",),
        ),
        _aggregate(),
    )
    assert exact.calls[0]["resource_id"] == "review"
    assert len(exact.calls) == 2
    assert any(
        "不能据此断言共享库中不存在其他匹配资料" in boundary
        for envelope in decision.envelopes
        for boundary in envelope.must_not_claim
    )
