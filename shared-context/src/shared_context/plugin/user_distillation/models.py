from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ...contracts.user_knowledge import (
    CARD_TYPES,
    EVIDENCE_MODES,
    MAINTENANCE_STATES,
    WORK_DOMAINS,
    USER_SCOPE_APPLICATION_LIMIT,
)
from ...contracts.text_quality import require_clean_canonical_text
from ...contracts.utils import now_iso, sha256_text, to_plain


ADMISSION_STATES = frozenset({"admitted_work_candidate", "unbound_work_candidate", "rejected"})
ADMISSION_EVIDENCE_GAPS = frozenset(
    {
        "work_scope",
        "real_query",
        "person_difference",
        "cross_context_value",
        "action_delta",
        "route_non_duplication",
        "useful_structure",
        "transfer_safety",
        "governed_scope",
    }
)
DEEP_REJECTION_REASONS = (
    "insufficient_evidence",
    "not_owner_specific",
    "no_action_delta",
    "not_transferable",
    "unsafe_to_retain",
)
ROUTE_CLASSIFICATIONS = frozenset(
    {
        "person_knowledge",
        "project_or_route_knowledge",
        "generic_knowledge",
    }
)
CLAIM_BASES = frozenset(
    {
        "explicit_owner_statement",
        "owner_confirmation",
        "owner_authored_material",
        "demonstrated_workflow",
        "observed_pattern",
    }
)
REUSE_BASES = (
    "single_case",
    "explicit_principle",
    "personal_meaning",
    "complete_workflow",
)
ACCUMULABLE_GAPS = frozenset(
    {"person_difference", "cross_context_value", "useful_structure"}
)
CONFIRMATION_STATES = frozenset({"inferred", "owner_confirmed"})
LIFECYCLE_STATES = frozenset({"active", "superseded", "revoked", "deleted_tombstone"})
DELETE_EVIDENCE_LOCAL_CONTROL_FIELDS = frozenset(
    {
        "local_resource_id",
        "exact_local_revision",
        "exact_local_content_hash",
        "expected_local_control_revision",
        "expected_local_head_generation",
        "expected_local_lifecycle_epoch",
        "canonical_control",
    }
)
DELETE_EVIDENCE_CANONICAL_CONTROL_FIELDS = frozenset(
    {
        "canonical_resource_id",
        "exact_canonical_revision",
        "exact_canonical_content_hash",
        "expected_canonical_head_generation",
        "expected_canonical_lifecycle_epoch",
        "revoked_attestation_refs",
    }
)


@dataclass
class ScopeApplication:
    scope_ref: str
    scope_role: str
    transfer_basis: str
    expected_acl_version: int
    observed_scope_lifecycle_epoch: int
    safety_generalization_hash: str = ""
    basis_evidence_refs: list[str] = field(default_factory=list)

    def validate(self) -> None:
        if not self.scope_ref:
            raise ValueError("scope_ref_required")
        if self.scope_role not in {"primary", "applicable"}:
            raise ValueError("invalid_scope_role")
        if self.transfer_basis not in {
            "current_work_application",
            "repeated_cross_task",
            "explicit_owner_transfer",
            "route_team_publication",
        }:
            raise ValueError("invalid_transfer_basis")
        if self.expected_acl_version <= 0 or self.observed_scope_lifecycle_epoch <= 0:
            raise ValueError("scope_version_required")

    def central_attestation(self, coverage_digest: str, count: int, mode: str) -> dict[str, Any]:
        self.validate()
        return {
            "scope_ref": self.scope_ref,
            "scope_role": self.scope_role,
            "transfer_basis": self.transfer_basis,
            "safety_generalization_hash": self.safety_generalization_hash,
            "expected_acl_version": self.expected_acl_version,
            "observed_scope_lifecycle_epoch": self.observed_scope_lifecycle_epoch,
            "coverage_digest": coverage_digest,
            "evidence_count": max(1, int(count)),
            "evidence_mode": mode,
        }


@dataclass
class AdmissionDecision:
    admission_id: str
    projection_digest: str
    status: str
    reason: str
    source_projection_digest: str = ""
    anchor_id: str = ""
    safe_slice_ref: str = ""
    work_domain: str = ""
    future_use_questions: list[str] = field(default_factory=list)
    card_types: list[str] = field(default_factory=list)
    candidate_anchor: str = ""
    knowledge_candidate_ref: str = ""
    candidate_label: str = ""
    scope_applications: list[ScopeApplication] = field(default_factory=list)
    missing_evidence: list[str] = field(default_factory=list)
    complete_card_types: list[str] = field(default_factory=list)
    route_classification: str = "person_knowledge"
    semantic_match_terms: list[str] = field(default_factory=list)
    claim_basis: str = "observed_pattern"
    reuse_basis: str = "single_case"
    expires_at: str = ""
    created_at: str = field(default_factory=now_iso)

    def __post_init__(self) -> None:
        self.scope_applications = normalize_scope_applications(self.scope_applications)

    def validate(self) -> None:
        if self.status not in ADMISSION_STATES:
            raise ValueError("invalid_admission_status")
        if self.status == "admitted_work_candidate":
            if self.work_domain not in WORK_DOMAINS:
                raise ValueError("work_domain_required")
            if not self.card_types:
                raise ValueError("card_type_required")
            if not self.future_use_questions:
                raise ValueError("future_use_question_required")
            if not self.candidate_anchor:
                raise ValueError("candidate_anchor_required")
            if not self.knowledge_candidate_ref:
                raise ValueError("knowledge_candidate_ref_required")
            if not self.source_projection_digest or not self.anchor_id or not self.safe_slice_ref:
                raise ValueError("anchor_level_admission_identity_required")
            if not self.scope_applications:
                raise ValueError("scope_application_required")
            for scope in self.scope_applications:
                scope.validate()
            if self.missing_evidence:
                raise ValueError("admitted_candidate_missing_evidence_forbidden")
        if self.status == "unbound_work_candidate":
            if not self.missing_evidence:
                raise ValueError("unbound_candidate_missing_evidence_required")
            if self.candidate_anchor and not self.knowledge_candidate_ref:
                raise ValueError("knowledge_candidate_ref_required")
        unknown_gaps = set(self.missing_evidence) - ADMISSION_EVIDENCE_GAPS
        if unknown_gaps:
            raise ValueError(
                f"invalid_admission_evidence_gap:{','.join(sorted(unknown_gaps))}"
            )
        if len(self.missing_evidence) != len(set(self.missing_evidence)):
            raise ValueError("duplicate_admission_evidence_gap")
        if self.claim_basis not in CLAIM_BASES:
            raise ValueError("invalid_claim_basis")
        if self.reuse_basis not in REUSE_BASES:
            raise ValueError("invalid_reuse_basis")
        if self.route_classification not in ROUTE_CLASSIFICATIONS:
            raise ValueError("invalid_route_classification")
        if (
            self.status != "rejected"
            and self.route_classification != "person_knowledge"
        ):
            raise ValueError("non_person_knowledge_must_be_rejected")
        if len(self.semantic_match_terms) > 12 or any(
            not isinstance(item, str) or not item.strip()
            for item in self.semantic_match_terms
        ):
            raise ValueError("semantic_match_terms_invalid")
        unknown_types = set(self.card_types) - CARD_TYPES
        if unknown_types:
            raise ValueError(f"invalid_card_type:{','.join(sorted(unknown_types))}")
        if len(self.card_types) != len(set(self.card_types)):
            raise ValueError("duplicate_card_type")
        unknown_complete_types = set(self.complete_card_types) - set(
            self.card_types
        )
        if unknown_complete_types:
            raise ValueError(
                "complete_card_type_outside_candidates:"
                + ",".join(sorted(unknown_complete_types))
            )
        if len(self.complete_card_types) != len(
            set(self.complete_card_types)
        ):
            raise ValueError("duplicate_complete_card_type")
        if (
            self.status == "admitted_work_candidate"
            and set(self.complete_card_types) != set(self.card_types)
        ):
            raise ValueError("admitted_card_structure_incomplete")


@dataclass
class EvidenceClaim:
    claim_id: str
    owner_user_id: str
    candidate_anchor: str
    card_type: str
    safe_summary: str
    evidence_mode: str
    claim_basis: str
    cluster_id: str
    episode_id: str
    episode_boundary_ref: str
    episode_slice_ref: str
    source_ref_id: str
    source_generation: int
    source_range_class: str
    source_hmac_digest: str
    hmac_key_id: str
    projection_version: str
    occurred_at: str
    scope_applications: list[ScopeApplication]
    ledger_state: str = "candidate"
    source_availability: str = "readable"
    live_card_ref_count: int = 0
    coverage: dict[str, Any] = field(default_factory=dict)
    contradiction_refs: list[str] = field(default_factory=list)
    correction_refs: list[str] = field(default_factory=list)
    source_cursor_from: int = 0
    source_cursor_to: int = 0
    source_projection_digest: str = ""
    structure_complete: bool = False
    reuse_basis: str = "single_case"
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    def __post_init__(self) -> None:
        self.scope_applications = normalize_scope_applications(self.scope_applications)

    def validate(self) -> None:
        if self.card_type not in CARD_TYPES:
            raise ValueError("invalid_card_type")
        if self.evidence_mode not in EVIDENCE_MODES:
            raise ValueError("invalid_evidence_mode")
        if self.ledger_state not in {"candidate", "attached", "contradicted", "discarded"}:
            raise ValueError("invalid_ledger_state")
        if self.source_availability not in {"readable", "pruned", "missing", "permission_lost"}:
            raise ValueError("invalid_source_availability")
        if not isinstance(self.structure_complete, bool):
            raise ValueError("evidence_structure_complete_boolean_required")
        if self.reuse_basis not in (*REUSE_BASES, "insufficient"):
            raise ValueError("invalid_evidence_reuse_basis")
        if (
            not self.safe_summary
            or not self.source_hmac_digest
            or not self.cluster_id
            or not self.episode_id
            or not self.episode_boundary_ref
            or not self.episode_slice_ref
        ):
            raise ValueError("evidence_contract_incomplete")
        for scope in self.scope_applications:
            scope.validate()


@dataclass
class KnowledgeCardDraft:
    local_resource_id: str
    owner_user_id: str
    resource_type: str
    title: str
    summary: str
    work_domain: str
    candidate_anchor: str
    candidate_identity: str
    content_body: str
    scope_applications: list[ScopeApplication]
    evidence_refs: list[str]
    source_workspace_ids: list[str] = field(default_factory=list)
    transferable_application_contexts: list[str] = field(default_factory=list)
    origin_examples: list[str] = field(default_factory=list)
    person_specific_delta: str = ""
    domain_tags: list[str] = field(default_factory=list)
    problem_types: list[str] = field(default_factory=list)
    question_types: list[str] = field(default_factory=list)
    future_use_questions: list[str] = field(default_factory=list)
    relation_refs: list[dict[str, Any]] = field(default_factory=list)
    method_components: list[dict[str, Any]] = field(default_factory=list)
    claim_basis: str = "observed_pattern"
    confirmation_state: str = "inferred"
    maintenance_state: str = "clean"
    lifecycle_status: str = "active"
    extraction_confidence: float = 0.0
    based_on_canonical_resource_id: str = ""
    based_on_canonical_revision: int = 0
    based_on_canonical_content_hash: str = ""
    created_at: str = field(default_factory=now_iso)

    def __post_init__(self) -> None:
        self.scope_applications = normalize_scope_applications(self.scope_applications)

    @property
    def content_hash(self) -> str:
        return sha256_text(self.content_body)

    def validate(self) -> None:
        require_clean_canonical_text(
            to_plain(self),
            error_prefix="user_card_text_quality_invalid",
        )
        if self.resource_type not in CARD_TYPES:
            raise ValueError("invalid_card_type")
        if self.work_domain not in WORK_DOMAINS:
            raise ValueError("invalid_work_domain")
        if self.confirmation_state not in CONFIRMATION_STATES:
            raise ValueError("invalid_confirmation_state")
        if self.maintenance_state not in MAINTENANCE_STATES:
            raise ValueError("invalid_maintenance_state")
        if self.lifecycle_status not in LIFECYCLE_STATES:
            raise ValueError("invalid_lifecycle_status")
        if not self.local_resource_id or not self.owner_user_id or not self.candidate_anchor or not self.candidate_identity:
            raise ValueError("card_identity_incomplete")
        required_content = {
            "title": self.title.strip(),
            "content_body": self.content_body.strip(),
            "future_use_questions": self.future_use_questions,
            "person_specific_delta": self.person_specific_delta.strip(),
        }
        missing_content = [
            field_name
            for field_name, field_value in required_content.items()
            if not field_value
        ]
        if missing_content:
            raise ValueError(
                "card_content_incomplete:" + ",".join(missing_content)
            )
        if not self.evidence_refs:
            raise ValueError("card_evidence_required")
        if len(self.transferable_application_contexts) > 12 or any(
            not isinstance(item, str) or not item.strip()
            for item in self.transferable_application_contexts
        ):
            raise ValueError("card_transferable_application_contexts_invalid")
        if len(self.origin_examples) > 12 or any(
            not isinstance(item, str) or not item.strip()
            for item in self.origin_examples
        ):
            raise ValueError("card_origin_examples_invalid")
        for scope in self.scope_applications:
            scope.validate()
        validate_card_shape(self)


@dataclass
class OwnerKnowledgeCommand:
    command_id: str
    command_payload_hash: str
    operation: str
    owner_user_id: str
    endpoint_id: str
    target_resource_ref: dict[str, Any]
    requested_resource_type: str = ""
    expected_revision: int = 0
    expected_content_hash: str = ""
    expected_head_generation: int = 0
    expected_lifecycle_epoch: int = 0
    scope_ref: str = ""
    expected_acl_version: int = 0
    expected_scope_lifecycle_epoch: int = 0
    structured_patch_or_owner_text: str = ""
    evidence_claim_ids: list[str] = field(default_factory=list)
    expected_ledger_revisions: list[int] = field(default_factory=list)
    affected_card_controls: list[dict[str, Any]] = field(default_factory=list)
    component_control: dict[str, Any] = field(default_factory=dict)
    card_evidence_mode: str = "detach_only"
    created_at: str = field(default_factory=now_iso)

    def validate(self) -> None:
        if self.operation not in {
            "teach",
            "review",
            "correct",
            "confirm",
            "revoke",
            "delete",
            "delete_evidence",
            "bind_component",
            "grant_component_access",
        }:
            raise ValueError("invalid_owner_command_operation")
        if not self.command_id or not self.command_payload_hash or not self.owner_user_id or not self.endpoint_id:
            raise ValueError("owner_command_identity_incomplete")
        if self.operation not in {"teach", "delete_evidence"} and not self.target_resource_ref:
            raise ValueError("owner_command_target_required")
        if self.operation not in {"teach", "delete_evidence"}:
            kind = str(self.target_resource_ref.get("identity_kind", ""))
            expected_key = {
                "local_generated_asset": "local_resource_id",
                "canonical_generated_asset": "canonical_resource_id",
            }.get(kind, "")
            if (
                not expected_key
                or set(self.target_resource_ref)
                != {"identity_kind", expected_key}
                or not str(self.target_resource_ref.get(expected_key, ""))
            ):
                raise ValueError("owner_command_target_invalid")
        if self.operation == "teach" and self.requested_resource_type not in CARD_TYPES:
            raise ValueError("teach_resource_type_required")
        if self.operation in {
            "confirm",
            "correct",
            "revoke",
            "delete",
            "bind_component",
            "grant_component_access",
        }:
            if (
                self.expected_revision <= 0
                or not _is_sha256_digest(self.expected_content_hash)
            ):
                raise ValueError("owner_command_exact_revision_required")
        if self.operation in {
            "correct",
            "confirm",
            "revoke",
            "delete",
        } and (
            self.expected_head_generation <= 0
            or self.expected_lifecycle_epoch <= 0
        ):
            raise ValueError("owner_command_head_and_lifecycle_required")
        if self.operation in {"bind_component", "grant_component_access"}:
            if not self.component_control.get("component_ref_id"):
                raise ValueError("component_control_ref_required")
            if not str(
                self.component_control.get("expected_full_content_digest", "")
            ).startswith("sha256:"):
                raise ValueError("component_control_exact_digest_required")
            local_fields = (
                str(self.component_control.get("local_artifact_id", "")),
                str(self.component_control.get("local_binding_id", "")),
                int(
                    self.component_control.get(
                        "expected_local_artifact_record_revision", 0
                    )
                    or 0
                ),
            )
            has_local = bool(local_fields[0] and local_fields[1] and local_fields[2] > 0)
            if any(bool(item) for item in local_fields) and not has_local:
                raise ValueError("component_control_exact_local_artifact_required")
            canonical_fields = (
                str(
                    self.component_control.get(
                        "canonical_artifact_resource_id", ""
                    )
                ),
                str(
                    self.component_control.get(
                        "canonical_artifact_view_id", ""
                    )
                ),
                int(
                    self.component_control.get(
                        "canonical_artifact_view_revision", 0
                    )
                    or 0
                ),
                str(self.component_control.get("route_scope", "")),
                str(self.component_control.get("governed_scope_ref", "")),
                int(
                    self.component_control.get(
                        "expected_canonical_artifact_record_revision", 0
                    )
                    or 0
                ),
            )
            has_canonical = bool(
                canonical_fields[0]
                and canonical_fields[1]
                and canonical_fields[2] > 0
                and canonical_fields[3]
                and canonical_fields[4]
                and canonical_fields[5] > 0
            )
            if any(bool(item) for item in canonical_fields) and not has_canonical:
                raise ValueError(
                    "component_control_exact_canonical_artifact_required"
                )
            if has_canonical and canonical_fields[3] != "user_distillation":
                raise ValueError("component_control_route_scope_invalid")
            if self.operation == "bind_component" and not (
                has_local or has_canonical
            ):
                raise ValueError("component_control_artifact_required")
            if self.operation == "grant_component_access" and not has_canonical:
                raise ValueError(
                    "component_control_exact_canonical_artifact_required"
                )
        if self.operation == "bind_component" and not self.component_control.get(
            "expected_component_contract_hash"
        ):
            raise ValueError("component_control_contract_hash_required")
        if self.operation == "bind_component" and self.component_control.get(
            "content_strategy"
        ) != "owner_read_through":
            raise ValueError("component_content_strategy_invalid")
        if self.operation == "grant_component_access":
            if (
                not self.scope_ref
                or self.expected_acl_version <= 0
                or self.expected_scope_lifecycle_epoch <= 0
            ):
                raise ValueError("component_access_scope_required")
            if self.component_control["access_action"] not in {
                "grant",
                "withdraw",
            }:
                raise ValueError("component_access_action_invalid")
            if (
                self.component_control["access_action"] == "grant"
                and not self.component_control.get("local_artifact_id")
            ):
                raise ValueError(
                    "component_access_initiating_local_artifact_required"
                )
            if self.component_control["access_action"] == "grant":
                operations = self.component_control.get("read_operations")
                if (
                    not isinstance(operations, list)
                    or not operations
                    or any(
                        not isinstance(item, str)
                        or item
                        not in {"summary", "search", "line_range", "full_text"}
                        for item in operations
                    )
                    or len(set(operations)) != len(operations)
                ):
                    raise ValueError("component_access_operations_invalid")
            if self.component_control["access_action"] == "withdraw" and (
                not self.component_control.get("expected_grant_id")
                or int(
                    self.component_control.get("expected_grant_revision", 0)
                    or 0
                )
                <= 0
            ):
                raise ValueError("component_access_withdraw_grant_required")
        if self.operation == "delete_evidence" and not self.evidence_claim_ids:
            raise ValueError("delete_evidence_claims_required")
        if self.operation == "delete_evidence":
            if len(self.evidence_claim_ids) != len(self.expected_ledger_revisions):
                raise ValueError("delete_evidence_ledger_revisions_required")
            if (
                any(not item for item in self.evidence_claim_ids)
                or len(set(self.evidence_claim_ids)) != len(self.evidence_claim_ids)
                or any(int(item) <= 0 for item in self.expected_ledger_revisions)
            ):
                raise ValueError("delete_evidence_ledger_controls_invalid")
            if not self.affected_card_controls:
                raise ValueError("delete_evidence_affected_controls_required")
            seen_local_ids: set[str] = set()
            seen_canonical_ids: set[str] = set()
            for control in self.affected_card_controls:
                if not isinstance(control, dict) or not set(control).issubset(
                    DELETE_EVIDENCE_LOCAL_CONTROL_FIELDS
                ):
                    raise ValueError("delete_evidence_local_control_fields_invalid")
                local_id = str(control.get("local_resource_id", ""))
                if not local_id or local_id in seen_local_ids:
                    raise ValueError("delete_evidence_local_control_identity_invalid")
                seen_local_ids.add(local_id)
                if (
                    int(control.get("exact_local_revision", 0) or 0) <= 0
                    or not _is_sha256_digest(
                        str(control.get("exact_local_content_hash", ""))
                    )
                    or int(
                        control.get("expected_local_control_revision", 0) or 0
                    )
                    <= 0
                    or int(
                        control.get("expected_local_head_generation", 0) or 0
                    )
                    <= 0
                    or int(
                        control.get("expected_local_lifecycle_epoch", 0) or 0
                    )
                    <= 0
                ):
                    raise ValueError("delete_evidence_local_control_cas_incomplete")
                if "canonical_control" not in control:
                    continue
                canonical = control["canonical_control"]
                if (
                    not isinstance(canonical, dict)
                    or set(canonical) != DELETE_EVIDENCE_CANONICAL_CONTROL_FIELDS
                ):
                    raise ValueError(
                        "delete_evidence_canonical_control_fields_invalid"
                    )
                canonical_id = str(canonical.get("canonical_resource_id", ""))
                revoked_refs = canonical.get("revoked_attestation_refs")
                if (
                    not canonical_id
                    or canonical_id in seen_canonical_ids
                    or int(canonical.get("exact_canonical_revision", 0) or 0)
                    <= 0
                    or not _is_sha256_digest(
                        str(canonical.get("exact_canonical_content_hash", ""))
                    )
                    or int(
                        canonical.get("expected_canonical_head_generation", 0)
                        or 0
                    )
                    <= 0
                    or int(
                        canonical.get("expected_canonical_lifecycle_epoch", 0)
                        or 0
                    )
                    <= 0
                    or not isinstance(revoked_refs, list)
                    or not revoked_refs
                    or any(not isinstance(item, str) or not item for item in revoked_refs)
                    or len(set(revoked_refs)) != len(revoked_refs)
                ):
                    raise ValueError(
                        "delete_evidence_canonical_control_cas_incomplete"
                    )
                seen_canonical_ids.add(canonical_id)
        if self.card_evidence_mode not in {"detach_only", "delete_unreferenced"}:
            raise ValueError("invalid_card_evidence_mode")


def _is_sha256_digest(value: str) -> bool:
    return (
        len(value) == 71
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def validate_card_shape(card: KnowledgeCardDraft) -> None:
    body = card.content_body.lower()
    if card.resource_type == "user_lexicon_entry":
        required = ("核心含义", "语境义项", "行动翻译", "常见误解")
    elif card.resource_type == "user_judgment_lens":
        required = ("决策问题", "信号优先级", "权衡", "例外")
    elif card.resource_type == "user_method_playbook":
        required = ("步骤", "质量门", "停止条件", "个人归属")
    else:
        required = ("触发信号", "协作意图", "推荐响应", "不应采取")
    missing = [item for item in required if item not in body and item.encode("utf-8").decode("utf-8") not in body]
    if missing:
        raise ValueError(f"card_shape_incomplete:{','.join(missing)}")


def usable_evidence(card_type: str, evidence: list[EvidenceClaim]) -> list[EvidenceClaim]:
    return [
        item for item in evidence
        if item.card_type == card_type
        and item.ledger_state in {"candidate", "attached"}
        and item.source_availability != "permission_lost"
        and item.reuse_basis != "insufficient"
    ]


def evidence_threshold(card_type: str, evidence: list[EvidenceClaim]) -> bool:
    matching = usable_evidence(card_type, evidence)
    if any(item.evidence_mode == "owner_correction" for item in matching):
        return True
    if any(
        item.evidence_mode
        in {"explicit_owner_statement", "owner_authored_material"}
        and item.claim_basis != "owner_confirmation"
        and item.structure_complete
        for item in matching
    ):
        return True
    if card_type == "user_method_playbook" and any(
        item.evidence_mode == "demonstrated_workflow"
        and item.structure_complete
        for item in matching
    ):
        return True
    episodes = {item.episode_id for item in matching if item.episode_id}
    if card_type == "user_lexicon_entry":
        return len(episodes) >= 2
    if card_type == "user_judgment_lens":
        return len(episodes) >= 2 and any(item.evidence_mode == "repeated_usage" for item in matching)
    if card_type == "user_method_playbook":
        return len(episodes) >= 2 and any(item.evidence_mode == "demonstrated_workflow" for item in matching)
    if card_type == "user_collaboration_protocol":
        return len(episodes) >= 2
    raise ValueError("invalid_card_type")


def normalize_scope_applications(values: list[ScopeApplication | dict[str, Any]]) -> list[ScopeApplication]:
    if not isinstance(values, list):
        raise TypeError("invalid_scope_applications")
    if len(values) > USER_SCOPE_APPLICATION_LIMIT:
        raise ValueError("scope_application_limit_exceeded")
    normalized: list[ScopeApplication] = []
    allowed = set(ScopeApplication.__dataclass_fields__)
    for value in values:
        if isinstance(value, ScopeApplication):
            normalized.append(value)
            continue
        if not isinstance(value, dict):
            raise TypeError("invalid_scope_application")
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise ValueError(
                f"ScopeApplication_unknown_fields:{','.join(unknown)}"
            )
        normalized.append(ScopeApplication(**value))
    scope_refs = [item.scope_ref for item in normalized]
    if len(scope_refs) != len(set(scope_refs)):
        raise ValueError("duplicate_scope_application")
    return normalized
