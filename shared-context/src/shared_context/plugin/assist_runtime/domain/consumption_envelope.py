from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Mapping, TypeAlias

from shared_context.contracts.utils import sha256_text, stable_id

from ._validation import (
    AssistDomainError,
    bounded_text,
    bounded_token,
    json_mapping,
    opaque_id,
    public_project_id,
    require_exact_fields,
    require_mapping,
    sha256_digest,
    string_tuple,
)
from .mode_instance import PROFESSIONAL_LENS_FORBIDDEN_USES
from .work_view_token import WorkViewToken


CONSUMPTION_ENVELOPE_SCHEMA = "consumption_envelope.v2"
EVIDENCE_CLAIM_SCHEMA = "evidence_claim.v2"
ACTION_GUIDANCE_SCHEMA = "action_guidance.v1"
EVIDENCE_CLAIMS_PAYLOAD_SCHEMA = "evidence_claims_payload.v2"
PROFESSIONAL_LENS_VIEW_SCHEMA = "professional_lens_view.v1"
WORK_APPLICATION_ITEM_SCHEMA = "work_application_item.v1"
WORK_APPLICATION_VIEW_SCHEMA = "work_application_view.v1"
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
    allowed_uses: tuple[str, ...]
    forbidden_uses: tuple[str, ...]
    method_claims: tuple[EvidenceClaim, ...]
    precedence: str = "below_official_project_facts"

    def __post_init__(self) -> None:
        opaque_id(self.subject_user_id, "subject_user_id")
        string_tuple(
            self.allowed_uses,
            "professional_lens_allowed_uses",
            maximum_items=16,
            item_maximum=64,
            allow_empty=False,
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


@dataclass(frozen=True)
class WorkApplicationItem:
    item_id: str
    item_kind: str
    title: str
    summary: str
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": WORK_APPLICATION_VIEW_SCHEMA,
            "project_id": self.project_id,
            "work_view_token": self.work_view_token.to_dict(),
            "items": [item.to_dict() for item in self.items],
            "last_delivered_fingerprint": self.last_delivered_fingerprint,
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
        bounded_token(self.output_target, "output_target")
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
            output_target=bounded_token(data["output_target"], "output_target"),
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
