from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, TYPE_CHECKING

from shared_context.contracts.utils import sha256_text

from ..domain.consumption_envelope import (
    EvidenceClaim,
    EvidenceClaimsPayload,
    ProfessionalLensViewPayload,
    WorkApplicationViewPayload,
)
from ..domain.application_cursor import VerificationSweepCursorPayload
from ..domain.verification_outcome import (
    VerificationOutcome,
    merge_verification_outcomes,
)
from ..domain.notification_decision import NotificationOpportunity
from .contracts import CheckpointDeclaration
from .task_scope import (
    declaration_applicability_scope,
    declaration_entity_fingerprint,
)

if TYPE_CHECKING:
    from ..domain.task_aggregate import AssistTaskAggregate
    from .consumption_kernel import KernelDecision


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


def _intent_fingerprint(declaration: CheckpointDeclaration) -> str:
    return sha256_text(
        _canonical_json(
            {
                "goal": declaration.task_understanding.goal,
                "output_target": declaration.consumption_request.output_target,
            }
        )
    )


def _entity_fingerprint(declaration: CheckpointDeclaration) -> str:
    return declaration_entity_fingerprint(declaration)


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
            continue
        tokens.update(run[index : index + 2] for index in range(len(run) - 1))
    return frozenset(item for item in tokens if item)


def _flatten_text(value: Any) -> str:
    if isinstance(value, Mapping):
        return " ".join(
            _flatten_text(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        )
    if isinstance(value, (list, tuple, set, frozenset)):
        return " ".join(_flatten_text(item) for item in value)
    return str(value or "")


def _claims(decision: "KernelDecision") -> tuple[tuple[EvidenceClaim, str], ...]:
    values: list[tuple[EvidenceClaim, str]] = []
    for envelope in decision.envelopes:
        payload = envelope.payload
        if isinstance(payload, EvidenceClaimsPayload):
            values.extend((item, envelope.profile_id) for item in payload.claims)
        elif isinstance(payload, ProfessionalLensViewPayload):
            values.extend((item, envelope.profile_id) for item in payload.method_claims)
    return tuple(values)


@dataclass(frozen=True)
class CompletionVerificationDecision:
    outcome: VerificationOutcome
    policy_signals: tuple[NotificationOpportunity, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.outcome, VerificationOutcome):
            raise ValueError("completion_verification_outcome_invalid")
        if not isinstance(self.policy_signals, (list, tuple)) or any(
            not isinstance(item, NotificationOpportunity)
            for item in self.policy_signals
        ):
            raise ValueError("completion_verification_policy_signals_invalid")
        object.__setattr__(self, "policy_signals", tuple(self.policy_signals))


def _prohibited_claim_outcome(
    completion_claims: Iterable[str],
    decision: "KernelDecision",
) -> tuple[VerificationOutcome | None, NotificationOpportunity | None]:
    boundaries: list[tuple[str, str, str]] = []
    for evidence_claim, profile_id in _claims(decision):
        boundaries.extend(
            (item, evidence_claim.role, profile_id)
            for item in evidence_claim.must_not_claim
        )
    for envelope in decision.envelopes:
        boundaries.extend(
            (item, "reference", envelope.profile_id)
            for item in envelope.must_not_claim
        )

    for completion_claim in completion_claims:
        claim_tokens = _semantic_tokens(completion_claim)
        for boundary, role, profile_id in boundaries:
            specific = _semantic_tokens(boundary).difference(_BOUNDARY_GENERIC)
            overlap = claim_tokens.intersection(specific)
            # One long domain token or two independent compact tokens is a
            # material collision.  Generic "completed/verified" wording is
            # deliberately removed: a Completion Gate may independently
            # attest completion even though a Rule card cannot.
            material = any(len(item) >= 5 for item in overlap) or len(overlap) >= 2
            if not specific or not material:
                continue
            status = (
                "blocked"
                if role == "must_follow"
                or profile_id == "user_professional_lens.v1"
                else "incomplete"
            )
            return (
                VerificationOutcome(
                    status,
                    ("checkpoint.completion_claim_forbidden",),
                ),
                NotificationOpportunity(
                    notice_key=sha256_text(
                        _canonical_json(
                            {
                                "kind": "safety_boundary",
                                "completion_claim": completion_claim,
                                "boundary": boundary,
                                "role": role,
                                "profile_id": profile_id,
                            }
                        )
                    ),
                    notice_kind="safety_boundary",
                    message=(
                        "当前完成声明触及已加载证据的明确使用边界，"
                        "必须先修正声明或补充验证依据。"
                    ),
                ),
            )
    return None, None


def _required_binding_ids(decision: "KernelDecision") -> frozenset[str]:
    values = {
        binding_id
        for envelope in decision.envelopes
        for binding_id in envelope.evidence_binding_ids
    }
    for mode in decision.modes:
        if mode.state in {"active", "dirty", "paused"}:
            values.update(mode.evidence_binding_ids)
    for cursor in decision.cursors:
        if cursor.state not in {"active", "dirty", "paused"}:
            continue
        values.update(
            getattr(cursor.payload, "work_item_binding_ids", ())
        )
    return frozenset(values)


def _scope_outcomes(
    declaration: CheckpointDeclaration,
    aggregate: "AssistTaskAggregate",
    decision: "KernelDecision",
) -> tuple[VerificationOutcome, ...]:
    outcomes: list[VerificationOutcome] = []
    if aggregate.intent_fingerprint and (
        aggregate.intent_fingerprint != _intent_fingerprint(declaration)
    ):
        outcomes.append(
            VerificationOutcome(
                "incomplete", ("checkpoint.intent_scope_changed",)
            )
        )
    if aggregate.entity_fingerprint and (
        aggregate.entity_fingerprint != _entity_fingerprint(declaration)
    ):
        outcomes.append(
            VerificationOutcome(
                "incomplete", ("checkpoint.entity_scope_changed",)
            )
        )

    uncovered_needs = set(declaration.context_needs).difference(
        decision.lease.covered_context_types
    )
    if uncovered_needs:
        outcomes.append(
            VerificationOutcome(
                "incomplete", ("checkpoint.context_need_not_leased",)
            )
        )

    if decision.lease.state == "dirty":
        outcomes.append(
            VerificationOutcome(
                "incomplete", ("checkpoint.lease_revalidation_required",)
            )
        )
    elif decision.lease.state in {"invalid", "closed"}:
        outcomes.append(
            VerificationOutcome(
                "unavailable", ("checkpoint.lease_unavailable",)
            )
        )

    bindings = {item.binding_id: item for item in decision.lease.bindings}
    if any(
        binding_id not in bindings
        or bindings[binding_id].state != "valid"
        for binding_id in _required_binding_ids(decision)
    ):
        outcomes.append(
            VerificationOutcome(
                "unavailable", ("checkpoint.evidence_binding_unavailable",)
            )
        )

    if any(item.state in {"dirty", "paused"} for item in decision.modes):
        outcomes.append(
            VerificationOutcome(
                "unavailable", ("checkpoint.mode_revalidation_required",)
            )
        )
    if any(
        isinstance(item.payload, VerificationSweepCursorPayload)
        and item.state != "closed"
        and (
            item.state in {"dirty", "paused"}
            or not item.payload.complete
        )
        for item in decision.cursors
    ):
        outcomes.append(
            VerificationOutcome(
                "incomplete",
                ("checkpoint.verification_continuation_pending",),
            )
        )
    return tuple(outcomes)


def _completion_gate_outcome(
    declaration: CheckpointDeclaration,
    decision: "KernelDecision",
) -> VerificationOutcome:
    explicit_work_scope = bool(
        declaration.consumption_request.work_focus_selectors
        or {
            "work_context",
            "work_progress",
            "scope_and_assignment",
            "dependencies",
            "blockers",
            "acceptance_requirements",
            "verification_requirements",
            "completion_gate",
        }.intersection(declaration.context_needs)
    )
    current_scope = declaration_applicability_scope(declaration)
    applicable_progress_binding = any(
        item.route_scope == "public_project_work_progress"
        and item.state in {"valid", "dirty"}
        and item.applicability_scope == current_scope
        for item in decision.lease.bindings
    )
    public_work_in_scope = bool(
        explicit_work_scope
        or applicable_progress_binding
        or any(
            item.profile_id == "public_work.v1"
            for item in decision.envelopes
        )
    )
    if not public_work_in_scope:
        verification_profiles = {
            envelope.profile_id for envelope in decision.envelopes
        }
        verification_profiles.update(
            proof.profile_id
            for cursor in decision.cursors
            if isinstance(cursor.payload, VerificationSweepCursorPayload)
            for proof in cursor.payload.verified_policy_proofs
        )
        if (
            any(claim.strip() for claim in declaration.completion_claims)
            and verification_profiles == {"user_professional_lens.v1"}
        ):
            # A Professional Lens proves that the selected method card is
            # readable and current.  It can constrain how work is performed,
            # but it is not evidence that the user's implementation claim is
            # true.  Keep the task open when it is the only route revalidated.
            return VerificationOutcome(
                "incomplete",
                ("checkpoint.professional_lens_cannot_attest_completion",),
            )
        # A Work Package Completion Gate is authoritative only for work that
        # actually entered the Progress plane.  Project rules, design
        # constraints, and a Professional Lens still have to revalidate their
        # own boundaries, but they must not create an impossible dependency
        # on an unrelated public-project record.
        return VerificationOutcome(
            "not_applicable", ("checkpoint.public_work_not_in_scope",)
        )
    gate_passed = "public_work.completion_gate_passed" in set(
        decision.verification_outcome.reasons
    )
    if not gate_passed:
        return VerificationOutcome(
            "incomplete", ("checkpoint.completion_gate_missing",)
        )

    explicit_focus = {
        item.object_id
        for item in declaration.consumption_request.work_focus_selectors
    }
    if not explicit_focus:
        return VerificationOutcome(
            "passed", ("checkpoint.completion_claims_authority_verified",)
        )

    observed: set[str] = set()
    for binding in decision.lease.bindings:
        if (
            binding.route_scope == "public_project_work_progress"
            and binding.state == "valid"
        ):
            observed.add(_flatten_text(binding.exact_selector).casefold())
    for envelope in decision.envelopes:
        if not isinstance(envelope.payload, WorkApplicationViewPayload):
            continue
        for item in envelope.payload.items:
            observed.add(
                " ".join(
                    (
                        item.title,
                        item.summary,
                        _flatten_text(item.exact_selector or {}),
                    )
                ).casefold()
            )
    if any(
        not any(focus.casefold() in evidence for evidence in observed)
        for focus in explicit_focus
    ):
        return VerificationOutcome(
            "incomplete", ("checkpoint.completion_gate_focus_mismatch",)
        )
    return VerificationOutcome(
        "passed", ("checkpoint.completion_claims_authority_verified",)
    )


def evaluate_completion_verification(
    declaration: CheckpointDeclaration,
    aggregate: "AssistTaskAggregate",
    decision: "KernelDecision",
) -> CompletionVerificationDecision:
    """Apply the task-level Completion Claim Gate after Route verification.

    Route outcomes prove that authoritative resources can be read and that
    their own machine state is current.  This policy performs the separate
    task-level judgment: the declaration still matches the leased task scope,
    every stateful dependency is revalidated, no completion claim crosses an
    evidence boundary, and an authoritative Public Work Completion Gate
    attests the claimed completion.  A Professional Lens can constrain this
    check but can never supply the attestation by itself.
    """

    if declaration.checkpoint_type != "verify":
        return CompletionVerificationDecision(
            VerificationOutcome.not_applicable()
        )
    outcomes: list[VerificationOutcome] = [decision.verification_outcome]
    policy_signals: list[NotificationOpportunity] = []
    outcomes.extend(_scope_outcomes(declaration, aggregate, decision))
    prohibited, safety_signal = _prohibited_claim_outcome(
        declaration.completion_claims, decision
    )
    if prohibited is not None:
        outcomes.append(prohibited)
    if safety_signal is not None:
        policy_signals.append(safety_signal)
    outcomes.append(_completion_gate_outcome(declaration, decision))
    outcome = merge_verification_outcomes(
        outcomes,
        default=VerificationOutcome(
            "incomplete", ("checkpoint.verification_evidence_missing",)
        ),
    )
    if outcome.status != "passed":
        blocking_reasons = tuple(
            item
            for item in outcome.reasons
            if not item.endswith("_passed")
            and not item.endswith(".verification_sweep_cached")
        )
        policy_signals.append(
            NotificationOpportunity(
                notice_key=sha256_text(
                    _canonical_json(
                        {
                            "kind": "completion_gate",
                            "task_id": declaration.task_id,
                            "task_generation": declaration.task_generation,
                            "completion_claims": declaration.completion_claims,
                            "outcome": {
                                "status": outcome.status,
                                "blocking_reasons": blocking_reasons,
                            },
                            "evidence_state": {
                                "lease": decision.lease.to_dict(),
                                "modes": [
                                    item.to_dict() for item in decision.modes
                                ],
                                "cursors": [
                                    item.to_dict() for item in decision.cursors
                                ],
                            },
                        }
                    )
                ),
                notice_kind="completion_gate",
                message=(
                    "当前完成声明被权威冲突或门禁阻断，不能作为已完成结果交付。"
                    if outcome.status == "blocked"
                    else "当前完成声明尚未通过证据与门禁复核，不能作为已完成结果交付。"
                ),
            )
        )
    return CompletionVerificationDecision(
        outcome=outcome,
        policy_signals=tuple(
            {item.notice_key: item for item in policy_signals}.values()
        ),
    )


__all__ = [
    "CompletionVerificationDecision",
    "evaluate_completion_verification",
]
