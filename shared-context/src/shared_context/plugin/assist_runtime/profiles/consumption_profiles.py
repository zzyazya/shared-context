from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ExactReadPolicy:
    normative: str
    explanatory: str


@dataclass(frozen=True)
class ConsumptionProfile:
    profile_id: str
    route_scope: str
    semantic_dependencies: frozenset[str]
    resource_kinds: frozenset[str]
    supported_capabilities: frozenset[str]
    activation_modes: frozenset[str]
    exact_read_policy: ExactReadPolicy
    authority_domain: str
    normativity: str
    precedence_constraints: tuple[str, ...]
    required_boundaries: tuple[str, ...]
    invalidation: tuple[str, ...]
    payload_type: str
    max_exact_reads: int
    max_verification_exact_reads: int


PROJECT_CONTEXT_PROFILE = ConsumptionProfile(
    profile_id="project_context.v1",
    route_scope="project_context_assets",
    semantic_dependencies=frozenset({"project_rules"}),
    resource_kinds=frozenset(
        {
            "project_rule",
            "cursor_rule",
            "workflow",
            "codex_skill",
            "cursor_skill",
            "project_skill",
            "context_note",
            "context_asset",
        }
    ),
    supported_capabilities=frozenset(
        {"explain", "apply", "review_against", "generate_from", "verify_against"}
    ),
    activation_modes=frozenset({"one_shot_action", "persistent_mode"}),
    exact_read_policy=ExactReadPolicy(
        normative="exact_selector_required",
        explanatory="exact_summary_required",
    ),
    authority_domain="project_context",
    normativity="official_by_resource",
    precedence_constraints=(
        "never_override_acl_or_project_safety",
        "official_project_rules_precede_personal_methods",
    ),
    required_boundaries=("scope", "freshness", "must_not_claim"),
    invalidation=("selector_stale", "module_changed", "permission_changed"),
    payload_type="evidence_claims",
    max_exact_reads=2,
    max_verification_exact_reads=2,
)


DESIGN_DECISION_PROFILE = ConsumptionProfile(
    profile_id="design_decision.v1",
    route_scope="design_thinking",
    semantic_dependencies=frozenset({"design_history"}),
    resource_kinds=frozenset({"design_artifact", "design_evolution"}),
    supported_capabilities=frozenset(
        {"explain", "apply", "review_against", "compare", "watch_delta", "verify_against"}
    ),
    activation_modes=frozenset({"one_shot_action", "persistent_mode"}),
    exact_read_policy=ExactReadPolicy(
        normative="canonical_revision_required",
        explanatory="relevant_revision_required",
    ),
    authority_domain="design_decision",
    normativity="official_or_explanatory_by_resource",
    precedence_constraints=(
        "never_override_acl_or_project_safety",
        "historical_design_never_becomes_current_by_similarity",
    ),
    required_boundaries=("scope", "freshness", "must_not_claim"),
    invalidation=("selector_stale", "scope_changed", "conflict_changed"),
    payload_type="evidence_claims",
    max_exact_reads=2,
    max_verification_exact_reads=2,
)


PROFESSIONAL_LENS_PROFILE = ConsumptionProfile(
    profile_id="user_professional_lens.v1",
    route_scope="user_distillation",
    semantic_dependencies=frozenset({"team_methods"}),
    resource_kinds=frozenset(
        {
            "user_lexicon_entry",
            "user_judgment_lens",
            "user_method_playbook",
            "user_collaboration_protocol",
        }
    ),
    supported_capabilities=frozenset(
        {
            "explain",
            "apply",
            "generate_from",
            "activate_lens",
            "review_against",
        }
    ),
    activation_modes=frozenset({"one_shot_action", "persistent_mode"}),
    exact_read_policy=ExactReadPolicy(
        normative="dedicated_handbook_exact_consume_required",
        explanatory="dedicated_handbook_exact_consume_required",
    ),
    authority_domain="professional_method",
    normativity="non_normative_personal_method",
    precedence_constraints=(
        "below_official_project_facts",
        "never_impersonate_subject",
    ),
    required_boundaries=("allowed_uses", "forbidden_uses", "provenance"),
    invalidation=("selector_stale", "task_changed", "permission_changed"),
    payload_type="professional_lens_view",
    max_exact_reads=4,
    max_verification_exact_reads=4,
)


PUBLIC_WORK_PROFILE = ConsumptionProfile(
    profile_id="public_work.v1",
    route_scope="public_project_work_progress",
    semantic_dependencies=frozenset({"work_state"}),
    resource_kinds=frozenset({"catalog", "feature", "work_package"}),
    supported_capabilities=frozenset(
        {"explain", "apply", "review_against", "watch_delta", "verify_against"}
    ),
    activation_modes=frozenset({"application_cursor"}),
    exact_read_policy=ExactReadPolicy(
        normative="role_aware_selector_required",
        explanatory="role_aware_compact_allowed",
    ),
    authority_domain="public_work",
    normativity="application_state",
    precedence_constraints=(
        "verification_gate_precedes_completion_claim",
        "role_visibility_is_not_expandable",
    ),
    required_boundaries=("role", "freshness", "allowed_actions"),
    invalidation=("work_view_token_changed", "permission_changed", "scope_changed"),
    payload_type="work_application_view",
    max_exact_reads=3,
    max_verification_exact_reads=16,
)


DEFAULT_PROFILES = (
    PROJECT_CONTEXT_PROFILE,
    DESIGN_DECISION_PROFILE,
    PROFESSIONAL_LENS_PROFILE,
    PUBLIC_WORK_PROFILE,
)
DIRECT_SEMANTIC_DEPENDENCIES = frozenset(
    dependency
    for profile in DEFAULT_PROFILES
    for dependency in profile.semantic_dependencies
)


class ConsumptionProfileRegistry:
    def __init__(self, profiles: tuple[ConsumptionProfile, ...] = DEFAULT_PROFILES):
        self._profiles = {profile.profile_id: profile for profile in profiles}
        if len(self._profiles) != len(profiles):
            raise ValueError("consumption_profile_id_duplicate")

    def get(self, profile_id: str) -> ConsumptionProfile:
        try:
            return self._profiles[profile_id]
        except KeyError as exc:
            raise KeyError(f"consumption_profile_unknown:{profile_id}") from exc

    def all(self) -> tuple[ConsumptionProfile, ...]:
        return tuple(self._profiles[key] for key in sorted(self._profiles))


__all__ = [
    "ConsumptionProfile",
    "ConsumptionProfileRegistry",
    "DEFAULT_PROFILES",
    "DESIGN_DECISION_PROFILE",
    "DIRECT_SEMANTIC_DEPENDENCIES",
    "ExactReadPolicy",
    "PROFESSIONAL_LENS_PROFILE",
    "PROJECT_CONTEXT_PROFILE",
    "PUBLIC_WORK_PROFILE",
]
