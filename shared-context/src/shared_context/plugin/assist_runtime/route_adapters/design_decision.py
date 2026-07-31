from __future__ import annotations

import re
from typing import Any, Mapping

from shared_context.contracts.utils import stable_id

from ..application.contracts import CheckpointDeclaration
from ..application.verification_sweep import (
    pending_sweep_targets_for_route,
)
from ..domain.consumption_envelope import (
    ActionGuidance,
    ConflictFact,
    ConflictItem,
    ConflictViewPayload,
    ConsumptionEnvelope,
    EvidenceClaim,
    EvidenceClaimsPayload,
    evidence_claim_ref,
)
from ..domain.verification_outcome import (
    VerificationOutcome,
    merge_verification_outcomes,
)
from ..ports.consumption import ExactReadPort
from ..profiles.consumption_profiles import DESIGN_DECISION_PROFILE
from .base import (
    AdapterInput,
    AdapterResult,
    BaseRouteAdapter,
    MatchResult,
    VerificationSweepAdvance,
)
from .shared import (
    applies_to,
    AUTHORITATIVE_READ_STATUSES,
    authority_permission_signal,
    authority_result_terminal,
    authoritative_read_outcome,
    binding_source_applicability,
    candidate_applicability,
    candidate_claim_semantics,
    candidate_covers_declaration_scope,
    candidate_kind,
    candidate_metadata,
    candidate_route,
    candidate_selector,
    candidate_title,
    capability_for,
    canonical_json,
    compact_claim,
    exact_selector_already_known,
    existing_binding_for_candidate,
    is_recalled_current_candidate,
    is_revalidation_candidate,
    make_binding,
    make_claim,
    read_claim,
    same_window_echo,
    selector_digest,
    source_bound_context_types,
)


DESIGN_CONTEXT_NEEDS = frozenset(
    {
        "design_rationale",
        "current_design",
        "design_history",
        "abandoned_directions",
        "stable_protocols",
    }
)
DESIGN_TERMS = ("设计", "方案", "架构", "为什么", "历史原因", "rationale", "design", "architecture")


def _design_binding_context_types(
    candidate: Mapping[str, Any],
    read: Mapping[str, Any],
    kind: str,
    *,
    defaults: tuple[str, ...] = (),
) -> tuple[str, ...]:
    return source_bound_context_types(
        candidate,
        read,
        allowed=DESIGN_CONTEXT_NEEDS,
        defaults=defaults,
    )


_CURRENT_DESIGN_ROLES = frozenset({"current_spec", "subsystem_spec"})
_HISTORICAL_DESIGN_STATES = frozenset(
    {"superseded", "historical", "archived", "abandoned"}
)
_HISTORICAL_DOCUMENT_ROLES = frozenset(
    {"historical", "archive", "superseded_spec", "abandoned_direction"}
)


def _classification_value(
    source: Mapping[str, Any], *keys: str
) -> str:
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().casefold()
    return ""


def _design_authority_classification(
    *,
    kind: str,
    candidate: Mapping[str, Any],
    read: Mapping[str, Any],
) -> tuple[str, str, bool, bool]:
    """Classify only from this exact authority read.

    Recall candidates and their metadata are discovery hints.  They may
    contradict an exact read (which is a fail-closed conflict), but they may
    never fill a classification field omitted by the authority response.
    """

    metadata = candidate_metadata(candidate)
    lifecycle = _classification_value(
        read,
        "lifecycle_state",
        "design_lifecycle_state",
    )
    document_role = _classification_value(
        read,
        "document_role",
        "design_document_role",
    )
    candidate_lifecycle_values = {
        value
        for source in (candidate, metadata)
        if (
            value := _classification_value(
                source,
                "lifecycle_state",
                "design_lifecycle_state",
            )
        )
    }
    candidate_role_values = {
        value
        for source in (candidate, metadata)
        if (
            value := _classification_value(
                source,
                "document_role",
                "design_document_role",
            )
        )
    }
    conflict = (
        len(candidate_lifecycle_values) > 1
        or len(candidate_role_values) > 1
        or (
            bool(lifecycle)
            and any(
                value != lifecycle for value in candidate_lifecycle_values
            )
        )
        or (
            bool(document_role)
            and any(
                value != document_role for value in candidate_role_values
            )
        )
    )

    if kind == "design_evolution":
        evolution_conflict = conflict or lifecycle == "current" or (
            document_role in _CURRENT_DESIGN_ROLES
        )
        if evolution_conflict:
            return "unverified", "unverified", False, True
        return "historical", "historical", False, False

    exact_pair_conflict = (
        lifecycle == "current"
        and bool(document_role)
        and document_role not in _CURRENT_DESIGN_ROLES
    ) or (
        document_role in _CURRENT_DESIGN_ROLES
        and bool(lifecycle)
        and lifecycle != "current"
    )
    conflict = conflict or exact_pair_conflict

    current = (
        lifecycle == "current"
        and document_role in _CURRENT_DESIGN_ROLES
        and not conflict
    )
    if current:
        role = "must_follow"
        freshness = "current"
    elif (
        lifecycle in _HISTORICAL_DESIGN_STATES
        or document_role in _HISTORICAL_DOCUMENT_ROLES
    ):
        role = "historical"
        freshness = "historical"
    else:
        role = "unverified"
        freshness = "unverified"

    if conflict:
        return "unverified", "unverified", False, True
    return role, freshness, current, False


class DesignDecisionAdapter(BaseRouteAdapter):
    profile = DESIGN_DECISION_PROFILE
    query_kind = "resource_recall"

    def __init__(self, exact_read: ExactReadPort) -> None:
        self._exact_read = exact_read

    @staticmethod
    def _clauses(value: str) -> tuple[str, ...]:
        result: list[str] = []
        for item in re.split(r"[\n。！？；.!?;]+", value):
            selected = " ".join(item.split()).strip()
            if selected and selected not in result:
                result.append(selected)
        return tuple(result)

    @classmethod
    def _revision_delta(
        cls, previous: str, current: str
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        previous_values = cls._clauses(previous)
        current_values = cls._clauses(current)
        previous_keys = {item.casefold() for item in previous_values}
        current_keys = {item.casefold() for item in current_values}
        added = tuple(
            item for item in current_values if item.casefold() not in previous_keys
        )
        removed = tuple(
            item for item in previous_values if item.casefold() not in current_keys
        )
        return added[:12], removed[:12]

    @staticmethod
    def _reported_conflicts_for(
        declaration: CheckpointDeclaration, binding_id: str
    ) -> tuple[Any, ...]:
        return tuple(
            item
            for item in declaration.reported_conflicts
            if item.authoritative_binding_id == binding_id
        )

    @classmethod
    def _compile_reported_conflicts(
        cls,
        *,
        declaration: CheckpointDeclaration,
        binding: Any,
        authoritative_claim: EvidenceClaim,
        title: str,
    ) -> tuple[
        tuple[ConsumptionEnvelope, ...],
        tuple[dict[str, Any], ...],
        tuple[dict[str, Any], ...],
    ]:
        envelopes: list[ConsumptionEnvelope] = []
        conflicts: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        normalized_authority = " ".join(
            authoritative_claim.claim.split()
        ).casefold()
        rebuilt_ref = evidence_claim_ref(
            binding.exact_selector,
            binding.fragment_locator,
            authoritative_claim.claim,
            authoritative_claim.comparison_key,
            authoritative_claim.semantic_value,
        )
        for report in cls._reported_conflicts_for(
            declaration, binding.binding_id
        ):
            reported_claim = " ".join(
                report.authoritative_claim.split()
            ).strip()
            if (
                rebuilt_ref != authoritative_claim.evidence_claim_ref
                or report.authoritative_evidence_claim_ref
                != authoritative_claim.evidence_claim_ref
                or reported_claim.casefold() != normalized_authority
            ):
                skipped.append(
                    {
                        "route_scope": cls.profile.route_scope,
                        "reason": "reported_conflict_authority_mismatch",
                        "conflict_key": report.conflict_key,
                    }
                )
                continue
            current_ref = stable_id(
                "claim",
                canonical_json(
                    {
                        "source_ref": report.current_fact.source_ref,
                        "claim": report.current_fact.claim,
                        "content_digest": report.current_fact.content_digest,
                    }
                ),
            )
            current_fact = ConflictFact(
                source_kind="agent_observation",
                source_ref=report.current_fact.source_ref,
                claim=report.current_fact.claim,
                evidence_claim_ref=current_ref,
                content_digest=report.current_fact.content_digest,
            )
            authority_fact = ConflictFact(
                source_kind="evidence_claim",
                source_ref=title,
                claim=reported_claim,
                evidence_claim_ref=authoritative_claim.evidence_claim_ref,
                exact_selector=dict(binding.exact_selector),
                content_digest=binding.content_fence,
            )
            item = ConflictItem(
                conflict_type=report.conflict_type,
                conflict_key=report.conflict_key,
                summary=(
                    f"当前实现事实“{compact_claim(report.current_fact.claim, 700)}”"
                    f"与正式设计“{compact_claim(reported_claim, 700)}”不一致。"
                ),
                current_fact=current_fact,
                authoritative_fact=authority_fact,
                impact=report.impact,
                options=report.options,
                resolution_required="user_direction",
                user_question="当前代码与正式设计不一致，请确认采用哪一处理方向。",
            )
            envelope = ConsumptionEnvelope(
                envelope_id=stable_id(
                    "envelope",
                    f"conflict:{binding.binding_id}:{report.conflict_key}:"
                    f"{report.current_fact.content_digest}",
                ),
                profile_id=cls.profile.profile_id,
                payload_type="conflict_view",
                evidence_binding_ids=(binding.binding_id,),
                capability="compare",
                output_target=declaration.consumption_request.output_target,
                authority_domain=cls.profile.authority_domain,
                freshness="current",
                confidence="high",
                applies_to=applies_to(declaration),
                action_delta="在继续实现或完成声明前，先处理代码与正式设计的冲突。",
                must_not_claim=(
                    "不能静默修改正式设计",
                    "不能把 Agent 报告的代码事实冒充为 Sidecar 独立读取结果",
                ),
                conflict_keys=(report.conflict_key,),
                invalidation_keys=cls.profile.invalidation,
                payload=ConflictViewPayload((item,)),
            )
            envelopes.append(envelope)
            conflicts.append(
                {
                    "route_scope": cls.profile.route_scope,
                    "conflict_key": report.conflict_key,
                    "conflict_type": report.conflict_type,
                    "resolution_required": "user_direction",
                    "message": item.user_question,
                }
            )
        return tuple(envelopes), tuple(conflicts), tuple(skipped)

    def match(self, declaration: CheckpointDeclaration, aggregate: Any) -> MatchResult:
        needs = DESIGN_CONTEXT_NEEDS.intersection(declaration.context_needs)
        text = " ".join(
            (declaration.task_understanding.goal, *declaration.uncertainties)
        ).casefold()
        semantic = any(term.casefold() in text for term in DESIGN_TERMS)
        verify_bindings = declaration.checkpoint_type == "verify" and any(
            item.route_scope == self.profile.route_scope
            and item.state in {"valid", "dirty"}
            for item in aggregate.context_lease.bindings
        )
        verify_sweep_pending = (
            declaration.checkpoint_type == "verify"
            and bool(
                pending_sweep_targets_for_route(
                    aggregate, self.profile.route_scope
                )
            )
        )
        dirty_bindings = declaration.checkpoint_type == "replan" and any(
            item.route_scope == self.profile.route_scope and item.state == "dirty"
            for item in aggregate.context_lease.bindings
        )
        reported_conflict = bool(declaration.reported_conflicts)
        return MatchResult(
            verify_bindings or verify_sweep_pending or dirty_bindings or reported_conflict
            or (declaration.checkpoint_type != "verify" and (bool(needs) or semantic)),
            tuple(sorted(needs))
            or (("completion_revalidation",) if verify_bindings else ())
            or (("dirty_binding_revalidation",) if dirty_bindings else ())
            or (("reported_code_design_conflict",) if reported_conflict else ())
            or (("design_semantic_signal",) if semantic else ()),
        )

    def _design_candidates(self, candidates: tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for item in candidates:
            route_scope = candidate_route(item)
            if candidate_kind(item) in self.profile.resource_kinds and (
                not route_scope or route_scope == self.profile.route_scope
            ):
                result.append(item)
            related = item.get("related_design_resources", [])
            if isinstance(related, list):
                for child in related:
                    if not isinstance(child, Mapping):
                        continue
                    child_value = dict(child)
                    child_route_scope = candidate_route(child_value)
                    if candidate_kind(child_value) in self.profile.resource_kinds and (
                        not child_route_scope
                        or child_route_scope == self.profile.route_scope
                    ):
                        result.append(child_value)
        return result

    def _watched_binding(self, aggregate: Any, resource_id: str) -> Any | None:
        return next(
            (
                item
                for item in aggregate.context_lease.bindings
                if item.route_scope == self.profile.route_scope
                and item.state in {"valid", "dirty"}
                and item.resource_id == resource_id
            ),
            None,
        )

    def consume(self, value: AdapterInput) -> AdapterResult:
        declaration = value.declaration
        bindings: list[Any] = []
        envelopes: list[ConsumptionEnvelope] = []
        skipped: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        outcomes: list[VerificationOutcome] = []
        policy_signals = []
        advancements: list[VerificationSweepAdvance] = []
        seen: set[str] = set()
        read_count = 0
        baselines: dict[
            str, tuple[str, Any, EvidenceClaim, str]
        ] = {}
        advanced_resources: set[str] = set()
        conflict_bindings_checked: set[str] = set()
        superseded_binding_ids: set[str] = set()
        partial_scope_resources: set[str] = set()
        capability = (
            "verify_against"
            if declaration.checkpoint_type == "verify"
            else capability_for(
                declaration,
                self.profile.supported_capabilities,
                "apply",
            )
        )
        design_candidates = []
        for item in self._design_candidates(value.candidates):
            applicable, reason, _ = candidate_applicability(item, declaration)
            if applicable:
                design_candidates.append(item)
                continue
            existing_binding = existing_binding_for_candidate(
                item, value.aggregate
            )
            if existing_binding is not None and existing_binding.state in {
                "valid",
                "dirty",
            }:
                bindings.append(existing_binding.transition("dirty"))
            skipped.append(
                {
                    "route_scope": self.profile.route_scope,
                    "reason": reason,
                    "resource_id": str(item.get("resource_id", "")),
                }
            )
            if declaration.checkpoint_type == "verify":
                outcomes.append(
                    VerificationOutcome(
                        "incomplete",
                        ("design_decision.source_not_applicable",),
                    )
                )
        current_selector_variants: dict[tuple[str, str], set[str]] = {}
        for item in design_candidates:
            resource_id = str(item.get("resource_id", ""))
            selector = candidate_selector(item)
            key = (candidate_kind(item), resource_id)
            recalled_current = is_recalled_current_candidate(item)
            if (
                (not is_revalidation_candidate(item) or recalled_current)
                and resource_id
                and selector
            ):
                current_selector_variants.setdefault(key, set()).add(
                    selector_digest(selector)
                )
        ambiguous_resources = {
            key
            for key, variants in current_selector_variants.items()
            if len(variants) > 1
        }
        unique_candidates: list[dict[str, Any]] = []
        seen_current_selectors: set[tuple[tuple[str, str], str]] = set()
        for item in design_candidates:
            resource_id = str(item.get("resource_id", ""))
            selector = candidate_selector(item)
            key = (candidate_kind(item), resource_id)
            current_candidate = (
                not is_revalidation_candidate(item)
                or is_recalled_current_candidate(item)
            )
            if (
                current_candidate
                and resource_id
                and selector
                and key in ambiguous_resources
            ):
                existing_binding = existing_binding_for_candidate(
                    item, value.aggregate
                )
                if existing_binding is not None and existing_binding.state in {
                    "valid",
                    "dirty",
                }:
                    bindings.append(existing_binding.transition("dirty"))
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "multiple_current_selectors",
                        "resource_id": resource_id,
                    }
                )
                continue
            if current_candidate and resource_id and selector:
                selector_key = (key, selector_digest(selector))
                if selector_key in seen_current_selectors:
                    continue
                seen_current_selectors.add(selector_key)
            unique_candidates.append(item)
        design_candidates = unique_candidates
        incoming_selectors: dict[str, set[str]] = {}
        if capability != "watch_delta":
            for item in design_candidates:
                if (
                    is_revalidation_candidate(item)
                    and not is_recalled_current_candidate(item)
                ):
                    continue
                resource_id = str(item.get("resource_id", ""))
                selector = candidate_selector(item)
                if resource_id and selector:
                    incoming_selectors.setdefault(resource_id, set()).add(
                        selector_digest(selector)
                    )
        for candidate in design_candidates:
            if read_count >= self.profile.max_exact_reads:
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "exact_read_budget_exceeded",
                        "resource_id": str(candidate.get("resource_id", "")),
                    }
                )
                if declaration.checkpoint_type == "verify":
                    outcomes.append(
                        VerificationOutcome(
                            "incomplete",
                            ("design_decision.exact_read_budget_exceeded",),
                        )
                    )
                continue
            resource_id = str(candidate.get("resource_id", ""))
            selector = candidate_selector(candidate)
            existing_binding = existing_binding_for_candidate(
                candidate, value.aggregate
            )
            watched_binding = self._watched_binding(
                value.aggregate, resource_id
            )
            revalidation = is_revalidation_candidate(candidate)
            replacement_selectors = incoming_selectors.get(resource_id, set())
            if (
                revalidation
                and replacement_selectors
                and selector
                and selector_digest(selector) not in replacement_selectors
            ):
                binding_id = str(candidate.get("_assist_binding_id", ""))
                if binding_id:
                    superseded_binding_ids.add(binding_id)
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "selector_superseded_by_recall",
                        "resource_id": resource_id,
                    }
                )
                continue
            if not resource_id or not selector:
                skipped.append({"route_scope": self.profile.route_scope, "reason": "exact_selector_required", "resource_id": resource_id})
                if declaration.checkpoint_type == "verify":
                    outcomes.append(
                        VerificationOutcome(
                            "incomplete", ("design_decision.selector_missing",)
                        )
                    )
                continue
            digest = selector_digest(selector)
            if digest in seen:
                continue
            seen.add(digest)
            if not revalidation and same_window_echo(candidate, declaration):
                skipped.append({"route_scope": self.profile.route_scope, "reason": "same_window_echo", "resource_id": resource_id})
                continue
            if not revalidation and declaration.checkpoint_type != "verify" and exact_selector_already_known(selector, declaration, value.aggregate):
                skipped.append({"route_scope": self.profile.route_scope, "reason": "exact_selector_already_covered", "resource_id": resource_id})
                continue
            read_count += 1
            read = self._exact_read.read(
                resource_id=resource_id,
                exact_selector=selector,
                workspace_path=declaration.workspace_ref.workspace_path,
                operation="summary",
                query="",
            )
            claim_text = read_claim(read)
            read_outcome = authoritative_read_outcome(
                read,
                reason_prefix="design_decision",
                evidence_present=bool(claim_text),
            )
            if declaration.checkpoint_type == "verify":
                outcomes.append(read_outcome)
            if (
                str(read.get("status", "")).casefold()
                not in AUTHORITATIVE_READ_STATUSES
                or not claim_text
                or read_outcome.status == "blocked"
            ):
                skipped.append({"route_scope": self.profile.route_scope, "reason": str(read.get("reason") or read.get("status") or "exact_read_failed"), "resource_id": resource_id})
                permission_signal = authority_permission_signal(
                    read,
                    route_scope=self.profile.route_scope,
                    subject_ref=resource_id,
                )
                if permission_signal is not None:
                    policy_signals.append(permission_signal)
                if existing_binding is not None and existing_binding.state in {"valid", "dirty"}:
                    terminal = read_outcome.status == "blocked" or authority_result_terminal(read)
                    bindings.append(
                        existing_binding.transition("invalid" if terminal else "dirty")
                    )
                if read_outcome.status == "blocked":
                    conflicts.append(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": read_outcome.reasons[0],
                            "resource_id": resource_id,
                        }
                    )
                continue
            kind = candidate_kind(candidate)
            role, freshness, current_default, classification_conflict = (
                _design_authority_classification(
                    kind=kind,
                    candidate=candidate,
                    read=read,
                )
            )
            fragment = "design:exact_summary"
            scope_complete, scope_reason = candidate_covers_declaration_scope(
                candidate,
                declaration,
            )
            covered_context_types = _design_binding_context_types(
                candidate,
                read,
                kind,
                defaults=(("current_design",) if current_default else ()),
            )
            if not current_default:
                covered_context_types = tuple(
                    item
                    for item in covered_context_types
                    if item != "current_design"
                )
            if not scope_complete or classification_conflict:
                covered_context_types = ()
            if classification_conflict:
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "design_authority_classification_conflict",
                        "resource_id": resource_id,
                    }
                )
                if declaration.checkpoint_type == "verify":
                    outcomes.append(
                        VerificationOutcome(
                            "incomplete",
                            (
                                "design_decision.authority_classification_conflict",
                            ),
                        )
                    )
            if not scope_complete:
                partial_scope_resources.add(resource_id)
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "partial_applicability_scope",
                        "scope_dimension": scope_reason.rsplit(":", 1)[-1],
                        "resource_id": resource_id,
                    }
                )
                if declaration.checkpoint_type == "verify":
                    outcomes.append(
                        VerificationOutcome(
                            "incomplete",
                            ("design_decision.partial_applicability_scope",),
                        )
                    )
            binding = make_binding(
                declaration=declaration,
                route_scope=self.profile.route_scope,
                resource_kind=kind,
                resource_id=resource_id,
                covered_context_types=covered_context_types,
                source_applicability=binding_source_applicability(candidate),
                exact_selector=selector,
                fragment_locator=fragment,
                usage_role=role,
                invalidation_keys=self.profile.invalidation,
                existing_binding=(existing_binding if revalidation else None),
            )
            comparison_key, semantic_value = candidate_claim_semantics(
                candidate, read
            )
            claim = make_claim(
                selector=selector,
                fragment_locator=fragment,
                claim=claim_text,
                role=role,
                boundaries=(
                    "current 与 historical 设计不得互相冒充",
                    "代码现状与正式设计冲突时必须披露冲突",
                ),
                must_not_claim=(
                    "历史方案不能作为当前 must-follow 结论",
                    "不能据此声称代码已经符合设计",
                ),
                comparison_key=comparison_key,
                semantic_value=semantic_value,
            )
            if capability == "watch_delta" and watched_binding is not None:
                watched_digest = selector_digest(watched_binding.exact_selector)
                if watched_digest == digest:
                    baselines[resource_id] = (
                        claim_text,
                        binding,
                        claim,
                        candidate_title(candidate),
                    )
                    continue

                baseline = baselines.get(resource_id)
                if baseline is None and read_count < self.profile.max_exact_reads:
                    read_count += 1
                    previous_read = self._exact_read.read(
                        resource_id=resource_id,
                        exact_selector=watched_binding.exact_selector,
                        workspace_path=declaration.workspace_ref.workspace_path,
                        operation="summary",
                        query="",
                    )
                    previous_text = read_claim(previous_read)
                    previous_outcome = authoritative_read_outcome(
                        previous_read,
                        reason_prefix="design_watch_baseline",
                        evidence_present=bool(previous_text),
                    )
                    if (
                        str(previous_read.get("status", "")).casefold()
                        in AUTHORITATIVE_READ_STATUSES
                        and previous_text
                        and previous_outcome.status != "blocked"
                    ):
                        previous_comparison_key, previous_semantic_value = (
                            candidate_claim_semantics(candidate, previous_read)
                        )
                        previous_claim = make_claim(
                            selector=watched_binding.exact_selector,
                            fragment_locator=watched_binding.fragment_locator,
                            claim=previous_text,
                            role=watched_binding.usage_role,
                            boundaries=(
                                "这是 Design Watch 已绑定 revision 的基线",
                                "代码现状与正式设计冲突时必须披露冲突",
                            ),
                            must_not_claim=(
                                "不能据此声称代码已经符合设计",
                            ),
                            comparison_key=previous_comparison_key,
                            semantic_value=previous_semantic_value,
                        )
                        baseline = (
                            previous_text,
                            watched_binding,
                            previous_claim,
                            candidate_title(candidate),
                        )
                        baselines[resource_id] = baseline
                    else:
                        terminal = (
                            previous_outcome.status == "blocked"
                            or authority_result_terminal(previous_read)
                        )
                        bindings.append(
                            watched_binding.transition(
                                "invalid" if terminal else "dirty"
                            )
                        )
                        permission_signal = authority_permission_signal(
                            previous_read,
                            route_scope=self.profile.route_scope,
                            subject_ref=resource_id,
                        )
                        if permission_signal is not None:
                            policy_signals.append(permission_signal)
                if baseline is None:
                    if (
                        declaration.checkpoint_type == "verify"
                        and read_count >= self.profile.max_exact_reads
                    ):
                        outcomes.append(
                            VerificationOutcome(
                                "incomplete",
                                (
                                    "design_decision.exact_read_budget_exceeded",
                                ),
                            )
                        )
                    skipped.append(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": "design_watch_baseline_unavailable",
                            "resource_id": resource_id,
                        }
                    )
                    continue
                previous_text, previous_binding, _, title = baseline
                added, removed = self._revision_delta(previous_text, claim_text)
                advanced_resources.add(resource_id)
                bindings.append(binding)
                if not added and not removed:
                    skipped.append(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": "design_watch_semantically_not_modified",
                            "resource_id": resource_id,
                        }
                    )
                    continue

                delta_claims: list[EvidenceClaim] = [
                    make_claim(
                        selector=selector,
                        fragment_locator=fragment,
                        claim=item,
                        role=role,
                        boundaries=(
                            "这是相对上一已绑定 revision 的新增或变更约束",
                            "代码现状与正式设计冲突时必须披露冲突",
                        ),
                        must_not_claim=("不能据此声称代码已经符合设计",),
                    )
                    for item in added
                ]
                if removed:
                    delta_claims.append(
                        make_claim(
                            selector={
                                "previous": dict(previous_binding.exact_selector),
                                "current": dict(selector),
                            },
                            fragment_locator="design:revision_delta",
                            claim=(
                                "本 revision 已移除或替代旧约束："
                                + "；".join(removed)
                            ),
                            role="reference",
                            boundaries=(
                                "移除项只描述两个 Exact Selector 之间的差异",
                            ),
                            must_not_claim=("被移除的旧约束不能继续作为 current must-follow",),
                        )
                    )
                guidance_steps = tuple(
                    [f"应用新增或变更的设计约束：{item}" for item in added]
                    + [f"停止沿用已移除的旧约束：{item}" for item in removed]
                )
                guidance = ActionGuidance(
                    guidance_id=stable_id(
                        "guidance",
                        f"{previous_binding.binding_id}:{binding.binding_id}",
                    ),
                    guidance_kind="design_delta",
                    steps=guidance_steps,
                    checks=("仅针对本次 revision delta 复核当前实现与计划。",),
                )
                envelopes.append(
                    ConsumptionEnvelope(
                        envelope_id=stable_id(
                            "envelope",
                            f"{previous_binding.binding_id}:{binding.binding_id}:watch_delta",
                        ),
                        profile_id=self.profile.profile_id,
                        payload_type=self.profile.payload_type,
                        evidence_binding_ids=(
                            previous_binding.binding_id,
                            binding.binding_id,
                        ),
                        capability="watch_delta",
                        output_target=declaration.consumption_request.output_target,
                        authority_domain=self.profile.authority_domain,
                        freshness=freshness,
                        confidence="high",
                        applies_to=applies_to(declaration),
                        action_delta=(
                            f"围绕「{title}」只应用 {len(added)} 项新增/变更和 "
                            f"{len(removed)} 项移除的 revision delta。"
                        ),
                        must_not_claim=tuple(
                            dict.fromkeys(
                                item
                                for delta_claim in delta_claims
                                for item in delta_claim.must_not_claim
                            )
                        ),
                        conflict_keys=(),
                        invalidation_keys=self.profile.invalidation,
                        payload=EvidenceClaimsPayload(
                            claims=tuple(delta_claims),
                            action_guidance=(guidance,),
                        ),
                    )
                )
                continue

            target_key = str(
                candidate.get("_assist_verification_target_key", "")
            )
            action = (
                "建立 Design Watch 并保存当前对象与 revision"
                if capability == "watch_delta"
                else "解释其历史边界"
                if role == "historical"
                else "作为未验证参考呈现，不施加正式设计约束"
                if role == "unverified"
                else "把当前正式设计约束加入当前动作"
            )
            envelope = ConsumptionEnvelope(
                envelope_id=stable_id("envelope", f"{binding.binding_id}:{capability}:{digest}"),
                profile_id=self.profile.profile_id,
                payload_type=self.profile.payload_type,
                evidence_binding_ids=(binding.binding_id,),
                capability=capability,
                output_target=declaration.consumption_request.output_target,
                authority_domain=self.profile.authority_domain,
                freshness=freshness,
                confidence="high",
                applies_to=applies_to(declaration),
                action_delta=f"围绕「{candidate_title(candidate)}」{action}。",
                must_not_claim=claim.must_not_claim,
                conflict_keys=(),
                invalidation_keys=self.profile.invalidation,
                payload=EvidenceClaimsPayload((claim,)),
            )
            bindings.append(binding)
            envelopes.append(envelope)
            if (
                declaration.checkpoint_type == "verify"
                and scope_complete
                and not classification_conflict
                and target_key
                and target_key in value.verification_pending_target_keys
            ):
                advancements.append(
                    VerificationSweepAdvance(
                        target_key=target_key,
                        binding_id=binding.binding_id,
                        envelope_id=envelope.envelope_id,
                    )
                )
            if self._reported_conflicts_for(declaration, binding.binding_id):
                conflict_bindings_checked.add(binding.binding_id)
                conflict_envelopes, conflict_values, conflict_skips = (
                    self._compile_reported_conflicts(
                        declaration=declaration,
                        binding=binding,
                        authoritative_claim=claim,
                        title=candidate_title(candidate),
                    )
                )
                envelopes.extend(conflict_envelopes)
                conflicts.extend(conflict_values)
                skipped.extend(conflict_skips)

        for resource_id, (
            _claim_text,
            binding,
            claim,
            title,
        ) in baselines.items():
            if resource_id in advanced_resources:
                continue
            bindings.append(binding)
            skipped.append(
                {
                    "route_scope": self.profile.route_scope,
                    "reason": "design_watch_not_modified",
                    "resource_id": resource_id,
                }
            )
            if self._reported_conflicts_for(declaration, binding.binding_id):
                conflict_bindings_checked.add(binding.binding_id)
                conflict_envelopes, conflict_values, conflict_skips = (
                    self._compile_reported_conflicts(
                        declaration=declaration,
                        binding=binding,
                        authoritative_claim=claim,
                        title=title,
                    )
                )
                envelopes.extend(conflict_envelopes)
                conflicts.extend(conflict_values)
                skipped.extend(conflict_skips)

        for report in declaration.reported_conflicts:
            if report.authoritative_binding_id not in conflict_bindings_checked:
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "reported_conflict_binding_unavailable",
                        "conflict_key": report.conflict_key,
                    }
                )
        aggregate_bindings_by_id = {
            item.binding_id: item
            for item in value.aggregate.context_lease.bindings
        }
        valid_replacement_coverages = {
            (item.route_scope, item.coverage_key)
            for item in bindings
            if item.state == "valid"
        }
        for binding_id in superseded_binding_ids:
            previous = aggregate_bindings_by_id.get(binding_id)
            if (
                previous is not None
                and previous.state in {"valid", "dirty"}
                and (previous.route_scope, previous.coverage_key)
                not in valid_replacement_coverages
            ):
                bindings.append(previous.transition("dirty"))
        return AdapterResult(
            bindings=tuple(bindings),
            envelopes=tuple(envelopes),
            skipped=tuple(skipped),
            conflicts=tuple(conflicts),
            policy_signals=tuple(policy_signals),
            recheck_conditions=(
                {"type": "selector_stale", "description": "设计 Exact Selector 或 canonical revision 变化"},
                {"type": "scope_changed", "description": "任务进入新的设计对象或模块"},
                *(
                    (
                        {
                            "type": "partial_applicability_scope",
                            "description": "当前设计只覆盖任务中的部分实体；缩小或拆分任务后重新声明",
                        },
                    )
                    if partial_scope_resources
                    else ()
                ),
            ) if bindings else (),
            query_status=(
                "verified"
                if declaration.checkpoint_type == "verify"
                and outcomes
                and merge_verification_outcomes(outcomes).status == "passed"
                else "consumed" if envelopes else "no_op"
            ),
            verification_outcome=(
                merge_verification_outcomes(
                    outcomes,
                    default=VerificationOutcome(
                        "incomplete",
                        ("design_decision.verification_evidence_missing",),
                    ),
                )
                if declaration.checkpoint_type == "verify"
                else VerificationOutcome.not_applicable()
            ),
            verification_advancements=tuple(advancements),
        )


__all__ = ["DESIGN_CONTEXT_NEEDS", "DesignDecisionAdapter"]
