from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any, Callable, Mapping, Protocol

from shared_context.contracts.assist_public_work import (
    ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA,
    PUBLIC_WORK_ANALYSIS_KINDS,
    PUBLIC_WORK_BASELINE_MODES,
    PUBLIC_WORK_EMPTY_PREFIX_DIGEST,
    PUBLIC_WORK_QUERY_CLOSURE_SCHEMA,
    PUBLIC_WORK_RESULT_EXTENTS,
    public_work_consumed_prefix_digest,
    public_work_focus_digest,
)
from shared_context.contracts.design_subject_resolution import (
    design_subject_unavailable_response,
    validate_design_subject_resolution_response,
)
from shared_context.contracts.public_project_work import (
    PUBLIC_PROJECT_WORK_QUERY_STATUSES,
    PublicProjectWorkContractError,
    validate_public_project_work_selector,
)
from shared_context.contracts.utils import sha256_text

from ..domain._validation import AssistDomainError
from ..domain.application_cursor import PublicWorkContinuation
from ..domain.work_view_token import WorkViewToken


_PRIORITY_ENTRY_FIELDS = {
    "work_package_id",
    "title",
    "status",
    "goal_summary",
    "declared_dependency_ids",
    "current_blocking_dependency_ids",
    "verification_status",
}
_PRIORITY_SUCCESSOR_FIELDS = {
    "work_package_id",
    "title",
    "status",
    "business_lifecycle",
    "declared_dependency_ids",
    "current_blocking_dependency_ids",
    "remaining_blocking_dependency_ids_after_entry",
    "has_reported_blocker",
    "dependency_gate_cleared_after_entry",
    "becomes_actionable_after_entry",
    "actionability_after_entry",
}
_CATALOG_LIFECYCLES = frozenset(
    {"planned", "active", "paused", "cancelled", "superseded", "archived"}
)
_TERMINAL_CATALOG_LIFECYCLES = frozenset(
    {"cancelled", "superseded", "archived"}
)
_FORMAL_WORK_STATUSES = frozenset(
    PUBLIC_PROJECT_WORK_QUERY_STATUSES.difference({"current"})
)
_FORMAL_STATUS_COUNT_KEYS = _FORMAL_WORK_STATUSES.union({"missing"})
_VERIFICATION_STATUSES = frozenset(
    {
        "missing",
        "passed",
        "failed",
        "withdrawn",
        "stale_after_new_contribution",
        "stale_after_catalog_change",
        "stale_after_verifier_change",
    }
)


def _closed_id_list(value: Any) -> bool:
    return bool(
        isinstance(value, list)
        and all(isinstance(item, str) and item for item in value)
        and len(value) == len(set(value))
    )


def _priority_entry_proof_digest_valid(
    query_closure: Mapping[str, Any],
) -> bool:
    proof_digest = query_closure.get("proof_digest")
    if not isinstance(proof_digest, str):
        return False
    proof = {
        str(key): value
        for key, value in query_closure.items()
        if str(key) != "proof_digest"
    }
    try:
        canonical = json.dumps(
            proof,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        return False
    return proof_digest == sha256_text(canonical)


def _priority_entry_exact_selector_valid(
    value: Any,
    *,
    token: WorkViewToken,
    work_package_id: str,
) -> bool:
    if not isinstance(value, Mapping):
        return False
    try:
        selector = validate_public_project_work_selector(
            value,
            expected_project_id=token.project_id,
        )
    except (PublicProjectWorkContractError, TypeError, ValueError):
        return False
    return bool(
        selector["object_kind"] == "work_package"
        and selector["work_package_id"] == work_package_id
        and selector["catalog_revision"] == token.catalog_revision
        and selector["query_view_generation"]
        == token.query_view_generation
        and selector["acl_version"] == token.acl_version
        and selector["lifecycle_epoch"] == token.scope_lifecycle_epoch
    )


def _priority_entry_closure_details_valid(
    query_closure: Mapping[str, Any],
) -> bool:
    root_ids = query_closure.get("dependency_root_ids")
    if not _closed_id_list(root_ids):
        return False
    root_ids = list(root_ids)
    root_count = query_closure.get("dependency_root_count")
    total = query_closure.get("total_work_packages")
    unfinished = query_closure.get("unfinished_work_packages")
    if (
        isinstance(root_count, bool)
        or not isinstance(root_count, int)
        or isinstance(total, bool)
        or not isinstance(total, int)
        or isinstance(unfinished, bool)
        or not isinstance(unfinished, int)
        or root_count != len(root_ids)
        or root_count > unfinished
        or unfinished > total
    ):
        return False
    status_counts_value = query_closure.get("formal_status_counts")
    if not isinstance(status_counts_value, Mapping):
        return False
    status_counts = dict(status_counts_value)
    if (
        any(
            not isinstance(key, str)
            or not key
            or key not in _FORMAL_STATUS_COUNT_KEYS
            or isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
            for key, value in status_counts.items()
        )
        or sum(status_counts.values()) != total
    ):
        return False

    unique_value = query_closure.get("unique_entry")
    if not isinstance(unique_value, Mapping):
        return False
    unique_entry = dict(unique_value)
    listed_status_counts: dict[str, int] = {}
    coverage_complete = query_closure.get("coverage_complete") is True
    if unique_entry:
        if set(unique_entry) != _PRIORITY_ENTRY_FIELDS:
            return False
        unique_id = unique_entry.get("work_package_id")
        unique_status = unique_entry.get("status")
        verification_status = unique_entry.get("verification_status")
        if (
            not coverage_complete
            or root_count != 1
            or not isinstance(unique_id, str)
            or unique_id not in root_ids
            or any(
                not isinstance(unique_entry.get(field), str)
                for field in ("title", "goal_summary")
            )
            or unique_status not in _FORMAL_WORK_STATUSES
            or unique_status == "done"
            or verification_status not in _VERIFICATION_STATUSES
            or (
                verification_status == "passed"
                and unique_status != "done"
            )
            or (
                verification_status == "failed"
                and unique_status != "verification_failed"
            )
            or (
                unique_status == "verification_failed"
                and verification_status != "failed"
            )
            or not _closed_id_list(
                unique_entry.get("declared_dependency_ids")
            )
            or not _closed_id_list(
                unique_entry.get("current_blocking_dependency_ids")
            )
            or bool(unique_entry.get("current_blocking_dependency_ids"))
        ):
            return False
        listed_status_counts[str(unique_status)] = 1
    elif coverage_complete and root_count == 1:
        return False

    successors_value = query_closure.get("direct_successors")
    if not isinstance(successors_value, list) or any(
        not isinstance(item, Mapping) for item in successors_value
    ):
        return False
    successors = [dict(item) for item in successors_value]
    if not unique_entry and successors:
        return False
    successor_ids: list[str] = []
    unique_id = str(unique_entry.get("work_package_id", ""))
    for successor in successors:
        if set(successor) != _PRIORITY_SUCCESSOR_FIELDS:
            return False
        successor_id = successor.get("work_package_id")
        declared = successor.get("declared_dependency_ids")
        current = successor.get("current_blocking_dependency_ids")
        remaining = successor.get(
            "remaining_blocking_dependency_ids_after_entry"
        )
        cleared = successor.get("dependency_gate_cleared_after_entry")
        has_reported_blocker = successor.get("has_reported_blocker")
        lifecycle = successor.get("business_lifecycle")
        successor_status = str(successor.get("status", ""))
        expected_actionability = (
            "terminal_lifecycle"
            if lifecycle in _TERMINAL_CATALOG_LIFECYCLES
            else "already_done"
            if successor_status == "done"
            else "paused"
            if lifecycle == "paused"
            else "remaining_dependencies"
            if remaining
            else "reported_blocker"
            if has_reported_blocker is True
            else "actionable"
        )
        if (
            not isinstance(successor_id, str)
            or not successor_id
            or successor_id == unique_id
            or not isinstance(successor.get("title"), str)
            or successor.get("status") not in _FORMAL_WORK_STATUSES
            or lifecycle not in _CATALOG_LIFECYCLES
            or not _closed_id_list(declared)
            or not _closed_id_list(current)
            or not _closed_id_list(remaining)
            or not set(current).issubset(set(declared))
            or not set(remaining).issubset(set(current))
            or (bool(current) and successor.get("status") != "blocked")
            or unique_id not in declared
            or unique_id not in current
            or remaining != [item for item in current if item != unique_id]
            or not isinstance(has_reported_blocker, bool)
            or (has_reported_blocker and successor_status != "blocked")
            or not isinstance(cleared, bool)
            or cleared != (not remaining)
            or successor.get("actionability_after_entry")
            != expected_actionability
            or not isinstance(
                successor.get("becomes_actionable_after_entry"), bool
            )
            or bool(successor.get("becomes_actionable_after_entry"))
            != (expected_actionability == "actionable")
        ):
            return False
        listed_status_counts[successor_status] = (
            listed_status_counts.get(successor_status, 0) + 1
        )
        successor_ids.append(successor_id)
    return bool(
        len(successor_ids) == len(set(successor_ids))
        and all(
            count <= int(status_counts.get(status, 0))
            for status, count in listed_status_counts.items()
        )
    )


@dataclass(frozen=True)
class RecallRequest:
    query: str
    workspace_path: str
    scope: str
    limit: int


@dataclass(frozen=True)
class RecallResponse:
    status: str
    candidates: tuple[dict[str, Any], ...]
    freshness: str
    reason: str = ""


class RecallPort(Protocol):
    def recall(self, request: RecallRequest) -> RecallResponse: ...


@dataclass(frozen=True)
class DesignSubjectResolutionRequest:
    subjects: tuple[str, ...]
    workspace_path: str
    reference_selectors: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class DesignSubjectResolutionResponse:
    status: str
    snapshot: dict[str, str]
    frontiers: tuple[dict[str, Any], ...]
    reason: str = ""
    retryable: bool = False


class DesignSubjectResolutionPort(Protocol):
    def resolve(
        self,
        request: DesignSubjectResolutionRequest,
    ) -> DesignSubjectResolutionResponse: ...


class ExactReadPort(Protocol):
    def read(
        self,
        *,
        resource_id: str,
        exact_selector: Mapping[str, Any],
        workspace_path: str,
        operation: str,
        query: str = "",
    ) -> dict[str, Any]: ...


class HandbookConsumptionPort(Protocol):
    def consume(
        self,
        *,
        subject_user_id: str,
        question_types: tuple[str, ...],
        text: str,
        retrieval_query: str,
        focus_mode: str,
        focus_identity: str,
        workspace_path: str,
    ) -> dict[str, Any]: ...

    def read_exact(
        self,
        *,
        selector: Mapping[str, Any],
        workspace_path: str,
        operation: str = "summary",
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ProgressDeltaRequest:
    workspace_path: str
    query: str
    focus_workstream_ids: tuple[str, ...]
    focus_feature_ids: tuple[str, ...]
    focus_work_package_ids: tuple[str, ...]
    known_work_view_token: WorkViewToken | None
    max_total_items: int
    result_extent: str
    baseline_mode: str
    page_size: int = 3
    continuation: PublicWorkContinuation | None = None
    analysis_kind: str = "none"


@dataclass(frozen=True)
class ProgressDeltaResponse:
    status: str
    work_view_token: WorkViewToken | None
    context: dict[str, Any]
    relevant_items: tuple[dict[str, Any], ...]
    reason: str = ""
    focus_closure: dict[str, tuple[str, ...]] = field(default_factory=dict)
    coverage_complete: bool = True
    coverage_reasons: tuple[str, ...] = ()
    page_offset: int = 0
    total_items: int = 0
    consumed_prefix_digest: str = ""
    next_continuation: PublicWorkContinuation | None = None
    continuation_reset: bool = False
    query_closure: dict[str, Any] = field(default_factory=dict)


class ProgressQueryPort(Protocol):
    def query_delta(self, request: ProgressDeltaRequest) -> ProgressDeltaResponse: ...

    def read_exact(
        self,
        *,
        workspace_path: str,
        selector: Mapping[str, Any],
        operation: str = "summary",
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class UsagePorts:
    recall: RecallPort
    design_subjects: DesignSubjectResolutionPort
    exact_read: ExactReadPort
    handbook: HandbookConsumptionPort
    progress: ProgressQueryPort


class CallableRecallPort:
    def __init__(self, callback: Callable[..., Mapping[str, Any]]) -> None:
        self._callback = callback

    def recall(self, request: RecallRequest) -> RecallResponse:
        result = dict(
            self._callback(
                query=request.query,
                scope=request.scope,
                workspace_path=request.workspace_path,
                limit=request.limit,
            )
        )
        status = str(result.get("status", "error"))
        values = result.get("resources", [])
        candidates = tuple(
            dict(item) for item in values if isinstance(item, Mapping)
        )
        freshness = "current" if status == "ok" else "pending"
        return RecallResponse(
            status=status,
            candidates=candidates,
            freshness=freshness,
            reason=str(result.get("reason", "")),
        )


class CallableDesignSubjectResolutionPort:
    def __init__(self, callback: Callable[..., Mapping[str, Any]]) -> None:
        self._callback = callback

    def resolve(
        self,
        request: DesignSubjectResolutionRequest,
    ) -> DesignSubjectResolutionResponse:
        try:
            raw = dict(
                self._callback(
                    subjects=request.subjects,
                    workspace_path=request.workspace_path,
                    **(
                        {"reference_selectors": request.reference_selectors}
                        if request.reference_selectors else {}
                    ),
                )
            )
            value = validate_design_subject_resolution_response(
                raw,
                expected_subjects=request.subjects,
            )
        except Exception as exc:
            value = design_subject_unavailable_response(
                request.subjects,
                reason=(
                    "design_subject_resolution_unavailable:"
                    f"{type(exc).__name__}"
                ),
                retryable=True,
            )
        return DesignSubjectResolutionResponse(
            status=str(value["status"]),
            snapshot=dict(value["snapshot"]),
            frontiers=tuple(dict(item) for item in value["frontiers"]),
            reason=str(value["reason"]),
            retryable=bool(value["retryable"]),
        )


class CallableExactReadPort:
    def __init__(self, callback: Callable[..., Mapping[str, Any]]) -> None:
        self._callback = callback

    def read(
        self,
        *,
        resource_id: str,
        exact_selector: Mapping[str, Any],
        workspace_path: str,
        operation: str,
        query: str = "",
    ) -> dict[str, Any]:
        return dict(
            self._callback(
                resource_id=resource_id,
                operation=operation,
                query=query,
                workspace_path=workspace_path,
                exact_selector=dict(exact_selector),
            )
        )


class CallableHandbookConsumptionPort:
    def __init__(
        self,
        callback: Callable[..., Mapping[str, Any]],
        exact_read_callback: Callable[..., Mapping[str, Any]],
    ) -> None:
        self._callback = callback
        self._exact_read_callback = exact_read_callback

    def consume(
        self,
        *,
        subject_user_id: str,
        question_types: tuple[str, ...],
        text: str,
        retrieval_query: str,
        focus_mode: str,
        focus_identity: str,
        workspace_path: str,
    ) -> dict[str, Any]:
        return dict(
            self._callback(
                subject_user_id,
                question_types=list(question_types),
                text=text,
                retrieval_query=retrieval_query,
                focus_mode=focus_mode,
                focus_identity=focus_identity,
                workspace_path=workspace_path,
            )
        )

    def read_exact(
        self,
        *,
        selector: Mapping[str, Any],
        workspace_path: str,
        operation: str = "summary",
    ) -> dict[str, Any]:
        del workspace_path
        return dict(
            self._exact_read_callback(
                dict(selector),
                operation=operation,
            )
        )


class CallableProgressQueryPort:
    def __init__(
        self,
        delta_callback: Callable[..., Mapping[str, Any]],
        read_callback: Callable[..., Mapping[str, Any]],
    ) -> None:
        self._delta_callback = delta_callback
        self._read_callback = read_callback

    def query_delta(self, request: ProgressDeltaRequest) -> ProgressDeltaResponse:
        invalid_input_reason = ""
        if request.baseline_mode not in PUBLIC_WORK_BASELINE_MODES:
            invalid_input_reason = (
                "assist_public_work_baseline_mode_invalid"
            )
        elif request.baseline_mode == "establish" and (
            request.known_work_view_token is not None
            or request.continuation is not None
        ):
            invalid_input_reason = (
                "assist_public_work_establish_state_invalid"
            )
        elif request.baseline_mode == "recheck" and (
            request.known_work_view_token is None
        ):
            invalid_input_reason = (
                "assist_public_work_recheck_token_required"
            )
        elif request.analysis_kind not in PUBLIC_WORK_ANALYSIS_KINDS:
            invalid_input_reason = (
                "assist_public_work_analysis_kind_invalid"
            )
        elif (
            request.result_extent not in PUBLIC_WORK_RESULT_EXTENTS
            or isinstance(request.max_total_items, bool)
            or not isinstance(request.max_total_items, int)
            or not 1 <= request.max_total_items <= 256
            or (
                request.result_extent == "bounded"
                and request.max_total_items > 16
            )
            or (
                request.analysis_kind == "priority_entry"
                and request.result_extent != "bounded"
            )
            or (
                request.result_extent == "exhaustive"
                and any(
                    (
                        request.focus_workstream_ids,
                        request.focus_feature_ids,
                        request.focus_work_package_ids,
                    )
                )
            )
            or (
                request.continuation is not None
                and (
                    request.continuation.page_size != request.page_size
                    or request.continuation.max_total_items
                    != request.max_total_items
                    or request.continuation.result_extent
                    != request.result_extent
                )
            )
        ):
            invalid_input_reason = (
                "assist_public_work_result_extent_invalid"
            )
        if invalid_input_reason:
            return ProgressDeltaResponse(
                status="invalid_request",
                work_view_token=None,
                context={},
                relevant_items=(),
                reason=invalid_input_reason,
            )
        result = dict(
            self._delta_callback(
                workspace_path=request.workspace_path,
                query=request.query,
                focus_workstream_ids=request.focus_workstream_ids,
                focus_feature_ids=request.focus_feature_ids,
                focus_work_package_ids=request.focus_work_package_ids,
                known_work_view_token=(
                    request.known_work_view_token.to_dict()
                    if request.known_work_view_token is not None
                    else None
                ),
                max_total_items=request.max_total_items,
                result_extent=request.result_extent,
                page_size=request.page_size,
                continuation=(
                    request.continuation.to_dict()
                    if request.continuation is not None
                    else None
                ),
                analysis_kind=request.analysis_kind,
                baseline_mode=request.baseline_mode,
            )
        )
        status = str(result.get("status", "error"))
        if status not in {"changed", "not_modified"}:
            return ProgressDeltaResponse(
                status=status,
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason=str(result.get("reason", "")),
            )
        if result.get("schema_version") != (
            ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA
        ):
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_delta_schema_invalid",
            )
        expected_fields = {
            "schema_version",
            "status",
            "freshness",
            "reason",
            "work_view_token",
            "context",
            "relevant_work_items",
            "focus_closure",
            "coverage",
            "pending",
            "query_closure",
        }
        if set(result) != expected_fields:
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_delta_fields_invalid",
            )
        token_value = result.get("work_view_token")
        try:
            if not isinstance(token_value, Mapping):
                raise AssistDomainError("work_view_token_mapping_required")
            token = WorkViewToken.from_dict(token_value)
        except (AssistDomainError, TypeError, ValueError):
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_token_invalid",
            )
        if (
            request.baseline_mode == "recheck"
            and request.known_work_view_token is not None
            and token.focus_digest
            != request.known_work_view_token.focus_digest
        ):
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_recheck_scope_changed",
            )
        admissible_scope_digests = {
            public_work_focus_digest(
                query=request.query,
                max_total_items=request.max_total_items,
                result_extent=request.result_extent,
                focus={
                    "workstream_ids": request.focus_workstream_ids,
                    "feature_ids": request.focus_feature_ids,
                    "work_package_ids": request.focus_work_package_ids,
                },
                coverage_complete=coverage_complete,
                analysis_kind=request.analysis_kind,
            )
            for coverage_complete in (True, False)
        }
        if token.focus_digest not in admissible_scope_digests:
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_response_scope_mismatch",
            )
        if request.baseline_mode == "establish" and status == "not_modified":
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_establish_not_modified_forbidden",
            )
        context_value = result.get("context")
        if not isinstance(context_value, Mapping):
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_delta_context_invalid",
            )
        context = dict(context_value)
        query_closure_value = result.get("query_closure")
        if not isinstance(query_closure_value, Mapping):
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_query_closure_object_required",
            )
        query_closure = dict(query_closure_value)
        if request.analysis_kind == "none":
            if query_closure:
                return ProgressDeltaResponse(
                    status="invalid_response",
                    work_view_token=None,
                    context=result,
                    relevant_items=(),
                    reason="assist_public_work_query_closure_unexpected",
                )
        elif status == "changed":
            expected_closure_fields = {
                "schema",
                "analysis_kind",
                "coverage_complete",
                "answer_ready",
                "catalog_revision",
                "query_view_generation",
                "total_work_packages",
                "unfinished_work_packages",
                "formal_status_counts",
                "dependency_root_count",
                "dependency_root_ids",
                "unique_entry",
                "direct_successors",
                "proof_digest",
                "must_not_claim",
                "reasons",
            }
            if (
                set(query_closure) != expected_closure_fields
                or query_closure.get("schema")
                != PUBLIC_WORK_QUERY_CLOSURE_SCHEMA
                or query_closure.get("analysis_kind")
                != request.analysis_kind
                or not isinstance(
                    query_closure.get("coverage_complete"), bool
                )
                or not isinstance(query_closure.get("answer_ready"), bool)
                or any(
                    isinstance(query_closure.get(field), bool)
                    or not isinstance(query_closure.get(field), int)
                    or int(query_closure.get(field, -1)) < 0
                    for field in (
                        "catalog_revision",
                        "query_view_generation",
                        "total_work_packages",
                        "unfinished_work_packages",
                        "dependency_root_count",
                    )
                )
                or not isinstance(
                    query_closure.get("formal_status_counts"), Mapping
                )
                or any(
                    not isinstance(key, str)
                    or isinstance(value, bool)
                    or not isinstance(value, int)
                    or value < 0
                    for key, value in dict(
                        query_closure.get("formal_status_counts", {})
                    ).items()
                )
                or not isinstance(
                    query_closure.get("dependency_root_ids"), list
                )
                or any(
                    not isinstance(item, str) or not item
                    for item in query_closure.get("dependency_root_ids", [])
                )
                or not isinstance(query_closure.get("unique_entry"), Mapping)
                or not isinstance(
                    query_closure.get("direct_successors"), list
                )
                or any(
                    not isinstance(item, Mapping)
                    for item in query_closure.get("direct_successors", [])
                )
                or not isinstance(query_closure.get("proof_digest"), str)
                or len(str(query_closure.get("proof_digest", ""))) != 71
                or not str(query_closure.get("proof_digest", "")).startswith(
                    "sha256:"
                )
                or int(query_closure.get("catalog_revision", -1))
                != token.catalog_revision
                or int(query_closure.get("query_view_generation", -1))
                != token.query_view_generation
                or not _priority_entry_proof_digest_valid(query_closure)
                or not isinstance(query_closure.get("must_not_claim"), list)
                or any(
                    not isinstance(item, str) or not item
                    for item in query_closure.get("must_not_claim", [])
                )
                or not isinstance(query_closure.get("reasons"), list)
                or any(
                    not isinstance(item, str) or not item
                    for item in query_closure.get("reasons", [])
                )
                or bool(query_closure.get("answer_ready"))
                != (
                    bool(query_closure.get("coverage_complete"))
                    and int(query_closure.get("dependency_root_count", 0))
                    == 1
                    and bool(dict(query_closure.get("unique_entry", {})))
                )
                or int(query_closure.get("dependency_root_count", 0))
                != len(query_closure.get("dependency_root_ids", []))
                or not _priority_entry_closure_details_valid(query_closure)
            ):
                return ProgressDeltaResponse(
                    status="invalid_response",
                    work_view_token=None,
                    context=result,
                    relevant_items=(),
                    reason="assist_public_work_query_closure_invalid",
                )
        elif query_closure:
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_query_closure_not_modified_forbidden",
            )
        raw_items = result.get("relevant_work_items")
        if not isinstance(raw_items, list) or any(
            not isinstance(item, Mapping) for item in raw_items
        ):
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_delta_items_invalid",
            )
        relevant = tuple(dict(item) for item in raw_items)
        if len(relevant) > request.page_size:
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_delta_item_limit_exceeded",
            )
        if request.analysis_kind == "priority_entry" and status == "changed":
            root_ids = {
                str(item)
                for item in query_closure.get("dependency_root_ids", [])
                if str(item)
            }
            malformed_priority_items = any(
                str(item.get("object_kind", "")) != "work_package"
                or not str(item.get("work_package_id", ""))
                for item in relevant
            )
            returned_work_package_id_list = [
                str(item.get("work_package_id", ""))
                for item in relevant
            ]
            returned_work_package_ids = set(returned_work_package_id_list)
            unique_entry = dict(query_closure.get("unique_entry", {}))
            unique_entry_id = str(
                unique_entry.get("work_package_id", "")
            )
            unique_item_valid = True
            if bool(query_closure.get("answer_ready")):
                unique_item_valid = len(relevant) == 1
                if unique_item_valid:
                    unique_item = relevant[0]
                    unique_item_valid = bool(
                        str(unique_item.get("work_package_id", ""))
                        == unique_entry_id
                        and _priority_entry_exact_selector_valid(
                            unique_item.get("exact_selector"),
                            token=token,
                            work_package_id=unique_entry_id,
                        )
                    )
            if (
                malformed_priority_items
                or len(returned_work_package_id_list)
                != len(returned_work_package_ids)
                or not returned_work_package_ids.issubset(root_ids)
                or (
                    bool(query_closure.get("answer_ready"))
                    and unique_entry_id not in returned_work_package_ids
                )
                or not unique_item_valid
            ):
                return ProgressDeltaResponse(
                    status="invalid_response",
                    work_view_token=None,
                    context=result,
                    relevant_items=(),
                    reason=(
                        "assist_public_work_priority_entry_items_inconsistent"
                    ),
                )
        if status == "not_modified" and relevant:
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_not_modified_items_forbidden",
            )
        freshness = result.get("freshness")
        pending = result.get("pending")
        focus_closure = result.get("focus_closure")
        coverage = result.get("coverage")
        if (
            freshness not in {"current", "pending"}
            or not isinstance(pending, Mapping)
            or set(pending)
            != {"projection", "source_generation", "query_view_generation"}
            or not isinstance(pending.get("projection"), bool)
            or isinstance(pending.get("source_generation"), bool)
            or not isinstance(pending.get("source_generation"), int)
            or isinstance(pending.get("query_view_generation"), bool)
            or not isinstance(pending.get("query_view_generation"), int)
            or bool(pending.get("projection")) != (freshness == "pending")
            or int(pending.get("source_generation", -1)) != token.source_generation
            or int(pending.get("query_view_generation", -1))
            != token.query_view_generation
            or not isinstance(focus_closure, Mapping)
            or set(focus_closure)
            != {
                "workstream_ids",
                "work_package_ids",
                "feature_ids",
                "dependency_work_package_ids",
            }
            or any(
                not isinstance(focus_closure.get(field), list)
                or any(
                    not isinstance(item, str)
                    for item in focus_closure.get(field, [])
                )
                for field in (
                    "workstream_ids",
                    "work_package_ids",
                    "feature_ids",
                    "dependency_work_package_ids",
                )
            )
            or not isinstance(coverage, Mapping)
            or set(coverage)
            != {
                "complete",
                "reasons",
                "page_offset",
                "total_items",
                "consumed_prefix_digest",
                "next_continuation",
                "continuation_reset",
            }
            or not isinstance(coverage.get("complete"), bool)
            or (
                request.analysis_kind == "priority_entry"
                and status == "changed"
                and bool(query_closure.get("coverage_complete"))
                != bool(coverage.get("complete"))
            )
            or not isinstance(coverage.get("reasons"), list)
            or any(not isinstance(item, str) for item in coverage.get("reasons", []))
            or len(set(coverage.get("reasons", [])))
            != len(coverage.get("reasons", []))
            or not set(coverage.get("reasons", [])).issubset(
                {
                    "focus_expansion_limit",
                    "focus_target_unresolved",
                    "priority_entry_state_missing",
                    "bounded_result_limit_exceeded",
                    "exhaustive_result_limit_exceeded",
                }
            )
            or bool(coverage.get("complete"))
            == bool(coverage.get("reasons"))
            or (
                status == "not_modified"
                and not bool(coverage.get("complete"))
            )
            or isinstance(coverage.get("page_offset"), bool)
            or not isinstance(coverage.get("page_offset"), int)
            or int(coverage.get("page_offset", -1)) < 0
            or isinstance(coverage.get("total_items"), bool)
            or not isinstance(coverage.get("total_items"), int)
            or int(coverage.get("total_items", -1)) < 0
            or int(coverage.get("page_offset", 0))
            > int(coverage.get("total_items", 0))
            or not isinstance(coverage.get("continuation_reset"), bool)
            or not isinstance(coverage.get("consumed_prefix_digest"), str)
            or (
                not bool(coverage.get("complete"))
                and (
                    relevant
                    or coverage.get("next_continuation") is not None
                    or int(coverage.get("page_offset", 0)) != 0
                )
            )
        ):
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_delta_fence_invalid",
            )
        continuation_value = coverage.get("next_continuation")
        try:
            next_continuation = (
                None
                if continuation_value is None
                else PublicWorkContinuation.from_dict(continuation_value)
            )
        except (AssistDomainError, TypeError, ValueError):
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_delta_continuation_invalid",
            )
        page_offset = int(coverage["page_offset"])
        total_items = int(coverage["total_items"])
        page_end = page_offset + len(relevant)
        consumed_prefix_digest = str(coverage["consumed_prefix_digest"])
        prior_prefix_digest = (
            request.continuation.consumed_prefix_digest
            if request.continuation is not None
            and not bool(coverage["continuation_reset"])
            else PUBLIC_WORK_EMPTY_PREFIX_DIGEST
        )
        expected_prefix_digest = (
            public_work_consumed_prefix_digest(
                prior_prefix_digest,
                page_offset,
                relevant,
            )
            if relevant
            else prior_prefix_digest
        )
        if (
            page_end > total_items
            or (
                status == "changed"
                and bool(coverage["complete"])
                and consumed_prefix_digest != expected_prefix_digest
            )
            or (
                request.continuation is not None
                and not bool(coverage["continuation_reset"])
                and page_offset != request.continuation.next_offset
            )
            or (
                next_continuation is not None
                and (
                    next_continuation.snapshot_digest
                    != token.visible_object_digest
                    or next_continuation.next_offset != page_end
                    or next_continuation.page_size != request.page_size
                    or next_continuation.total_items != total_items
                    or next_continuation.max_total_items
                    != request.max_total_items
                    or next_continuation.result_extent
                    != request.result_extent
                    or next_continuation.consumed_prefix_digest
                    != consumed_prefix_digest
                    or page_end >= total_items
                )
            )
            or (
                bool(coverage["complete"])
                and status == "changed"
                and ((page_end < total_items) != (next_continuation is not None))
            )
            or (
                status == "not_modified"
                and (
                    page_offset != 0
                    or relevant
                    or next_continuation is not None
                    or consumed_prefix_digest
                    )
            )
        ):
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_delta_page_fence_invalid",
            )
        normalized_closure = {
            field: tuple(str(item) for item in focus_closure[field])
            for field in (
                "workstream_ids",
                "work_package_ids",
                "feature_ids",
                "dependency_work_package_ids",
            )
        }
        if bool(coverage["complete"]) and (
            not set(request.focus_workstream_ids).issubset(
                normalized_closure["workstream_ids"]
            )
            or not set(request.focus_feature_ids).issubset(
                normalized_closure["feature_ids"]
            )
            or not set(request.focus_work_package_ids).issubset(
                (
                    *normalized_closure["work_package_ids"],
                    *normalized_closure["dependency_work_package_ids"],
                )
            )
        ):
            return ProgressDeltaResponse(
                status="invalid_response",
                work_view_token=None,
                context=result,
                relevant_items=(),
                reason="assist_public_work_delta_coverage_inconsistent",
            )
        return ProgressDeltaResponse(
            status=status,
            work_view_token=token,
            context=context,
            relevant_items=relevant,
            reason=str(result.get("reason", "")),
            focus_closure=normalized_closure,
            coverage_complete=bool(coverage["complete"]),
            coverage_reasons=tuple(str(item) for item in coverage["reasons"]),
            page_offset=page_offset,
            total_items=total_items,
            consumed_prefix_digest=consumed_prefix_digest,
            next_continuation=next_continuation,
            continuation_reset=bool(coverage["continuation_reset"]),
            query_closure=query_closure,
        )

    def read_exact(
        self,
        *,
        workspace_path: str,
        selector: Mapping[str, Any],
        operation: str = "summary",
    ) -> dict[str, Any]:
        return dict(
            self._read_callback(
                selector=dict(selector),
                workspace_path=workspace_path,
                operation=operation,
                query=None,
            )
        )


__all__ = [
    "CallableDesignSubjectResolutionPort",
    "CallableExactReadPort",
    "CallableHandbookConsumptionPort",
    "CallableProgressQueryPort",
    "CallableRecallPort",
    "DesignSubjectResolutionPort",
    "DesignSubjectResolutionRequest",
    "DesignSubjectResolutionResponse",
    "ExactReadPort",
    "HandbookConsumptionPort",
    "ProgressDeltaRequest",
    "ProgressDeltaResponse",
    "ProgressQueryPort",
    "RecallPort",
    "RecallRequest",
    "RecallResponse",
    "UsagePorts",
]
