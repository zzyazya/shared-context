from __future__ import annotations

from typing import Any

from ..contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from ..contracts.utils import to_plain
from .route_registry import RouteRegistry


class ContextEventDispatcher:
    """Generic dispatcher. Concrete routes are composed through RouteRegistry."""

    def __init__(self, route_registry: RouteRegistry):
        self.route_registry = route_registry

    def dispatch(
        self,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        route_results: list[dict[str, Any]] = []
        skipped_routes: list[dict[str, str]] = []
        routes = self.route_registry.all_routes()
        for route in routes:
            if not self.route_registry.is_subscribed(route, event.action):
                skipped_routes.append({"route_scope": route.route_scope, "reason": "event_not_subscribed"})
                continue
            if not route.accepts(event):
                skipped_routes.append({"route_scope": route.route_scope, "reason": "event_not_accepted"})
                continue
            route_results.append(route.run_event(event, identity, workspace, policies))
        executed = [item for item in route_results if item.get("status") == "ok"]
        return {
            "status": "ok",
            "event": to_plain(event),
            "routes_considered": [route.route_scope for route in routes],
            "routes_executed": len(executed),
            "routes_skipped": len(skipped_routes) + len([item for item in route_results if item.get("status") == "skipped"]),
            "route_results": route_results,
            "skipped_routes": skipped_routes,
            "event_dispatcher_does_not_encode_route_behavior": True,
        }


def summarize_route_results(route_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for item in route_results:
        summaries.append(
            {
                "route_scope": item.get("route_scope", ""),
                "status": item.get("status", ""),
                "route_action": item.get("route_action", ""),
                "summary": to_plain(item.get("runtime_summary", {})),
            }
        )
    return summaries

