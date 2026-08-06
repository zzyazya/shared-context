from __future__ import annotations

from dataclasses import dataclass, replace
import json
import unicodedata
from typing import Any, Mapping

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
    workspace_identifier,
)


BINDING_APPLICABILITY_SCOPE_SCHEMA = "assist_binding_applicability_scope.v2"
BINDING_SOURCE_APPLICABILITY_SCHEMA = "assist_binding_source_applicability.v1"
NON_NAMED_IDENTITY_FENCE_SCHEMA = "assist_non_named_identity_fence.v1"
EVIDENCE_SUBJECT_COVERAGE_SCHEMA = "assist_evidence_subject_coverage.v2"
EVIDENCE_BINDING_SCHEMA = "assist_evidence_binding.v6"
CONTEXT_LEASE_SCHEMA = "assist_context_lease.v5"
EVIDENCE_STATES = frozenset({"valid", "dirty", "invalid", "closed"})
LEASE_STATES = frozenset({"empty", "valid", "dirty", "invalid", "closed"})
USAGE_ROLES = frozenset(
    {"must_follow", "should_follow", "reference", "historical", "unverified"}
)
_EVIDENCE_TRANSITIONS = {
    "valid": frozenset({"valid", "dirty", "invalid", "closed"}),
    "dirty": frozenset({"dirty", "valid", "invalid", "closed"}),
    "invalid": frozenset({"invalid", "closed"}),
    "closed": frozenset({"closed"}),
}


def non_named_design_identity_fence_digests(
    *,
    subject_ref: str,
    resource_id: str,
    canonical_object_key: str,
    canonical_name: str,
    exact_selector_digest: str,
    identity_digest: str,
) -> tuple[str, str]:
    """Fence broad Design coverage to one exact authority identity proof.

    Broad consumption has no named-subject completeness frontier.  These
    digests therefore bind only the exact selected object's governed identity
    snapshot and explicitly record that the frontier kind is non-named.  They
    must never be interpreted as proof that a subject-wide scan was complete.
    """

    bounded_text(
        subject_ref,
        "non_named_identity_subject_ref",
        maximum=512,
        required=True,
    )
    bounded_text(
        resource_id,
        "non_named_identity_resource_id",
        maximum=512,
        required=True,
    )
    bounded_text(
        canonical_object_key,
        "non_named_identity_canonical_object_key",
        maximum=512,
        required=True,
    )
    bounded_text(
        canonical_name,
        "non_named_identity_canonical_name",
        maximum=512,
        required=True,
    )
    selector_digest = sha256_digest(
        exact_selector_digest,
        "non_named_identity_exact_selector_digest",
    )
    governed_identity_digest = sha256_digest(
        identity_digest,
        "non_named_identity_digest",
    )
    snapshot_material = {
        "schema": NON_NAMED_IDENTITY_FENCE_SCHEMA,
        "fence_kind": "non_named_exact_authority_snapshot",
        "resource_id": resource_id,
        "exact_selector_digest": selector_digest,
        "identity_digest": governed_identity_digest,
    }
    snapshot_digest = sha256_text(
        json.dumps(
            snapshot_material,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    frontier_material = {
        "schema": NON_NAMED_IDENTITY_FENCE_SCHEMA,
        "frontier_kind": "non_named_exact_authority",
        "complete_subject_frontier": False,
        "subject_ref": subject_ref,
        "resource_id": resource_id,
        "canonical_object_key": canonical_object_key,
        "canonical_name": canonical_name,
        "identity_snapshot_fence_digest": snapshot_digest,
    }
    return snapshot_digest, sha256_text(
        json.dumps(
            frontier_material,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


@dataclass(frozen=True)
class EvidenceSubjectCoverage:
    authority_domain: str
    subject_kind: str
    subject_ref: str
    identity_value: str
    canonical_object_key: str
    canonical_name: str
    matched_identity: str
    match_basis: str
    resource_id: str
    exact_selector_digest: str
    identity_digest: str
    identity_snapshot_fence_digest: str
    identity_frontier_digest: str

    def __post_init__(self) -> None:
        if self.authority_domain != "design_decision" or self.subject_kind != "design_object":
            raise AssistDomainError("evidence_subject_coverage_domain_invalid")
        for label, value in (
            ("ref", self.subject_ref),
            ("identity", self.identity_value),
            ("object_key", self.canonical_object_key),
            ("canonical_name", self.canonical_name),
            ("matched_identity", self.matched_identity),
            ("resource_id", self.resource_id),
        ):
            bounded_text(value, f"subject_coverage_{label}", maximum=512, required=True)
        if self.match_basis not in {
            "canonical_name", "design_object_key", "governed_alias", "bound_canonical_object"
        }:
            raise AssistDomainError("evidence_subject_coverage_match_basis_invalid")
        normalized_identity = " ".join(
            unicodedata.normalize("NFKC", self.identity_value).split()
        ).casefold()
        expected_ref = stable_id(
            "design_subject",
            f"{self.authority_domain}:{self.subject_kind}:{normalized_identity}",
        )
        if self.subject_ref != expected_ref:
            raise AssistDomainError("evidence_subject_coverage_ref_mismatch")
        normalized_match = " ".join(
            unicodedata.normalize("NFKC", self.matched_identity).split()
        ).casefold()
        normalized_name = " ".join(
            unicodedata.normalize("NFKC", self.canonical_name).split()
        ).casefold()
        normalized_key = " ".join(
            unicodedata.normalize("NFKC", self.canonical_object_key).split()
        ).casefold()
        if self.match_basis == "canonical_name" and (
            normalized_identity != normalized_name
            or normalized_match != normalized_name
        ):
            raise AssistDomainError("evidence_subject_coverage_match_mismatch")
        if self.match_basis == "design_object_key" and (
            normalized_identity != normalized_key
            or normalized_match != normalized_key
        ):
            raise AssistDomainError("evidence_subject_coverage_match_mismatch")
        if self.match_basis == "governed_alias" and (
            normalized_match != normalized_identity
        ):
            raise AssistDomainError("evidence_subject_coverage_match_mismatch")
        if self.match_basis == "bound_canonical_object" and (
            normalized_identity != normalized_name
            or normalized_match != normalized_key
        ):
            raise AssistDomainError("evidence_subject_coverage_match_mismatch")
        sha256_digest(self.exact_selector_digest, "subject_coverage_selector_digest")
        sha256_digest(self.identity_digest, "subject_coverage_identity_digest")
        sha256_digest(
            self.identity_snapshot_fence_digest,
            "subject_coverage_identity_snapshot_fence_digest",
        )
        sha256_digest(
            self.identity_frontier_digest,
            "subject_coverage_identity_frontier_digest",
        )
        if self.match_basis == "bound_canonical_object":
            expected_snapshot, expected_frontier = (
                non_named_design_identity_fence_digests(
                    subject_ref=self.subject_ref,
                    resource_id=self.resource_id,
                    canonical_object_key=self.canonical_object_key,
                    canonical_name=self.canonical_name,
                    exact_selector_digest=self.exact_selector_digest,
                    identity_digest=self.identity_digest,
                )
            )
            if (
                self.identity_snapshot_fence_digest != expected_snapshot
                or self.identity_frontier_digest != expected_frontier
            ):
                raise AssistDomainError(
                    "evidence_subject_coverage_non_named_fence_mismatch"
                )

    def to_dict(self) -> dict[str, Any]:
        return {"schema": EVIDENCE_SUBJECT_COVERAGE_SCHEMA, **self.__dict__}

    @property
    def semantic_ref(self) -> str:
        """Human-readable subject identity exposed to the Agent surface."""

        identity = (
            self.canonical_name
            if self.match_basis == "bound_canonical_object"
            else self.identity_value
        )
        return f"design_object:{identity}"

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "EvidenceSubjectCoverage":
        data = require_mapping(value, "evidence_subject_coverage")
        fields = {
            "schema", "authority_domain", "subject_kind", "subject_ref", "identity_value",
            "canonical_object_key", "canonical_name", "matched_identity", "match_basis",
            "resource_id", "exact_selector_digest", "identity_digest",
            "identity_snapshot_fence_digest", "identity_frontier_digest",
        }
        require_exact_fields(data, fields, "evidence_subject_coverage")
        if data["schema"] != EVIDENCE_SUBJECT_COVERAGE_SCHEMA:
            raise AssistDomainError("evidence_subject_coverage_schema_invalid")
        return cls(**{key: str(data[key]) for key in fields if key != "schema"})


@dataclass(frozen=True)
class BindingApplicabilityScope:
    """Closed declaration inputs under which one exact source was accepted.

    This is intentionally an exact fence, not a best-effort applicability
    description.  Cross-task reuse requires every structured input used by
    ``candidate_applicability`` to remain equal.  A future Route-specific
    wildcard contract must therefore be introduced explicitly rather than
    inferred from a missing candidate field or a textual coverage key.
    """

    workspace_id: str
    project_id: str
    entity_fingerprint: str
    goal_fingerprint: str
    planned_actions_fingerprint: str
    output_target_fingerprint: str
    required_subjects_fingerprint: str
    task_phase: str

    def __post_init__(self) -> None:
        workspace_identifier(self.workspace_id)
        public_project_id(self.project_id, required=False)
        sha256_digest(self.entity_fingerprint, "applicability_entity_fingerprint")
        sha256_digest(self.goal_fingerprint, "applicability_goal_fingerprint")
        sha256_digest(
            self.planned_actions_fingerprint,
            "applicability_planned_actions_fingerprint",
        )
        sha256_digest(
            self.output_target_fingerprint,
            "applicability_output_target_fingerprint",
        )
        sha256_digest(
            self.required_subjects_fingerprint,
            "applicability_required_subjects_fingerprint",
        )
        bounded_token(self.task_phase, "applicability_task_phase")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": BINDING_APPLICABILITY_SCOPE_SCHEMA,
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "entity_fingerprint": self.entity_fingerprint,
            "goal_fingerprint": self.goal_fingerprint,
            "planned_actions_fingerprint": self.planned_actions_fingerprint,
            "output_target_fingerprint": self.output_target_fingerprint,
            "required_subjects_fingerprint": self.required_subjects_fingerprint,
            "task_phase": self.task_phase,
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "BindingApplicabilityScope":
        data = require_mapping(value, "binding_applicability_scope")
        require_exact_fields(
            data,
            {
                "schema",
                "workspace_id",
                "project_id",
                "entity_fingerprint",
                "goal_fingerprint",
                "planned_actions_fingerprint",
                "output_target_fingerprint",
                "required_subjects_fingerprint",
                "task_phase",
            },
            "binding_applicability_scope",
        )
        if data["schema"] != BINDING_APPLICABILITY_SCOPE_SCHEMA:
            raise AssistDomainError("binding_applicability_scope_schema_invalid")
        return cls(
            workspace_id=workspace_identifier(data["workspace_id"]),
            project_id=public_project_id(data["project_id"], required=False),
            entity_fingerprint=sha256_digest(
                data["entity_fingerprint"],
                "applicability_entity_fingerprint",
            ),
            goal_fingerprint=sha256_digest(
                data["goal_fingerprint"],
                "applicability_goal_fingerprint",
            ),
            planned_actions_fingerprint=sha256_digest(
                data["planned_actions_fingerprint"],
                "applicability_planned_actions_fingerprint",
            ),
            output_target_fingerprint=sha256_digest(
                data["output_target_fingerprint"],
                "applicability_output_target_fingerprint",
            ),
            required_subjects_fingerprint=sha256_digest(
                data["required_subjects_fingerprint"],
                "applicability_required_subjects_fingerprint",
            ),
            task_phase=bounded_token(
                data["task_phase"], "applicability_task_phase"
            ),
        )


@dataclass(frozen=True)
class BindingSourceApplicability:
    """Normalized source-authored fences required for every revalidation."""

    modules: tuple[str, ...] = ()
    file_patterns: tuple[str, ...] = ()
    features: tuple[str, ...] = ()
    phases: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    anti_statements: tuple[str, ...] = ()
    advisory_statements: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for label, values in (
            ("source_applicability_modules", self.modules),
            ("source_applicability_file_patterns", self.file_patterns),
            ("source_applicability_features", self.features),
            ("source_applicability_phases", self.phases),
            ("source_applicability_tools", self.tools),
            ("source_applicability_anti_statements", self.anti_statements),
            ("source_applicability_advisory_statements", self.advisory_statements),
        ):
            string_tuple(
                values,
                label,
                maximum_items=64,
                item_maximum=512,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": BINDING_SOURCE_APPLICABILITY_SCHEMA,
            "modules": list(self.modules),
            "file_patterns": list(self.file_patterns),
            "features": list(self.features),
            "phases": list(self.phases),
            "tools": list(self.tools),
            "anti_statements": list(self.anti_statements),
            "advisory_statements": list(self.advisory_statements),
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "BindingSourceApplicability":
        data = require_mapping(value, "binding_source_applicability")
        fields = {
            "schema",
            "modules",
            "file_patterns",
            "features",
            "phases",
            "tools",
            "anti_statements",
            "advisory_statements",
        }
        require_exact_fields(data, fields, "binding_source_applicability")
        if data["schema"] != BINDING_SOURCE_APPLICABILITY_SCHEMA:
            raise AssistDomainError("binding_source_applicability_schema_invalid")
        return cls(
            modules=string_tuple(
                data["modules"],
                "source_applicability_modules",
                maximum_items=64,
                item_maximum=512,
            ),
            file_patterns=string_tuple(
                data["file_patterns"],
                "source_applicability_file_patterns",
                maximum_items=64,
                item_maximum=512,
            ),
            features=string_tuple(
                data["features"],
                "source_applicability_features",
                maximum_items=64,
                item_maximum=512,
            ),
            phases=string_tuple(
                data["phases"],
                "source_applicability_phases",
                maximum_items=64,
                item_maximum=512,
            ),
            tools=string_tuple(
                data["tools"],
                "source_applicability_tools",
                maximum_items=64,
                item_maximum=512,
            ),
            anti_statements=string_tuple(
                data["anti_statements"],
                "source_applicability_anti_statements",
                maximum_items=64,
                item_maximum=512,
            ),
            advisory_statements=string_tuple(
                data["advisory_statements"],
                "source_applicability_advisory_statements",
                maximum_items=64,
                item_maximum=512,
            ),
        )


@dataclass(frozen=True)
class EvidenceBinding:
    binding_id: str
    coverage_key: str
    route_scope: str
    resource_kind: str
    resource_id: str
    covered_context_types: tuple[str, ...]
    applicability_scope: BindingApplicabilityScope
    source_applicability: BindingSourceApplicability
    exact_selector: dict[str, Any]
    fragment_locator: str
    usage_role: str
    content_fence: str
    permission_fence: str
    lifecycle_fence: str
    invalidation_keys: tuple[str, ...]
    subject_coverage: tuple[EvidenceSubjectCoverage, ...] = ()
    state: str = "valid"

    def __post_init__(self) -> None:
        opaque_id(self.binding_id, "binding_id")
        bounded_text(self.coverage_key, "coverage_key", maximum=512, required=True)
        bounded_token(self.route_scope, "route_scope")
        bounded_token(self.resource_kind, "resource_kind")
        bounded_text(self.resource_id, "binding_resource_id", maximum=512, required=True)
        string_tuple(
            self.covered_context_types,
            "evidence_covered_context_types",
            maximum_items=32,
            item_maximum=192,
        )
        if not isinstance(self.applicability_scope, BindingApplicabilityScope):
            raise AssistDomainError("binding_applicability_scope_invalid")
        if not isinstance(self.source_applicability, BindingSourceApplicability):
            raise AssistDomainError("binding_source_applicability_invalid")
        object.__setattr__(
            self,
            "exact_selector",
            json_mapping(
                self.exact_selector,
                "exact_selector",
                max_bytes=32_000,
                allow_empty=False,
            ),
        )
        bounded_text(
            self.fragment_locator,
            "fragment_locator",
            maximum=512,
            required=True,
        )
        if self.usage_role not in USAGE_ROLES:
            raise AssistDomainError("evidence_usage_role_invalid")
        bounded_text(
            self.content_fence, "content_fence", maximum=512, required=True
        )
        bounded_text(
            self.permission_fence, "permission_fence", maximum=512, required=True
        )
        bounded_text(
            self.lifecycle_fence, "lifecycle_fence", maximum=512, required=True
        )
        string_tuple(
            self.invalidation_keys,
            "invalidation_keys",
            maximum_items=32,
            item_maximum=192,
            allow_empty=False,
        )
        if self.state not in EVIDENCE_STATES:
            raise AssistDomainError("evidence_state_invalid")
        if any(
            not isinstance(item, EvidenceSubjectCoverage)
            for item in self.subject_coverage
        ):
            raise AssistDomainError("evidence_subject_coverage_invalid")
        refs = tuple(item.subject_ref for item in self.subject_coverage)
        if len(refs) != len(set(refs)):
            raise AssistDomainError("evidence_subject_coverage_duplicate")
        selector_digest = sha256_text(
            json.dumps(
                self.exact_selector,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        if any(
            item.resource_id != self.resource_id
            or item.exact_selector_digest != selector_digest
            for item in self.subject_coverage
        ):
            raise AssistDomainError("evidence_subject_coverage_source_mismatch")

    @property
    def usable(self) -> bool:
        return self.state in {"valid", "dirty"}

    def transition(self, state: str) -> "EvidenceBinding":
        if state not in EVIDENCE_STATES:
            raise AssistDomainError("evidence_state_invalid")
        if state not in _EVIDENCE_TRANSITIONS[self.state]:
            raise AssistDomainError(
                f"evidence_state_transition_invalid:{self.state}:{state}"
            )
        return replace(self, state=state)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": EVIDENCE_BINDING_SCHEMA,
            "binding_id": self.binding_id,
            "coverage_key": self.coverage_key,
            "route_scope": self.route_scope,
            "resource_kind": self.resource_kind,
            "resource_id": self.resource_id,
            "covered_context_types": list(self.covered_context_types),
            "applicability_scope": self.applicability_scope.to_dict(),
            "source_applicability": self.source_applicability.to_dict(),
            "exact_selector": json_mapping(
                self.exact_selector,
                "exact_selector",
                max_bytes=32_000,
                allow_empty=False,
            ),
            "fragment_locator": self.fragment_locator,
            "usage_role": self.usage_role,
            "content_fence": self.content_fence,
            "permission_fence": self.permission_fence,
            "lifecycle_fence": self.lifecycle_fence,
            "invalidation_keys": list(self.invalidation_keys),
            "subject_coverage": [
                item.to_dict() for item in self.subject_coverage
            ],
            "state": self.state,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "EvidenceBinding":
        data = require_mapping(value, "evidence_binding")
        require_exact_fields(
            data,
            {
                "schema",
                "binding_id",
                "coverage_key",
                "route_scope",
                "resource_kind",
                "resource_id",
                "covered_context_types",
                "applicability_scope",
                "source_applicability",
                "exact_selector",
                "fragment_locator",
                "usage_role",
                "content_fence",
                "permission_fence",
                "lifecycle_fence",
                "invalidation_keys",
                "subject_coverage",
                "state",
            },
            "evidence_binding",
        )
        if data["schema"] != EVIDENCE_BINDING_SCHEMA:
            raise AssistDomainError("evidence_binding_schema_invalid")
        return cls(
            binding_id=opaque_id(data["binding_id"], "binding_id"),
            coverage_key=bounded_text(
                data["coverage_key"], "coverage_key", maximum=512, required=True
            ),
            route_scope=bounded_token(data["route_scope"], "route_scope"),
            resource_kind=bounded_token(data["resource_kind"], "resource_kind"),
            resource_id=bounded_text(
                data["resource_id"],
                "binding_resource_id",
                maximum=512,
                required=True,
            ),
            covered_context_types=string_tuple(
                data["covered_context_types"],
                "evidence_covered_context_types",
                maximum_items=32,
                item_maximum=192,
            ),
            applicability_scope=BindingApplicabilityScope.from_dict(
                require_mapping(
                    data["applicability_scope"],
                    "binding_applicability_scope",
                )
            ),
            source_applicability=BindingSourceApplicability.from_dict(
                require_mapping(
                    data["source_applicability"],
                    "binding_source_applicability",
                )
            ),
            exact_selector=json_mapping(
                data["exact_selector"],
                "exact_selector",
                max_bytes=32_000,
                allow_empty=False,
            ),
            fragment_locator=bounded_text(
                data["fragment_locator"],
                "fragment_locator",
                maximum=512,
                required=True,
            ),
            usage_role=bounded_token(data["usage_role"], "usage_role"),
            content_fence=bounded_text(
                data["content_fence"],
                "content_fence",
                maximum=512,
                required=True,
            ),
            permission_fence=bounded_text(
                data["permission_fence"],
                "permission_fence",
                maximum=512,
                required=True,
            ),
            lifecycle_fence=bounded_text(
                data["lifecycle_fence"],
                "lifecycle_fence",
                maximum=512,
                required=True,
            ),
            invalidation_keys=string_tuple(
                data["invalidation_keys"],
                "invalidation_keys",
                maximum_items=32,
                item_maximum=192,
                allow_empty=False,
            ),
            subject_coverage=tuple(
                EvidenceSubjectCoverage.from_dict(item)
                for item in data["subject_coverage"]
            ),
            state=bounded_token(data["state"], "state"),
        )


@dataclass(frozen=True)
class ContextLease:
    lease_id: str
    state: str
    covered_context_types: tuple[str, ...]
    bindings: tuple[EvidenceBinding, ...]

    def __post_init__(self) -> None:
        opaque_id(self.lease_id, "lease_id")
        if self.state not in LEASE_STATES:
            raise AssistDomainError("context_lease_state_invalid")
        string_tuple(
            self.covered_context_types,
            "covered_context_types",
            maximum_items=128,
            item_maximum=192,
        )
        if any(not isinstance(item, EvidenceBinding) for item in self.bindings):
            raise AssistDomainError("context_lease_binding_invalid")
        binding_ids = [item.binding_id for item in self.bindings]
        if len(set(binding_ids)) != len(binding_ids):
            raise AssistDomainError("context_lease_binding_duplicate")
        expected_coverage = derive_covered_context_types(self.bindings)
        if self.covered_context_types != expected_coverage:
            raise AssistDomainError("context_lease_coverage_not_source_bound")
        usable_coverages = [
            (item.route_scope, item.coverage_key, item.fragment_locator)
            for item in self.bindings
            if item.usable
        ]
        if len(set(usable_coverages)) != len(usable_coverages):
            raise AssistDomainError(
                "context_lease_usable_coverage_duplicate"
            )
        expected_state = derive_lease_state(self.bindings)
        if self.state != expected_state:
            raise AssistDomainError(
                f"context_lease_state_mismatch:{self.state}:{expected_state}"
            )

    @classmethod
    def empty(cls, lease_id: str) -> "ContextLease":
        return cls(
            lease_id=opaque_id(lease_id, "lease_id"),
            state="empty",
            covered_context_types=(),
            bindings=(),
        )

    def replace_bindings(
        self,
        bindings: tuple[EvidenceBinding, ...],
    ) -> "ContextLease":
        return ContextLease(
            lease_id=self.lease_id,
            state=derive_lease_state(bindings),
            covered_context_types=derive_covered_context_types(bindings),
            bindings=bindings,
        )

    def binding(self, binding_id: str) -> EvidenceBinding | None:
        return next(
            (item for item in self.bindings if item.binding_id == binding_id),
            None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CONTEXT_LEASE_SCHEMA,
            "lease_id": self.lease_id,
            "state": self.state,
            "covered_context_types": list(self.covered_context_types),
            "bindings": [item.to_dict() for item in self.bindings],
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ContextLease":
        data = require_mapping(value, "context_lease")
        require_exact_fields(
            data,
            {
                "schema",
                "lease_id",
                "state",
                "covered_context_types",
                "bindings",
            },
            "context_lease",
        )
        if data["schema"] != CONTEXT_LEASE_SCHEMA:
            raise AssistDomainError("context_lease_schema_invalid")
        raw_bindings = data["bindings"]
        if isinstance(raw_bindings, (str, bytes)) or not isinstance(
            raw_bindings, (list, tuple)
        ):
            raise AssistDomainError("context_lease_bindings_array_required")
        if len(raw_bindings) > 512:
            raise AssistDomainError("context_lease_bindings_too_many")
        return cls(
            lease_id=opaque_id(data["lease_id"], "lease_id"),
            state=bounded_token(data["state"], "state"),
            covered_context_types=string_tuple(
                data["covered_context_types"],
                "covered_context_types",
                maximum_items=128,
                item_maximum=192,
            ),
            bindings=tuple(
                EvidenceBinding.from_dict(
                    require_mapping(item, "evidence_binding")
                )
                for item in raw_bindings
            ),
        )


def derive_lease_state(bindings: tuple[EvidenceBinding, ...]) -> str:
    if not bindings:
        return "empty"
    states = {item.state for item in bindings}
    if states == {"closed"}:
        return "closed"
    if "dirty" in states:
        return "dirty"
    if "valid" in states:
        return "valid"
    return "invalid"


def derive_covered_context_types(
    bindings: tuple[EvidenceBinding, ...],
) -> tuple[str, ...]:
    """Derive coverage only from currently valid, source-bound evidence."""

    return tuple(
        dict.fromkeys(
            context_type
            for binding in bindings
            if binding.state == "valid"
            for context_type in binding.covered_context_types
        )
    )


__all__ = [
    "BINDING_APPLICABILITY_SCOPE_SCHEMA",
    "BINDING_SOURCE_APPLICABILITY_SCHEMA",
    "CONTEXT_LEASE_SCHEMA",
    "EVIDENCE_BINDING_SCHEMA",
    "EVIDENCE_SUBJECT_COVERAGE_SCHEMA",
    "EVIDENCE_STATES",
    "LEASE_STATES",
    "NON_NAMED_IDENTITY_FENCE_SCHEMA",
    "BindingApplicabilityScope",
    "BindingSourceApplicability",
    "ContextLease",
    "EvidenceBinding",
    "EvidenceSubjectCoverage",
    "derive_covered_context_types",
    "derive_lease_state",
    "non_named_design_identity_fence_digests",
]
