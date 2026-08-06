from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Mapping, TypeAlias

from shared_context.contracts.utils import sha256_text, stable_id

from ._validation import (
    AssistDomainError,
    MAX_OUTPUT_TARGET_LENGTH,
    boolean,
    bounded_text,
    bounded_token,
    json_mapping,
    nonnegative_int,
    opaque_id,
    public_project_id,
    require_exact_fields,
    require_mapping,
    sha256_digest,
    string_tuple,
)
from .mode_instance import (
    PROFESSIONAL_LENS_FORBIDDEN_USES,
    professional_lens_focus_identity_is_valid,
)
from .output_use import PROFESSIONAL_LENS_ALLOWED_USES
from .work_view_token import WorkViewToken


CONSUMPTION_ENVELOPE_SCHEMA = "consumption_envelope.v2"
EVIDENCE_CLAIM_SCHEMA = "evidence_claim.v2"
ACTION_GUIDANCE_SCHEMA = "action_guidance.v1"
EVIDENCE_CLAIMS_PAYLOAD_SCHEMA = "evidence_claims_payload.v2"
PROFESSIONAL_LENS_VIEW_SCHEMA = "professional_lens_view.v3"
WORK_APPLICATION_ITEM_SCHEMA = "work_application_item.v2"
WORK_APPLICATION_VIEW_SCHEMA = "work_application_view.v2"
CONFLICT_FACT_SCHEMA = "conflict_fact.v1"
CONFLICT_ITEM_SCHEMA = "conflict_item.v2"
CONFLICT_VIEW_SCHEMA = "conflict_view.v2"
PAYLOAD_TYPES = frozenset(
    {
        "evidence_claims",
        "professional_lens_view",
        "work_application_view",
        "conflict_view",
    }
)
CONSUMPTION_CAPABILITIES = frozenset(
    {
        "explain",
        "apply",
        "review_against",
        "generate_from",
        "compare",
        "activate_lens",
        "watch_delta",
        "verify_against",
        "compose",
    }
)
PROFESSIONAL_LENS_VIEW_ALLOWED_USES = frozenset(
    {"explain", "apply", "review_against", "generate_from"}
)
PROFESSIONAL_LENS_VIEW_USE_CONTRACT_KINDS = frozenset(
    {"one_shot_capability", "persistent_output"}
)
FRESHNESS_VALUES = frozenset({"current", "historical", "pending", "unverified"})
CONFIDENCE_VALUES = frozenset({"high", "medium", "low"})
WORK_APPLICATION_KINDS = frozenset(
    {
        "work_brief",
        "work_delta",
        "next_best_action",
        "decision_queue",
        "verification_queue",
        "completion_gate",
    }
)
WORK_APPLICATION_FACT_SCHEMAS = frozenset(
    {
        "work_object_facts.v1",
        "work_package_delivery_facts.v1",
        "feature_delivery_facts.v1",
        "matched_work_summary_facts.v2",
        "work_action_facts.v1",
        "priority_entry_conclusion_facts.v1",
    }
)
_FEATURE_DELIVERY_CATEGORIES = (
    "implementation_reported_complete",
    "verification_pending_after_completion_claim",
    "reported_blocker",
    "waiting_on_dependency",
)
_QUERY_PROGRESS_COUNT_FIELDS = (
    "matched",
    "no_progress_observed",
    "implementation_in_progress",
    "implementation_reported_complete",
    "verification_pending_after_completion_claim",
    "reported_blocker",
    "waiting_on_dependency",
    "formal_done",
    "verification_failed",
)
_QUERY_NOTABLE_CATEGORIES = (
    "implementation_reported_complete",
    "implementation_in_progress",
    "reported_blocker",
    "waiting_on_dependency",
    "verification_failed",
)


def evidence_claim_ref(
    exact_selector: Mapping[str, Any],
    fragment_locator: str,
    claim: str,
    comparison_key: str = "",
    semantic_value: str = "",
) -> str:
    selector = json_mapping(
        exact_selector,
        "exact_selector",
        max_bytes=32_000,
        allow_empty=False,
    )
    fragment = bounded_text(
        fragment_locator,
        "fragment_locator",
        maximum=512,
        required=True,
    )
    normalized_claim = re.sub(r"\s+", " ", claim).strip()
    bounded_text(normalized_claim, "claim", maximum=4000, required=True)
    material = {
        "exact_selector_digest": sha256_text(
            json.dumps(
                selector,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        ),
        "fragment_locator": fragment,
        "normalized_claim_digest": sha256_text(normalized_claim),
        "comparison_key": str(comparison_key).strip(),
        "semantic_value_digest": (
            sha256_text(str(semantic_value).strip()) if str(semantic_value).strip() else ""
        ),
    }
    return stable_id(
        "claim",
        json.dumps(material, sort_keys=True, separators=(",", ":")),
    )


@dataclass(frozen=True)
class EvidenceClaim:
    evidence_claim_ref: str
    claim: str
    role: str
    boundaries: tuple[str, ...] = ()
    must_not_claim: tuple[str, ...] = ()
    comparison_key: str = ""
    semantic_value: str = ""

    def __post_init__(self) -> None:
        opaque_id(self.evidence_claim_ref, "evidence_claim_ref")
        bounded_text(self.claim, "claim", maximum=4000, required=True)
        if self.role not in {
            "must_follow",
            "should_follow",
            "reference",
            "historical",
            "unverified",
        }:
            raise AssistDomainError("evidence_claim_role_invalid")
        string_tuple(
            self.boundaries,
            "claim_boundaries",
            maximum_items=32,
            item_maximum=512,
        )
        string_tuple(
            self.must_not_claim,
            "claim_must_not_claim",
            maximum_items=32,
            item_maximum=512,
        )
        comparison_key = bounded_text(
            self.comparison_key,
            "evidence_claim_comparison_key",
            maximum=512,
        )
        semantic_value = bounded_text(
            self.semantic_value,
            "evidence_claim_semantic_value",
            maximum=1000,
        )
        if bool(comparison_key) != bool(semantic_value):
            raise AssistDomainError("evidence_claim_comparison_incomplete")

    @classmethod
    def from_evidence(
        cls,
        *,
        exact_selector: Mapping[str, Any],
        fragment_locator: str,
        claim: str,
        role: str,
        boundaries: tuple[str, ...] = (),
        must_not_claim: tuple[str, ...] = (),
        comparison_key: str = "",
        semantic_value: str = "",
    ) -> "EvidenceClaim":
        return cls(
            evidence_claim_ref=evidence_claim_ref(
                exact_selector,
                fragment_locator,
                claim,
                comparison_key,
                semantic_value,
            ),
            claim=claim,
            role=role,
            boundaries=boundaries,
            must_not_claim=must_not_claim,
            comparison_key=comparison_key,
            semantic_value=semantic_value,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": EVIDENCE_CLAIM_SCHEMA,
            "evidence_claim_ref": self.evidence_claim_ref,
            "claim": self.claim,
            "role": self.role,
            "boundaries": list(self.boundaries),
            "must_not_claim": list(self.must_not_claim),
            "comparison_key": self.comparison_key,
            "semantic_value": self.semantic_value,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "EvidenceClaim":
        data = require_mapping(value, "evidence_claim")
        require_exact_fields(
            data,
            {
                "schema",
                "evidence_claim_ref",
                "claim",
                "role",
                "boundaries",
                "must_not_claim",
                "comparison_key",
                "semantic_value",
            },
            "evidence_claim",
        )
        if data["schema"] != EVIDENCE_CLAIM_SCHEMA:
            raise AssistDomainError("evidence_claim_schema_invalid")
        return cls(
            evidence_claim_ref=opaque_id(
                data["evidence_claim_ref"], "evidence_claim_ref"
            ),
            claim=bounded_text(data["claim"], "claim", maximum=4000, required=True),
            role=bounded_token(data["role"], "role"),
            boundaries=string_tuple(
                data["boundaries"],
                "claim_boundaries",
                maximum_items=32,
                item_maximum=512,
            ),
            must_not_claim=string_tuple(
                data["must_not_claim"],
                "claim_must_not_claim",
                maximum_items=32,
                item_maximum=512,
            ),
            comparison_key=bounded_text(
                data["comparison_key"],
                "evidence_claim_comparison_key",
                maximum=512,
            ),
            semantic_value=bounded_text(
                data["semantic_value"],
                "evidence_claim_semantic_value",
                maximum=1000,
            ),
        )


@dataclass(frozen=True)
class ActionGuidance:
    guidance_id: str
    guidance_kind: str
    steps: tuple[str, ...]
    preconditions: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        opaque_id(self.guidance_id, "action_guidance_id")
        if self.guidance_kind not in {
            "rule",
            "skill",
            "workflow",
            "tooling",
            "context_asset",
            "project_context",
            "design_delta",
        }:
            raise AssistDomainError("action_guidance_kind_invalid")
        string_tuple(
            self.steps,
            "action_guidance_steps",
            maximum_items=24,
            item_maximum=1000,
            allow_empty=False,
        )
        string_tuple(
            self.preconditions,
            "action_guidance_preconditions",
            maximum_items=24,
            item_maximum=1000,
        )
        string_tuple(
            self.checks,
            "action_guidance_checks",
            maximum_items=24,
            item_maximum=1000,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": ACTION_GUIDANCE_SCHEMA,
            "guidance_id": self.guidance_id,
            "guidance_kind": self.guidance_kind,
            "steps": list(self.steps),
            "preconditions": list(self.preconditions),
            "checks": list(self.checks),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ActionGuidance":
        data = require_mapping(value, "action_guidance")
        require_exact_fields(
            data,
            {
                "schema",
                "guidance_id",
                "guidance_kind",
                "steps",
                "preconditions",
                "checks",
            },
            "action_guidance",
        )
        if data["schema"] != ACTION_GUIDANCE_SCHEMA:
            raise AssistDomainError("action_guidance_schema_invalid")
        return cls(
            guidance_id=opaque_id(data["guidance_id"], "action_guidance_id"),
            guidance_kind=bounded_token(data["guidance_kind"], "guidance_kind"),
            steps=string_tuple(
                data["steps"],
                "action_guidance_steps",
                maximum_items=24,
                item_maximum=1000,
                allow_empty=False,
            ),
            preconditions=string_tuple(
                data["preconditions"],
                "action_guidance_preconditions",
                maximum_items=24,
                item_maximum=1000,
            ),
            checks=string_tuple(
                data["checks"],
                "action_guidance_checks",
                maximum_items=24,
                item_maximum=1000,
            ),
        )


@dataclass(frozen=True)
class EvidenceClaimsPayload:
    claims: tuple[EvidenceClaim, ...]
    action_guidance: tuple[ActionGuidance, ...] = ()

    def __post_init__(self) -> None:
        if not self.claims or len(self.claims) > 64:
            raise AssistDomainError("evidence_claims_count_invalid")
        if any(not isinstance(item, EvidenceClaim) for item in self.claims):
            raise AssistDomainError("evidence_claim_invalid")
        refs = [item.evidence_claim_ref for item in self.claims]
        if len(refs) != len(set(refs)):
            raise AssistDomainError("evidence_claim_duplicate")
        if len(self.action_guidance) > 32 or any(
            not isinstance(item, ActionGuidance) for item in self.action_guidance
        ):
            raise AssistDomainError("action_guidance_invalid")
        guidance_ids = [item.guidance_id for item in self.action_guidance]
        if len(guidance_ids) != len(set(guidance_ids)):
            raise AssistDomainError("action_guidance_duplicate")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": EVIDENCE_CLAIMS_PAYLOAD_SCHEMA,
            "claims": [item.to_dict() for item in self.claims],
            "action_guidance": [item.to_dict() for item in self.action_guidance],
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "EvidenceClaimsPayload":
        data = require_mapping(value, "evidence_claims_payload")
        require_exact_fields(
            data,
            {"schema", "claims", "action_guidance"},
            "evidence_claims_payload",
        )
        if data["schema"] != EVIDENCE_CLAIMS_PAYLOAD_SCHEMA:
            raise AssistDomainError("evidence_claims_payload_schema_invalid")
        raw = data["claims"]
        if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
            raise AssistDomainError("evidence_claims_array_required")
        guidance = data["action_guidance"]
        if isinstance(guidance, (str, bytes)) or not isinstance(
            guidance, (list, tuple)
        ):
            raise AssistDomainError("action_guidance_array_required")
        return cls(
            claims=tuple(
                EvidenceClaim.from_dict(require_mapping(item, "evidence_claim"))
                for item in raw
            ),
            action_guidance=tuple(
                ActionGuidance.from_dict(require_mapping(item, "action_guidance"))
                for item in guidance
            ),
        )


@dataclass(frozen=True)
class ProfessionalLensViewPayload:
    subject_user_id: str
    focus_identity: str
    use_contract_kind: str
    allowed_uses: tuple[str, ...]
    forbidden_uses: tuple[str, ...]
    method_claims: tuple[EvidenceClaim, ...]
    precedence: str = "below_official_project_facts"

    def __post_init__(self) -> None:
        opaque_id(self.subject_user_id, "subject_user_id")
        if not professional_lens_focus_identity_is_valid(
            self.focus_identity
        ):
            raise AssistDomainError("professional_lens_focus_identity_invalid")
        allowed_uses = string_tuple(
            self.allowed_uses,
            "professional_lens_allowed_uses",
            maximum_items=16,
            item_maximum=64,
            allow_empty=False,
        )
        use_contract_kind = bounded_token(
            self.use_contract_kind,
            "professional_lens_view_use_contract_kind",
        )
        if use_contract_kind not in PROFESSIONAL_LENS_VIEW_USE_CONTRACT_KINDS:
            raise AssistDomainError(
                "professional_lens_view_use_contract_kind_invalid"
            )
        allowed_set = (
            PROFESSIONAL_LENS_VIEW_ALLOWED_USES
            if use_contract_kind == "one_shot_capability"
            else PROFESSIONAL_LENS_ALLOWED_USES
        )
        if not set(allowed_uses).issubset(allowed_set):
            raise AssistDomainError(
                "professional_lens_view_allowed_use_invalid"
            )
        if (
            use_contract_kind == "one_shot_capability"
            and len(allowed_uses) != 1
        ):
            raise AssistDomainError(
                "professional_lens_view_one_shot_use_count_invalid"
            )
        forbidden = string_tuple(
            self.forbidden_uses,
            "professional_lens_forbidden_uses",
            maximum_items=16,
            item_maximum=96,
            allow_empty=False,
        )
        if set(forbidden) != PROFESSIONAL_LENS_FORBIDDEN_USES:
            raise AssistDomainError("professional_lens_forbidden_uses_incomplete")
        if not self.method_claims or len(self.method_claims) > 32:
            raise AssistDomainError("professional_lens_method_claims_count_invalid")
        if any(not isinstance(item, EvidenceClaim) for item in self.method_claims):
            raise AssistDomainError("professional_lens_method_claim_invalid")
        if self.precedence != "below_official_project_facts":
            raise AssistDomainError("professional_lens_precedence_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PROFESSIONAL_LENS_VIEW_SCHEMA,
            "subject_user_id": self.subject_user_id,
            "focus_identity": self.focus_identity,
            "use_contract_kind": self.use_contract_kind,
            "allowed_uses": list(self.allowed_uses),
            "forbidden_uses": list(self.forbidden_uses),
            "method_claims": [item.to_dict() for item in self.method_claims],
            "precedence": self.precedence,
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "ProfessionalLensViewPayload":
        data = require_mapping(value, "professional_lens_view")
        require_exact_fields(
            data,
            {
                "schema",
                "subject_user_id",
                "focus_identity",
                "use_contract_kind",
                "allowed_uses",
                "forbidden_uses",
                "method_claims",
                "precedence",
            },
            "professional_lens_view",
        )
        if data["schema"] != PROFESSIONAL_LENS_VIEW_SCHEMA:
            raise AssistDomainError("professional_lens_view_schema_invalid")
        raw = data["method_claims"]
        if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
            raise AssistDomainError("professional_lens_method_claims_array_required")
        return cls(
            subject_user_id=opaque_id(data["subject_user_id"], "subject_user_id"),
            focus_identity=(
                str(data["focus_identity"])
                if isinstance(data["focus_identity"], str)
                else ""
            ),
            use_contract_kind=bounded_token(
                data["use_contract_kind"],
                "professional_lens_view_use_contract_kind",
            ),
            allowed_uses=string_tuple(
                data["allowed_uses"],
                "professional_lens_allowed_uses",
                maximum_items=16,
                item_maximum=64,
                allow_empty=False,
            ),
            forbidden_uses=string_tuple(
                data["forbidden_uses"],
                "professional_lens_forbidden_uses",
                maximum_items=16,
                item_maximum=96,
                allow_empty=False,
            ),
            method_claims=tuple(
                EvidenceClaim.from_dict(require_mapping(item, "evidence_claim"))
                for item in raw
            ),
            precedence=bounded_token(data["precedence"], "precedence"),
        )


def _fact_string_list(
    value: Any,
    label: str,
    *,
    maximum_items: int,
    item_maximum: int = 512,
) -> list[str]:
    return list(
        string_tuple(
            value,
            label,
            maximum_items=maximum_items,
            item_maximum=item_maximum,
        )
    )


def _fact_count_map(
    value: Any,
    label: str,
    *,
    maximum_items: int = 32,
    exact_keys: tuple[str, ...] | None = None,
) -> dict[str, int]:
    selected = require_mapping(value, label)
    if len(selected) > maximum_items:
        raise AssistDomainError(f"{label}_too_many_items")
    if exact_keys is not None:
        require_exact_fields(selected, set(exact_keys), label)
    result: dict[str, int] = {}
    for raw_key, raw_count in selected.items():
        key = bounded_token(raw_key, f"{label}_key")
        result[key] = nonnegative_int(raw_count, f"{label}_{key}")
    return result


def _fact_references(
    value: Any,
    label: str,
    *,
    maximum_items: int = 8,
) -> list[dict[str, str]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise AssistDomainError(f"{label}_array_required")
    if len(value) > maximum_items:
        raise AssistDomainError(f"{label}_too_many_items")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in value:
        selected = require_mapping(raw, f"{label}_item")
        require_exact_fields(
            selected,
            {"work_package_id", "title"},
            f"{label}_item",
        )
        work_package_id = bounded_text(
            selected["work_package_id"],
            f"{label}_work_package_id",
            maximum=192,
            required=True,
        )
        if work_package_id in seen:
            raise AssistDomainError(f"{label}_duplicates_forbidden")
        seen.add(work_package_id)
        result.append(
            {
                "work_package_id": work_package_id,
                "title": bounded_text(
                    selected["title"],
                    f"{label}_title",
                    maximum=1000,
                ),
            }
        )
    return result


def _fact_notable_references(
    value: Any,
    label: str,
    *,
    maximum_items: int = 4,
) -> list[dict[str, str]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise AssistDomainError(f"{label}_array_required")
    if len(value) > maximum_items:
        raise AssistDomainError(f"{label}_too_many_items")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in value:
        selected = require_mapping(raw, f"{label}_item")
        require_exact_fields(
            selected,
            {
                "work_package_id",
                "title",
                "latest_progress",
                "current_blocker",
                "next_action",
            },
            f"{label}_item",
        )
        work_package_id = bounded_text(
            selected["work_package_id"],
            f"{label}_work_package_id",
            maximum=192,
            required=True,
        )
        if work_package_id in seen:
            raise AssistDomainError(f"{label}_duplicates_forbidden")
        seen.add(work_package_id)
        result.append(
            {
                "work_package_id": work_package_id,
                "title": bounded_text(
                    selected["title"], f"{label}_title", maximum=1000
                ),
                "latest_progress": bounded_text(
                    selected["latest_progress"],
                    f"{label}_latest_progress",
                    maximum=1200,
                ),
                "current_blocker": bounded_text(
                    selected["current_blocker"],
                    f"{label}_current_blocker",
                    maximum=1200,
                ),
                "next_action": bounded_text(
                    selected["next_action"],
                    f"{label}_next_action",
                    maximum=1200,
                ),
            }
        )
    return result


def _validate_work_application_facts(
    value: Any,
    *,
    item_kind: str,
) -> dict[str, Any]:
    facts = json_mapping(
        value,
        "work_application_facts",
        max_bytes=32_000,
        allow_empty=False,
    )
    schema = bounded_token(facts.get("schema"), "work_application_facts_schema")
    if schema not in WORK_APPLICATION_FACT_SCHEMAS:
        raise AssistDomainError("work_application_facts_schema_invalid")

    if schema == "work_object_facts.v1":
        require_exact_fields(
            facts,
            {"schema", "object_kind", "formal_status", "verification_status"},
            "work_object_facts",
        )
        bounded_token(facts["object_kind"], "work_object_kind")
        bounded_token(facts["formal_status"], "work_object_formal_status")
        bounded_token(
            facts["verification_status"], "work_object_verification_status"
        )
    elif schema == "work_package_delivery_facts.v1":
        require_exact_fields(
            facts,
            {
                "schema",
                "object_kind",
                "work_package_id",
                "formal_status",
                "implementation_status",
                "implementation_reported_complete",
                "completion_claim_provenance",
                "verification_status",
                "latest_progress",
                "current_blocker",
                "next_action",
                "catalog_planned_stage_id",
                "observed_stage_ids",
                "blocked_reason_types",
                "declared_dependencies",
                "blocking_dependencies",
            },
            "work_package_delivery_facts",
        )
        if facts["object_kind"] != "work_package":
            raise AssistDomainError("work_package_delivery_object_kind_invalid")
        bounded_text(
            facts["work_package_id"],
            "work_package_delivery_id",
            maximum=192,
            required=True,
        )
        for field in (
            "formal_status",
            "implementation_status",
            "completion_claim_provenance",
            "verification_status",
        ):
            bounded_token(facts[field], f"work_package_delivery_{field}")
        boolean(
            facts["implementation_reported_complete"],
            "work_package_delivery_implementation_reported_complete",
        )
        for field in (
            "latest_progress",
            "current_blocker",
            "next_action",
            "catalog_planned_stage_id",
        ):
            bounded_text(
                facts[field], f"work_package_delivery_{field}", maximum=1200
            )
        _fact_string_list(
            facts["observed_stage_ids"],
            "work_package_delivery_observed_stage_ids",
            maximum_items=16,
            item_maximum=192,
        )
        _fact_string_list(
            facts["blocked_reason_types"],
            "work_package_delivery_blocked_reason_types",
            maximum_items=16,
            item_maximum=192,
        )
        _fact_references(
            facts["declared_dependencies"],
            "work_package_delivery_declared_dependencies",
            maximum_items=32,
        )
        _fact_references(
            facts["blocking_dependencies"],
            "work_package_delivery_blocking_dependencies",
            maximum_items=32,
        )
    elif schema == "feature_delivery_facts.v1":
        require_exact_fields(
            facts,
            {
                "schema",
                "object_kind",
                "feature_id",
                "formal_status",
                "verification_status",
                "work_package_status_counts",
                "progress_counts",
                "representative_items",
            },
            "feature_delivery_facts",
        )
        if facts["object_kind"] != "feature":
            raise AssistDomainError("feature_delivery_object_kind_invalid")
        bounded_text(
            facts["feature_id"],
            "feature_delivery_id",
            maximum=192,
            required=True,
        )
        bounded_token(facts["formal_status"], "feature_delivery_formal_status")
        bounded_token(
            facts["verification_status"], "feature_delivery_verification_status"
        )
        _fact_count_map(
            facts["work_package_status_counts"],
            "feature_delivery_work_package_status_counts",
        )
        _fact_count_map(
            facts["progress_counts"],
            "feature_delivery_progress_counts",
            exact_keys=_FEATURE_DELIVERY_CATEGORIES,
        )
        representatives = require_mapping(
            facts["representative_items"],
            "feature_delivery_representative_items",
        )
        require_exact_fields(
            representatives,
            set(_FEATURE_DELIVERY_CATEGORIES),
            "feature_delivery_representative_items",
        )
        for category in _FEATURE_DELIVERY_CATEGORIES:
            _fact_references(
                representatives[category],
                f"feature_delivery_{category}_items",
            )
    elif schema == "matched_work_summary_facts.v2":
        require_exact_fields(
            facts,
            {
                "schema",
                "project_id",
                "scope_lifecycle_epoch",
                "acl_version",
                "catalog_revision",
                "source_generation",
                "query_view_generation",
                "focus_digest",
                "query_summary_digest",
                "matched_total",
                "target_resolution",
                "object_kind_counts",
                "formal_status_counts",
                "work_package_formal_status_counts",
                "work_package_progress_counts",
                "latest_matched_work_update_at",
                "feature_count",
                "feature_summaries",
                "feature_summaries_truncated",
                "workstream_count",
                "workstream_summaries",
                "workstream_summaries_truncated",
                "observation_coverage",
            },
            "matched_work_summary_facts",
        )
        public_project_id(facts["project_id"])
        for field in (
            "scope_lifecycle_epoch",
            "acl_version",
            "catalog_revision",
            "source_generation",
            "query_view_generation",
            "matched_total",
            "feature_count",
            "workstream_count",
        ):
            nonnegative_int(facts[field], f"matched_work_summary_{field}")
        sha256_digest(facts["focus_digest"], "matched_work_summary_focus_digest")
        sha256_digest(
            facts["query_summary_digest"],
            "matched_work_summary_query_summary_digest",
        )
        target = require_mapping(
            facts["target_resolution"], "matched_work_summary_target_resolution"
        )
        require_exact_fields(
            target,
            {"mode", "is_unique", "resolved_object"},
            "matched_work_summary_target_resolution",
        )
        bounded_token(target["mode"], "matched_work_summary_target_mode")
        boolean(target["is_unique"], "matched_work_summary_target_is_unique")
        resolved = require_mapping(
            target["resolved_object"], "matched_work_summary_resolved_object"
        )
        if resolved:
            require_exact_fields(
                resolved,
                {"object_kind", "title", "feature_id", "work_package_id"},
                "matched_work_summary_resolved_object",
            )
            bounded_token(
                resolved["object_kind"], "matched_work_summary_resolved_kind"
            )
            for field in ("title", "feature_id", "work_package_id"):
                bounded_text(
                    resolved[field],
                    f"matched_work_summary_resolved_{field}",
                    maximum=1000 if field == "title" else 192,
                )
        for field in (
            "object_kind_counts",
            "formal_status_counts",
            "work_package_formal_status_counts",
        ):
            _fact_count_map(facts[field], f"matched_work_summary_{field}")
        _fact_count_map(
            facts["work_package_progress_counts"],
            "matched_work_summary_progress_counts",
            exact_keys=_QUERY_PROGRESS_COUNT_FIELDS,
        )
        bounded_text(
            facts["latest_matched_work_update_at"],
            "matched_work_summary_latest_update",
            maximum=128,
        )
        boolean(
            facts["feature_summaries_truncated"],
            "matched_work_summary_feature_summaries_truncated",
        )
        raw_features = facts["feature_summaries"]
        if isinstance(raw_features, (str, bytes)) or not isinstance(
            raw_features, (list, tuple)
        ):
            raise AssistDomainError("matched_work_summary_features_array_required")
        if len(raw_features) > 4:
            raise AssistDomainError("matched_work_summary_features_too_many_items")
        for raw_feature in raw_features:
            feature = require_mapping(raw_feature, "matched_work_summary_feature")
            require_exact_fields(
                feature,
                {
                    "feature_id",
                    "title",
                    "formal_status",
                    "work_package_count",
                    "work_package_progress_counts",
                    "notable_work_packages",
                    "notable_work_packages_truncated",
                },
                "matched_work_summary_feature",
            )
            bounded_text(
                feature["feature_id"],
                "matched_work_summary_feature_id",
                maximum=192,
                required=True,
            )
            bounded_text(
                feature["title"], "matched_work_summary_feature_title", maximum=1000
            )
            bounded_token(
                feature["formal_status"],
                "matched_work_summary_feature_formal_status",
            )
            nonnegative_int(
                feature["work_package_count"],
                "matched_work_summary_feature_work_package_count",
            )
            _fact_count_map(
                feature["work_package_progress_counts"],
                "matched_work_summary_feature_progress_counts",
                exact_keys=tuple(
                    field for field in _QUERY_PROGRESS_COUNT_FIELDS if field != "matched"
                ),
            )
            notable = require_mapping(
                feature["notable_work_packages"],
                "matched_work_summary_feature_notable",
            )
            require_exact_fields(
                notable,
                set(_QUERY_NOTABLE_CATEGORIES),
                "matched_work_summary_feature_notable",
            )
            for category in _QUERY_NOTABLE_CATEGORIES:
                _fact_notable_references(
                    notable[category],
                    f"matched_work_summary_feature_{category}",
                    maximum_items=2,
                )
            notable_truncated = require_mapping(
                feature["notable_work_packages_truncated"],
                "matched_work_summary_feature_notable_truncated",
            )
            require_exact_fields(
                notable_truncated,
                set(_QUERY_NOTABLE_CATEGORIES),
                "matched_work_summary_feature_notable_truncated",
            )
            for category in _QUERY_NOTABLE_CATEGORIES:
                boolean(
                    notable_truncated[category],
                    f"matched_work_summary_feature_{category}_truncated",
                )
        boolean(
            facts["workstream_summaries_truncated"],
            "matched_work_summary_workstream_summaries_truncated",
        )
        raw_workstreams = facts["workstream_summaries"]
        if isinstance(raw_workstreams, (str, bytes)) or not isinstance(
            raw_workstreams, (list, tuple)
        ):
            raise AssistDomainError("matched_work_summary_workstreams_array_required")
        if len(raw_workstreams) > 4:
            raise AssistDomainError("matched_work_summary_workstreams_too_many_items")
        for raw_workstream in raw_workstreams:
            workstream = require_mapping(
                raw_workstream, "matched_work_summary_workstream"
            )
            require_exact_fields(
                workstream,
                {
                    "workstream_id",
                    "title",
                    "feature_count",
                    "work_package_count",
                    "formal_done_work_package_count",
                    "implementation_reported_complete_count",
                    "verification_pending_after_completion_claim_count",
                },
                "matched_work_summary_workstream",
            )
            bounded_text(
                workstream["workstream_id"],
                "matched_work_summary_workstream_id",
                maximum=192,
                required=True,
            )
            bounded_text(
                workstream["title"],
                "matched_work_summary_workstream_title",
                maximum=1000,
            )
            for field in (
                "feature_count",
                "work_package_count",
                "formal_done_work_package_count",
                "implementation_reported_complete_count",
                "verification_pending_after_completion_claim_count",
            ):
                nonnegative_int(
                    workstream[field], f"matched_work_summary_workstream_{field}"
                )
        observation = require_mapping(
            facts["observation_coverage"],
            "matched_work_summary_observation_coverage",
        )
        require_exact_fields(
            observation,
            {
                "covers",
                "observed_through",
                "current_active_windows_fully_observed",
                "limitations",
            },
            "matched_work_summary_observation_coverage",
        )
        bounded_token(
            observation["covers"], "matched_work_summary_observation_covers"
        )
        bounded_text(
            observation["observed_through"],
            "matched_work_summary_observed_through",
            maximum=128,
        )
        bounded_token(
            observation["current_active_windows_fully_observed"],
            "matched_work_summary_active_window_coverage",
        )
        _fact_string_list(
            observation["limitations"],
            "matched_work_summary_observation_limitations",
            maximum_items=8,
            item_maximum=512,
        )
    elif schema == "work_action_facts.v1":
        require_exact_fields(
            facts,
            {"schema", "action_kind", "entries"},
            "work_action_facts",
        )
        action_kind = bounded_token(facts["action_kind"], "work_action_kind")
        expected_kind = {
            "next_action": "next_best_action",
            "decision_queue": "decision_queue",
            "verification_queue": "verification_queue",
        }.get(action_kind)
        if expected_kind is None or item_kind != expected_kind:
            raise AssistDomainError("work_action_item_kind_mismatch")
        _fact_string_list(
            facts["entries"],
            "work_action_entries",
            maximum_items=8,
            item_maximum=1200,
        )
    else:
        require_exact_fields(
            facts,
            {"schema", "dependency_root_count", "dependency_root_ids"},
            "priority_entry_conclusion_facts",
        )
        count = nonnegative_int(
            facts["dependency_root_count"],
            "priority_entry_dependency_root_count",
        )
        root_ids = _fact_string_list(
            facts["dependency_root_ids"],
            "priority_entry_dependency_root_ids",
            maximum_items=128,
            item_maximum=192,
        )
        if count != len(root_ids):
            raise AssistDomainError("priority_entry_dependency_root_count_mismatch")
    return facts


@dataclass(frozen=True)
class WorkApplicationItem:
    item_id: str
    item_kind: str
    title: str
    summary: str
    facts: dict[str, Any]
    exact_selector: dict[str, Any] | None
    allowed_actions: tuple[str, ...]
    boundaries: tuple[str, ...]

    def __post_init__(self) -> None:
        opaque_id(self.item_id, "work_application_item_id")
        if self.item_kind not in WORK_APPLICATION_KINDS:
            raise AssistDomainError("work_application_item_kind_invalid")
        bounded_text(self.title, "work_application_item_title", maximum=1000, required=True)
        bounded_text(
            self.summary,
            "work_application_item_summary",
            maximum=4000,
            required=True,
        )
        object.__setattr__(
            self,
            "facts",
            _validate_work_application_facts(self.facts, item_kind=self.item_kind),
        )
        if self.exact_selector is not None:
            object.__setattr__(
                self,
                "exact_selector",
                json_mapping(
                    self.exact_selector,
                    "work_application_exact_selector",
                    max_bytes=32_000,
                    allow_empty=False,
                ),
            )
        string_tuple(
            self.allowed_actions,
            "work_application_allowed_actions",
            maximum_items=32,
            item_maximum=96,
        )
        string_tuple(
            self.boundaries,
            "work_application_boundaries",
            maximum_items=32,
            item_maximum=512,
            allow_empty=False,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": WORK_APPLICATION_ITEM_SCHEMA,
            "item_id": self.item_id,
            "item_kind": self.item_kind,
            "title": self.title,
            "summary": self.summary,
            "facts": json_mapping(
                self.facts,
                "work_application_facts",
                max_bytes=32_000,
                allow_empty=False,
            ),
            "exact_selector": (
                None
                if self.exact_selector is None
                else json_mapping(
                    self.exact_selector,
                    "work_application_exact_selector",
                    max_bytes=32_000,
                    allow_empty=False,
                )
            ),
            "allowed_actions": list(self.allowed_actions),
            "boundaries": list(self.boundaries),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "WorkApplicationItem":
        data = require_mapping(value, "work_application_item")
        require_exact_fields(
            data,
            {
                "schema",
                "item_id",
                "item_kind",
                "title",
                "summary",
                "facts",
                "exact_selector",
                "allowed_actions",
                "boundaries",
            },
            "work_application_item",
        )
        if data["schema"] != WORK_APPLICATION_ITEM_SCHEMA:
            raise AssistDomainError("work_application_item_schema_invalid")
        selector = data["exact_selector"]
        return cls(
            item_id=opaque_id(data["item_id"], "work_application_item_id"),
            item_kind=bounded_token(data["item_kind"], "item_kind"),
            title=bounded_text(
                data["title"], "work_application_item_title", maximum=1000, required=True
            ),
            summary=bounded_text(
                data["summary"],
                "work_application_item_summary",
                maximum=4000,
                required=True,
            ),
            facts=_validate_work_application_facts(
                data["facts"], item_kind=bounded_token(data["item_kind"], "item_kind")
            ),
            exact_selector=(
                None
                if selector is None
                else json_mapping(
                    selector,
                    "work_application_exact_selector",
                    max_bytes=32_000,
                    allow_empty=False,
                )
            ),
            allowed_actions=string_tuple(
                data["allowed_actions"],
                "work_application_allowed_actions",
                maximum_items=32,
                item_maximum=96,
            ),
            boundaries=string_tuple(
                data["boundaries"],
                "work_application_boundaries",
                maximum_items=32,
                item_maximum=512,
                allow_empty=False,
            ),
        )


@dataclass(frozen=True)
class WorkApplicationViewPayload:
    project_id: str
    work_view_token: WorkViewToken
    items: tuple[WorkApplicationItem, ...]
    last_delivered_fingerprint: str
    query_closure: dict[str, Any]

    def __post_init__(self) -> None:
        public_project_id(self.project_id)
        if not isinstance(self.work_view_token, WorkViewToken):
            raise AssistDomainError("work_application_token_invalid")
        if self.work_view_token.project_id != self.project_id:
            raise AssistDomainError("work_application_project_mismatch")
        if not self.items or len(self.items) > 128:
            raise AssistDomainError("work_application_items_count_invalid")
        if any(not isinstance(item, WorkApplicationItem) for item in self.items):
            raise AssistDomainError("work_application_item_invalid")
        ids = [item.item_id for item in self.items]
        if len(ids) != len(set(ids)):
            raise AssistDomainError("work_application_item_duplicate")
        sha256_digest(
            self.last_delivered_fingerprint,
            "last_delivered_fingerprint",
        )
        object.__setattr__(
            self,
            "query_closure",
            json_mapping(
                self.query_closure,
                "work_application_query_closure",
                max_bytes=64_000,
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": WORK_APPLICATION_VIEW_SCHEMA,
            "project_id": self.project_id,
            "work_view_token": self.work_view_token.to_dict(),
            "items": [item.to_dict() for item in self.items],
            "last_delivered_fingerprint": self.last_delivered_fingerprint,
            "query_closure": json_mapping(
                self.query_closure,
                "work_application_query_closure",
                max_bytes=64_000,
            ),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "WorkApplicationViewPayload":
        data = require_mapping(value, "work_application_view")
        require_exact_fields(
            data,
            {
                "schema",
                "project_id",
                "work_view_token",
                "items",
                "last_delivered_fingerprint",
                "query_closure",
            },
            "work_application_view",
        )
        if data["schema"] != WORK_APPLICATION_VIEW_SCHEMA:
            raise AssistDomainError("work_application_view_schema_invalid")
        raw = data["items"]
        if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
            raise AssistDomainError("work_application_items_array_required")
        return cls(
            project_id=public_project_id(data["project_id"]),
            work_view_token=WorkViewToken.from_dict(
                require_mapping(data["work_view_token"], "work_view_token")
            ),
            items=tuple(
                WorkApplicationItem.from_dict(
                    require_mapping(item, "work_application_item")
                )
                for item in raw
            ),
            last_delivered_fingerprint=sha256_digest(
                data["last_delivered_fingerprint"],
                "last_delivered_fingerprint",
            ),
            query_closure=json_mapping(
                data["query_closure"],
                "work_application_query_closure",
                max_bytes=64_000,
            ),
        )


@dataclass(frozen=True)
class ConflictFact:
    source_kind: str
    source_ref: str
    claim: str
    evidence_claim_ref: str
    exact_selector: dict[str, Any] | None = None
    content_digest: str = ""

    def __post_init__(self) -> None:
        if self.source_kind not in {"agent_observation", "evidence_claim"}:
            raise AssistDomainError("conflict_fact_source_kind_invalid")
        bounded_text(
            self.source_ref,
            "conflict_fact_source_ref",
            maximum=2048,
            required=True,
        )
        bounded_text(
            self.claim,
            "conflict_fact_claim",
            maximum=2000,
            required=True,
        )
        opaque_id(self.evidence_claim_ref, "conflict_fact_evidence_claim_ref")
        if self.exact_selector is not None:
            object.__setattr__(
                self,
                "exact_selector",
                json_mapping(
                    self.exact_selector,
                    "conflict_fact_exact_selector",
                    max_bytes=32_000,
                    allow_empty=False,
                ),
            )
        if self.content_digest:
            sha256_digest(self.content_digest, "conflict_fact_content_digest")
        if self.source_kind == "evidence_claim" and self.exact_selector is None:
            raise AssistDomainError("conflict_authoritative_selector_required")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CONFLICT_FACT_SCHEMA,
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "claim": self.claim,
            "evidence_claim_ref": self.evidence_claim_ref,
            "exact_selector": (
                None if self.exact_selector is None else dict(self.exact_selector)
            ),
            "content_digest": self.content_digest,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ConflictFact":
        data = require_mapping(value, "conflict_fact")
        require_exact_fields(
            data,
            {
                "schema",
                "source_kind",
                "source_ref",
                "claim",
                "evidence_claim_ref",
                "exact_selector",
                "content_digest",
            },
            "conflict_fact",
        )
        if data["schema"] != CONFLICT_FACT_SCHEMA:
            raise AssistDomainError("conflict_fact_schema_invalid")
        selector = data["exact_selector"]
        return cls(
            source_kind=bounded_token(data["source_kind"], "conflict_fact_source_kind"),
            source_ref=bounded_text(
                data["source_ref"],
                "conflict_fact_source_ref",
                maximum=2048,
                required=True,
            ),
            claim=bounded_text(
                data["claim"], "conflict_fact_claim", maximum=2000, required=True
            ),
            evidence_claim_ref=opaque_id(
                data["evidence_claim_ref"], "conflict_fact_evidence_claim_ref"
            ),
            exact_selector=(
                None
                if selector is None
                else json_mapping(
                    selector,
                    "conflict_fact_exact_selector",
                    max_bytes=32_000,
                    allow_empty=False,
                )
            ),
            content_digest=bounded_text(
                data["content_digest"],
                "conflict_fact_content_digest",
                maximum=80,
            ),
        )


@dataclass(frozen=True)
class ConflictItem:
    conflict_type: str
    conflict_key: str
    summary: str
    current_fact: ConflictFact
    authoritative_fact: ConflictFact
    impact: str
    options: tuple[str, ...]
    resolution_required: str
    user_question: str

    def __post_init__(self) -> None:
        bounded_token(self.conflict_type, "conflict_type")
        bounded_text(self.conflict_key, "conflict_key", maximum=512, required=True)
        bounded_text(self.summary, "conflict_summary", maximum=2000, required=True)
        if not isinstance(self.current_fact, ConflictFact) or not isinstance(
            self.authoritative_fact, ConflictFact
        ):
            raise AssistDomainError("conflict_fact_invalid")
        if self.authoritative_fact.source_kind != "evidence_claim":
            raise AssistDomainError("conflict_authoritative_fact_required")
        if (
            self.current_fact.evidence_claim_ref
            == self.authoritative_fact.evidence_claim_ref
        ):
            raise AssistDomainError("conflict_requires_distinct_claims")
        bounded_text(self.impact, "conflict_impact", maximum=2000, required=True)
        string_tuple(
            self.options,
            "conflict_options",
            maximum_items=8,
            item_maximum=1000,
            allow_empty=False,
        )
        if self.resolution_required not in {
            "user_direction",
            "automatic_precedence",
        }:
            raise AssistDomainError("conflict_resolution_invalid")
        bounded_text(
            self.user_question,
            "conflict_user_question",
            maximum=2000,
            required=True,
        )

    @property
    def evidence_claim_refs(self) -> tuple[str, str]:
        return (
            self.current_fact.evidence_claim_ref,
            self.authoritative_fact.evidence_claim_ref,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CONFLICT_ITEM_SCHEMA,
            "conflict_type": self.conflict_type,
            "conflict_key": self.conflict_key,
            "summary": self.summary,
            "current_fact": self.current_fact.to_dict(),
            "authoritative_fact": self.authoritative_fact.to_dict(),
            "impact": self.impact,
            "options": list(self.options),
            "resolution_required": self.resolution_required,
            "user_question": self.user_question,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ConflictItem":
        data = require_mapping(value, "conflict_item")
        require_exact_fields(
            data,
            {
                "schema",
                "conflict_type",
                "conflict_key",
                "summary",
                "current_fact",
                "authoritative_fact",
                "impact",
                "options",
                "resolution_required",
                "user_question",
            },
            "conflict_item",
        )
        if data["schema"] != CONFLICT_ITEM_SCHEMA:
            raise AssistDomainError("conflict_item_schema_invalid")
        return cls(
            conflict_type=bounded_token(data["conflict_type"], "conflict_type"),
            conflict_key=bounded_text(
                data["conflict_key"], "conflict_key", maximum=512, required=True
            ),
            summary=bounded_text(
                data["summary"], "conflict_summary", maximum=2000, required=True
            ),
            current_fact=ConflictFact.from_dict(
                require_mapping(data["current_fact"], "conflict_current_fact")
            ),
            authoritative_fact=ConflictFact.from_dict(
                require_mapping(
                    data["authoritative_fact"], "conflict_authoritative_fact"
                )
            ),
            impact=bounded_text(
                data["impact"], "conflict_impact", maximum=2000, required=True
            ),
            options=string_tuple(
                data["options"],
                "conflict_options",
                maximum_items=8,
                item_maximum=1000,
                allow_empty=False,
            ),
            resolution_required=bounded_token(
                data["resolution_required"], "resolution_required"
            ),
            user_question=bounded_text(
                data["user_question"],
                "conflict_user_question",
                maximum=2000,
                required=True,
            ),
        )


@dataclass(frozen=True)
class ConflictViewPayload:
    conflicts: tuple[ConflictItem, ...]

    def __post_init__(self) -> None:
        if not self.conflicts or len(self.conflicts) > 32:
            raise AssistDomainError("conflict_view_count_invalid")
        if any(not isinstance(item, ConflictItem) for item in self.conflicts):
            raise AssistDomainError("conflict_item_invalid")
        keys = [item.conflict_key for item in self.conflicts]
        if len(keys) != len(set(keys)):
            raise AssistDomainError("conflict_item_duplicate")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CONFLICT_VIEW_SCHEMA,
            "conflicts": [item.to_dict() for item in self.conflicts],
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ConflictViewPayload":
        data = require_mapping(value, "conflict_view")
        require_exact_fields(data, {"schema", "conflicts"}, "conflict_view")
        if data["schema"] != CONFLICT_VIEW_SCHEMA:
            raise AssistDomainError("conflict_view_schema_invalid")
        raw = data["conflicts"]
        if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
            raise AssistDomainError("conflicts_array_required")
        return cls(
            conflicts=tuple(
                ConflictItem.from_dict(require_mapping(item, "conflict_item"))
                for item in raw
            )
        )


ConsumptionPayload: TypeAlias = (
    EvidenceClaimsPayload
    | ProfessionalLensViewPayload
    | WorkApplicationViewPayload
    | ConflictViewPayload
)


@dataclass(frozen=True)
class ConsumptionEnvelope:
    envelope_id: str
    profile_id: str
    payload_type: str
    evidence_binding_ids: tuple[str, ...]
    capability: str
    output_target: str
    authority_domain: str
    freshness: str
    confidence: str
    applies_to: tuple[str, ...]
    action_delta: str
    must_not_claim: tuple[str, ...]
    conflict_keys: tuple[str, ...]
    invalidation_keys: tuple[str, ...]
    payload: ConsumptionPayload

    def __post_init__(self) -> None:
        opaque_id(self.envelope_id, "envelope_id")
        bounded_token(self.profile_id, "profile_id")
        if self.payload_type not in PAYLOAD_TYPES:
            raise AssistDomainError("consumption_payload_type_invalid")
        string_tuple(
            self.evidence_binding_ids,
            "envelope_evidence_binding_ids",
            maximum_items=128,
            allow_empty=False,
        )
        if self.capability not in CONSUMPTION_CAPABILITIES:
            raise AssistDomainError("consumption_capability_invalid")
        # output_target is supplied by the Agent as a short natural-language
        # description of the intended result.  It is not a machine token:
        # preserving spaces and Unicode here keeps the request, envelope and
        # ledger contracts aligned.
        bounded_text(
            self.output_target,
            "output_target",
            maximum=MAX_OUTPUT_TARGET_LENGTH,
            required=True,
        )
        bounded_token(self.authority_domain, "authority_domain")
        if self.freshness not in FRESHNESS_VALUES:
            raise AssistDomainError("consumption_freshness_invalid")
        if self.confidence not in CONFIDENCE_VALUES:
            raise AssistDomainError("consumption_confidence_invalid")
        string_tuple(
            self.applies_to,
            "consumption_applies_to",
            maximum_items=64,
            item_maximum=512,
            allow_empty=False,
        )
        bounded_text(
            self.action_delta,
            "consumption_action_delta",
            maximum=4000,
            required=True,
        )
        for label, values in (
            ("consumption_must_not_claim", self.must_not_claim),
            ("consumption_conflict_keys", self.conflict_keys),
            ("consumption_invalidation_keys", self.invalidation_keys),
        ):
            string_tuple(values, label, maximum_items=64, item_maximum=512)
        expected_payload = {
            "evidence_claims": EvidenceClaimsPayload,
            "professional_lens_view": ProfessionalLensViewPayload,
            "work_application_view": WorkApplicationViewPayload,
            "conflict_view": ConflictViewPayload,
        }[self.payload_type]
        if not isinstance(self.payload, expected_payload):
            raise AssistDomainError("consumption_payload_kind_mismatch")
        if self.payload_type == "conflict_view" and not self.conflict_keys:
            raise AssistDomainError("conflict_view_keys_required")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CONSUMPTION_ENVELOPE_SCHEMA,
            "envelope_id": self.envelope_id,
            "profile_id": self.profile_id,
            "payload_type": self.payload_type,
            "evidence_binding_ids": list(self.evidence_binding_ids),
            "capability": self.capability,
            "output_target": self.output_target,
            "authority_domain": self.authority_domain,
            "freshness": self.freshness,
            "confidence": self.confidence,
            "applies_to": list(self.applies_to),
            "action_delta": self.action_delta,
            "must_not_claim": list(self.must_not_claim),
            "conflict_keys": list(self.conflict_keys),
            "invalidation_keys": list(self.invalidation_keys),
            "payload": self.payload.to_dict(),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ConsumptionEnvelope":
        data = require_mapping(value, "consumption_envelope")
        require_exact_fields(
            data,
            {
                "schema",
                "envelope_id",
                "profile_id",
                "payload_type",
                "evidence_binding_ids",
                "capability",
                "output_target",
                "authority_domain",
                "freshness",
                "confidence",
                "applies_to",
                "action_delta",
                "must_not_claim",
                "conflict_keys",
                "invalidation_keys",
                "payload",
            },
            "consumption_envelope",
        )
        if data["schema"] != CONSUMPTION_ENVELOPE_SCHEMA:
            raise AssistDomainError("consumption_envelope_schema_invalid")
        payload_type = bounded_token(data["payload_type"], "payload_type")
        payload_data = require_mapping(data["payload"], "consumption_payload")
        parser = {
            "evidence_claims": EvidenceClaimsPayload.from_dict,
            "professional_lens_view": ProfessionalLensViewPayload.from_dict,
            "work_application_view": WorkApplicationViewPayload.from_dict,
            "conflict_view": ConflictViewPayload.from_dict,
        }.get(payload_type)
        if parser is None:
            raise AssistDomainError("consumption_payload_type_invalid")
        return cls(
            envelope_id=opaque_id(data["envelope_id"], "envelope_id"),
            profile_id=bounded_token(data["profile_id"], "profile_id"),
            payload_type=payload_type,
            evidence_binding_ids=string_tuple(
                data["evidence_binding_ids"],
                "envelope_evidence_binding_ids",
                maximum_items=128,
                allow_empty=False,
            ),
            capability=bounded_token(data["capability"], "capability"),
            output_target=bounded_text(
                data["output_target"],
                "output_target",
                maximum=MAX_OUTPUT_TARGET_LENGTH,
                required=True,
            ),
            authority_domain=bounded_token(
                data["authority_domain"], "authority_domain"
            ),
            freshness=bounded_token(data["freshness"], "freshness"),
            confidence=bounded_token(data["confidence"], "confidence"),
            applies_to=string_tuple(
                data["applies_to"],
                "consumption_applies_to",
                maximum_items=64,
                item_maximum=512,
                allow_empty=False,
            ),
            action_delta=bounded_text(
                data["action_delta"],
                "consumption_action_delta",
                maximum=4000,
                required=True,
            ),
            must_not_claim=string_tuple(
                data["must_not_claim"],
                "consumption_must_not_claim",
                maximum_items=64,
                item_maximum=512,
            ),
            conflict_keys=string_tuple(
                data["conflict_keys"],
                "consumption_conflict_keys",
                maximum_items=64,
                item_maximum=512,
            ),
            invalidation_keys=string_tuple(
                data["invalidation_keys"],
                "consumption_invalidation_keys",
                maximum_items=64,
                item_maximum=512,
            ),
            payload=parser(payload_data),
        )


__all__ = [
    "ACTION_GUIDANCE_SCHEMA",
    "ActionGuidance",
    "CONSUMPTION_CAPABILITIES",
    "CONSUMPTION_ENVELOPE_SCHEMA",
    "PAYLOAD_TYPES",
    "PROFESSIONAL_LENS_VIEW_ALLOWED_USES",
    "PROFESSIONAL_LENS_VIEW_USE_CONTRACT_KINDS",
    "ConflictFact",
    "ConflictItem",
    "ConflictViewPayload",
    "ConsumptionEnvelope",
    "ConsumptionPayload",
    "EvidenceClaim",
    "EvidenceClaimsPayload",
    "ProfessionalLensViewPayload",
    "WorkApplicationItem",
    "WorkApplicationViewPayload",
    "evidence_claim_ref",
]
