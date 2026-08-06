from __future__ import annotations

from dataclasses import dataclass, replace
import json
import re
from typing import Any, Iterable

from shared_context.contracts.utils import sha256_text, stable_id

from ..domain.application_cursor import (
    ApplicationCursor,
    VerificationPolicyClaim,
    VerificationPolicyProof,
    VerificationSweepCursorPayload,
    VerificationSweepTargetRef,
    verification_sweep_snapshot_digest,
)
from ..domain.consumption_envelope import (
    ConsumptionEnvelope,
    EvidenceClaimsPayload,
    ProfessionalLensViewPayload,
    evidence_claim_ref,
)
from ..domain.evidence_binding import EvidenceBinding
from ..domain.mode_instance import (
    ModeInstance,
    ProfessionalLensModePayload,
    normalize_professional_lens_focus_identity,
)
from .contracts import CheckpointDeclaration
from .task_scope import (
    applicability_scope_digest,
    declaration_applicability_scope,
)


VERIFICATION_SWEEP_CURSOR_KIND = "verification_sweep"
PROJECT_CONTEXT_ROUTE = "project_context_assets"
DESIGN_ROUTE = "design_thinking"
PROFESSIONAL_LENS_ROUTE = "user_distillation"
VERIFICATION_SWEEP_ROUTES = frozenset(
    {PROJECT_CONTEXT_ROUTE, DESIGN_ROUTE, PROFESSIONAL_LENS_ROUTE}
)
_OFFICIAL_POLICY_PROFILES = frozenset(
    {"project_context.v1", "design_decision.v1", "public_work.v1"}
)
_LATIN_OR_NUMBER = re.compile(r"[a-z0-9]+(?:[._:/-][a-z0-9]+)*")
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_BOUNDARY_GENERIC = frozenset(
    {
        "不能",
        "不得",
        "禁止",
        "据此",
        "声称",
        "宣称",
        "已经",
        "完成",
        "实现",
        "验证",
        "检查",
        "cannot",
        "cant",
        "claim",
        "claims",
        "complete",
        "completed",
        "completion",
        "evidence",
        "implementation",
        "implemented",
        "must",
        "never",
        "not",
        "this",
        "verified",
        "verify",
    }
)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def canonical_completion_claims(
    completion_claims: Iterable[str],
) -> tuple[str, ...]:
    """Return the set identity used by every completion-verification fence."""

    return tuple(
        sorted(
            {
                item.casefold()
                for item in completion_claims
                if item.strip()
            }
        )
    )


def professional_lens_semantic_key(mode: ModeInstance) -> str:
    if not isinstance(mode.payload, ProfessionalLensModePayload):
        return ""
    return _canonical_json(
        {
            "subject_user_id": mode.payload.subject_user_id,
            "focus_identity": normalize_professional_lens_focus_identity(
                mode.payload.focus_identity
            ),
            "allowed_uses": sorted(mode.payload.allowed_uses),
        }
    )


def verification_target_key(
    binding: EvidenceBinding,
    *,
    route_semantic_key: str = "",
) -> str:
    """Return a stable authority target identity independent of Binding IDs."""

    return sha256_text(
        _canonical_json(
            {
                "route_scope": binding.route_scope,
                "resource_kind": binding.resource_kind,
                "resource_id": binding.resource_id,
                "coverage_key": binding.coverage_key,
                "covered_context_types": sorted(
                    binding.covered_context_types
                ),
                "fragment_locator": binding.fragment_locator,
                "usage_role": binding.usage_role,
                "route_semantic_key": route_semantic_key,
                "exact_selector": dict(binding.exact_selector),
                "content_fence": binding.content_fence,
                "permission_fence": binding.permission_fence,
                "lifecycle_fence": binding.lifecycle_fence,
                "source_applicability": binding.source_applicability.to_dict(),
            }
        )
    )


def _verification_lineage_key(
    binding: EvidenceBinding,
    *,
    route_semantic_key: str = "",
) -> str:
    return sha256_text(
        _canonical_json(
            {
                "route_scope": binding.route_scope,
                "resource_kind": binding.resource_kind,
                "resource_id": binding.resource_id,
                "coverage_key": binding.coverage_key,
                "fragment_locator": binding.fragment_locator,
                "route_semantic_key": route_semantic_key,
            }
        )
    )


@dataclass(frozen=True)
class VerificationSweepTarget:
    target_key: str
    route_scope: str
    binding_id: str
    lineage_key: str
    route_semantic_key: str = ""
    requires_revalidation: bool = False

    @property
    def ref(self) -> VerificationSweepTargetRef:
        return VerificationSweepTargetRef(
            target_key=self.target_key,
            route_scope=self.route_scope,
        )


class VerificationPolicyProofBindingError(ValueError):
    """A delivered policy claim is not bound to the target authority."""


def _binding_target(
    binding: EvidenceBinding,
    *,
    route_semantic_key: str = "",
    mode_state: str = "",
) -> VerificationSweepTarget:
    return VerificationSweepTarget(
        target_key=verification_target_key(
            binding,
            route_semantic_key=route_semantic_key,
        ),
        route_scope=binding.route_scope,
        binding_id=binding.binding_id,
        lineage_key=_verification_lineage_key(
            binding,
            route_semantic_key=route_semantic_key,
        ),
        route_semantic_key=route_semantic_key,
        requires_revalidation=(
            binding.state != "valid"
            or bool(mode_state and mode_state != "active")
        ),
    )


def _all_binding_targets(aggregate: Any) -> tuple[VerificationSweepTarget, ...]:
    bindings = {
        item.binding_id: item for item in aggregate.context_lease.bindings
    }
    targets: list[VerificationSweepTarget] = []
    for binding in aggregate.context_lease.bindings:
        if binding.route_scope in {PROJECT_CONTEXT_ROUTE, DESIGN_ROUTE}:
            targets.append(_binding_target(binding))
    for mode in aggregate.mode_instances:
        if (
            mode.mode_kind != "professional_lens"
            or mode.state not in {"active", "dirty"}
            or not isinstance(mode.payload, ProfessionalLensModePayload)
        ):
            continue
        semantic_key = professional_lens_semantic_key(mode)
        for binding_id in mode.evidence_binding_ids:
            binding = bindings.get(binding_id)
            if (
                binding is not None
                and binding.route_scope == PROFESSIONAL_LENS_ROUTE
            ):
                targets.append(
                    _binding_target(
                        binding,
                        route_semantic_key=semantic_key,
                        mode_state=mode.state,
                    )
                )
    bindings = {
        item.binding_id: item for item in aggregate.context_lease.bindings
    }

    def priority(item: VerificationSweepTarget) -> tuple[int, int]:
        state = bindings[item.binding_id].state
        return (
            {"valid": 3, "dirty": 2, "invalid": 1, "closed": 0}.get(
                state, -1
            ),
            0 if item.requires_revalidation else 1,
        )

    by_key: dict[str, VerificationSweepTarget] = {}
    for item in targets:
        current = by_key.get(item.target_key)
        if current is None or priority(item) >= priority(current):
            by_key[item.target_key] = item
    return tuple(by_key[key] for key in sorted(by_key))


def collect_verification_targets(
    aggregate: Any,
    existing: ApplicationCursor | None,
) -> tuple[VerificationSweepTarget, ...]:
    all_targets = _all_binding_targets(aggregate)
    current = tuple(
        item
        for item in all_targets
        if next(
            binding
            for binding in aggregate.context_lease.bindings
            if binding.binding_id == item.binding_id
        ).state
        in {"valid", "dirty"}
    )
    by_key = {item.target_key: item for item in current}
    current_lineages = {item.lineage_key for item in current}
    if (
        existing is not None
        and isinstance(existing.payload, VerificationSweepCursorPayload)
    ):
        existing_keys = set(existing.payload.target_keys)
        for item in all_targets:
            if item.target_key not in existing_keys:
                continue
            if (
                item.lineage_key in current_lineages
                and item.target_key not in by_key
            ):
                continue
            by_key.setdefault(item.target_key, item)
    return tuple(by_key[key] for key in sorted(by_key))


def verification_sweep_cursor(aggregate: Any) -> ApplicationCursor | None:
    return next(
        (
            item
            for item in aggregate.application_cursors
            if item.cursor_kind == VERIFICATION_SWEEP_CURSOR_KIND
            and isinstance(item.payload, VerificationSweepCursorPayload)
            and item.state != "closed"
        ),
        None,
    )


def prepare_verification_sweep(
    declaration: CheckpointDeclaration,
    aggregate: Any,
) -> tuple[
    ApplicationCursor | None,
    tuple[VerificationSweepTarget, ...],
    frozenset[str],
]:
    if declaration.checkpoint_type != "verify":
        return None, (), frozenset()
    existing = verification_sweep_cursor(aggregate)
    targets = collect_verification_targets(aggregate, existing)
    if not targets and existing is None:
        return None, (), frozenset()
    refs = tuple(item.ref for item in targets)
    def normalized_objects(values: Any) -> list[Any]:
        normalized = [
            item.to_dict() if hasattr(item, "to_dict") else item
            for item in values
        ]
        return sorted(normalized, key=_canonical_json)

    # This is the complete verification-requirement fence, not merely the
    # task entity scope.  Any declaration field that can add/remove a Route,
    # change a consumption obligation, or alter a completion judgment resets
    # persisted proofs even when the authority target snapshot is unchanged.
    scope_digest = sha256_text(
        _canonical_json(
            {
                "applicability_scope": applicability_scope_digest(
                    declaration_applicability_scope(declaration)
                ),
                "context_needs": sorted(
                    {item.casefold() for item in declaration.context_needs}
                ),
                "capabilities": sorted(
                    {
                        item.casefold()
                        for item in declaration.consumption_request.capabilities
                    }
                ),
                "subject_mode": (
                    declaration.consumption_request.subject_mode
                ),
                "mode_commands": normalized_objects(
                    declaration.consumption_request.mode_commands
                ),
                "work_focus_selectors": normalized_objects(
                    declaration.consumption_request.work_focus_selectors
                ),
                "team_method_focus": (
                    declaration.consumption_request.team_method_focus.to_dict()
                ),
                "uncertainties": sorted(
                    {item.casefold() for item in declaration.uncertainties}
                ),
                "known_evidence": normalized_objects(
                    declaration.known_evidence
                ),
                "reported_conflicts": normalized_objects(
                    declaration.reported_conflicts
                ),
                "completion_claims": canonical_completion_claims(
                    declaration.completion_claims
                ),
            }
        )
    )
    snapshot_digest = verification_sweep_snapshot_digest(refs)
    existing_payload = (
        existing.payload
        if existing is not None
        and existing.state == "active"
        and isinstance(existing.payload, VerificationSweepCursorPayload)
        else None
    )
    same_requirement = bool(
        existing_payload is not None
        and existing_payload.task_generation == aggregate.task_generation
        and existing_payload.scope_digest == scope_digest
    )
    same_snapshot = bool(
        same_requirement
        and existing_payload is not None
        and existing_payload.snapshot_digest == snapshot_digest
        and existing_payload.targets == refs
    )
    # Closing or pausing one independently identified target must not erase
    # proofs for targets that remain unchanged. Additions and replacements are
    # deliberately excluded because they require a new complete snapshot.
    targets_removed_only = bool(
        same_requirement
        and existing_payload is not None
        and {item.target_key for item in refs}
        < set(existing_payload.target_keys)
    )
    reusable = same_snapshot or targets_removed_only
    target_by_key = {item.target_key: item for item in targets}
    verified_proofs = (
        tuple(
            item
            for item in existing.payload.verified_policy_proofs
            if item.target_key in target_by_key
            and not target_by_key[item.target_key].requires_revalidation
        )
        if reusable and existing is not None
        else ()
    )
    project_context_position = (
        existing.payload.project_context_position
        if reusable and existing is not None
        else 0
    )
    design_position = (
        existing.payload.design_position
        if reusable and existing is not None
        else 0
    )
    professional_lens_position = (
        existing.payload.professional_lens_position
        if reusable and existing is not None
        else 0
    )
    payload = VerificationSweepCursorPayload(
        task_generation=aggregate.task_generation,
        scope_digest=scope_digest,
        snapshot_digest=snapshot_digest,
        targets=refs,
        verified_policy_proofs=verified_proofs,
        project_context_position=project_context_position,
        design_position=design_position,
        professional_lens_position=professional_lens_position,
    )
    cursor = ApplicationCursor(
        cursor_id=(
            existing.cursor_id
            if existing is not None
            else stable_id(
                "cursor",
                f"{aggregate.task_id}:{aggregate.task_generation}:verification_sweep",
            )
        ),
        cursor_kind=VERIFICATION_SWEEP_CURSOR_KIND,
        state="active",
        payload=payload,
    )
    return cursor, targets, frozenset(payload.pending_target_keys)


def advance_verification_sweep(
    cursor: ApplicationCursor,
    proofs: tuple[VerificationPolicyProof, ...],
    *,
    drop_target_keys: frozenset[str] = frozenset(),
) -> ApplicationCursor:
    if not isinstance(cursor.payload, VerificationSweepCursorPayload):
        raise ValueError("verification_sweep_cursor_payload_required")
    allowed = set(cursor.payload.target_keys)
    pending = set(cursor.payload.pending_target_keys)
    proof_keys = tuple(item.target_key for item in proofs)
    if len(proof_keys) != len(set(proof_keys)):
        raise ValueError("verification_sweep_advancement_duplicate")
    if not set(proof_keys).issubset(pending):
        raise ValueError("verification_sweep_advancement_not_pending")
    if not set(drop_target_keys).issubset(allowed):
        raise ValueError("verification_sweep_drop_target_unknown")
    by_key = {
        item.target_key: item
        for item in (*cursor.payload.verified_policy_proofs, *proofs)
        if item.target_key in allowed
        and item.target_key not in drop_target_keys
    }
    verified_proofs = tuple(
        by_key[item.target_key]
        for item in cursor.payload.targets
        if item.target_key in by_key
    )
    return replace(
        cursor,
        state="active",
        payload=replace(
            cursor.payload,
            verified_policy_proofs=verified_proofs,
        ),
    )


def verification_policy_proof(
    target_key: str,
    envelope: ConsumptionEnvelope,
    binding: EvidenceBinding,
) -> VerificationPolicyProof:
    payload = envelope.payload
    claims = ()
    if isinstance(payload, EvidenceClaimsPayload):
        claims = payload.claims
    elif isinstance(payload, ProfessionalLensViewPayload):
        claims = payload.method_claims
    if binding.binding_id not in envelope.evidence_binding_ids:
        raise VerificationPolicyProofBindingError(
            "verification_policy_binding_not_in_envelope"
        )
    for claim in claims:
        expected_ref = evidence_claim_ref(
            binding.exact_selector,
            binding.fragment_locator,
            claim.claim,
            claim.comparison_key,
            claim.semantic_value,
        )
        if claim.evidence_claim_ref != expected_ref:
            raise VerificationPolicyProofBindingError(
                "verification_policy_claim_binding_mismatch"
            )
    if len(claims) > 16:
        raise ValueError("verification_policy_proof_claims_too_many")
    if len(envelope.must_not_claim) > 64:
        raise ValueError("verification_policy_proof_boundaries_too_many")
    return VerificationPolicyProof(
        target_key=target_key,
        profile_id=envelope.profile_id,
        freshness=envelope.freshness,
        claims=tuple(
            VerificationPolicyClaim(
                role=item.role,
                comparison_key=item.comparison_key,
                semantic_value=item.semantic_value,
                must_not_claim=item.must_not_claim,
            )
            for item in claims
        ),
        envelope_boundaries=envelope.must_not_claim,
    )


def verification_official_conflict_target_keys(
    proofs: tuple[VerificationPolicyProof, ...],
) -> frozenset[str]:
    comparable: dict[
        str, list[tuple[VerificationPolicyProof, VerificationPolicyClaim]]
    ] = {}
    for proof in proofs:
        if (
            proof.profile_id not in _OFFICIAL_POLICY_PROFILES
            or proof.freshness != "current"
        ):
            continue
        for claim in proof.claims:
            if (
                claim.role not in {"historical", "unverified"}
                and claim.comparison_key
                and claim.semantic_value
            ):
                comparable.setdefault(claim.comparison_key, []).append(
                    (proof, claim)
                )
    conflicts: set[str] = set()
    for values in comparable.values():
        semantic_values = {
            claim.semantic_value.casefold().strip()
            for _proof, claim in values
        }
        if len(semantic_values) > 1:
            conflicts.update(proof.target_key for proof, _claim in values)
    return frozenset(conflicts)


def verification_lens_conflict_target_keys(
    proofs: tuple[VerificationPolicyProof, ...],
) -> frozenset[str]:
    official: dict[str, set[str]] = {}
    lens: list[tuple[VerificationPolicyProof, VerificationPolicyClaim]] = []
    for proof in proofs:
        for claim in proof.claims:
            if (
                proof.freshness != "current"
                or claim.role in {"historical", "unverified"}
                or not claim.comparison_key
                or not claim.semantic_value
            ):
                continue
            if proof.profile_id in _OFFICIAL_POLICY_PROFILES:
                official.setdefault(claim.comparison_key, set()).add(
                    claim.semantic_value.casefold().strip()
                )
            elif proof.profile_id == "user_professional_lens.v1":
                lens.append((proof, claim))
    return frozenset(
        proof.target_key
        for proof, claim in lens
        if claim.comparison_key in official
        and claim.semantic_value.casefold().strip()
        not in official[claim.comparison_key]
    )


def _stem(token: str) -> str:
    if len(token) > 5 and token.endswith("ies"):
        return token[:-3] + "y"
    for suffix in ("ing", "ed", "es", "s"):
        if len(token) > len(suffix) + 3 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def _semantic_tokens(value: str) -> frozenset[str]:
    normalized = value.casefold()
    tokens = {_stem(item) for item in _LATIN_OR_NUMBER.findall(normalized)}
    for run in _CJK_RUN.findall(normalized):
        tokens.add(run)
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(
                run[index : index + 2] for index in range(len(run) - 1)
            )
    return frozenset(item for item in tokens if item)


def verification_completion_conflicts(
    proofs: tuple[VerificationPolicyProof, ...],
    completion_claims: tuple[str, ...],
) -> tuple[str, frozenset[str]]:
    status = ""
    conflicting: set[str] = set()
    for proof in proofs:
        boundaries = [
            (boundary, claim.role)
            for claim in proof.claims
            for boundary in claim.must_not_claim
        ]
        boundaries.extend(
            (boundary, "reference")
            for boundary in proof.envelope_boundaries
        )
        for completion_claim in completion_claims:
            claim_tokens = _semantic_tokens(completion_claim)
            for boundary, role in boundaries:
                specific = _semantic_tokens(boundary).difference(
                    _BOUNDARY_GENERIC
                )
                overlap = claim_tokens.intersection(specific)
                material = any(len(item) >= 5 for item in overlap) or (
                    len(overlap) >= 2
                )
                if not specific or not material:
                    continue
                conflicting.add(proof.target_key)
                if (
                    role == "must_follow"
                    or proof.profile_id == "user_professional_lens.v1"
                ):
                    status = "blocked"
                elif not status:
                    status = "incomplete"
    return status, frozenset(conflicting)


def ordered_pending_sweep_targets(
    cursor: ApplicationCursor,
    targets: tuple[VerificationSweepTarget, ...],
    route_scope: str,
) -> tuple[VerificationSweepTarget, ...]:
    if not isinstance(cursor.payload, VerificationSweepCursorPayload):
        return ()
    pending = set(cursor.payload.pending_target_keys)
    route_targets = tuple(
        item
        for item in targets
        if item.route_scope == route_scope
    )
    if not route_targets:
        return ()
    position = cursor.payload.route_position(route_scope) % len(route_targets)
    rotated = (*route_targets[position:], *route_targets[:position])
    values = tuple(
        item
        for item in rotated
        if item.target_key in pending
    )
    return values


def rotate_verification_sweep(
    cursor: ApplicationCursor,
    dispatched_by_route: dict[str, tuple[str, ...]],
) -> ApplicationCursor:
    if not isinstance(cursor.payload, VerificationSweepCursorPayload):
        raise ValueError("verification_sweep_cursor_payload_required")

    def next_position(route_scope: str) -> int:
        route_targets = tuple(
            item.target_key
            for item in cursor.payload.targets
            if item.route_scope == route_scope
        )
        dispatched = dispatched_by_route.get(route_scope, ())
        if not route_targets or not dispatched:
            return cursor.payload.route_position(route_scope)
        last = dispatched[-1]
        if last not in route_targets:
            return cursor.payload.route_position(route_scope)
        return (route_targets.index(last) + 1) % len(route_targets)

    return replace(
        cursor,
        payload=replace(
            cursor.payload,
            project_context_position=next_position(PROJECT_CONTEXT_ROUTE),
            design_position=next_position(DESIGN_ROUTE),
            professional_lens_position=next_position(
                PROFESSIONAL_LENS_ROUTE
            ),
        ),
    )


def pending_sweep_targets_for_route(
    aggregate: Any,
    route_scope: str,
) -> frozenset[str]:
    cursor = verification_sweep_cursor(aggregate)
    if cursor is None or not isinstance(
        cursor.payload, VerificationSweepCursorPayload
    ):
        return frozenset()
    pending = set(cursor.payload.pending_target_keys)
    return frozenset(
        item.target_key
        for item in cursor.payload.targets
        if item.route_scope == route_scope and item.target_key in pending
    )


__all__ = [
    "DESIGN_ROUTE",
    "PROFESSIONAL_LENS_ROUTE",
    "PROJECT_CONTEXT_ROUTE",
    "VERIFICATION_SWEEP_CURSOR_KIND",
    "VERIFICATION_SWEEP_ROUTES",
    "VerificationPolicyProofBindingError",
    "VerificationSweepTarget",
    "advance_verification_sweep",
    "canonical_completion_claims",
    "collect_verification_targets",
    "ordered_pending_sweep_targets",
    "pending_sweep_targets_for_route",
    "prepare_verification_sweep",
    "professional_lens_semantic_key",
    "rotate_verification_sweep",
    "verification_completion_conflicts",
    "verification_lens_conflict_target_keys",
    "verification_official_conflict_target_keys",
    "verification_policy_proof",
    "verification_sweep_cursor",
    "verification_target_key",
]
