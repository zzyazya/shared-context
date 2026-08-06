from __future__ import annotations

from dataclasses import dataclass, replace
import json
from typing import Any, Mapping, TypeAlias

from shared_context.contracts.assist_public_work import (
    PUBLIC_WORK_CONTINUATION_SCHEMA,
    PUBLIC_WORK_ANALYSIS_KINDS,
    PUBLIC_WORK_EXHAUSTIVE_MAX_TOTAL_ITEMS,
    PUBLIC_WORK_RESULT_EXTENTS,
    public_work_focus_digest,
)
from shared_context.contracts.utils import sha256_text

from ._validation import (
    AssistDomainError,
    bounded_text,
    bounded_token,
    nonnegative_int,
    opaque_id,
    public_project_id,
    positive_int,
    require_exact_fields,
    require_mapping,
    sha256_digest,
    string_tuple,
)
from .work_view_token import WorkViewToken


APPLICATION_CURSOR_SCHEMA = "assist_application_cursor.v3"
PUBLIC_WORK_PULSE_CURSOR_SCHEMA = "public_work_pulse_cursor_payload.v5"
PUBLIC_WORK_QUERY_BASELINE_SCHEMA = "public_work_query_baseline.v1"
PUBLIC_WORK_MATCH_TRAVERSAL_SCHEMA = "public_work_match_traversal.v1"
VERIFICATION_SWEEP_CURSOR_SCHEMA = "verification_sweep_cursor_payload.v1"
VERIFICATION_SWEEP_TARGET_SCHEMA = "verification_sweep_target_ref.v1"
VERIFICATION_POLICY_CLAIM_SCHEMA = "verification_policy_claim.v1"
VERIFICATION_POLICY_PROOF_SCHEMA = "verification_policy_proof.v1"
VERIFICATION_SWEEP_ROUTE_SCOPES = frozenset(
    {
        "project_context_assets",
        "design_thinking",
        "user_distillation",
    }
)
VERIFICATION_POLICY_CLAIM_ROLES = frozenset(
    {
        "must_follow",
        "should_follow",
        "reference",
        "historical",
        "unverified",
    }
)
VERIFICATION_POLICY_FRESHNESS_VALUES = frozenset(
    {"current", "historical", "pending", "unverified"}
)
CURSOR_STATES = frozenset({"active", "dirty", "paused", "closed"})
_CURSOR_TRANSITIONS = {
    "active": frozenset({"active", "dirty", "paused", "closed"}),
    "dirty": frozenset({"dirty", "active", "paused", "closed"}),
    "paused": frozenset({"paused", "active", "dirty", "closed"}),
    "closed": frozenset({"closed"}),
}


def verification_sweep_snapshot_digest(
    targets: tuple["VerificationSweepTargetRef", ...],
) -> str:
    """Bind one persisted Sweep snapshot to its exact ordered target set."""

    return sha256_text(
        json.dumps(
            [item.to_dict() for item in targets],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


@dataclass(frozen=True)
class PublicWorkContinuation:
    snapshot_digest: str
    next_offset: int
    consumed_prefix_digest: str
    page_size: int
    total_items: int
    max_total_items: int
    result_extent: str
    seal: str

    def __post_init__(self) -> None:
        sha256_digest(self.snapshot_digest, "snapshot_digest")
        positive_int(self.next_offset, "next_offset")
        if self.next_offset > 256:
            raise AssistDomainError("next_offset_too_large")
        sha256_digest(self.consumed_prefix_digest, "consumed_prefix_digest")
        if self.page_size not in {1, 2, 3}:
            raise AssistDomainError("continuation_page_size_invalid")
        positive_int(self.total_items, "continuation_total_items")
        if self.total_items > 256 or self.next_offset > self.total_items:
            raise AssistDomainError("continuation_total_items_invalid")
        positive_int(self.max_total_items, "continuation_max_total_items")
        if self.max_total_items > 256 or self.total_items > self.max_total_items:
            raise AssistDomainError("continuation_max_total_items_invalid")
        if self.result_extent not in {"bounded", "exhaustive"}:
            raise AssistDomainError("continuation_result_extent_invalid")
        sha256_digest(self.seal, "continuation_seal")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PUBLIC_WORK_CONTINUATION_SCHEMA,
            "snapshot_digest": self.snapshot_digest,
            "next_offset": self.next_offset,
            "consumed_prefix_digest": self.consumed_prefix_digest,
            "page_size": self.page_size,
            "total_items": self.total_items,
            "max_total_items": self.max_total_items,
            "result_extent": self.result_extent,
            "seal": self.seal,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PublicWorkContinuation":
        data = require_mapping(value, "public_work_continuation")
        require_exact_fields(
            data,
            {
                "schema",
                "snapshot_digest",
                "next_offset",
                "consumed_prefix_digest",
                "page_size",
                "total_items",
                "max_total_items",
                "result_extent",
                "seal",
            },
            "public_work_continuation",
        )
        if data["schema"] != PUBLIC_WORK_CONTINUATION_SCHEMA:
            raise AssistDomainError("public_work_continuation_schema_invalid")
        return cls(
            snapshot_digest=sha256_digest(
                data["snapshot_digest"], "snapshot_digest"
            ),
            next_offset=positive_int(data["next_offset"], "next_offset"),
            consumed_prefix_digest=sha256_digest(
                data["consumed_prefix_digest"], "consumed_prefix_digest"
            ),
            page_size=positive_int(data["page_size"], "page_size"),
            total_items=positive_int(data["total_items"], "total_items"),
            max_total_items=positive_int(
                data["max_total_items"], "max_total_items"
            ),
            result_extent=bounded_token(
                data["result_extent"], "result_extent"
            ),
            seal=sha256_digest(data["seal"], "continuation_seal"),
        )


@dataclass(frozen=True)
class PublicWorkMatchTraversal:
    state: str
    query: str
    result_extent: str
    max_total_items: int
    total_items: int
    delivered_item_count: int
    delivered_prefix_digest: str
    continuation: PublicWorkContinuation | None

    def __post_init__(self) -> None:
        if self.state not in {"reading", "complete"}:
            raise AssistDomainError("public_work_traversal_state_invalid")
        bounded_text(self.query, "public_work_traversal_query", maximum=8000)
        try:
            query_bytes = self.query.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise AssistDomainError("public_work_traversal_query_invalid") from exc
        if len(query_bytes) > 8000:
            raise AssistDomainError("public_work_traversal_query_too_large")
        if self.result_extent != "exhaustive":
            raise AssistDomainError("public_work_traversal_extent_invalid")
        positive_int(self.max_total_items, "public_work_traversal_max_total_items")
        if self.max_total_items > 256:
            raise AssistDomainError("public_work_traversal_max_total_items_invalid")
        nonnegative_int(self.total_items, "public_work_traversal_total_items")
        if self.total_items > self.max_total_items:
            raise AssistDomainError("public_work_traversal_total_items_invalid")
        nonnegative_int(
            self.delivered_item_count,
            "public_work_traversal_delivered_item_count",
        )
        if self.delivered_item_count > self.total_items:
            raise AssistDomainError("public_work_traversal_delivered_count_invalid")
        sha256_digest(
            self.delivered_prefix_digest,
            "public_work_traversal_delivered_prefix_digest",
        )
        if self.state == "reading":
            if (
                not isinstance(self.continuation, PublicWorkContinuation)
                or self.continuation.result_extent != self.result_extent
                or self.continuation.max_total_items != self.max_total_items
                or self.continuation.total_items != self.total_items
                or self.continuation.next_offset != self.delivered_item_count
                or self.continuation.consumed_prefix_digest
                != self.delivered_prefix_digest
            ):
                raise AssistDomainError("public_work_traversal_continuation_invalid")
        elif (
            self.continuation is not None
            or self.delivered_item_count != self.total_items
        ):
            raise AssistDomainError("public_work_traversal_completion_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PUBLIC_WORK_MATCH_TRAVERSAL_SCHEMA,
            "state": self.state,
            "query": self.query,
            "result_extent": self.result_extent,
            "max_total_items": self.max_total_items,
            "total_items": self.total_items,
            "delivered_item_count": self.delivered_item_count,
            "delivered_prefix_digest": self.delivered_prefix_digest,
            "continuation": (
                self.continuation.to_dict()
                if self.continuation is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PublicWorkMatchTraversal":
        data = require_mapping(value, "public_work_match_traversal")
        require_exact_fields(
            data,
            {
                "schema",
                "state",
                "query",
                "result_extent",
                "max_total_items",
                "total_items",
                "delivered_item_count",
                "delivered_prefix_digest",
                "continuation",
            },
            "public_work_match_traversal",
        )
        if data["schema"] != PUBLIC_WORK_MATCH_TRAVERSAL_SCHEMA:
            raise AssistDomainError("public_work_match_traversal_schema_invalid")
        continuation = data["continuation"]
        return cls(
            state=bounded_token(data["state"], "public_work_traversal_state"),
            query=bounded_text(
                data["query"], "public_work_traversal_query", maximum=8000
            ),
            result_extent=bounded_token(
                data["result_extent"], "public_work_traversal_extent"
            ),
            max_total_items=positive_int(
                data["max_total_items"], "public_work_traversal_max_total_items"
            ),
            total_items=nonnegative_int(
                data["total_items"], "public_work_traversal_total_items"
            ),
            delivered_item_count=nonnegative_int(
                data["delivered_item_count"],
                "public_work_traversal_delivered_item_count",
            ),
            delivered_prefix_digest=sha256_digest(
                data["delivered_prefix_digest"],
                "public_work_traversal_delivered_prefix_digest",
            ),
            continuation=(
                None
                if continuation is None
                else PublicWorkContinuation.from_dict(
                    require_mapping(continuation, "public_work_continuation")
                )
            ),
        )


@dataclass(frozen=True)
class PublicWorkQueryBaseline:
    query: str
    analysis_kind: str
    result_extent: str
    max_total_items: int
    page_size: int
    focus_workstream_ids: tuple[str, ...]
    focus_feature_ids: tuple[str, ...]
    focus_work_package_ids: tuple[str, ...]
    focus_digest: str

    def __post_init__(self) -> None:
        bounded_text(self.query, "public_work_baseline_query", maximum=8000)
        try:
            query_bytes = self.query.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise AssistDomainError(
                "public_work_baseline_query_invalid"
            ) from exc
        if len(query_bytes) > 8000:
            raise AssistDomainError("public_work_baseline_query_too_large")
        if self.analysis_kind not in PUBLIC_WORK_ANALYSIS_KINDS:
            raise AssistDomainError(
                "public_work_baseline_analysis_kind_invalid"
            )
        if self.result_extent not in PUBLIC_WORK_RESULT_EXTENTS:
            raise AssistDomainError("public_work_baseline_extent_invalid")
        positive_int(
            self.max_total_items,
            "public_work_baseline_max_total_items",
        )
        if (
            self.max_total_items > PUBLIC_WORK_EXHAUSTIVE_MAX_TOTAL_ITEMS
            or (
                self.result_extent == "bounded"
                and self.max_total_items > 16
            )
        ):
            raise AssistDomainError(
                "public_work_baseline_max_total_items_invalid"
            )
        if self.page_size not in {1, 2, 3}:
            raise AssistDomainError("public_work_baseline_page_size_invalid")
        for label, values in (
            ("focus_workstream_ids", self.focus_workstream_ids),
            ("focus_feature_ids", self.focus_feature_ids),
            ("focus_work_package_ids", self.focus_work_package_ids),
        ):
            string_tuple(values, label, maximum_items=128)
        has_focus = any(
            (
                self.focus_workstream_ids,
                self.focus_feature_ids,
                self.focus_work_package_ids,
            )
        )
        if self.result_extent == "exhaustive" and has_focus:
            raise AssistDomainError(
                "public_work_baseline_exhaustive_focus_forbidden"
            )
        if self.analysis_kind == "priority_entry" and (
            self.result_extent != "bounded" or has_focus
        ):
            raise AssistDomainError(
                "public_work_baseline_priority_entry_scope_invalid"
            )
        sha256_digest(self.focus_digest, "public_work_baseline_focus_digest")
        if self.focus_digest != public_work_focus_digest(
            query=self.query,
            max_total_items=self.max_total_items,
            result_extent=self.result_extent,
            focus={
                "workstream_ids": self.focus_workstream_ids,
                "feature_ids": self.focus_feature_ids,
                "work_package_ids": self.focus_work_package_ids,
            },
            analysis_kind=self.analysis_kind,
        ):
            raise AssistDomainError(
                "public_work_baseline_focus_digest_mismatch"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PUBLIC_WORK_QUERY_BASELINE_SCHEMA,
            "query": self.query,
            "analysis_kind": self.analysis_kind,
            "result_extent": self.result_extent,
            "max_total_items": self.max_total_items,
            "page_size": self.page_size,
            "focus_workstream_ids": list(self.focus_workstream_ids),
            "focus_feature_ids": list(self.focus_feature_ids),
            "focus_work_package_ids": list(self.focus_work_package_ids),
            "focus_digest": self.focus_digest,
        }

    @classmethod
    def create(
        cls,
        *,
        query: str,
        analysis_kind: str,
        result_extent: str,
        max_total_items: int,
        page_size: int,
        focus_workstream_ids: tuple[str, ...],
        focus_feature_ids: tuple[str, ...],
        focus_work_package_ids: tuple[str, ...],
    ) -> "PublicWorkQueryBaseline":
        return cls(
            query=query,
            analysis_kind=analysis_kind,
            result_extent=result_extent,
            max_total_items=max_total_items,
            page_size=page_size,
            focus_workstream_ids=focus_workstream_ids,
            focus_feature_ids=focus_feature_ids,
            focus_work_package_ids=focus_work_package_ids,
            focus_digest=public_work_focus_digest(
                query=query,
                max_total_items=max_total_items,
                result_extent=result_extent,
                focus={
                    "workstream_ids": focus_workstream_ids,
                    "feature_ids": focus_feature_ids,
                    "work_package_ids": focus_work_package_ids,
                },
                analysis_kind=analysis_kind,
            ),
        )

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "PublicWorkQueryBaseline":
        data = require_mapping(value, "public_work_query_baseline")
        require_exact_fields(
            data,
            {
                "schema",
                "query",
                "analysis_kind",
                "result_extent",
                "max_total_items",
                "page_size",
                "focus_workstream_ids",
                "focus_feature_ids",
                "focus_work_package_ids",
                "focus_digest",
            },
            "public_work_query_baseline",
        )
        if data["schema"] != PUBLIC_WORK_QUERY_BASELINE_SCHEMA:
            raise AssistDomainError(
                "public_work_query_baseline_schema_invalid"
            )
        return cls(
            query=bounded_text(
                data["query"],
                "public_work_baseline_query",
                maximum=8000,
            ),
            analysis_kind=bounded_token(
                data["analysis_kind"],
                "public_work_baseline_analysis_kind",
            ),
            result_extent=bounded_token(
                data["result_extent"], "public_work_baseline_extent"
            ),
            max_total_items=positive_int(
                data["max_total_items"],
                "public_work_baseline_max_total_items",
            ),
            page_size=positive_int(
                data["page_size"], "public_work_baseline_page_size"
            ),
            focus_workstream_ids=string_tuple(
                data["focus_workstream_ids"],
                "focus_workstream_ids",
                maximum_items=128,
            ),
            focus_feature_ids=string_tuple(
                data["focus_feature_ids"],
                "focus_feature_ids",
                maximum_items=128,
            ),
            focus_work_package_ids=string_tuple(
                data["focus_work_package_ids"],
                "focus_work_package_ids",
                maximum_items=128,
            ),
            focus_digest=sha256_digest(
                data["focus_digest"],
                "public_work_baseline_focus_digest",
            ),
        )


@dataclass(frozen=True)
class PublicWorkPulseCursorPayload:
    project_id: str
    role_view: str
    query_baseline: PublicWorkQueryBaseline
    known_work_view_token: WorkViewToken | None
    last_delivered_fingerprint: str
    work_item_binding_ids: tuple[str, ...]
    traversal: PublicWorkMatchTraversal | None = None

    def __post_init__(self) -> None:
        public_project_id(self.project_id)
        bounded_token(self.role_view, "role_view")
        if not isinstance(self.query_baseline, PublicWorkQueryBaseline):
            raise AssistDomainError("public_work_query_baseline_invalid")
        if self.known_work_view_token is not None:
            if not isinstance(self.known_work_view_token, WorkViewToken):
                raise AssistDomainError("known_work_view_token_invalid")
            if self.known_work_view_token.project_id != self.project_id:
                raise AssistDomainError("work_view_token_project_mismatch")
            if (
                self.known_work_view_token.focus_digest
                != self.query_baseline.focus_digest
            ):
                raise AssistDomainError(
                    "work_view_token_baseline_scope_mismatch"
                )
        sha256_digest(
            self.last_delivered_fingerprint,
            "last_delivered_fingerprint",
            required=False,
        )
        string_tuple(
            self.work_item_binding_ids,
            "work_item_binding_ids",
            maximum_items=512,
        )
        if self.traversal is not None and not isinstance(
            self.traversal, PublicWorkMatchTraversal
        ):
            raise AssistDomainError("public_work_traversal_invalid")
        if self.traversal is not None and (
            self.traversal.query != self.query_baseline.query
            or self.traversal.result_extent
            != self.query_baseline.result_extent
            or self.traversal.max_total_items
            != self.query_baseline.max_total_items
            or self.query_baseline.analysis_kind != "none"
        ):
            raise AssistDomainError(
                "public_work_traversal_baseline_mismatch"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PUBLIC_WORK_PULSE_CURSOR_SCHEMA,
            "project_id": self.project_id,
            "role_view": self.role_view,
            "query_baseline": self.query_baseline.to_dict(),
            "known_work_view_token": (
                self.known_work_view_token.to_dict()
                if self.known_work_view_token is not None
                else None
            ),
            "last_delivered_fingerprint": self.last_delivered_fingerprint,
            "work_item_binding_ids": list(self.work_item_binding_ids),
            "traversal": (
                self.traversal.to_dict()
                if self.traversal is not None
                else None
            ),
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "PublicWorkPulseCursorPayload":
        data = require_mapping(value, "public_work_pulse_cursor")
        require_exact_fields(
            data,
            {
                "schema",
                "project_id",
                "role_view",
                "query_baseline",
                "known_work_view_token",
                "last_delivered_fingerprint",
                "work_item_binding_ids",
                "traversal",
            },
            "public_work_pulse_cursor",
        )
        if data["schema"] != PUBLIC_WORK_PULSE_CURSOR_SCHEMA:
            raise AssistDomainError("public_work_pulse_cursor_schema_invalid")
        token = data["known_work_view_token"]
        traversal = data["traversal"]
        return cls(
            project_id=public_project_id(data["project_id"]),
            role_view=bounded_token(data["role_view"], "role_view"),
            query_baseline=PublicWorkQueryBaseline.from_dict(
                require_mapping(
                    data["query_baseline"], "public_work_query_baseline"
                )
            ),
            known_work_view_token=(
                None
                if token is None
                else WorkViewToken.from_dict(
                    require_mapping(token, "known_work_view_token")
                )
            ),
            last_delivered_fingerprint=sha256_digest(
                data["last_delivered_fingerprint"],
                "last_delivered_fingerprint",
                required=False,
            ),
            work_item_binding_ids=string_tuple(
                data["work_item_binding_ids"],
                "work_item_binding_ids",
                maximum_items=512,
            ),
            traversal=(
                None
                if traversal is None
                else PublicWorkMatchTraversal.from_dict(
                    require_mapping(traversal, "public_work_match_traversal")
                )
            ),
        )


@dataclass(frozen=True)
class VerificationSweepTargetRef:
    target_key: str
    route_scope: str

    def __post_init__(self) -> None:
        sha256_digest(self.target_key, "verification_sweep_target_key")
        bounded_token(self.route_scope, "verification_sweep_route_scope")
        if self.route_scope not in VERIFICATION_SWEEP_ROUTE_SCOPES:
            raise AssistDomainError("verification_sweep_route_scope_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": VERIFICATION_SWEEP_TARGET_SCHEMA,
            "target_key": self.target_key,
            "route_scope": self.route_scope,
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "VerificationSweepTargetRef":
        data = require_mapping(value, "verification_sweep_target_ref")
        require_exact_fields(
            data,
            {"schema", "target_key", "route_scope"},
            "verification_sweep_target_ref",
        )
        if data["schema"] != VERIFICATION_SWEEP_TARGET_SCHEMA:
            raise AssistDomainError(
                "verification_sweep_target_ref_schema_invalid"
            )
        return cls(
            target_key=sha256_digest(
                data["target_key"], "verification_sweep_target_key"
            ),
            route_scope=bounded_token(
                data["route_scope"], "verification_sweep_route_scope"
            ),
        )


@dataclass(frozen=True)
class VerificationPolicyClaim:
    role: str
    comparison_key: str
    semantic_value: str
    must_not_claim: tuple[str, ...]

    def __post_init__(self) -> None:
        role = bounded_token(self.role, "verification_policy_claim_role")
        if role not in VERIFICATION_POLICY_CLAIM_ROLES:
            raise AssistDomainError("verification_policy_claim_role_invalid")
        comparison_key = bounded_text(
            self.comparison_key,
            "verification_policy_comparison_key",
            required=False,
            maximum=512,
        )
        semantic_value = bounded_text(
            self.semantic_value,
            "verification_policy_semantic_value",
            required=False,
            maximum=1200,
        )
        string_tuple(
            self.must_not_claim,
            "verification_policy_claim_boundaries",
            maximum_items=32,
            item_maximum=1200,
        )
        if bool(comparison_key) != bool(semantic_value):
            raise AssistDomainError(
                "verification_policy_claim_comparison_incomplete"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": VERIFICATION_POLICY_CLAIM_SCHEMA,
            "role": self.role,
            "comparison_key": self.comparison_key,
            "semantic_value": self.semantic_value,
            "must_not_claim": list(self.must_not_claim),
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "VerificationPolicyClaim":
        data = require_mapping(value, "verification_policy_claim")
        require_exact_fields(
            data,
            {
                "schema",
                "role",
                "comparison_key",
                "semantic_value",
                "must_not_claim",
            },
            "verification_policy_claim",
        )
        if data["schema"] != VERIFICATION_POLICY_CLAIM_SCHEMA:
            raise AssistDomainError("verification_policy_claim_schema_invalid")
        return cls(
            role=bounded_token(data["role"], "verification_policy_claim_role"),
            comparison_key=bounded_text(
                data["comparison_key"],
                "verification_policy_comparison_key",
                required=False,
                maximum=512,
            ),
            semantic_value=bounded_text(
                data["semantic_value"],
                "verification_policy_semantic_value",
                required=False,
                maximum=1200,
            ),
            must_not_claim=string_tuple(
                data["must_not_claim"],
                "verification_policy_claim_boundaries",
                maximum_items=32,
                item_maximum=1200,
            ),
        )


@dataclass(frozen=True)
class VerificationPolicyProof:
    target_key: str
    profile_id: str
    freshness: str
    claims: tuple[VerificationPolicyClaim, ...]
    envelope_boundaries: tuple[str, ...]

    def __post_init__(self) -> None:
        sha256_digest(self.target_key, "verification_policy_target_key")
        bounded_token(self.profile_id, "verification_policy_profile_id")
        freshness = bounded_token(
            self.freshness, "verification_policy_freshness"
        )
        if freshness not in VERIFICATION_POLICY_FRESHNESS_VALUES:
            raise AssistDomainError("verification_policy_freshness_invalid")
        if not isinstance(self.claims, (list, tuple)) or any(
            not isinstance(item, VerificationPolicyClaim)
            for item in self.claims
        ):
            raise AssistDomainError("verification_policy_claims_invalid")
        if len(self.claims) > 16:
            raise AssistDomainError("verification_policy_claims_too_many")
        string_tuple(
            self.envelope_boundaries,
            "verification_policy_envelope_boundaries",
            maximum_items=64,
            item_maximum=1200,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": VERIFICATION_POLICY_PROOF_SCHEMA,
            "target_key": self.target_key,
            "profile_id": self.profile_id,
            "freshness": self.freshness,
            "claims": [item.to_dict() for item in self.claims],
            "envelope_boundaries": list(self.envelope_boundaries),
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "VerificationPolicyProof":
        data = require_mapping(value, "verification_policy_proof")
        require_exact_fields(
            data,
            {
                "schema",
                "target_key",
                "profile_id",
                "freshness",
                "claims",
                "envelope_boundaries",
            },
            "verification_policy_proof",
        )
        if data["schema"] != VERIFICATION_POLICY_PROOF_SCHEMA:
            raise AssistDomainError("verification_policy_proof_schema_invalid")
        raw_claims = data["claims"]
        if isinstance(raw_claims, (str, bytes)) or not isinstance(
            raw_claims, (list, tuple)
        ):
            raise AssistDomainError("verification_policy_claims_array_required")
        return cls(
            target_key=sha256_digest(
                data["target_key"], "verification_policy_target_key"
            ),
            profile_id=bounded_token(
                data["profile_id"], "verification_policy_profile_id"
            ),
            freshness=bounded_token(
                data["freshness"], "verification_policy_freshness"
            ),
            claims=tuple(
                VerificationPolicyClaim.from_dict(
                    require_mapping(item, "verification_policy_claim")
                )
                for item in raw_claims
            ),
            envelope_boundaries=string_tuple(
                data["envelope_boundaries"],
                "verification_policy_envelope_boundaries",
                maximum_items=64,
                item_maximum=1200,
            ),
        )


@dataclass(frozen=True)
class VerificationSweepCursorPayload:
    task_generation: int
    scope_digest: str
    snapshot_digest: str
    targets: tuple[VerificationSweepTargetRef, ...]
    verified_policy_proofs: tuple[VerificationPolicyProof, ...]
    project_context_position: int
    design_position: int
    professional_lens_position: int

    def __post_init__(self) -> None:
        positive_int(self.task_generation, "verification_sweep_task_generation")
        sha256_digest(self.scope_digest, "verification_sweep_scope_digest")
        sha256_digest(
            self.snapshot_digest, "verification_sweep_snapshot_digest"
        )
        if not isinstance(self.targets, (list, tuple)) or any(
            not isinstance(item, VerificationSweepTargetRef)
            for item in self.targets
        ):
            raise AssistDomainError("verification_sweep_targets_invalid")
        if len(self.targets) > 512:
            raise AssistDomainError("verification_sweep_targets_too_many")
        target_keys = tuple(item.target_key for item in self.targets)
        if len(target_keys) != len(set(target_keys)):
            raise AssistDomainError("verification_sweep_target_duplicate")
        if self.snapshot_digest != verification_sweep_snapshot_digest(
            tuple(self.targets)
        ):
            raise AssistDomainError(
                "verification_sweep_snapshot_digest_mismatch"
            )
        if not isinstance(self.verified_policy_proofs, (list, tuple)) or any(
            not isinstance(item, VerificationPolicyProof)
            for item in self.verified_policy_proofs
        ):
            raise AssistDomainError("verification_sweep_policy_proofs_invalid")
        if len(self.verified_policy_proofs) > 512:
            raise AssistDomainError("verification_sweep_policy_proofs_too_many")
        proof_keys = tuple(
            item.target_key for item in self.verified_policy_proofs
        )
        if len(proof_keys) != len(set(proof_keys)):
            raise AssistDomainError("verification_sweep_policy_proof_duplicate")
        if not set(proof_keys).issubset(target_keys):
            raise AssistDomainError("verification_sweep_verified_target_unknown")
        for label, value in (
            ("project_context_position", self.project_context_position),
            ("design_position", self.design_position),
            ("professional_lens_position", self.professional_lens_position),
        ):
            nonnegative_int(value, f"verification_sweep_{label}")
            if value > 512:
                raise AssistDomainError(
                    f"verification_sweep_{label}_too_large"
                )

    @property
    def target_keys(self) -> tuple[str, ...]:
        return tuple(item.target_key for item in self.targets)

    @property
    def pending_target_keys(self) -> tuple[str, ...]:
        verified = set(self.verified_target_keys)
        return tuple(
            item.target_key for item in self.targets
            if item.target_key not in verified
        )

    @property
    def complete(self) -> bool:
        return not self.pending_target_keys

    @property
    def verified_target_keys(self) -> tuple[str, ...]:
        return tuple(
            item.target_key for item in self.verified_policy_proofs
        )

    def route_position(self, route_scope: str) -> int:
        return {
            "project_context_assets": self.project_context_position,
            "design_thinking": self.design_position,
            "user_distillation": self.professional_lens_position,
        }.get(route_scope, 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": VERIFICATION_SWEEP_CURSOR_SCHEMA,
            "task_generation": self.task_generation,
            "scope_digest": self.scope_digest,
            "snapshot_digest": self.snapshot_digest,
            "targets": [item.to_dict() for item in self.targets],
            "verified_policy_proofs": [
                item.to_dict() for item in self.verified_policy_proofs
            ],
            "project_context_position": self.project_context_position,
            "design_position": self.design_position,
            "professional_lens_position": self.professional_lens_position,
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "VerificationSweepCursorPayload":
        data = require_mapping(value, "verification_sweep_cursor")
        require_exact_fields(
            data,
            {
                "schema",
                "task_generation",
                "scope_digest",
                "snapshot_digest",
                "targets",
                "verified_policy_proofs",
                "project_context_position",
                "design_position",
                "professional_lens_position",
            },
            "verification_sweep_cursor",
        )
        if data["schema"] != VERIFICATION_SWEEP_CURSOR_SCHEMA:
            raise AssistDomainError("verification_sweep_cursor_schema_invalid")
        raw_targets = data["targets"]
        if isinstance(raw_targets, (str, bytes)) or not isinstance(
            raw_targets, (list, tuple)
        ):
            raise AssistDomainError("verification_sweep_targets_array_required")
        raw_proofs = data["verified_policy_proofs"]
        if isinstance(raw_proofs, (str, bytes)) or not isinstance(
            raw_proofs, (list, tuple)
        ):
            raise AssistDomainError(
                "verification_sweep_policy_proofs_array_required"
            )
        return cls(
            task_generation=positive_int(
                data["task_generation"],
                "verification_sweep_task_generation",
            ),
            scope_digest=sha256_digest(
                data["scope_digest"], "verification_sweep_scope_digest"
            ),
            snapshot_digest=sha256_digest(
                data["snapshot_digest"],
                "verification_sweep_snapshot_digest",
            ),
            targets=tuple(
                VerificationSweepTargetRef.from_dict(
                    require_mapping(item, "verification_sweep_target_ref")
                )
                for item in raw_targets
            ),
            verified_policy_proofs=tuple(
                VerificationPolicyProof.from_dict(
                    require_mapping(item, "verification_policy_proof")
                )
                for item in raw_proofs
            ),
            project_context_position=nonnegative_int(
                data["project_context_position"],
                "verification_sweep_project_context_position",
            ),
            design_position=nonnegative_int(
                data["design_position"],
                "verification_sweep_design_position",
            ),
            professional_lens_position=nonnegative_int(
                data["professional_lens_position"],
                "verification_sweep_professional_lens_position",
            ),
        )


CursorPayload: TypeAlias = (
    PublicWorkPulseCursorPayload | VerificationSweepCursorPayload
)


@dataclass(frozen=True)
class ApplicationCursor:
    cursor_id: str
    cursor_kind: str
    state: str
    payload: CursorPayload

    def __post_init__(self) -> None:
        opaque_id(self.cursor_id, "cursor_id")
        bounded_token(self.cursor_kind, "cursor_kind")
        if self.state not in CURSOR_STATES:
            raise AssistDomainError("application_cursor_state_invalid")
        expected_payload = {
            "public_work_pulse": PublicWorkPulseCursorPayload,
            "verification_sweep": VerificationSweepCursorPayload,
        }.get(self.cursor_kind)
        if expected_payload is None or not isinstance(
            self.payload, expected_payload
        ):
            raise AssistDomainError("application_cursor_payload_kind_mismatch")

    def transition(self, state: str) -> "ApplicationCursor":
        if state not in CURSOR_STATES or state not in _CURSOR_TRANSITIONS[self.state]:
            raise AssistDomainError(
                f"application_cursor_state_transition_invalid:{self.state}:{state}"
            )
        return replace(self, state=state)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": APPLICATION_CURSOR_SCHEMA,
            "cursor_id": self.cursor_id,
            "cursor_kind": self.cursor_kind,
            "state": self.state,
            "payload": self.payload.to_dict(),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ApplicationCursor":
        data = require_mapping(value, "application_cursor")
        require_exact_fields(
            data,
            {"schema", "cursor_id", "cursor_kind", "state", "payload"},
            "application_cursor",
        )
        if data["schema"] != APPLICATION_CURSOR_SCHEMA:
            raise AssistDomainError("application_cursor_schema_invalid")
        kind = bounded_token(data["cursor_kind"], "cursor_kind")
        if kind not in {"public_work_pulse", "verification_sweep"}:
            raise AssistDomainError("application_cursor_kind_invalid")
        payload_data = require_mapping(
            data["payload"], "application_cursor_payload"
        )
        return cls(
            cursor_id=opaque_id(data["cursor_id"], "cursor_id"),
            cursor_kind=kind,
            state=bounded_token(data["state"], "state"),
            payload=(
                PublicWorkPulseCursorPayload.from_dict(payload_data)
                if kind == "public_work_pulse"
                else VerificationSweepCursorPayload.from_dict(payload_data)
            ),
        )


__all__ = [
    "APPLICATION_CURSOR_SCHEMA",
    "CURSOR_STATES",
    "ApplicationCursor",
    "CursorPayload",
    "PublicWorkContinuation",
    "PublicWorkMatchTraversal",
    "PublicWorkPulseCursorPayload",
    "PublicWorkQueryBaseline",
    "PUBLIC_WORK_QUERY_BASELINE_SCHEMA",
    "VERIFICATION_SWEEP_CURSOR_SCHEMA",
    "VERIFICATION_POLICY_CLAIM_SCHEMA",
    "VERIFICATION_POLICY_CLAIM_ROLES",
    "VERIFICATION_POLICY_FRESHNESS_VALUES",
    "VERIFICATION_POLICY_PROOF_SCHEMA",
    "VERIFICATION_SWEEP_ROUTE_SCOPES",
    "VERIFICATION_SWEEP_TARGET_SCHEMA",
    "VerificationSweepCursorPayload",
    "VerificationSweepTargetRef",
    "VerificationPolicyClaim",
    "VerificationPolicyProof",
]
