from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ....contracts.public_project_work import (
    validate_public_project_work_selector,
    validate_public_project_work_target_selector,
)
from ....contracts.utils import sha256_text, stable_id, utf8_safe_json_value


AUTHORIZED_SOURCE_HANDLE_SCHEMA = "authorized_source_handle.v1"
SOURCE_RECEIPT_SCHEMA = "source_receipt.v1"
WORK_FACT_SCHEMA = "assist_work_fact.v1"
EVIDENCE_GRAPH_SCHEMA = "assist_source_evidence_graph.v1"
CATALOG_SNAPSHOT_SCHEMA = "assist_catalog_snapshot.v1"
CATALOG_PROPOSAL_SCHEMA = "assist_catalog_proposal.v1"
COMPOSITION_REQUEST_SCHEMA = "assist_work_catalog_composition.v1"
COMPOSITION_RESULT_SCHEMA = "assist_work_catalog_composition_result.v2"

HANDLE_KINDS = frozenset(
    {
        "current_turn_anchor",
        "conversation_slice",
        "artifact_view",
        "central_exact_resource",
        "public_work_item",
    }
)

AUTHORITY_CLASSES = frozenset(
    {
        "maintainer_explicit",
        "maintainer_authored_material",
        "formal_project_resource",
        "member_self_statement",
        "agent_report",
        "development_evidence",
        "supporting_only",
        "handbook_non_authoritative",
    }
)

FACT_KINDS = frozenset(
    {
        "workstream",
        "feature",
        "work_package",
        "catalog_update",
        "execution_plan",
        "contribution_hint",
        "verification_hint",
        "uncertainty",
        "conflict",
    }
)

PROMOTION_SIGNALS = frozenset(
    {
        "independent_delivery_boundary",
        "cross_person_responsibility",
        "external_dependency",
        "independent_acceptance",
        "exceeds_parent_scope",
    }
)

CATALOG_FIELD_WHITELISTS: dict[str, frozenset[str]] = {
    "workstream": frozenset(
        {
            "title",
            "goal_and_boundary",
            "milestone_id",
            "planned_start",
            "planned_end",
            "business_lifecycle",
        }
    ),
    "feature": frozenset(
        {
            "title",
            "goal_and_boundary",
            "workstream_ref",
            "primary_owner_user_id",
            "participant_user_ids",
            "coordinator_user_ids",
            "dependency_feature_refs",
            "business_lifecycle",
            "current_stage_id",
            "milestone_id",
            "module_id",
            "area",
            "release",
            "planned_start",
            "planned_end",
            "verification_profile_id",
            "verification_kind",
            "required_checks",
            "verification_owner_user_ids",
            "verification_role",
            "allowed_delivery_subject_kinds",
            "require_subject_digest",
        }
    ),
    "work_package": frozenset(
        {
            "title",
            "goal_and_boundary",
            "parent_feature_ref",
            "primary_owner_user_id",
            "contributor_user_ids",
            "reviewer_user_ids",
            "tester_user_ids",
            "acceptance_owner_user_ids",
            "dependency_work_package_refs",
            "required",
            "business_lifecycle",
            "current_stage_id",
            "stage_profile_id",
            "stages",
            "planned_start",
            "planned_end",
            "bound_development_document_refs",
            "verification_profile_id",
            "verification_kind",
            "required_checks",
            "verification_owner_user_ids",
            "verification_role",
            "allowed_delivery_subject_kinds",
            "require_subject_digest",
        }
    ),
}

_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,191}$")


class ComposerContractError(ValueError):
    pass


def canonical_json(value: Any) -> str:
    return json.dumps(
        utf8_safe_json_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def content_digest(value: Any) -> str:
    if isinstance(value, str):
        return sha256_text(value)
    return sha256_text(canonical_json(value))


@dataclass(frozen=True)
class AllowedRange:
    range_kind: str
    range_ref: str
    start: int
    end: int

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "AllowedRange":
        data = _closed_mapping(
            value,
            {"range_kind", "range_ref", "start", "end"},
            "authorized_source_allowed_range",
        )
        kind = _enum(
            data["range_kind"],
            {"full", "anchor", "cursor", "section", "line_range"},
            "authorized_source_range_kind",
        )
        reference = _bounded_text(
            data["range_ref"], "authorized_source_range_ref", 512, allow_empty=kind == "full"
        )
        start = _nonnegative_int(data["start"], "authorized_source_range_start")
        end = _nonnegative_int(data["end"], "authorized_source_range_end")
        if kind == "full":
            if start != 0 or end != 0 or reference != "full":
                raise ComposerContractError("authorized_source_full_range_invalid")
        elif not reference or end <= start:
            raise ComposerContractError("authorized_source_bounded_range_invalid")
        return cls(kind, reference, start, end)

    def to_dict(self) -> dict[str, Any]:
        return {
            "range_kind": self.range_kind,
            "range_ref": self.range_ref,
            "start": self.start,
            "end": self.end,
        }


_HANDLE_FENCE_FIELDS: dict[str, frozenset[str]] = {
    "current_turn_anchor": frozenset(
        {"request_ref", "anchor_ref", "host_event_nonce", "turn_generation"}
    ),
    "conversation_slice": frozenset(
        {
            "source_ref_id",
            "source_generation",
            "cursor_from",
            "cursor_to",
            "origin_window_id_hash",
            "projection_digest",
        }
    ),
    "artifact_view": frozenset(
        {
            "local_artifact_id",
            "artifact_view_id",
            "artifact_view_revision",
            "record_revision",
            "binding_id",
            "grant_id",
            "grant_revision",
            "scope_ref",
            "acl_version",
            "lifecycle_epoch",
            "canonical_resource_id",
            "canonical_view_id",
            "canonical_view_revision",
            "route_scope",
            "governed_scope_ref",
        }
    ),
    "central_exact_resource": frozenset(
        {
            "selector_schema",
            "exact_selector",
            "exact_selector_digest",
            "route_scope",
            "governed_scope_ref",
            "acl_version",
            "lifecycle_epoch",
            "grant_id",
            "grant_revision",
            "resource_id",
            "resource_revision",
        }
    ),
    "public_work_item": frozenset({"exact_selector"}),
}

_AUTHORIZATION_BASES: dict[str, frozenset[str]] = {
    "current_turn_anchor": frozenset(
        {"host_attested_user_input", "agent_declared_user_input"}
    ),
    "conversation_slice": frozenset({"conversation_projection_grant"}),
    "artifact_view": frozenset({"artifact_exact_view_grant"}),
    "central_exact_resource": frozenset({"central_exact_read_grant"}),
    "public_work_item": frozenset({"progress_exact_read_grant"}),
}

_ACTOR_ATTRIBUTION_BASES = frozenset(
    {
        "authenticated_user_message",
        "authenticated_attachment",
        "maintainer_authored_material",
        "member_self_statement",
        "formal_resource_author",
        "agent_report",
        "unattributed_supporting",
    }
)


@dataclass(frozen=True)
class AuthorizedSourceHandle:
    handle_schema: str
    handle_kind: str
    handle_id: str
    principal_fingerprint: str
    project_binding: str
    authorization_basis: str
    actor_attribution_basis: str
    version_fence: dict[str, Any]
    content_digest: str
    allowed_ranges: tuple[AllowedRange, ...]
    created_at: str

    @classmethod
    def from_dict(
        cls,
        value: Mapping[str, Any],
        *,
        expected_kind: str | None = None,
    ) -> "AuthorizedSourceHandle":
        data = _closed_mapping(
            value,
            {
                "handle_schema",
                "handle_kind",
                "handle_id",
                "principal_fingerprint",
                "project_binding",
                "authorization_basis",
                "actor_attribution_basis",
                "version_fence",
                "content_digest",
                "allowed_ranges",
                "created_at",
            },
            "authorized_source_handle",
        )
        if data["handle_schema"] != AUTHORIZED_SOURCE_HANDLE_SCHEMA:
            raise ComposerContractError("authorized_source_handle_schema_invalid")
        kind = _enum(data["handle_kind"], HANDLE_KINDS, "authorized_source_handle_kind")
        if expected_kind is not None and kind != expected_kind:
            raise ComposerContractError("authorized_source_handle_array_kind_mismatch")
        handle_id = _safe_id(data["handle_id"], "authorized_source_handle_id")
        principal = _digest(data["principal_fingerprint"], "authorized_source_principal")
        project = _bounded_text(
            data["project_binding"], "authorized_source_project_binding", 192
        )
        authorization_basis = _enum(
            data["authorization_basis"],
            _AUTHORIZATION_BASES[kind],
            "authorized_source_authorization_basis",
        )
        attribution = _enum(
            data["actor_attribution_basis"],
            _ACTOR_ATTRIBUTION_BASES,
            "authorized_source_actor_attribution_basis",
        )
        fence = dict(
            _closed_mapping(
                data["version_fence"],
                set(_HANDLE_FENCE_FIELDS[kind]),
                f"authorized_source_{kind}_version_fence",
            )
        )
        _validate_version_fence(kind, fence, project)
        digest = _digest(data["content_digest"], "authorized_source_content_digest")
        raw_ranges = _sequence(data["allowed_ranges"], "authorized_source_allowed_ranges", 64)
        ranges = tuple(AllowedRange.from_dict(_mapping(item, "authorized_source_allowed_range")) for item in raw_ranges)
        if not ranges:
            raise ComposerContractError("authorized_source_allowed_range_required")
        if len({canonical_json(item.to_dict()) for item in ranges}) != len(ranges):
            raise ComposerContractError("authorized_source_allowed_range_duplicate")
        created_at = _bounded_text(data["created_at"], "authorized_source_created_at", 128)
        return cls(
            AUTHORIZED_SOURCE_HANDLE_SCHEMA,
            kind,
            handle_id,
            principal,
            project,
            authorization_basis,
            attribution,
            fence,
            digest,
            ranges,
            created_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "handle_schema": self.handle_schema,
            "handle_kind": self.handle_kind,
            "handle_id": self.handle_id,
            "principal_fingerprint": self.principal_fingerprint,
            "project_binding": self.project_binding,
            "authorization_basis": self.authorization_basis,
            "actor_attribution_basis": self.actor_attribution_basis,
            "version_fence": utf8_safe_json_value(self.version_fence),
            "content_digest": self.content_digest,
            "allowed_ranges": [item.to_dict() for item in self.allowed_ranges],
            "created_at": self.created_at,
        }

    @property
    def semantic_identity(self) -> str:
        """Stable identity of the bounded source, independent of issuance.

        ``handle_id`` is an authority seal lookup key.  It must not also be
        the sole evidence de-duplication key: a repeated issuance of the same
        exact source would otherwise amplify one fact or re-introduce a
        source that the user removed during refinement.  Attribution and
        authorization are still checked on every concrete handle; the
        semantic identity deliberately describes only the source boundary.
        """

        ranges = sorted(
            (item.to_dict() for item in self.allowed_ranges),
            key=canonical_json,
        )
        return sha256_text(
            canonical_json(
                {
                    "handle_kind": self.handle_kind,
                    "principal_fingerprint": self.principal_fingerprint,
                    "project_binding": self.project_binding,
                    "version_fence": self.version_fence,
                    "content_digest": self.content_digest,
                    "allowed_ranges": ranges,
                }
            )
        )


def _validate_version_fence(kind: str, fence: dict[str, Any], project: str) -> None:
    if kind == "current_turn_anchor":
        for field in ("request_ref", "anchor_ref", "host_event_nonce"):
            _bounded_text(fence[field], f"authorized_source_{field}", 512)
        _positive_int(fence["turn_generation"], "authorized_source_turn_generation")
        return
    if kind == "conversation_slice":
        _bounded_text(fence["source_ref_id"], "authorized_source_source_ref_id", 512)
        _positive_int(fence["source_generation"], "authorized_source_source_generation")
        cursor_from = _nonnegative_int(fence["cursor_from"], "authorized_source_cursor_from")
        cursor_to = _positive_int(fence["cursor_to"], "authorized_source_cursor_to")
        if cursor_to <= cursor_from:
            raise ComposerContractError("authorized_source_cursor_range_invalid")
        _digest(fence["origin_window_id_hash"], "authorized_source_origin_window_hash")
        _digest(fence["projection_digest"], "authorized_source_projection_digest")
        return
    if kind == "artifact_view":
        for field in (
            "local_artifact_id",
            "artifact_view_id",
            "binding_id",
            "grant_id",
            "scope_ref",
            "canonical_resource_id",
            "canonical_view_id",
            "route_scope",
            "governed_scope_ref",
        ):
            _bounded_text(fence[field], f"authorized_source_{field}", 512)
        for field in (
            "artifact_view_revision",
            "record_revision",
            "grant_revision",
            "acl_version",
            "lifecycle_epoch",
            "canonical_view_revision",
        ):
            _positive_int(fence[field], f"authorized_source_{field}")
        return
    if kind == "central_exact_resource":
        for field in (
            "selector_schema",
            "route_scope",
            "governed_scope_ref",
            "grant_id",
            "resource_id",
        ):
            _bounded_text(fence[field], f"authorized_source_{field}", 512)
        for field in ("acl_version", "lifecycle_epoch", "grant_revision", "resource_revision"):
            _positive_int(fence[field], f"authorized_source_{field}")
        selector = _mapping(fence["exact_selector"], "authorized_source_exact_selector")
        if sha256_text(canonical_json(selector)) != _digest(
            fence["exact_selector_digest"], "authorized_source_exact_selector_digest"
        ):
            raise ComposerContractError("authorized_source_exact_selector_digest_mismatch")
        return
    selector = validate_public_project_work_selector(
        _mapping(fence["exact_selector"], "authorized_source_progress_selector"),
        expected_project_id=project,
    )
    fence["exact_selector"] = selector


@dataclass(frozen=True)
class ResolveContext:
    principal_fingerprint: str
    workspace_id: str
    project_id: str
    request_id: str

    def __post_init__(self) -> None:
        _digest(self.principal_fingerprint, "resolve_context_principal")
        _bounded_text(self.workspace_id, "resolve_context_workspace", 192)
        _bounded_text(self.project_id, "resolve_context_project", 192)
        _safe_id(self.request_id, "resolve_context_request_id")


@dataclass(frozen=True)
class SourceReadResult:
    content: Any
    source_content_digest: str
    resolved_content_digest: str
    actual_version_fence: dict[str, Any]
    actor_attribution_basis: str
    actor_user_id: str
    authority_class: str
    route_scope: str
    observed_at: str
    resolved_ranges: tuple[AllowedRange, ...]

    def __post_init__(self) -> None:
        _digest(self.source_content_digest, "source_read_source_digest")
        _digest(self.resolved_content_digest, "source_read_resolved_digest")
        if content_digest(self.content) != self.resolved_content_digest:
            raise ComposerContractError("source_read_resolved_digest_mismatch")
        _mapping(self.actual_version_fence, "source_read_actual_version_fence")
        _enum(
            self.actor_attribution_basis,
            _ACTOR_ATTRIBUTION_BASES,
            "source_read_actor_attribution_basis",
        )
        _bounded_text(self.actor_user_id, "source_read_actor_user_id", 192, allow_empty=True)
        _enum(self.authority_class, AUTHORITY_CLASSES, "source_read_authority_class")
        _bounded_text(self.route_scope, "source_read_route_scope", 192)
        _bounded_text(self.observed_at, "source_read_observed_at", 128)
        if not self.resolved_ranges:
            raise ComposerContractError("source_read_resolved_ranges_required")


@dataclass(frozen=True)
class SourceReceipt:
    receipt_schema: str
    source_receipt_id: str
    handle_id: str
    handle_kind: str
    project_id: str
    access_result: str
    actual_version_fence_digest: str
    actor_attribution_basis: str
    actor_user_id: str
    authority_class: str
    route_scope: str
    resolved_ranges: tuple[AllowedRange, ...]
    source_content_digest: str
    resolved_content_digest: str
    source_observed_at: str
    resolved_at: str

    @classmethod
    def create(
        cls,
        handle: AuthorizedSourceHandle,
        result: SourceReadResult,
        *,
        project_id: str,
        resolved_at: str,
    ) -> "SourceReceipt":
        material = {
            "handle_id": handle.handle_id,
            "handle_kind": handle.handle_kind,
            "project_id": project_id,
            "actual_version_fence": result.actual_version_fence,
            "source_content_digest": result.source_content_digest,
            "resolved_content_digest": result.resolved_content_digest,
            "actor_attribution_basis": result.actor_attribution_basis,
            "actor_user_id": result.actor_user_id,
            "authority_class": result.authority_class,
            "route_scope": result.route_scope,
            "source_observed_at": result.observed_at,
            "ranges": [item.to_dict() for item in result.resolved_ranges],
        }
        return cls(
            SOURCE_RECEIPT_SCHEMA,
            stable_id("source_receipt", canonical_json(material)),
            handle.handle_id,
            handle.handle_kind,
            project_id,
            "resolved",
            sha256_text(canonical_json(result.actual_version_fence)),
            result.actor_attribution_basis,
            result.actor_user_id,
            result.authority_class,
            result.route_scope,
            result.resolved_ranges,
            result.source_content_digest,
            result.resolved_content_digest,
            result.observed_at,
            resolved_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_schema": self.receipt_schema,
            "source_receipt_id": self.source_receipt_id,
            "handle_id": self.handle_id,
            "handle_kind": self.handle_kind,
            "project_id": self.project_id,
            "access_result": self.access_result,
            "actual_version_fence_digest": self.actual_version_fence_digest,
            "actor_attribution_basis": self.actor_attribution_basis,
            "actor_user_id": self.actor_user_id,
            "authority_class": self.authority_class,
            "route_scope": self.route_scope,
            "resolved_ranges": [item.to_dict() for item in self.resolved_ranges],
            "source_content_digest": self.source_content_digest,
            "resolved_content_digest": self.resolved_content_digest,
            "source_observed_at": self.source_observed_at,
            "resolved_at": self.resolved_at,
        }


@dataclass(frozen=True)
class ResolvedSourceEvidence:
    handle: AuthorizedSourceHandle
    receipt: SourceReceipt
    content: Any = field(repr=False)


@dataclass(frozen=True)
class WorkFact:
    fact_schema: str
    fact_id: str
    fact_kind: str
    object_kind: str
    target_ref: str
    parent_ref: str
    fields: dict[str, Any]
    authority_class: str
    actor_user_id: str
    evidence_range_refs: tuple[str, ...]
    promotion_signals: tuple[str, ...]
    contradicts_fact_ids: tuple[str, ...]
    confidence: str

    @classmethod
    def from_dict(
        cls,
        value: Mapping[str, Any],
        *,
        source_receipt: SourceReceipt,
    ) -> "WorkFact":
        data = _closed_mapping(
            value,
            {
                "fact_schema",
                "fact_id",
                "fact_kind",
                "object_kind",
                "target_ref",
                "parent_ref",
                "fields",
                "authority_class",
                "actor_user_id",
                "evidence_range_refs",
                "promotion_signals",
                "contradicts_fact_ids",
                "confidence",
            },
            "assist_work_fact",
        )
        if data["fact_schema"] != WORK_FACT_SCHEMA:
            raise ComposerContractError("assist_work_fact_schema_invalid")
        fact_kind = _enum(data["fact_kind"], FACT_KINDS, "assist_work_fact_kind")
        object_kind = _enum(
            data["object_kind"],
            {"", "workstream", "feature", "work_package"},
            "assist_work_fact_object_kind",
        )
        expected_object = fact_kind if fact_kind in CATALOG_FIELD_WHITELISTS else object_kind
        if fact_kind in CATALOG_FIELD_WHITELISTS and object_kind != fact_kind:
            raise ComposerContractError("assist_work_fact_object_kind_mismatch")
        if fact_kind == "catalog_update" and not object_kind:
            raise ComposerContractError("assist_work_fact_update_object_kind_required")
        if fact_kind in {"execution_plan", "contribution_hint", "verification_hint"} and object_kind not in {"feature", "work_package"}:
            raise ComposerContractError("assist_work_fact_target_object_kind_required")
        if fact_kind in {"uncertainty", "conflict"} and object_kind not in {"", "workstream", "feature", "work_package"}:
            raise ComposerContractError("assist_work_fact_object_kind_invalid")
        target = _bounded_text(data["target_ref"], "assist_work_fact_target_ref", 512, allow_empty=True)
        parent = _bounded_text(data["parent_ref"], "assist_work_fact_parent_ref", 512, allow_empty=True)
        fields = dict(_mapping(data["fields"], "assist_work_fact_fields"))
        if expected_object in CATALOG_FIELD_WHITELISTS:
            unknown = set(fields).difference(CATALOG_FIELD_WHITELISTS[expected_object])
            if unknown:
                raise ComposerContractError(
                    "assist_work_fact_fields_unknown:" + ",".join(sorted(unknown))
                )
        _validate_fact_fields(fields)
        authority = _enum(data["authority_class"], AUTHORITY_CLASSES, "assist_work_fact_authority")
        if authority != source_receipt.authority_class:
            raise ComposerContractError("assist_work_fact_authority_elevation_forbidden")
        actor = _bounded_text(data["actor_user_id"], "assist_work_fact_actor", 192, allow_empty=True)
        if actor != source_receipt.actor_user_id:
            raise ComposerContractError("assist_work_fact_actor_mismatch")
        range_refs = _string_tuple(data["evidence_range_refs"], "assist_work_fact_evidence_ranges", 64, allow_empty_items=False)
        allowed_refs = {item.range_ref for item in source_receipt.resolved_ranges}
        if not range_refs or not set(range_refs).issubset(allowed_refs):
            raise ComposerContractError("assist_work_fact_evidence_range_not_resolved")
        signals = _string_tuple(data["promotion_signals"], "assist_work_fact_promotion_signals", 5)
        if not set(signals).issubset(PROMOTION_SIGNALS):
            raise ComposerContractError("assist_work_fact_promotion_signal_invalid")
        contradicts = _string_tuple(data["contradicts_fact_ids"], "assist_work_fact_contradicts", 64)
        confidence = _enum(data["confidence"], {"high", "medium", "low"}, "assist_work_fact_confidence")
        supplied_id = _bounded_text(data["fact_id"], "assist_work_fact_id", 192, allow_empty=True)
        material = {
            "receipt": source_receipt.source_receipt_id,
            "kind": fact_kind,
            "object_kind": object_kind,
            "target": target,
            "parent": parent,
            "fields": fields,
            "ranges": list(range_refs),
        }
        deterministic_id = stable_id("work_fact", canonical_json(material))
        if supplied_id and supplied_id != deterministic_id:
            raise ComposerContractError("assist_work_fact_id_not_deterministic")
        return cls(
            WORK_FACT_SCHEMA,
            deterministic_id,
            fact_kind,
            object_kind,
            target,
            parent,
            utf8_safe_json_value(fields),
            authority,
            actor,
            range_refs,
            signals,
            contradicts,
            confidence,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "fact_schema": self.fact_schema,
            "fact_id": self.fact_id,
            "fact_kind": self.fact_kind,
            "object_kind": self.object_kind,
            "target_ref": self.target_ref,
            "parent_ref": self.parent_ref,
            "fields": utf8_safe_json_value(self.fields),
            "authority_class": self.authority_class,
            "actor_user_id": self.actor_user_id,
            "evidence_range_refs": list(self.evidence_range_refs),
            "promotion_signals": list(self.promotion_signals),
            "contradicts_fact_ids": list(self.contradicts_fact_ids),
            "confidence": self.confidence,
        }


def _validate_fact_fields(fields: Mapping[str, Any]) -> None:
    if len(fields) > 48:
        raise ComposerContractError("assist_work_fact_fields_too_many")
    encoded = canonical_json(fields).encode("utf-8")
    if len(encoded) > 24_000:
        raise ComposerContractError("assist_work_fact_fields_too_large")
    forbidden = {
        "absolute_path",
        "full_chat",
        "full_document",
        "locator",
        "prompt",
        "raw_chat",
        "reasoning",
        "transcript",
    }
    def walk(value: Any, depth: int = 0) -> None:
        if depth > 8:
            raise ComposerContractError("assist_work_fact_fields_too_deep")
        if isinstance(value, Mapping):
            if any(not isinstance(key, str) for key in value):
                raise ComposerContractError(
                    "assist_work_fact_field_names_invalid"
                )
            if set(value).intersection(forbidden):
                raise ComposerContractError(
                    "assist_work_fact_forbidden_content_field"
                )
            if len(value) > 100:
                raise ComposerContractError(
                    "assist_work_fact_nested_fields_too_many"
                )
            for item in value.values():
                walk(item, depth + 1)
            return
        if isinstance(value, Sequence) and not isinstance(
            value, (str, bytes, bytearray)
        ):
            if len(value) > 100:
                raise ComposerContractError(
                    "assist_work_fact_nested_array_too_many"
                )
            for item in value:
                walk(item, depth + 1)
            return
        if value is not None and not isinstance(
            value, (str, int, float, bool)
        ):
            raise ComposerContractError("assist_work_fact_value_not_json")

    walk(fields)


@dataclass(frozen=True)
class CatalogSnapshot:
    snapshot_schema: str
    project_id: str
    principal_fingerprint: str
    catalog_revision: int
    governed_scope_ref: str
    acl_version: int
    lifecycle_epoch: int
    exact_catalog_selector: dict[str, Any]
    can_manage_catalog: bool
    workstreams: tuple[dict[str, Any], ...]
    features: tuple[dict[str, Any], ...]
    work_packages: tuple[dict[str, Any], ...]
    target_selectors: dict[str, dict[str, Any]]

    def __post_init__(self) -> None:
        if self.snapshot_schema != CATALOG_SNAPSHOT_SCHEMA:
            raise ComposerContractError("assist_catalog_snapshot_schema_invalid")
        _bounded_text(self.project_id, "assist_catalog_snapshot_project", 192)
        _digest(self.principal_fingerprint, "assist_catalog_snapshot_principal")
        _nonnegative_int(self.catalog_revision, "assist_catalog_snapshot_revision")
        selector = validate_public_project_work_selector(
            self.exact_catalog_selector,
            expected_project_id=self.project_id,
        )
        if (
            selector["object_kind"] != "catalog"
            or int(selector["catalog_revision"]) != self.catalog_revision
            or selector["governed_scope_ref"] != self.governed_scope_ref
            or int(selector["acl_version"]) != self.acl_version
            or int(selector["lifecycle_epoch"]) != self.lifecycle_epoch
        ):
            raise ComposerContractError("assist_catalog_snapshot_selector_mismatch")
        for key, target in self.target_selectors.items():
            validated = validate_public_project_work_target_selector(target)
            if (
                validated["project_id"] != self.project_id
                or int(validated["catalog_revision"]) != self.catalog_revision
                or validated["governed_scope_ref"] != self.governed_scope_ref
                or int(validated["acl_version"]) != self.acl_version
                or int(validated["lifecycle_epoch"]) != self.lifecycle_epoch
            ):
                raise ComposerContractError("assist_catalog_target_selector_mismatch")
            if key not in {
                str(validated["feature_id"]),
                str(validated["work_package_id"]),
            }:
                raise ComposerContractError("assist_catalog_target_selector_key_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_schema": self.snapshot_schema,
            "project_id": self.project_id,
            "principal_fingerprint": self.principal_fingerprint,
            "catalog_revision": self.catalog_revision,
            "governed_scope_ref": self.governed_scope_ref,
            "acl_version": self.acl_version,
            "lifecycle_epoch": self.lifecycle_epoch,
            "exact_catalog_selector": utf8_safe_json_value(self.exact_catalog_selector),
            "can_manage_catalog": self.can_manage_catalog,
            "workstreams": list(self.workstreams),
            "features": list(self.features),
            "work_packages": list(self.work_packages),
            "target_selectors": utf8_safe_json_value(self.target_selectors),
        }


@dataclass(frozen=True)
class DecisionAnswer:
    decision_id: str
    answer_kind: str
    selected_option_ids: tuple[str, ...]
    value: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DecisionAnswer":
        data = _closed_mapping(
            value,
            {"decision_id", "answer_kind", "selected_option_ids", "value"},
            "assist_composition_decision_answer",
        )
        decision_id = _safe_id(data["decision_id"], "assist_composition_decision_id")
        kind = _enum(
            data["answer_kind"],
            {"accept_default", "select_options", "provide_value", "defer"},
            "assist_composition_decision_answer_kind",
        )
        options = _string_tuple(data["selected_option_ids"], "assist_composition_selected_options", 32)
        text = _bounded_text(data["value"], "assist_composition_answer_value", 4000, allow_empty=True)
        if kind == "select_options" and not options:
            raise ComposerContractError("assist_composition_selected_option_required")
        if kind == "provide_value" and not text:
            raise ComposerContractError("assist_composition_answer_value_required")
        if kind in {"accept_default", "defer"} and (options or text):
            raise ComposerContractError("assist_composition_answer_payload_forbidden")
        return cls(decision_id, kind, options, text)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "answer_kind": self.answer_kind,
            "selected_option_ids": list(self.selected_option_ids),
            "value": self.value,
        }


@dataclass(frozen=True)
class CompositionLimits:
    max_sources: int
    max_evidence_chars: int

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CompositionLimits":
        data = _closed_mapping(
            value,
            {"max_sources", "max_evidence_chars"},
            "assist_composition_limits",
        )
        sources = _positive_int(data["max_sources"], "assist_composition_max_sources")
        chars = _positive_int(data["max_evidence_chars"], "assist_composition_max_evidence_chars")
        if sources > 32 or not 1_000 <= chars <= 64_000:
            raise ComposerContractError("assist_composition_limits_out_of_range")
        return cls(sources, chars)

    def to_dict(self) -> dict[str, int]:
        return {
            "max_sources": self.max_sources,
            "max_evidence_chars": self.max_evidence_chars,
        }


_SOURCE_ARRAYS = {
    "current_turn_anchors": "current_turn_anchor",
    "conversation_slice_handles": "conversation_slice",
    "artifact_view_handles": "artifact_view",
    "central_resource_handles": "central_exact_resource",
    "progress_item_handles": "public_work_item",
}


@dataclass(frozen=True)
class CompositionRequest:
    schema: str
    request_id: str
    operation: str
    workspace_id: str
    project_id: str
    composition_session_id: str
    expected_composition_revision: int
    handles: tuple[AuthorizedSourceHandle, ...]
    decision_answers: tuple[DecisionAnswer, ...]
    limits: CompositionLimits

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CompositionRequest":
        data = _closed_mapping(
            value,
            {
                "schema",
                "request_id",
                "operation",
                "workspace_ref",
                "composition_session_id",
                "expected_composition_revision",
                *_SOURCE_ARRAYS,
                "decision_answers",
                "limits",
            },
            "assist_work_catalog_composition",
        )
        if data["schema"] != COMPOSITION_REQUEST_SCHEMA:
            raise ComposerContractError("assist_composition_schema_invalid")
        request_id = _safe_id(data["request_id"], "assist_composition_request_id")
        operation = _enum(
            data["operation"], {"compose", "refine", "discard"}, "assist_composition_operation"
        )
        workspace = _closed_mapping(
            data["workspace_ref"], {"workspace_id", "project_id"}, "assist_composition_workspace_ref"
        )
        workspace_id = _bounded_text(workspace["workspace_id"], "assist_composition_workspace_id", 192)
        project_id = _bounded_text(workspace["project_id"], "assist_composition_project_id", 192)
        session_id = _bounded_text(
            data["composition_session_id"], "assist_composition_session_id", 192, allow_empty=True
        )
        revision = _nonnegative_int(
            data["expected_composition_revision"], "assist_composition_expected_revision"
        )
        handles: list[AuthorizedSourceHandle] = []
        for array_name, kind in _SOURCE_ARRAYS.items():
            values = _sequence(data[array_name], f"assist_composition_{array_name}", 32)
            handles.extend(
                AuthorizedSourceHandle.from_dict(
                    _mapping(item, f"assist_composition_{array_name}_item"),
                    expected_kind=kind,
                )
                for item in values
            )
        if len({item.handle_id for item in handles}) != len(handles):
            raise ComposerContractError("assist_composition_source_handle_duplicate")
        if len({item.semantic_identity for item in handles}) != len(handles):
            raise ComposerContractError(
                "assist_composition_source_semantic_duplicate"
            )
        answers = tuple(
            DecisionAnswer.from_dict(_mapping(item, "assist_composition_decision_answer"))
            for item in _sequence(data["decision_answers"], "assist_composition_decision_answers", 64)
        )
        if len({item.decision_id for item in answers}) != len(answers):
            raise ComposerContractError("assist_composition_decision_answer_duplicate")
        limits = CompositionLimits.from_dict(_mapping(data["limits"], "assist_composition_limits"))
        if len(handles) > limits.max_sources:
            raise ComposerContractError("assist_composition_source_limit_exceeded")
        if operation == "compose":
            if session_id or revision != 0 or answers or not handles:
                raise ComposerContractError("assist_composition_compose_state_invalid")
        elif operation == "refine":
            if not session_id or revision < 1 or not answers:
                raise ComposerContractError("assist_composition_refine_state_invalid")
        else:
            if not session_id or revision < 1 or handles or answers:
                raise ComposerContractError("assist_composition_discard_state_invalid")
        return cls(
            COMPOSITION_REQUEST_SCHEMA,
            request_id,
            operation,
            workspace_id,
            project_id,
            session_id,
            revision,
            tuple(handles),
            answers,
            limits,
        )

    def to_dict(self) -> dict[str, Any]:
        arrays = {name: [] for name in _SOURCE_ARRAYS}
        reverse = {kind: name for name, kind in _SOURCE_ARRAYS.items()}
        for handle in self.handles:
            arrays[reverse[handle.handle_kind]].append(handle.to_dict())
        return {
            "schema": self.schema,
            "request_id": self.request_id,
            "operation": self.operation,
            "workspace_ref": {
                "workspace_id": self.workspace_id,
                "project_id": self.project_id,
            },
            "composition_session_id": self.composition_session_id,
            "expected_composition_revision": self.expected_composition_revision,
            **arrays,
            "decision_answers": [item.to_dict() for item in self.decision_answers],
            "limits": self.limits.to_dict(),
        }

    @property
    def payload_hash(self) -> str:
        return sha256_text(canonical_json(self.to_dict()))


def _closed_mapping(value: Any, fields: set[str], label: str) -> Mapping[str, Any]:
    data = _mapping(value, label)
    names = {str(key) for key in data}
    if names != fields:
        missing = sorted(fields - names)
        unknown = sorted(names - fields)
        detail = []
        if missing:
            detail.append("missing=" + ",".join(missing))
        if unknown:
            detail.append("unknown=" + ",".join(unknown))
        raise ComposerContractError(f"{label}_fields_invalid:" + ";".join(detail))
    return data


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ComposerContractError(f"{label}_mapping_required")
    if any(not isinstance(key, str) for key in value):
        raise ComposerContractError(f"{label}_field_names_invalid")
    return value


def _sequence(value: Any, label: str, maximum: int) -> Sequence[Any]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise ComposerContractError(f"{label}_array_required")
    if len(value) > maximum:
        raise ComposerContractError(f"{label}_too_many_items")
    return value


def _bounded_text(
    value: Any,
    label: str,
    maximum: int,
    *,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ComposerContractError(f"{label}_string_required")
    text = value.strip()
    if (not allow_empty and not text) or len(text.encode("utf-8")) > maximum:
        raise ComposerContractError(f"{label}_invalid")
    return text


def _safe_id(value: Any, label: str) -> str:
    text = _bounded_text(value, label, 192)
    if _SAFE_ID.fullmatch(text) is None:
        raise ComposerContractError(f"{label}_invalid")
    return text


def _digest(value: Any, label: str) -> str:
    text = _bounded_text(value, label, 71)
    if _SHA256.fullmatch(text) is None:
        raise ComposerContractError(f"{label}_invalid")
    return text


def _enum(value: Any, allowed: set[str] | frozenset[str], label: str) -> str:
    text = _bounded_text(value, label, 192, allow_empty="" in allowed)
    if text not in allowed:
        raise ComposerContractError(f"{label}_invalid")
    return text


def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ComposerContractError(f"{label}_positive_required")
    return value


def _nonnegative_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ComposerContractError(f"{label}_nonnegative_required")
    return value


def _string_tuple(
    value: Any,
    label: str,
    maximum: int,
    *,
    allow_empty_items: bool = False,
) -> tuple[str, ...]:
    values = _sequence(value, label, maximum)
    result: list[str] = []
    for item in values:
        text = _bounded_text(item, label + "_item", 512, allow_empty=allow_empty_items)
        if text in result:
            raise ComposerContractError(f"{label}_duplicate")
        result.append(text)
    return tuple(result)


__all__ = [
    "AUTHORIZED_SOURCE_HANDLE_SCHEMA",
    "AUTHORITY_CLASSES",
    "AuthorizedSourceHandle",
    "CATALOG_FIELD_WHITELISTS",
    "CATALOG_PROPOSAL_SCHEMA",
    "CATALOG_SNAPSHOT_SCHEMA",
    "COMPOSITION_REQUEST_SCHEMA",
    "COMPOSITION_RESULT_SCHEMA",
    "CatalogSnapshot",
    "ComposerContractError",
    "CompositionLimits",
    "CompositionRequest",
    "DecisionAnswer",
    "EVIDENCE_GRAPH_SCHEMA",
    "FACT_KINDS",
    "HANDLE_KINDS",
    "PROMOTION_SIGNALS",
    "ResolveContext",
    "ResolvedSourceEvidence",
    "SOURCE_RECEIPT_SCHEMA",
    "SourceReadResult",
    "SourceReceipt",
    "WORK_FACT_SCHEMA",
    "WorkFact",
    "AllowedRange",
    "canonical_json",
    "content_digest",
]
