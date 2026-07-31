from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol

from shared_context.contracts.assist_public_work import (
    ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA,
)

from ..domain._validation import AssistDomainError
from ..domain.application_cursor import PublicWorkContinuation
from ..domain.work_view_token import WorkViewToken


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
        question_type: str,
        text: str,
        terms: tuple[str, ...],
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
    limit: int
    page_size: int = 3
    continuation: PublicWorkContinuation | None = None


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
    next_continuation: PublicWorkContinuation | None = None
    continuation_reset: bool = False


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
        question_type: str,
        text: str,
        terms: tuple[str, ...],
        workspace_path: str,
    ) -> dict[str, Any]:
        return dict(
            self._callback(
                subject_user_id,
                question_type=question_type,
                text=text,
                terms=list(terms),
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
                limit=request.limit,
                page_size=request.page_size,
                continuation=(
                    request.continuation.to_dict()
                    if request.continuation is not None
                    else None
                ),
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
                "next_continuation",
                "continuation_reset",
            }
            or not isinstance(coverage.get("complete"), bool)
            or not isinstance(coverage.get("reasons"), list)
            or any(not isinstance(item, str) for item in coverage.get("reasons", []))
            or len(set(coverage.get("reasons", [])))
            != len(coverage.get("reasons", []))
            or not set(coverage.get("reasons", [])).issubset(
                {
                    "focus_expansion_limit",
                    "focus_target_unresolved",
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
        if (
            page_end > total_items
            or (
                next_continuation is not None
                and (
                    next_continuation.snapshot_digest
                    != token.visible_object_digest
                    or next_continuation.next_offset != page_end
                    or next_continuation.page_size != request.page_size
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
            next_continuation=next_continuation,
            continuation_reset=bool(coverage["continuation_reset"]),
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
    "CallableExactReadPort",
    "CallableHandbookConsumptionPort",
    "CallableProgressQueryPort",
    "CallableRecallPort",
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
