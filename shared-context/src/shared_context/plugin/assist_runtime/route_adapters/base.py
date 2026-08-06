from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from ..application.contracts import CheckpointDeclaration
from ..domain.application_cursor import ApplicationCursor
from ..domain.consumption_envelope import (
    ConsumptionEnvelope,
    EvidenceClaimsPayload,
    ProfessionalLensViewPayload,
)
from ..domain.evidence_binding import EvidenceBinding
from ..domain.mode_instance import ModeInstance
from ..domain.notification_decision import NotificationOpportunity
from ..domain.verification_outcome import VerificationOutcome
from ..profiles.consumption_profiles import ConsumptionProfile
from ..profiles.consumption_profiles import DIRECT_SEMANTIC_DEPENDENCIES


@dataclass(frozen=True)
class MatchResult:
    matched: bool
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class QueryPlan:
    query_kind: str
    required: bool
    reason: str


@dataclass(frozen=True)
class AdapterInput:
    declaration: CheckpointDeclaration
    aggregate: Any
    candidates: tuple[dict[str, Any], ...] = ()
    design_subject_frontiers: tuple[dict[str, Any], ...] = ()
    design_subject_snapshot: dict[str, str] | None = None
    design_subject_resolution_status: str = "not_needed"
    verification_pending_target_keys: frozenset[str] = frozenset()


@dataclass(frozen=True)
class VerificationSweepAdvance:
    target_key: str
    binding_id: str
    envelope_id: str


@dataclass(frozen=True)
class AdapterResult:
    bindings: tuple[EvidenceBinding, ...] = ()
    envelopes: tuple[ConsumptionEnvelope, ...] = ()
    modes: tuple[ModeInstance, ...] = ()
    cursors: tuple[ApplicationCursor, ...] = ()
    skipped: tuple[dict[str, Any], ...] = ()
    conflicts: tuple[dict[str, Any], ...] = ()
    recheck_conditions: tuple[dict[str, Any], ...] = ()
    policy_signals: tuple[NotificationOpportunity, ...] = ()
    query_status: str = "not_needed"
    dependency_requirement: str = "required"
    verification_outcome: VerificationOutcome = VerificationOutcome.not_applicable()
    verification_advancements: tuple[VerificationSweepAdvance, ...] = ()

    def __post_init__(self) -> None:
        if self.dependency_requirement not in {"required", "not_required"}:
            raise ValueError("adapter_dependency_requirement_invalid")
        if not isinstance(self.verification_outcome, VerificationOutcome):
            raise ValueError("adapter_verification_outcome_invalid")
        if not isinstance(self.policy_signals, (list, tuple)) or any(
            not isinstance(item, NotificationOpportunity)
            for item in self.policy_signals
        ):
            raise ValueError("adapter_policy_signals_invalid")
        object.__setattr__(self, "policy_signals", tuple(self.policy_signals))
        if not isinstance(self.verification_advancements, (list, tuple)) or any(
            not isinstance(item, VerificationSweepAdvance)
            for item in self.verification_advancements
        ):
            raise ValueError("adapter_verification_advancements_invalid")
        object.__setattr__(
            self,
            "verification_advancements",
            tuple(self.verification_advancements),
        )

    @property
    def has_action_delta(self) -> bool:
        return bool(self.envelopes)


class RouteConsumptionAdapter(Protocol):
    profile: ConsumptionProfile

    def match(self, declaration: CheckpointDeclaration, aggregate: Any) -> MatchResult: ...

    def plan_query(self, match: MatchResult) -> QueryPlan: ...

    def consume(self, value: AdapterInput) -> AdapterResult: ...

    def invalidate(
        self,
        event: Mapping[str, Any],
        evidence_bindings: tuple[EvidenceBinding, ...],
        mode_instances: tuple[ModeInstance, ...],
    ) -> tuple[str, ...]: ...

    def compose(
        self,
        envelopes: tuple[ConsumptionEnvelope, ...],
        precedence_policy: Mapping[str, Any],
    ) -> tuple[ConsumptionEnvelope, ...]: ...


class BaseRouteAdapter:
    profile: ConsumptionProfile
    query_kind = "none"

    def semantic_dependency_reasons(
        self, declaration: CheckpointDeclaration
    ) -> tuple[str, ...]:
        """Return this Route's direct, closed semantic-admission signals."""

        return tuple(
            f"semantic_dependency:{item}"
            for item in declaration.semantic_admission.context_dependencies
            if item in self.profile.semantic_dependencies
        )

    @staticmethod
    def _declared_direct_domains(
        declaration: CheckpointDeclaration,
    ) -> frozenset[str]:
        return frozenset(
            declaration.semantic_admission.context_dependencies
        ).intersection(DIRECT_SEMANTIC_DEPENDENCIES)

    def allows_closed_need_match(
        self, declaration: CheckpointDeclaration
    ) -> bool:
        """Fence typed context needs behind any explicit direct choice."""

        selected = self._declared_direct_domains(declaration)
        return not selected or bool(
            selected.intersection(self.profile.semantic_dependencies)
        )

    def allows_text_domain_inference(
        self, declaration: CheckpointDeclaration
    ) -> bool:
        """Fence broad text inference behind the Agent's closed domain choice.

        Natural-language inference is useful when no direct authority domain
        was declared.  Once the Agent has selected one or more direct domains
        from the complete window, however, generic words such as "current",
        "project", "rule", "progress", or "design" must not expand the
        request into adjacent Routes.  Explicit multi-Route consumption still
        works by declaring each independently required direct domain.
        """

        selected = self._declared_direct_domains(declaration)
        return not selected or bool(
            selected.intersection(self.profile.semantic_dependencies)
        )

    def plan_query(self, match: MatchResult) -> QueryPlan:
        return QueryPlan(
            query_kind=self.query_kind,
            required=match.matched,
            reason=match.reasons[0] if match.reasons else "not_matched",
        )

    def invalidate(
        self,
        event: Mapping[str, Any],
        evidence_bindings: tuple[EvidenceBinding, ...],
        mode_instances: tuple[ModeInstance, ...],
    ) -> tuple[str, ...]:
        del mode_instances
        event_keys = {
            str(item) for item in event.get("dirty_keys", [])
        } if isinstance(event.get("dirty_keys"), list) else set()
        dirty: list[str] = []
        for binding in evidence_bindings:
            if binding.route_scope != self.profile.route_scope:
                continue
            matched = event_keys.intersection(binding.invalidation_keys)
            dirty.extend(sorted(matched))
        return tuple(dict.fromkeys(dirty))

    def compose(
        self,
        envelopes: tuple[ConsumptionEnvelope, ...],
        precedence_policy: Mapping[str, Any],
    ) -> tuple[ConsumptionEnvelope, ...]:
        groups = tuple(precedence_policy.get("groups", ()))
        required_groups = {
            "must_follow",
            "current_decisions",
            "task_and_completion_boundaries",
            "active_professional_methods",
            "supporting_or_historical",
            "conflicts",
            "must_not_claim",
        }
        if not required_groups.issubset(groups):
            raise ValueError("route_composition_precedence_incomplete")
        profile_order = precedence_policy.get("profile_order", {})
        if not isinstance(profile_order, Mapping):
            raise ValueError("route_composition_profile_order_invalid")

        def claims_for(item: ConsumptionEnvelope) -> tuple[Any, ...]:
            if isinstance(item.payload, EvidenceClaimsPayload):
                return item.payload.claims
            if isinstance(item.payload, ProfessionalLensViewPayload):
                return item.payload.method_claims
            return ()

        def group_index(item: ConsumptionEnvelope) -> int:
            if item.payload_type == "conflict_view":
                return groups.index("conflicts")
            claims = claims_for(item)
            if any(claim.role == "must_follow" for claim in claims):
                return groups.index("must_follow")
            if item.profile_id == "public_work.v1":
                return groups.index("task_and_completion_boundaries")
            if item.profile_id == "user_professional_lens.v1":
                return groups.index("active_professional_methods")
            if item.freshness == "current":
                return groups.index("current_decisions")
            return groups.index("supporting_or_historical")

        selected = (
            item for item in envelopes if item.profile_id == self.profile.profile_id
        )
        unique: dict[tuple[Any, ...], ConsumptionEnvelope] = {}
        for item in selected:
            claims = claims_for(item)
            novelty_key = (
                item.payload_type,
                item.output_target,
                item.action_delta,
                item.applies_to,
                tuple(
                    (
                        claim.role,
                        claim.comparison_key,
                        claim.semantic_value.casefold(),
                        " ".join(claim.claim.split()).casefold(),
                    )
                    for claim in claims
                ),
                (
                    item.envelope_id
                    if not claims or item.capability == "verify_against"
                    else ""
                ),
            )
            unique.setdefault(novelty_key, item)
        return tuple(
            sorted(
                unique.values(),
                key=lambda item: (
                    group_index(item),
                    int(profile_order.get(item.profile_id, 999)),
                    item.envelope_id,
                ),
            )
        )


__all__ = [
    "AdapterInput",
    "AdapterResult",
    "BaseRouteAdapter",
    "MatchResult",
    "QueryPlan",
    "RouteConsumptionAdapter",
    "VerificationSweepAdvance",
]
