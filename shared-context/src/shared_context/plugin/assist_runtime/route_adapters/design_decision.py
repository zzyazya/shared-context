from __future__ import annotations

from dataclasses import replace
import re
import unicodedata
from typing import Any, Mapping

from shared_context.contracts.design_subject_resolution import (
    normalize_design_subject_identity,
)
from shared_context.contracts.utils import sha256_text, stable_id

from ..application.contracts import CheckpointDeclaration
from ..application.recall_query import compose_declaration_search_query
from ..application.task_scope import declaration_applicability_scope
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
from ..domain.evidence_binding import (
    EvidenceSubjectCoverage,
    non_named_design_identity_fence_digests,
)
from ..domain.notification_decision import NotificationOpportunity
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
    capability_for,
    canonical_json,
    compact_claim,
    existing_binding_for_candidate,
    is_recalled_current_candidate,
    is_revalidation_candidate,
    make_binding,
    make_claim,
    read_claim,
    same_window_echo,
    selector_digest,
    source_applicability_candidate_fields,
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
_ACTION_LIKE_DESIGN_CAPABILITIES = frozenset(
    {"apply", "review_against", "watch_delta", "verify_against"}
)
_FORMAL_ROUTE_SUFFIX = re.compile(
    r"(?:[\s_\-/·:：]+route|[\s_\-/·:：]*路由)$",
    re.IGNORECASE,
)
_FORMAL_ROUTE_KEY_SUFFIX = re.compile(
    r"(?:^|[-_/:])route$",
    re.IGNORECASE,
)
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
    def _semantic_pair(claim: EvidenceClaim) -> tuple[str, str] | None:
        """Return an authority-backed comparison pair when one is complete.

        Design manifests may carry a structured comparison key/value in
        addition to their human-readable summary.  Once both revisions expose
        that pair, it is the semantic authority for a watch: a wording-only
        rewrite must not be presented as an actionable Delta.  Incomplete
        pairs deliberately fall back to the bounded clause comparison above.
        """

        key = " ".join(str(claim.comparison_key).split()).casefold()
        value = " ".join(str(claim.semantic_value).split()).casefold()
        return (key, value) if key and value else None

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
        current_clause_values = {
            " ".join(item.split()).casefold()
            for item in cls._clauses(authoritative_claim.claim)
        }
        for report in cls._reported_conflicts_for(
            declaration, binding.binding_id
        ):
            reported_claim = " ".join(
                report.authoritative_claim.split()
            ).strip()
            normalized_report = reported_claim.casefold()
            full_claim_match = (
                report.authoritative_evidence_claim_ref
                == authoritative_claim.evidence_claim_ref
                and normalized_report == normalized_authority
            )
            delta_clause_ref = evidence_claim_ref(
                binding.exact_selector,
                binding.fragment_locator,
                reported_claim,
            )
            current_delta_clause_match = (
                binding.usage_role == "must_follow"
                and authoritative_claim.role == "must_follow"
                and report.authoritative_evidence_claim_ref
                == delta_clause_ref
                and normalized_report in current_clause_values
            )
            if (
                rebuilt_ref != authoritative_claim.evidence_claim_ref
                or not (full_claim_match or current_delta_clause_match)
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
                evidence_claim_ref=(
                    report.authoritative_evidence_claim_ref
                ),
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
                applies_to=tuple(
                    item.semantic_ref for item in binding.subject_coverage
                ),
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
        named_subject_signal = any(
            item.authority_domain == "design_decision"
            for item in declaration.consumption_request.required_subjects
        )
        closed_need_match = self.allows_closed_need_match(declaration)
        needs = (
            DESIGN_CONTEXT_NEEDS.intersection(declaration.context_needs)
            if closed_need_match
            else frozenset()
        )
        dependency_reasons = self.semantic_dependency_reasons(declaration)
        text = " ".join(
            (
                declaration.task_understanding.goal,
                *declaration.context_needs,
                *declaration.task_understanding.features,
                *declaration.task_understanding.modules,
                *declaration.uncertainties,
                *declaration.planned_actions,
            )
        ).casefold()
        semantic = self.allows_text_domain_inference(declaration) and any(
            term.casefold() in text for term in DESIGN_TERMS
        )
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
            named_subject_signal
            or verify_bindings or verify_sweep_pending or dirty_bindings or reported_conflict
            or (
                declaration.checkpoint_type != "verify"
                and (bool(needs) or bool(dependency_reasons) or semantic)
            ),
            tuple(sorted(needs))
            + dependency_reasons
            + (("completion_revalidation",) if verify_bindings else ())
            + (("dirty_binding_revalidation",) if dirty_bindings else ())
            + (("reported_code_design_conflict",) if reported_conflict else ())
            + (("required_design_subject",) if named_subject_signal else ())
            + (("design_semantic_signal",) if semantic else ()),
        )

    @staticmethod
    def _identity_forms(
        value: str,
        *,
        strip_formal_route_suffix: bool = False,
    ) -> tuple[str, ...]:
        normalized = " ".join(
            unicodedata.normalize("NFKC", value).split()
        ).strip().casefold()
        if not normalized:
            return ()
        if strip_formal_route_suffix:
            suffixless = _FORMAL_ROUTE_SUFFIX.sub("", normalized).strip()
            if suffixless and suffixless != normalized:
                return (normalized, suffixless)
        return (normalized,)

    @staticmethod
    def _is_formal_route_identity(
        candidate: Mapping[str, Any],
        metadata: Mapping[str, Any],
    ) -> bool:
        object_kind = str(
            candidate.get("object_kind")
            or metadata.get("object_kind")
            or ""
        ).strip().casefold()
        if object_kind in {"route", "路由"}:
            return True
        for source in (candidate, metadata):
            object_key = str(source.get("design_object_key", "")).strip()
            if object_key and _FORMAL_ROUTE_KEY_SUFFIX.search(object_key):
                return True
        return False

    @classmethod
    def _identity_values(cls, candidate: Mapping[str, Any]) -> tuple[str, ...]:
        metadata = candidate_metadata(candidate)
        strip_route_suffix = cls._is_formal_route_identity(
            candidate,
            metadata,
        )
        values: list[str] = []
        for source in (candidate, metadata):
            for key in ("title", "canonical_name", "design_object_key"):
                raw = source.get(key)
                if isinstance(raw, str):
                    for normalized in cls._identity_forms(
                        raw,
                        strip_formal_route_suffix=strip_route_suffix,
                    ):
                        if normalized not in values:
                            values.append(normalized)
            aliases = source.get("object_aliases", ())
            if isinstance(aliases, (list, tuple)):
                for raw in aliases:
                    if not isinstance(raw, str):
                        continue
                    for normalized in cls._identity_forms(
                        raw,
                        strip_formal_route_suffix=strip_route_suffix,
                    ):
                        if normalized not in values:
                            values.append(normalized)
        return tuple(values)

    @classmethod
    def _identity_priority(
        cls,
        candidate: Mapping[str, Any],
        declaration: CheckpointDeclaration,
    ) -> int:
        verification_target = str(
            candidate.get("_assist_verification_target_key", "")
        )
        if verification_target:
            return 3
        revalidation = is_revalidation_candidate(candidate)
        identities = cls._identity_values(candidate)
        if not identities:
            return 1 if revalidation else 0
        entities = {
            normalized
            for item in (
                *declaration.task_understanding.features,
                *declaration.task_understanding.modules,
            )
            for normalized in cls._identity_forms(item)
        }
        if any(identity in entities for identity in identities):
            return 3 if revalidation else 2
        if revalidation:
            return 1
        task_material = " ".join(
            (
                declaration.task_understanding.goal,
                *declaration.context_needs,
                *declaration.uncertainties,
            )
        ).casefold()
        if any(
            len(identity) >= 2 and identity in task_material
            for identity in identities
        ):
            return 1
        return 0

    @classmethod
    def _authority_projection(
        cls,
        read: Mapping[str, Any],
        *,
        resource_id: str,
        resource_kind: str,
        selector: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        raw = read.get("design_identity_projection")
        if not isinstance(raw, Mapping):
            return None
        expected_fields = {
            "schema", "authority_basis", "resource_id", "resource_kind",
            "canonical_object_key", "canonical_name", "governed_aliases",
            "governed_scope_ref", "identity_digest", "exact_selector_digest",
        }
        if set(raw) != expected_fields:
            return None
        aliases = raw.get("governed_aliases")
        if (
            not isinstance(aliases, list)
            or len(aliases) > 64
            or any(
                not isinstance(item, str)
                or not item.strip()
                or len(item.strip()) > 512
                for item in aliases
            )
        ):
            return None
        projection = {str(key): value for key, value in raw.items()}
        if (
            projection["schema"] != "design_identity_projection.v1"
            or projection["authority_basis"] != "exact_selected_governed_manifest"
            or projection["resource_id"] != resource_id
            or projection["resource_kind"] != resource_kind
            or projection["exact_selector_digest"] != selector_digest(selector)
        ):
            return None
        identity_material = {
            "canonical_object_key": str(projection["canonical_object_key"]).strip(),
            "canonical_name": str(projection["canonical_name"]).strip(),
            "governed_aliases": sorted(set(aliases)),
            "governed_scope_ref": str(projection["governed_scope_ref"]).strip(),
        }
        if any(
            not identity_material[field]
            or len(identity_material[field]) > 512
            for field in (
                "canonical_object_key",
                "canonical_name",
                "governed_scope_ref",
            )
        ):
            return None
        if projection["identity_digest"] != sha256_text(canonical_json(identity_material)):
            return None
        return {**projection, **identity_material}

    @staticmethod
    def _projection_matches_named_frontier(
        candidate: Mapping[str, Any],
        projection: Mapping[str, Any],
    ) -> bool:
        expected = candidate.get("_assist_design_frontier_projection")
        fence = candidate.get(
            "_assist_design_frontier_authority_fence"
        )
        subject_frontiers = candidate.get(
            "_assist_design_subject_frontiers"
        )
        if (
            not isinstance(expected, Mapping)
            or not isinstance(fence, Mapping)
            or not isinstance(subject_frontiers, Mapping)
            or not subject_frontiers
        ):
            return False
        fields = {
            "schema",
            "authority_basis",
            "resource_id",
            "resource_kind",
            "canonical_object_key",
            "canonical_name",
            "governed_aliases",
            "governed_scope_ref",
            "identity_digest",
            "exact_selector_digest",
        }
        if set(expected) != fields or any(
            projection.get(field) != expected.get(field)
            for field in fields
        ):
            return False
        if (
            fence.get("identity_digest")
            != projection.get("identity_digest")
            or fence.get("exact_selector_digest")
            != projection.get("exact_selector_digest")
        ):
            return False
        for raw_spec in subject_frontiers.values():
            if not isinstance(raw_spec, Mapping):
                return False
            canonical = raw_spec.get("canonical_object")
            if not isinstance(canonical, Mapping) or any(
                str(canonical.get(field, "")).strip()
                != str(projection.get(field, "")).strip()
                for field in (
                    "governed_scope_ref",
                    "canonical_object_key",
                    "canonical_name",
                )
            ):
                return False
            if (
                raw_spec.get("snapshot_fence_digest")
                != fence.get("snapshot_fence_digest")
                or not str(raw_spec.get("frontier_digest", "")).startswith(
                    "sha256:"
                )
            ):
                return False
        return True

    @classmethod
    def _subject_coverage(
        cls,
        declaration: CheckpointDeclaration,
        projection: Mapping[str, Any],
        candidate: Mapping[str, Any],
    ) -> tuple[EvidenceSubjectCoverage, ...]:
        identities = {
            "design_object_key": cls._identity_forms(
                str(projection["canonical_object_key"])
            )[0],
            "canonical_name": cls._identity_forms(
                str(projection["canonical_name"])
            )[0],
        }
        aliases = {
            item
            for raw in projection["governed_aliases"]
            for item in cls._identity_forms(str(raw))
        }
        requirements = tuple(
            item
            for item in declaration.consumption_request.required_subjects
            if item.authority_domain == "design_decision"
        )
        named_frontiers = candidate.get(
            "_assist_design_subject_frontiers"
        )
        named_frontiers = (
            dict(named_frontiers)
            if isinstance(named_frontiers, Mapping)
            else {}
        )
        values: list[EvidenceSubjectCoverage] = []
        for requirement in requirements:
            frontier_spec = named_frontiers.get(requirement.subject_ref)
            if not isinstance(frontier_spec, Mapping):
                continue
            target = cls._identity_forms(requirement.identity_value)[0]
            if target == identities["canonical_name"]:
                basis = "canonical_name"
            elif target == identities["design_object_key"]:
                basis = "design_object_key"
            elif target in aliases:
                basis = "governed_alias"
            else:
                continue
            values.append(
                EvidenceSubjectCoverage(
                    authority_domain=requirement.authority_domain,
                    subject_kind=requirement.subject_kind,
                    subject_ref=requirement.subject_ref,
                    identity_value=requirement.identity_value,
                    canonical_object_key=str(projection["canonical_object_key"]),
                    canonical_name=str(projection["canonical_name"]),
                    matched_identity=target,
                    match_basis=basis,
                    resource_id=str(projection["resource_id"]),
                    exact_selector_digest=str(projection["exact_selector_digest"]),
                    identity_digest=str(projection["identity_digest"]),
                    identity_snapshot_fence_digest=str(
                        frontier_spec.get("snapshot_fence_digest", "")
                    ),
                    identity_frontier_digest=str(
                        frontier_spec.get("frontier_digest", "")
                    ),
                )
            )
        if not requirements:
            canonical_identity = str(projection["canonical_name"])
            normalized_identity = " ".join(
                unicodedata.normalize("NFKC", canonical_identity).split()
            ).casefold()
            subject_ref = stable_id(
                "design_subject",
                "design_decision:design_object:"
                f"{normalized_identity}",
            )
            (
                non_named_snapshot_fence,
                non_named_frontier_fence,
            ) = non_named_design_identity_fence_digests(
                subject_ref=subject_ref,
                resource_id=str(projection["resource_id"]),
                canonical_object_key=str(
                    projection["canonical_object_key"]
                ),
                canonical_name=str(projection["canonical_name"]),
                exact_selector_digest=str(
                    projection["exact_selector_digest"]
                ),
                identity_digest=str(projection["identity_digest"]),
            )
            values.append(
                EvidenceSubjectCoverage(
                    authority_domain="design_decision",
                    subject_kind="design_object",
                    subject_ref=subject_ref,
                    identity_value=canonical_identity,
                    canonical_object_key=str(projection["canonical_object_key"]),
                    canonical_name=str(projection["canonical_name"]),
                    matched_identity=str(projection["canonical_object_key"]),
                    match_basis="bound_canonical_object",
                    resource_id=str(projection["resource_id"]),
                    exact_selector_digest=str(projection["exact_selector_digest"]),
                    identity_digest=str(projection["identity_digest"]),
                    identity_snapshot_fence_digest=(
                        non_named_snapshot_fence
                    ),
                    identity_frontier_digest=(
                        non_named_frontier_fence
                    ),
                )
            )
        return tuple(values)

    @staticmethod
    def _evolution_search_query(
        declaration: CheckpointDeclaration,
    ) -> str:
        return compose_declaration_search_query(
            declaration,
            reason_prefix="assist_design_exact_search_query",
        ).value

    def _ordered_design_group(
        self,
        group: list[dict[str, Any]],
        declaration: CheckpointDeclaration,
    ) -> list[dict[str, Any]]:
        capability = capability_for(
            declaration,
            self.profile.supported_capabilities,
            "apply",
        )
        historical_explanation = (
            capability in {"explain", "compare"}
            and (
                "design_history"
                in declaration.semantic_admission.context_dependencies
                or "design_history" in declaration.context_needs
            )
        )
        current_required = (
            capability in {"apply", "review_against", "verify_against"}
            or "current_design" in declaration.context_needs
        )
        if not historical_explanation and not current_required:
            return group

        evolution = [
            item
            for item in group
            if candidate_kind(item) == "design_evolution"
        ]
        current = [
            item
            for item in group
            if candidate_kind(item) == "design_artifact"
        ]
        other = [
            item
            for item in group
            if candidate_kind(item)
            not in {"design_evolution", "design_artifact"}
        ]
        ordered: list[dict[str, Any]] = []
        first = evolution if historical_explanation else current
        second = current if historical_explanation else evolution
        if first:
            ordered.append(first[0])
        if second:
            ordered.append(second[0])
        ordered.extend(first[1:])
        ordered.extend(second[1:])
        ordered.extend(other)
        return ordered

    def _design_candidates(
        self,
        candidates: tuple[dict[str, Any], ...],
        declaration: CheckpointDeclaration,
    ) -> list[dict[str, Any]]:
        groups: list[tuple[int, int, list[dict[str, Any]]]] = []
        for index, item in enumerate(candidates):
            group: list[dict[str, Any]] = []
            route_scope = candidate_route(item)
            if candidate_kind(item) in self.profile.resource_kinds and (
                not route_scope or route_scope == self.profile.route_scope
            ):
                group.append(item)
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
                        group.append(child_value)
            if group:
                group = self._ordered_design_group(group, declaration)
                groups.append(
                    (
                        max(
                            self._identity_priority(candidate, declaration)
                            for candidate in group
                        ),
                        index,
                        group,
                    )
                )
        groups.sort(key=lambda item: (-item[0], item[1]))
        if not groups:
            return []

        highest_priority = groups[0][0]
        target_groups = [
            item for item in groups if item[0] == highest_priority
        ]
        lower_groups = [
            item for item in groups if item[0] != highest_priority
        ]
        if highest_priority >= 2 and len(target_groups) == 1:
            # A single explicit object match is stronger than generic object
            # diversity.  Keep its history/current projections together so a
            # two-read budget can close the user's question in one checkpoint.
            target = target_groups[0][2]
            return target + [
                group[0] for _, _, group in lower_groups
            ] + [
                child
                for _, _, group in lower_groups
                for child in group[1:]
            ]

        # With no unique explicit target, preserve diversity across equally
        # relevant design objects before loading complementary projections.
        return [
            group[0] for _, _, group in groups
        ] + [
            child
            for _, _, group in groups
            for child in group[1:]
        ]

    @classmethod
    def _named_frontier_candidates(
        cls,
        value: AdapterInput,
        required_subjects: tuple[Any, ...],
        capability: str,
    ) -> tuple[
        tuple[dict[str, Any], ...],
        dict[str, dict[str, Any]],
        dict[str, str],
        bool,
    ]:
        """Compile one closed, per-subject authority frontier into candidates.

        Named Design consumption never falls back to Recall.  The only
        candidates admitted here are exact selectors emitted by the central
        ACL-visible identity frontier for this checkpoint.
        """

        snapshot = value.design_subject_snapshot
        snapshot_fence = (
            str(snapshot.get("fence_digest", "")).strip()
            if isinstance(snapshot, Mapping)
            else ""
        )
        frontiers = tuple(value.design_subject_frontiers)
        invalid = bool(
            not snapshot_fence
            or len(frontiers) != len(required_subjects)
            or value.design_subject_resolution_status
            not in {"ok", "partial"}
        )
        by_ref: dict[str, dict[str, Any]] = {}
        unresolved: dict[str, str] = {}
        candidates_by_key: dict[
            tuple[str, str, str], dict[str, Any]
        ] = {}
        subject_candidate_keys: dict[
            str, list[tuple[str, str, str]]
        ] = {item.subject_ref: [] for item in required_subjects}

        for index, requirement in enumerate(required_subjects):
            if index >= len(frontiers):
                unresolved[requirement.subject_ref] = (
                    "design_subject_frontier_missing"
                )
                invalid = True
                continue
            raw_frontier = frontiers[index]
            if not isinstance(raw_frontier, Mapping):
                unresolved[requirement.subject_ref] = (
                    "design_subject_frontier_invalid"
                )
                invalid = True
                continue
            frontier = dict(raw_frontier)
            try:
                identity_matches = (
                    normalize_design_subject_identity(
                        frontier.get("identity_value", "")
                    )
                    == normalize_design_subject_identity(
                        requirement.identity_value
                    )
                )
            except (TypeError, ValueError):
                identity_matches = False
            if (
                not identity_matches
                or frontier.get("snapshot_fence_digest")
                != snapshot_fence
            ):
                unresolved[requirement.subject_ref] = (
                    "design_subject_frontier_fence_mismatch"
                )
                invalid = True
                continue
            by_ref[requirement.subject_ref] = frontier
            status = str(frontier.get("status", "")).strip()
            if status != "unique":
                unresolved[requirement.subject_ref] = (
                    "design_subject_not_obtained"
                    if status == "not_obtained"
                    else "design_subject_identity_ambiguous"
                    if status == "ambiguous"
                    else "design_subject_frontier_partial"
                )
                continue
            canonical = frontier.get("canonical_object")
            raw_candidates = frontier.get("candidates")
            if (
                frontier.get("coverage_complete") is not True
                or not isinstance(canonical, Mapping)
                or set(canonical)
                != {
                    "governed_scope_ref",
                    "canonical_object_key",
                    "canonical_name",
                }
                or any(not str(item).strip() for item in canonical.values())
                or not isinstance(raw_candidates, list)
                or not raw_candidates
                or not str(frontier.get("frontier_digest", "")).startswith(
                    "sha256:"
                )
            ):
                unresolved[requirement.subject_ref] = (
                    "design_subject_frontier_invalid"
                )
                invalid = True
                continue
            frontier_spec = {
                "identity_value": requirement.identity_value,
                "canonical_object": {
                    str(key): str(item).strip()
                    for key, item in canonical.items()
                },
                "snapshot_fence_digest": snapshot_fence,
                "frontier_digest": str(frontier["frontier_digest"]),
            }
            for raw_candidate in raw_candidates:
                if not isinstance(raw_candidate, Mapping):
                    invalid = True
                    unresolved[requirement.subject_ref] = (
                        "design_subject_frontier_candidate_invalid"
                    )
                    continue
                resource_id = str(raw_candidate.get("resource_id", "")).strip()
                resource_kind = str(
                    raw_candidate.get("resource_kind", "")
                ).strip()
                selector = raw_candidate.get("exact_selector")
                identity_projection = raw_candidate.get(
                    "identity_projection"
                )
                authority_fence = raw_candidate.get("authority_fence")
                if (
                    not resource_id
                    or resource_kind
                    not in {"design_artifact", "design_evolution"}
                    or not isinstance(selector, Mapping)
                    or not isinstance(identity_projection, Mapping)
                    or not isinstance(authority_fence, Mapping)
                    or authority_fence.get("snapshot_fence_digest")
                    != snapshot_fence
                ):
                    invalid = True
                    unresolved[requirement.subject_ref] = (
                        "design_subject_frontier_candidate_invalid"
                    )
                    continue
                digest = selector_digest(selector)
                key = (resource_kind, resource_id, digest)
                candidate = candidates_by_key.setdefault(
                    key,
                    {
                        "resource_id": resource_id,
                        "resource_kind": resource_kind,
                        "route_scope": "design_thinking",
                        "exact_selector": dict(selector),
                        "_assist_design_frontier_projection": dict(
                            identity_projection
                        ),
                        "_assist_design_frontier_authority_fence": dict(
                            authority_fence
                        ),
                        "_assist_design_subject_frontiers": {},
                    },
                )
                if (
                    candidate["_assist_design_frontier_projection"]
                    != dict(identity_projection)
                    or candidate[
                        "_assist_design_frontier_authority_fence"
                    ]
                    != dict(authority_fence)
                ):
                    invalid = True
                    unresolved[requirement.subject_ref] = (
                        "design_subject_frontier_candidate_conflict"
                    )
                    continue
                candidate["_assist_design_subject_frontiers"][
                    requirement.subject_ref
                ] = frontier_spec
                if key not in subject_candidate_keys[requirement.subject_ref]:
                    subject_candidate_keys[requirement.subject_ref].append(key)

        historical_first = bool(
            capability in {"explain", "compare"}
            or "design_history" in value.declaration.context_needs
            or "design_history"
            in value.declaration.semantic_admission.context_dependencies
        )

        def preference(key: tuple[str, str, str]) -> tuple[int, str, str]:
            kind, resource_id, digest = key
            preferred_kind = (
                "design_evolution" if historical_first else "design_artifact"
            )
            return (0 if kind == preferred_kind else 1, resource_id, digest)

        for keys in subject_candidate_keys.values():
            keys.sort(key=preference)
        ordered: list[dict[str, Any]] = []
        emitted: set[tuple[str, str, str]] = set()
        maximum = max(
            (len(keys) for keys in subject_candidate_keys.values()),
            default=0,
        )
        # Round-robin prevents one multi-resource object from consuming the
        # complete exact-read budget before another named object is visited.
        for offset in range(maximum):
            for requirement in required_subjects:
                keys = subject_candidate_keys[requirement.subject_ref]
                if offset >= len(keys):
                    continue
                key = keys[offset]
                if key in emitted:
                    continue
                emitted.add(key)
                ordered.append(candidates_by_key[key])
        return tuple(ordered), by_ref, unresolved, invalid

    @staticmethod
    def _dirty_required_subject_bindings(
        aggregate: Any,
        subject_refs: set[str],
    ) -> tuple[Any, ...]:
        return tuple(
            binding.transition("dirty")
            for binding in aggregate.context_lease.bindings
            if binding.route_scope == "design_thinking"
            and binding.state == "valid"
            and any(
                item.subject_ref in subject_refs
                for item in binding.subject_coverage
            )
        )

    @staticmethod
    def _coverage_matches_frontier(
        coverage: EvidenceSubjectCoverage,
        frontier: Mapping[str, Any],
    ) -> bool:
        if frontier.get("status") != "unique":
            return False
        canonical = frontier.get("canonical_object")
        candidates = frontier.get("candidates")
        if not isinstance(canonical, Mapping) or not isinstance(
            candidates, list
        ):
            return False
        if (
            coverage.canonical_object_key
            != str(canonical.get("canonical_object_key", ""))
            or coverage.canonical_name
            != str(canonical.get("canonical_name", ""))
            or coverage.identity_snapshot_fence_digest
            != str(frontier.get("snapshot_fence_digest", ""))
            or coverage.identity_frontier_digest
            != str(frontier.get("frontier_digest", ""))
        ):
            return False
        return any(
            isinstance(item, Mapping)
            and str(item.get("resource_id", "")) == coverage.resource_id
            and isinstance(item.get("identity_projection"), Mapping)
            and item["identity_projection"].get("identity_digest")
            == coverage.identity_digest
            and item["identity_projection"].get(
                "exact_selector_digest"
            )
            == coverage.exact_selector_digest
            for item in candidates
        )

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

    def _reusable_subject_binding(
        self,
        *,
        aggregate: Any,
        candidate: Mapping[str, Any],
        declaration: CheckpointDeclaration,
        selector: Mapping[str, Any],
        required_subject_refs: set[str],
    ) -> Any | None:
        """Return only a persisted, scope-identical exact subject proof."""

        if declaration.conversation_coverage.memory_status != "active":
            return None
        expected_scope = declaration_applicability_scope(declaration)
        expected_source_scope = binding_source_applicability(candidate)
        selector_fence = selector_digest(selector)
        resource_id = str(candidate.get("resource_id", ""))
        resource_kind = candidate_kind(candidate)
        raw_frontiers = candidate.get(
            "_assist_design_subject_frontiers"
        )
        expected_frontiers = (
            dict(raw_frontiers)
            if isinstance(raw_frontiers, Mapping)
            else {}
        )
        expected_projection = candidate.get(
            "_assist_design_frontier_projection"
        )
        if required_subject_refs and (
            set(expected_frontiers) != required_subject_refs
            or not isinstance(expected_projection, Mapping)
        ):
            return None
        for binding in aggregate.context_lease.bindings:
            if (
                binding.route_scope != self.profile.route_scope
                or binding.state != "valid"
                or binding.resource_id != resource_id
                or binding.resource_kind != resource_kind
                or selector_digest(binding.exact_selector) != selector_fence
                or binding.applicability_scope != expected_scope
                or binding.source_applicability != expected_source_scope
            ):
                continue
            covered_refs = {
                item.subject_ref for item in binding.subject_coverage
            }
            if not required_subject_refs.issubset(covered_refs):
                continue
            coverage_by_ref = {
                item.subject_ref: item for item in binding.subject_coverage
            }
            if required_subject_refs and any(
                (
                    coverage_by_ref[subject_ref].identity_snapshot_fence_digest
                    != str(
                        expected_frontiers[subject_ref].get(
                            "snapshot_fence_digest", ""
                        )
                    )
                    or coverage_by_ref[
                        subject_ref
                    ].identity_frontier_digest
                    != str(
                        expected_frontiers[subject_ref].get(
                            "frontier_digest", ""
                        )
                    )
                    or coverage_by_ref[subject_ref].identity_digest
                    != str(expected_projection.get("identity_digest", ""))
                    or coverage_by_ref[
                        subject_ref
                    ].exact_selector_digest
                    != str(
                        expected_projection.get(
                            "exact_selector_digest", ""
                        )
                    )
                )
                for subject_ref in required_subject_refs
            ):
                continue
            return binding
        return None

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
        subject_uniqueness_unresolved = False
        action_scope_unresolved = False
        batch_frontier_stale = False
        capability = (
            "verify_against"
            if declaration.checkpoint_type == "verify"
            else capability_for(
                declaration,
                self.profile.supported_capabilities,
                "apply",
            )
        )
        required_subjects = tuple(
            item
            for item in declaration.consumption_request.required_subjects
            if item.authority_domain == "design_decision"
        )
        required_subject_refs = {
            item.subject_ref for item in required_subjects
        }
        named_frontiers_by_ref: dict[str, dict[str, Any]] = {}
        named_unresolved_subjects: dict[str, str] = {}
        named_fact_partial_subject_refs: set[str] = set()
        named_frontier_invalid = False
        source_candidates = value.candidates
        preinvalidated_binding_ids: set[str] = set()
        if required_subjects:
            (
                source_candidates,
                named_frontiers_by_ref,
                named_unresolved_subjects,
                named_frontier_invalid,
            ) = self._named_frontier_candidates(
                value,
                required_subjects,
                capability,
            )
            for binding in value.aggregate.context_lease.bindings:
                relevant_coverages = tuple(
                    coverage
                    for coverage in binding.subject_coverage
                    if coverage.subject_ref in required_subject_refs
                )
                if (
                    binding.route_scope != self.profile.route_scope
                    or binding.state != "valid"
                    or not relevant_coverages
                ):
                    continue
                if any(
                    coverage.subject_ref
                    not in named_frontiers_by_ref
                    or not self._coverage_matches_frontier(
                        coverage,
                        named_frontiers_by_ref[coverage.subject_ref],
                    )
                    for coverage in relevant_coverages
                ):
                    bindings.append(binding.transition("dirty"))
                    preinvalidated_binding_ids.add(binding.binding_id)
            skipped.extend(
                {
                    "route_scope": self.profile.route_scope,
                    "reason": reason,
                    "subject_ref": subject_ref,
                }
                for subject_ref, reason in named_unresolved_subjects.items()
            )
            if named_frontier_invalid:
                dirty = self._dirty_required_subject_bindings(
                    value.aggregate,
                    required_subject_refs,
                )
                return AdapterResult(
                    bindings=tuple(
                        {
                            item.binding_id: item
                            for item in (*bindings, *dirty)
                        }.values()
                    ),
                    skipped=tuple(
                        [
                            *skipped,
                            {
                                "route_scope": self.profile.route_scope,
                                "reason": (
                                    "design_subject_frontier_batch_invalid"
                                ),
                            },
                        ]
                    ),
                    query_status="partial",
                    verification_outcome=(
                        VerificationOutcome(
                            "incomplete",
                            (
                                "design_decision."
                                "identity_frontier_invalid",
                            ),
                        )
                        if declaration.checkpoint_type == "verify"
                        else VerificationOutcome.not_applicable()
                    ),
                )
            if (
                capability in _ACTION_LIKE_DESIGN_CAPABILITIES
                and named_unresolved_subjects
            ):
                dirty = self._dirty_required_subject_bindings(
                    value.aggregate,
                    required_subject_refs,
                )
                return AdapterResult(
                    bindings=tuple(
                        {item.binding_id: item for item in dirty}.values()
                    ),
                    skipped=tuple(
                        [
                            *skipped,
                            {
                                "route_scope": self.profile.route_scope,
                                "reason": (
                                    "required_subject_coverage_incomplete"
                                ),
                                "missing_subject_count": len(
                                    named_unresolved_subjects
                                ),
                            },
                        ]
                    ),
                    query_status="partial",
                    verification_outcome=(
                        VerificationOutcome(
                            "incomplete",
                            (
                                "design_decision."
                                "required_subject_coverage_incomplete",
                            ),
                        )
                        if declaration.checkpoint_type == "verify"
                        else VerificationOutcome.not_applicable()
                    ),
                )
        design_candidates = []
        for item in self._design_candidates(
            tuple(source_candidates), declaration
        ):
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
        reported_binding_ids = {
            item.authoritative_binding_id
            for item in declaration.reported_conflicts
        }
        if reported_binding_ids:
            design_candidates.sort(
                key=lambda item: (
                    0
                    if str(item.get("_assist_binding_id", ""))
                    in reported_binding_ids
                    else 1
                )
            )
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
                if required_subjects:
                    raw_frontiers = candidate.get(
                        "_assist_design_subject_frontiers"
                    )
                    if isinstance(raw_frontiers, Mapping):
                        named_fact_partial_subject_refs.update(
                            str(item) for item in raw_frontiers
                        )
                    else:
                        subject_uniqueness_unresolved = True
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
            raw_candidate_frontiers = candidate.get(
                "_assist_design_subject_frontiers"
            )
            candidate_subject_refs = (
                {
                    str(item)
                    for item in raw_candidate_frontiers
                }
                if isinstance(raw_candidate_frontiers, Mapping)
                else set(required_subject_refs)
            )
            reusable_binding = self._reusable_subject_binding(
                aggregate=value.aggregate,
                candidate=candidate,
                declaration=declaration,
                selector=selector,
                required_subject_refs=candidate_subject_refs,
            )
            if not revalidation and same_window_echo(candidate, declaration):
                if reusable_binding is not None:
                    bindings.append(reusable_binding)
                    skipped.append({"route_scope": self.profile.route_scope, "reason": "same_window_echo", "resource_id": resource_id})
                    continue
            if not revalidation and declaration.checkpoint_type != "verify":
                selector_known_by_agent = any(
                    item.exact_selector
                    and selector_digest(item.exact_selector) == digest
                    for item in declaration.known_evidence
                )
                if (
                    capability != "watch_delta"
                    and (
                        reusable_binding is not None
                        or (
                            selector_known_by_agent
                            and not required_subjects
                        )
                    )
                ):
                    if reusable_binding is not None:
                        bindings.append(reusable_binding)
                    skipped.append({"route_scope": self.profile.route_scope, "reason": "exact_selector_already_covered", "resource_id": resource_id})
                    continue
            kind = candidate_kind(candidate)
            read_operation = (
                "search"
                if kind == "design_evolution"
                and capability in {"explain", "compare"}
                and declaration.checkpoint_type != "verify"
                else "summary"
            )
            read_query = (
                self._evolution_search_query(declaration)
                if read_operation == "search"
                else ""
            )
            read_count += 1
            read = self._exact_read.read(
                resource_id=resource_id,
                exact_selector=selector,
                workspace_path=declaration.workspace_ref.workspace_path,
                operation=read_operation,
                query=read_query,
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
                if required_subjects:
                    if (
                        str(read.get("status", "")).casefold()
                        not in AUTHORITATIVE_READ_STATUSES
                        or read_outcome.status == "blocked"
                    ):
                        batch_frontier_stale = True
                        break
                    named_fact_partial_subject_refs.update(
                        candidate_subject_refs
                    )
                continue
            projection = self._authority_projection(
                read,
                resource_id=resource_id,
                resource_kind=kind,
                selector=selector,
            )
            if projection is None:
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "design_identity_authority_unavailable",
                        "resource_id": resource_id,
                    }
                )
                if declaration.checkpoint_type == "verify":
                    outcomes.append(
                        VerificationOutcome(
                            "incomplete",
                            (
                                "design_decision.identity_authority_unavailable",
                            ),
                        )
                    )
                if required_subjects:
                    batch_frontier_stale = True
                    break
                continue
            if required_subjects and not self._projection_matches_named_frontier(
                candidate,
                projection,
            ):
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "design_subject_frontier_exact_mismatch",
                        "resource_id": resource_id,
                    }
                )
                if existing_binding is not None and existing_binding.state in {
                    "valid",
                    "dirty",
                }:
                    bindings.append(existing_binding.transition("dirty"))
                batch_frontier_stale = True
                if declaration.checkpoint_type == "verify":
                    outcomes.append(
                        VerificationOutcome(
                            "incomplete",
                            ("design_decision.identity_frontier_stale",),
                        )
                    )
                break
            subject_coverage = self._subject_coverage(
                declaration,
                projection,
                candidate,
            )
            if required_subjects and not subject_coverage:
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "required_subject_not_covered",
                        "resource_id": resource_id,
                    }
                )
                batch_frontier_stale = True
                break
            exact_source_scope = binding_source_applicability(read)
            effective_candidate = {
                **candidate,
                **source_applicability_candidate_fields(
                    exact_source_scope
                ),
            }
            exact_applicable, exact_reason, _ = candidate_applicability(
                effective_candidate,
                declaration,
            )
            if not exact_applicable:
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": exact_reason,
                        "resource_id": resource_id,
                    }
                )
                if existing_binding is not None and existing_binding.state in {
                    "valid",
                    "dirty",
                }:
                    bindings.append(existing_binding.transition("dirty"))
                named_fact_partial_subject_refs.update(
                    candidate_subject_refs
                )
                continue
            canonical_title = str(projection["canonical_name"])
            role, freshness, current_default, classification_conflict = (
                _design_authority_classification(
                    kind=kind,
                    candidate=effective_candidate,
                    read=read,
                )
            )
            fragment = f"design:exact_{read_operation}"
            scope_complete, scope_reason = candidate_covers_declaration_scope(
                effective_candidate,
                declaration,
            )
            covered_context_types = _design_binding_context_types(
                effective_candidate,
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
                if capability in {
                    "apply",
                    "review_against",
                    "watch_delta",
                    "verify_against",
                }:
                    action_scope_unresolved = True
                    if existing_binding is not None and existing_binding.state in {
                        "valid",
                        "dirty",
                    }:
                        bindings.append(existing_binding.transition("dirty"))
                    continue
            binding = make_binding(
                declaration=declaration,
                route_scope=self.profile.route_scope,
                resource_kind=kind,
                resource_id=resource_id,
                covered_context_types=covered_context_types,
                source_applicability=binding_source_applicability(
                    effective_candidate
                ),
                exact_selector=selector,
                fragment_locator=fragment,
                usage_role=role,
                invalidation_keys=self.profile.invalidation,
                subject_coverage=subject_coverage,
                existing_binding=(existing_binding if revalidation else None),
            )
            comparison_key, semantic_value = candidate_claim_semantics(
                effective_candidate, read
            )
            claim = make_claim(
                selector=selector,
                fragment_locator=fragment,
                claim=claim_text,
                role=role,
                boundaries=(
                    "current 与 historical 设计不得互相冒充",
                    "代码现状与正式设计冲突时必须披露冲突",
                    *(
                        ("该来源仅覆盖当前任务的部分适用范围",)
                        if not scope_complete
                        else ()
                    ),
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
                        canonical_title,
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
                    previous_projection = self._authority_projection(
                        previous_read,
                        resource_id=resource_id,
                        resource_kind=kind,
                        selector=watched_binding.exact_selector,
                    )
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
                        and previous_projection is not None
                        and previous_projection["canonical_object_key"]
                        == projection["canonical_object_key"]
                    ):
                        previous_comparison_key, previous_semantic_value = (
                            candidate_claim_semantics(
                                effective_candidate,
                                previous_read,
                            )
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
                            str(previous_projection["canonical_name"]),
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
                previous_text, previous_binding, previous_claim, title = baseline
                added, removed = self._revision_delta(previous_text, claim_text)

                # A governed comparison pair is stronger than presentation
                # text.  If both revisions expose it, ignore wording-only
                # edits and surface a Delta only when the semantic value
                # actually changed.  Older/partial resources retain the
                # bounded clause fallback rather than guessing semantics.
                previous_semantics = self._semantic_pair(previous_claim)
                current_semantics = self._semantic_pair(claim)
                semantic_changed = False
                if previous_semantics is not None and current_semantics is not None:
                    semantic_changed = previous_semantics != current_semantics
                    if not semantic_changed:
                        added, removed = (), ()
                    elif not added and not removed:
                        # Keep a human-readable current claim for a semantic
                        # transition whose wording stayed unchanged.
                        added = (claim_text,)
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
                        comparison_key=claim.comparison_key,
                        semantic_value=claim.semantic_value,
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
                        evidence_binding_ids=(binding.binding_id,),
                        capability="watch_delta",
                        output_target=declaration.consumption_request.output_target,
                        authority_domain=self.profile.authority_domain,
                        freshness=freshness,
                        confidence="high",
                        applies_to=tuple(
                            item.semantic_ref for item in subject_coverage
                        ),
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
                policy_signals.append(
                    NotificationOpportunity(
                        notice_key=sha256_text(
                            canonical_json(
                                {
                                    "notice_kind": "design_delta",
                                    "route_scope": self.profile.route_scope,
                                    "resource_id": resource_id,
                                    "added": sorted(set(added)),
                                    "removed": sorted(set(removed)),
                                    "previous_semantics": previous_semantics,
                                    "current_semantics": current_semantics,
                                }
                            )
                        ),
                        notice_kind="design_delta",
                        message=(
                            f"「{title}」的设计约束发生真实语义变化："
                            f"{len(added)} 项新增或变更，{len(removed)} 项移除。"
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
                confidence=("high" if scope_complete else "medium"),
                applies_to=tuple(
                    item.semantic_ref for item in subject_coverage
                ),
                action_delta=f"围绕「{canonical_title}」{action}。",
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
                        title=canonical_title,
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
        aggregate_subject_bindings = tuple(
            binding
            for binding in value.aggregate.context_lease.bindings
            if binding.route_scope == self.profile.route_scope
            and binding.state == "valid"
            and binding.binding_id not in preinvalidated_binding_ids
            and any(
                coverage.subject_ref in required_subject_refs
                for coverage in binding.subject_coverage
            )
                )
        if batch_frontier_stale:
            dirty = self._dirty_required_subject_bindings(
                value.aggregate,
                required_subject_refs,
            )
            bindings = [
                item for item in bindings if item.state != "valid"
            ]
            bindings.extend(dirty)
            envelopes = []
            advancements = []
            named_unresolved_subjects.update(
                {
                    subject_ref: "design_subject_frontier_stale"
                    for subject_ref in required_subject_refs
                }
            )
            skipped.append(
                {
                    "route_scope": self.profile.route_scope,
                    "reason": "design_subject_frontier_batch_stale",
                }
            )
            if declaration.checkpoint_type == "verify":
                outcomes.append(
                    VerificationOutcome(
                        "incomplete",
                        ("design_decision.identity_frontier_stale",),
                    )
                )
        subject_object_keys: dict[str, set[str]] = {}
        for binding in (*aggregate_subject_bindings, *bindings):
            if binding.state != "valid":
                continue
            for coverage in binding.subject_coverage:
                subject_object_keys.setdefault(
                    coverage.subject_ref,
                    set(),
                ).add(coverage.canonical_object_key)
        ambiguous_subject_refs = {
            subject_ref
            for subject_ref, object_keys in subject_object_keys.items()
            if subject_ref in required_subject_refs and len(object_keys) > 1
        }
        ambiguous_current_binding_ids = {
            binding.binding_id
            for binding in bindings
            if any(
                item.subject_ref in ambiguous_subject_refs
                for item in binding.subject_coverage
            )
        }
        ambiguous_existing_bindings = tuple(
            binding
            for binding in aggregate_subject_bindings
            if any(
                item.subject_ref in ambiguous_subject_refs
                for item in binding.subject_coverage
            )
        )
        ambiguous_binding_ids = {
            *ambiguous_current_binding_ids,
            *(item.binding_id for item in ambiguous_existing_bindings),
        }
        if ambiguous_subject_refs:
            bindings = [
                item
                for item in bindings
                if item.binding_id not in ambiguous_binding_ids
            ]
            bindings.extend(
                item.transition("dirty")
                for item in ambiguous_existing_bindings
            )
            envelopes = [
                item
                for item in envelopes
                if not ambiguous_binding_ids.intersection(
                    item.evidence_binding_ids
                )
            ]
            advancements = [
                item
                for item in advancements
                if item.binding_id not in ambiguous_binding_ids
                and item.envelope_id
                in {envelope.envelope_id for envelope in envelopes}
            ]
            for subject_ref in sorted(ambiguous_subject_refs):
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "required_subject_authority_ambiguous",
                        "subject_ref": subject_ref,
                    }
                )
        if subject_uniqueness_unresolved:
            unresolved_binding_ids = {
                binding.binding_id
                for binding in bindings
                if any(
                    coverage.subject_ref in required_subject_refs
                    for coverage in binding.subject_coverage
                )
            }
            unresolved_existing_bindings = tuple(
                binding
                for binding in value.aggregate.context_lease.bindings
                if binding.route_scope == self.profile.route_scope
                and binding.state == "valid"
                and any(
                    coverage.subject_ref in required_subject_refs
                    for coverage in binding.subject_coverage
                )
            )
            unresolved_binding_ids.update(
                item.binding_id for item in unresolved_existing_bindings
            )
            bindings = [
                item
                for item in bindings
                if item.binding_id not in unresolved_binding_ids
            ]
            bindings.extend(
                item.transition("dirty")
                for item in unresolved_existing_bindings
            )
            envelopes = [
                item
                for item in envelopes
                if not unresolved_binding_ids.intersection(
                    item.evidence_binding_ids
                )
            ]
            advancements = [
                item
                for item in advancements
                if item.binding_id not in unresolved_binding_ids
                and item.envelope_id
                in {envelope.envelope_id for envelope in envelopes}
            ]
        covered_required_refs = {
            coverage.subject_ref
            for binding in bindings
            if binding.state == "valid"
            for coverage in binding.subject_coverage
            if coverage.subject_ref in required_subject_refs
        }
        subject_coverage_complete = (
            required_subject_refs.issubset(covered_required_refs)
            and not subject_uniqueness_unresolved
            and not named_unresolved_subjects
            and not named_fact_partial_subject_refs
            and not batch_frontier_stale
        )
        if subject_uniqueness_unresolved:
            skipped.append(
                {
                    "route_scope": self.profile.route_scope,
                    "reason": "required_subject_uniqueness_unresolved",
                }
            )
        if not subject_coverage_complete:
            skipped.append(
                {
                    "route_scope": self.profile.route_scope,
                    "reason": "required_subject_coverage_incomplete",
                    "missing_subject_count": len(
                        required_subject_refs - covered_required_refs
                    ),
                    "partial_subject_count": len(
                        named_fact_partial_subject_refs
                    ),
                }
            )
        if (
            required_subjects
            and capability in _ACTION_LIKE_DESIGN_CAPABILITIES
            and not subject_coverage_complete
        ):
            dirty = self._dirty_required_subject_bindings(
                value.aggregate,
                required_subject_refs,
            )
            bindings = [
                item for item in bindings if item.state != "valid"
            ]
            bindings.extend(dirty)
            envelopes = []
            advancements = []
            if declaration.checkpoint_type == "verify":
                outcomes.append(
                    VerificationOutcome(
                        "incomplete",
                        (
                            "design_decision."
                            "required_subject_coverage_incomplete",
                        ),
                    )
                )
        elif (
            required_subjects
            and capability in {"explain", "compare"}
            and not subject_coverage_complete
            and not batch_frontier_stale
        ):
            partial_boundaries = (
                "本轮只有部分命名设计对象取得了闭合依据；"
                "已取得对象的事实不能套用于未取得对象",
                "不能据此声称命名对象之间的完整比较已经成立",
                "未取得只表示本轮没有可消费依据，不表示对象不存在或团队从未作出相关决定",
            )
            envelopes = [
                replace(
                    item,
                    confidence="medium",
                    must_not_claim=tuple(
                        dict.fromkeys(
                            (*item.must_not_claim, *partial_boundaries)
                        )
                    ),
                )
                for item in envelopes
            ]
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
        deduplicated_bindings = tuple(
            {item.binding_id: item for item in bindings}.values()
        )
        return AdapterResult(
            bindings=deduplicated_bindings,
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
            ) if deduplicated_bindings else (),
            query_status=(
                "verified"
                if declaration.checkpoint_type == "verify"
                and outcomes
                and subject_coverage_complete
                and not action_scope_unresolved
                and not partial_scope_resources
                and merge_verification_outcomes(outcomes).status == "passed"
                else "partial"
                if (
                    not subject_coverage_complete
                    or action_scope_unresolved
                    or bool(partial_scope_resources)
                )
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
