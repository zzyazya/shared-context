from __future__ import annotations

import time
from typing import Any, Callable

from ..contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from ..contracts.utils import to_plain
from .event_authority import ProducerExecutionAuthority
from .event_definitions import EVENT_DEFINITIONS
from .lease_heartbeat import LeaseLostError
from .llm_budget import (
    LocalLLMBudgetLedger,
    active_llm_deadline_monotonic,
    event_llm_time_budget_seconds,
    llm_budget_scope,
    llm_route_scope,
)
from .route_registry import RouteRegistry


class ContextEventDispatcher:
    """Generic dispatcher. Concrete routes are composed through RouteRegistry."""

    def __init__(
        self,
        route_registry: RouteRegistry,
        *,
        producer_authority_verifier: Callable[
            [ContextEvent, WorkspaceRecord, ProducerExecutionAuthority], None
        ]
        | None = None,
        llm_budget: LocalLLMBudgetLedger | None = None,
    ):
        self.route_registry = route_registry
        self.producer_authority_verifier = producer_authority_verifier
        self.llm_budget = llm_budget

    def dispatch(
        self,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        execution_guard: Callable[..., None] | None = None,
        producer_execution_authority: ProducerExecutionAuthority | None = None,
        target_route_scopes: frozenset[str] | None = None,
        _llm_budget_bound: bool = False,
    ) -> dict[str, Any]:
        if self.llm_budget is not None and not _llm_budget_bound:
            with llm_budget_scope(
                self.llm_budget,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                event_action=event.action,
                deadline_monotonic=(
                    time.monotonic()
                    + event_llm_time_budget_seconds(event.action)
                ),
            ):
                return self.dispatch(
                    event,
                    identity,
                    workspace,
                    policies,
                    execution_guard=execution_guard,
                    producer_execution_authority=producer_execution_authority,
                    target_route_scopes=target_route_scopes,
                    _llm_budget_bound=True,
                )
        outer_guard = execution_guard or (lambda: None)
        definition = EVENT_DEFINITIONS.require(event.action)
        authority_error = self._producer_authority_error(
            event,
            workspace,
            definition.execution_authority_owner,
            definition.execution_authority_kind,
            producer_execution_authority,
        )
        if authority_error:
            return {
                "status": "rejected",
                "reason": authority_error,
                "event": to_plain(event),
                "routes_considered": [],
                "routes_executed": 0,
                "routes_skipped": 0,
                "route_results": [],
                "skipped_routes": [],
                "producer_execution_authority_required": bool(
                    definition.producer_execution_authority_required
                ),
                "event_dispatcher_does_not_encode_route_behavior": True,
            }

        def guard(*, origin_window_id_hash: str = "") -> None:
            if origin_window_id_hash:
                event_window_id_hash = str(
                    event.payload.get("window_id_hash", "")
                ).strip()
                if (
                    event.action
                    != "agent_window_long_silence_observed"
                    or origin_window_id_hash != event_window_id_hash
                ):
                    raise LeaseLostError(
                        "event_execution_origin_window_mismatch"
                    )
            outer_guard()
            if producer_execution_authority is not None:
                verifier = self.producer_authority_verifier
                if verifier is None:
                    raise LeaseLostError("producer_execution_authority_unverifiable")
                verifier(event, workspace, producer_execution_authority)

        guard()
        if not policies.route_enabled:
            return {
                "status": "skipped",
                "reason": "route_disabled",
                "event": to_plain(event),
                "routes_considered": [],
                "routes_executed": 0,
                "routes_skipped": 0,
                "route_results": [],
                "skipped_routes": [],
                "event_dispatcher_does_not_encode_route_behavior": True,
            }
        all_routes = self.route_registry.all_routes()
        requested_scopes = (
            frozenset(str(item).strip() for item in target_route_scopes)
            if target_route_scopes is not None
            else None
        )
        if requested_scopes is not None:
            known_scopes = {route.route_scope for route in all_routes}
            unknown_scopes = sorted(requested_scopes - known_scopes)
            if not requested_scopes or unknown_scopes:
                return {
                    "status": "rejected",
                    "reason": (
                        "target_route_scopes_required"
                        if not requested_scopes
                        else "unknown_target_route_scopes:"
                        + ",".join(unknown_scopes)
                    ),
                    "event": to_plain(event),
                    "routes_considered": [],
                    "routes_executed": 0,
                    "routes_skipped": 0,
                    "route_results": [],
                    "skipped_routes": [],
                    "route_selection_is_out_of_band": True,
                    "event_dispatcher_does_not_encode_route_behavior": True,
                }
        route_results: list[dict[str, Any]] = []
        skipped_routes: list[dict[str, str]] = []
        routes = tuple(
            route
            for route in all_routes
            if requested_scopes is None or route.route_scope in requested_scopes
        )
        scheduled_routes = []
        for route in routes:
            guard()
            if not self.route_registry.is_subscribed(route, event.action):
                skipped_routes.append({"route_scope": route.route_scope, "reason": "event_not_subscribed"})
                continue
            if not route.accepts(event):
                skipped_routes.append({"route_scope": route.route_scope, "reason": "event_not_accepted"})
                continue
            scheduled_routes.append(route)

        for route_index, route in enumerate(scheduled_routes):
            guard()
            try:
                route_deadline = fair_event_route_deadline(
                    route,
                    remaining_route_count=(
                        len(scheduled_routes) - route_index
                    ),
                )
                if self.llm_budget is not None and route_deadline is not None:
                    with llm_budget_scope(
                        self.llm_budget,
                        owner_user_id=identity.user_id,
                        workspace_id=workspace.workspace_id,
                        route_scope=route.route_scope,
                        event_action=event.action,
                        deadline_monotonic=route_deadline,
                    ), llm_route_scope(route.route_scope):
                        route_results.append(
                            route.run_event(
                                event,
                                identity,
                                workspace,
                                policies,
                                execution_guard=guard,
                            )
                        )
                else:
                    with llm_route_scope(route.route_scope):
                        route_results.append(
                            route.run_event(
                                event,
                                identity,
                                workspace,
                                policies,
                                execution_guard=guard,
                            )
                        )
            except LeaseLostError as exc:
                # Re-check the dispatcher-owned fence.  If it is lost, abort
                # the whole event; otherwise this was a Route-private lease
                # loss and must not starve later independent Routes.
                guard()
                route_results.append(
                    {
                        "status": "error",
                        "route_scope": route.route_scope,
                        "source_event": event.action,
                        "reason": f"{type(exc).__name__}:{exc}",
                        "retry_required": True,
                        "route_private_lease_lost": True,
                    }
                )
            except Exception as exc:
                route_results.append(
                    {
                        "status": "error",
                        "route_scope": route.route_scope,
                        "source_event": event.action,
                        "reason": f"{type(exc).__name__}:{exc}",
                        "retry_required": route_exception_is_retryable(exc),
                    }
                )
            guard()
        executed = [
            item
            for item in route_results
            if item.get("status") in {"ok", "partial"}
        ]
        failed = [item for item in route_results if item.get("status") == "error"]
        deferred = [
            item for item in route_results if route_result_has_deferred_work(item)
        ]
        return {
            "status": "partial" if failed or deferred else "ok",
            "event": to_plain(event),
            "routes_considered": [route.route_scope for route in routes],
            "routes_executed": len(executed),
            "routes_failed": len(failed),
            "routes_deferred": len(deferred),
            "routes_skipped": len(skipped_routes) + len([item for item in route_results if item.get("status") == "skipped"]),
            "route_results": route_results,
            "skipped_routes": skipped_routes,
            "route_selection_is_out_of_band": requested_scopes is not None,
            "event_dispatcher_does_not_encode_route_behavior": True,
        }
    def _producer_authority_error(
        self,
        event: ContextEvent,
        workspace: WorkspaceRecord,
        expected_owner: str,
        expected_kind: str,
        authority: ProducerExecutionAuthority | None,
    ) -> str:
        if not expected_owner:
            return (
                "producer_execution_authority_not_accepted"
                if authority is not None
                else ""
            )
        if authority is None:
            return "producer_execution_authority_required"
        if self.producer_authority_verifier is None:
            return "producer_execution_authority_unverifiable"
        if authority.event_name != event.action:
            return "producer_execution_authority_event_mismatch"
        if authority.authority_owner != expected_owner:
            return "producer_execution_authority_owner_mismatch"
        if authority.authority_kind != expected_kind:
            return "producer_execution_authority_kind_mismatch"
        if authority.workspace_id != workspace.workspace_id:
            return "producer_execution_authority_workspace_mismatch"
        if event.source != expected_owner:
            return "producer_execution_authority_source_mismatch"
        try:
            self.producer_authority_verifier(event, workspace, authority)
        except Exception as exc:
            return f"producer_execution_authority_invalid:{type(exc).__name__}:{exc}"
        return ""


def fair_event_route_deadline(
    route: Any,
    *,
    remaining_route_count: int,
) -> float | None:
    """Give every subscribed Route a bounded share of one event window.

    Unused time is recalculated for the remaining Routes, while a durable
    Route's own declared slice remains an upper bound.  This keeps an earlier
    Route from consuming the whole event deadline before later Routes can even
    persist their continuation state.
    """

    outer_deadline = active_llm_deadline_monotonic()
    if outer_deadline is None:
        return None
    now = time.monotonic()
    remaining_seconds = max(0.1, outer_deadline - now)
    fair_seconds = remaining_seconds / max(1, int(remaining_route_count))
    declared_slice = getattr(route, "durable_time_slice_seconds", 0.0)
    try:
        declared_seconds = float(declared_slice)
    except (TypeError, ValueError):
        declared_seconds = 0.0
    if declared_seconds > 0:
        fair_seconds = min(fair_seconds, declared_seconds)
    return min(outer_deadline, now + max(0.1, fair_seconds))


def route_result_has_deferred_work(result: dict[str, Any]) -> bool:
    if result.get("status") == "partial" or bool(result.get("retry_required")):
        return True
    deferred_projections = result.get("deferred_projections")
    if isinstance(deferred_projections, list) and deferred_projections:
        return True
    summary = result.get("runtime_summary", {})
    if not isinstance(summary, dict):
        return False
    for key, value in summary.items():
        if "deferred" not in str(key):
            continue
        try:
            if int(value or 0) > 0:
                return True
        except (TypeError, ValueError):
            if bool(value):
                return True
    return False


def route_exception_is_retryable(error: BaseException) -> bool:
    return isinstance(error, (ConnectionError, OSError, TimeoutError))


def summarize_route_results(route_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for item in route_results:
        summaries.append(
            {
                "route_scope": item.get("route_scope", ""),
                "status": item.get("status", ""),
                "route_action": item.get("route_action", ""),
                "reason": item.get("reason", ""),
                "retry_required": bool(item.get("retry_required", False)),
                "summary": to_plain(item.get("runtime_summary", {})),
            }
        )
    return summaries
