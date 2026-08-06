from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Iterable, Mapping

from shared_context.contracts.utils import stable_id

from ..domain.consumption_envelope import (
    ConflictFact,
    ConflictItem,
    ConflictViewPayload,
    ConsumptionEnvelope,
    EvidenceClaim,
    EvidenceClaimsPayload,
    ProfessionalLensViewPayload,
    evidence_claim_ref,
)
from ..domain.evidence_binding import EvidenceBinding
from ..route_adapters.base import RouteConsumptionAdapter


OFFICIAL_PROFILES = frozenset(
    {"project_context.v1", "design_decision.v1", "public_work.v1"}
)


@dataclass(frozen=True)
class CrossRouteComposition:
    envelopes: tuple[ConsumptionEnvelope, ...]
    conflicts: tuple[dict[str, Any], ...] = ()
    skipped: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class _ComparableClaim:
    envelope: ConsumptionEnvelope
    claim: EvidenceClaim
    binding: EvidenceBinding


def _normalized(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def _claims(envelope: ConsumptionEnvelope) -> tuple[EvidenceClaim, ...]:
    if isinstance(envelope.payload, EvidenceClaimsPayload):
        return envelope.payload.claims
    if isinstance(envelope.payload, ProfessionalLensViewPayload):
        return envelope.payload.method_claims
    return ()


def _binding_for_claim(
    envelope: ConsumptionEnvelope,
    claim: EvidenceClaim,
    bindings: Mapping[str, EvidenceBinding],
    *,
    expected_route_scope: str,
) -> EvidenceBinding | None:
    for binding_id in envelope.evidence_binding_ids:
        binding = bindings.get(binding_id)
        if (
            binding is None
            or binding.state != "valid"
            or binding.route_scope != expected_route_scope
        ):
            continue
        expected = evidence_claim_ref(
            binding.exact_selector,
            binding.fragment_locator,
            claim.claim,
            claim.comparison_key,
            claim.semantic_value,
        )
        if expected == claim.evidence_claim_ref:
            return binding
    # A claim is comparable only when its immutable ref can be reconstructed
    # from one of the Envelope's exact bindings.  Falling back to an arbitrary
    # binding would let a malformed or synthetic claim borrow another
    # resource's authority and create a false cross-Route conflict.
    return None


def _profile_order(
    precedence_policy: Mapping[str, Any],
    *,
    required_profiles: set[str],
) -> dict[str, int]:
    """Validate and return the caller's closed profile precedence policy.

    Precedence is a product/governance decision, not an implementation
    constant.  Missing or malformed policy must stop composition rather than
    silently falling back to a stale order.  Every profile participating in
    this composition must be explicitly ranked; this keeps adding a Route a
    deliberate contract change.
    """

    if not isinstance(precedence_policy, Mapping):
        raise ValueError("route_composition_precedence_policy_invalid")
    raw = precedence_policy.get("profile_order")
    if not isinstance(raw, Mapping) or not raw:
        raise ValueError("route_composition_profile_order_invalid")
    order: dict[str, int] = {}
    for profile_id, rank in raw.items():
        if not isinstance(profile_id, str) or not profile_id.strip():
            raise ValueError("route_composition_profile_order_key_invalid")
        if isinstance(rank, bool) or not isinstance(rank, int):
            raise ValueError("route_composition_profile_order_value_invalid")
        order[profile_id] = rank
    missing = sorted(required_profiles.difference(order))
    if missing:
        raise ValueError(
            "route_composition_profile_order_missing:" + ",".join(missing)
        )
    return order


def _rank(
    envelope: ConsumptionEnvelope,
    profile_order: Mapping[str, int],
) -> tuple[int, int, str]:
    if envelope.payload_type == "conflict_view":
        return 0, 0, envelope.envelope_id
    claims = _claims(envelope)
    if envelope.freshness == "historical" or (
        claims and all(item.role in {"historical", "reference"} for item in claims)
    ):
        # Historical/reference material is always below current material,
        # regardless of the relative policy numbers chosen by the caller.
        return 2, profile_order[envelope.profile_id], envelope.envelope_id
    return 1, profile_order[envelope.profile_id], envelope.envelope_id


class EvidenceComposer:
    """Compose only explicitly comparable claims under a partial authority order.

    The composer never infers semantic opposition from prose.  A Route must
    provide both ``comparison_key`` and ``semantic_value`` on a claim.  This
    keeps adding Routes mechanical while preventing similarity from silently
    becoming authority or conflict.
    """

    def compose(
        self,
        *,
        adapters: Iterable[RouteConsumptionAdapter],
        envelopes: Iterable[ConsumptionEnvelope],
        bindings: Mapping[str, EvidenceBinding],
        precedence_policy: Mapping[str, Any],
    ) -> CrossRouteComposition:
        adapter_values = tuple(adapters)
        route_scope_by_profile_id = {
            item.profile.profile_id: item.profile.route_scope
            for item in adapter_values
        }
        source_by_id = {item.envelope_id: item for item in envelopes}
        profile_order = _profile_order(
            precedence_policy,
            required_profiles={
                *route_scope_by_profile_id,
                *{
                    item.profile_id
                    for item in source_by_id.values()
                    if item.payload_type != "conflict_view"
                },
            },
        )
        selected: dict[str, ConsumptionEnvelope] = {}
        for adapter in adapter_values:
            for item in adapter.compose(
                tuple(
                    sorted(
                        source_by_id.values(),
                        key=lambda value: _rank(value, profile_order),
                    )
                ),
                precedence_policy,
            ):
                if item.profile_id == adapter.profile.profile_id:
                    selected.setdefault(item.envelope_id, item)

        comparable: dict[str, list[_ComparableClaim]] = {}
        for envelope in selected.values():
            for claim in _claims(envelope):
                if not claim.comparison_key or not claim.semantic_value:
                    continue
                expected_route_scope = route_scope_by_profile_id.get(
                    envelope.profile_id
                )
                if expected_route_scope is None:
                    continue
                binding = _binding_for_claim(
                    envelope,
                    claim,
                    bindings,
                    expected_route_scope=expected_route_scope,
                )
                if binding is None:
                    continue
                comparable.setdefault(claim.comparison_key, []).append(
                    _ComparableClaim(envelope, claim, binding)
                )

        generated: list[ConsumptionEnvelope] = []
        conflicts: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        suppressed_envelope_ids: set[str] = set()
        for comparison_key, values in sorted(comparable.items()):
            by_value: dict[str, list[_ComparableClaim]] = {}
            for item in values:
                by_value.setdefault(
                    _normalized(item.claim.semantic_value), []
                ).append(item)
            if len(by_value) < 2:
                continue

            official = [
                item
                for item in values
                if item.envelope.profile_id in OFFICIAL_PROFILES
                and item.envelope.freshness == "current"
                and item.claim.role not in {"historical", "unverified"}
            ]
            lens = [
                item
                for item in values
                if item.envelope.profile_id == "user_professional_lens.v1"
            ]
            official_values = {
                _normalized(item.claim.semantic_value) for item in official
            }
            lens_conflicts = [
                item
                for item in lens
                if official_values
                and _normalized(item.claim.semantic_value) not in official_values
            ]
            if lens_conflicts:
                authority = sorted(
                    official,
                    key=lambda item: _rank(item.envelope, profile_order),
                )[0]
                lower = sorted(lens_conflicts, key=lambda item: item.envelope.envelope_id)[0]
                suppressed_envelope_ids.update(
                    item.envelope.envelope_id for item in lens_conflicts
                )
                generated.append(
                    self._conflict_envelope(
                        comparison_key=comparison_key,
                        lower=lower,
                        authority=authority,
                        conflict_type="professional_lens_vs_official_fact",
                        resolution_required="automatic_precedence",
                        declaration_target=authority.envelope.output_target,
                        evidence_binding_ids=(authority.binding.binding_id,),
                        options=("保持正式项目事实，并停用本轮冲突 Lens。",),
                        impact="Professional Lens 只能提供方法，不能覆盖正式项目事实。",
                    )
                )
                conflicts.append(
                    {
                        "route_scope": "cross_route_composer",
                        "conflict_key": comparison_key,
                        "conflict_type": "professional_lens_vs_official_fact",
                        "resolution_required": "automatic_precedence",
                        "message": "Professional Lens 与正式事实冲突，本轮已停用该 Lens。",
                    }
                )
                skipped.extend(
                    {
                        "route_scope": item.envelope.profile_id,
                        "reason": "professional_lens_suppressed_by_official_fact",
                        "conflict_key": comparison_key,
                        "envelope_id": item.envelope.envelope_id,
                    }
                    for item in lens_conflicts
                )

            if len(official_values) > 1:
                ordered = sorted(
                    official,
                    key=lambda item: _rank(item.envelope, profile_order),
                )
                authority = ordered[0]
                lower = next(
                    item
                    for item in ordered[1:]
                    if _normalized(item.claim.semantic_value)
                    != _normalized(authority.claim.semantic_value)
                )
                generated.append(
                    self._conflict_envelope(
                        comparison_key=comparison_key,
                        lower=lower,
                        authority=authority,
                        conflict_type="official_fact_conflict",
                        resolution_required="user_direction",
                        declaration_target=authority.envelope.output_target,
                        evidence_binding_ids=tuple(
                            dict.fromkeys(
                                (
                                    authority.binding.binding_id,
                                    lower.binding.binding_id,
                                )
                            )
                        ),
                        options=(
                            "按更高优先级正式来源继续，并修订另一来源。",
                            "暂停当前动作，先由责任人澄清正式事实。",
                        ),
                        impact="两个可比较的 current 正式事实给出了不同约束，不能静默选择。",
                    )
                )
                conflicts.append(
                    {
                        "route_scope": "cross_route_composer",
                        "conflict_key": comparison_key,
                        "conflict_type": "official_fact_conflict",
                        "resolution_required": "user_direction",
                        "message": "发现两个可比较的 current 正式事实冲突，需要用户确认。",
                    }
                )

        result = [
            item
            for item in selected.values()
            if item.envelope_id not in suppressed_envelope_ids
        ]
        result.extend(generated)
        unique = {item.envelope_id: item for item in result}
        return CrossRouteComposition(
            envelopes=tuple(
                sorted(
                    unique.values(),
                    key=lambda value: _rank(value, profile_order),
                )
            ),
            conflicts=tuple(conflicts),
            skipped=tuple(skipped),
        )

    @staticmethod
    def _conflict_envelope(
        *,
        comparison_key: str,
        lower: _ComparableClaim,
        authority: _ComparableClaim,
        conflict_type: str,
        resolution_required: str,
        declaration_target: str,
        evidence_binding_ids: tuple[str, ...],
        options: tuple[str, ...],
        impact: str,
    ) -> ConsumptionEnvelope:
        lower_fact = ConflictFact(
            source_kind="evidence_claim",
            source_ref=lower.envelope.profile_id,
            claim=lower.claim.claim,
            evidence_claim_ref=lower.claim.evidence_claim_ref,
            exact_selector=dict(lower.binding.exact_selector),
            content_digest=lower.binding.content_fence,
        )
        authority_fact = ConflictFact(
            source_kind="evidence_claim",
            source_ref=authority.envelope.profile_id,
            claim=authority.claim.claim,
            evidence_claim_ref=authority.claim.evidence_claim_ref,
            exact_selector=dict(authority.binding.exact_selector),
            content_digest=authority.binding.content_fence,
        )
        item = ConflictItem(
            conflict_type=conflict_type,
            conflict_key=comparison_key,
            summary=(
                f"{lower.envelope.profile_id} 与 {authority.envelope.profile_id} "
                f"对 {comparison_key} 给出不同约束。"
            ),
            current_fact=lower_fact,
            authoritative_fact=authority_fact,
            impact=impact,
            options=options,
            resolution_required=resolution_required,
            user_question=(
                "两个正式事实冲突，请确认采用哪一处理方向。"
                if resolution_required == "user_direction"
                else "已按正式事实优先规则停用本轮冲突 Lens。"
            ),
        )
        payload = ConflictViewPayload((item,))
        envelope_id = stable_id(
            "envelope",
            f"cross-route:{comparison_key}:{lower.claim.evidence_claim_ref}:"
            f"{authority.claim.evidence_claim_ref}:{resolution_required}",
        )
        return ConsumptionEnvelope(
            envelope_id=envelope_id,
            profile_id="cross_route_composer.v1",
            payload_type="conflict_view",
            evidence_binding_ids=evidence_binding_ids,
            capability="compose",
            output_target=declaration_target,
            authority_domain="cross_route_authority",
            freshness="current",
            confidence="high",
            applies_to=tuple(
                dict.fromkeys(
                    (*authority.envelope.applies_to, *lower.envelope.applies_to)
                )
            )[:64],
            action_delta=(
                "请求用户裁决正式事实冲突后再继续当前动作。"
                if resolution_required == "user_direction"
                else "保持正式事实，并停用本轮冲突的 Professional Lens。"
            ),
            must_not_claim=("不能用较低权威来源静默覆盖正式事实",),
            conflict_keys=(comparison_key,),
            invalidation_keys=tuple(
                dict.fromkeys(
                    (
                        *authority.envelope.invalidation_keys,
                        *lower.envelope.invalidation_keys,
                    )
                )
            )[:64],
            payload=payload,
        )


__all__ = [
    "CrossRouteComposition",
    "EvidenceComposer",
    "OFFICIAL_PROFILES",
]
