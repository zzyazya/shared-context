from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Protocol

from ..contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from .event_definitions import EVENT_DEFINITIONS
from .state import LocalState


@dataclass(frozen=True)
class RouteRuntimeServices:
    conversation_runtime: Any
    generated_repository: Any
    generated_outboxes: dict[str, Any]
    artifact_registry: Any
    artifact_inbox: Any
    scope_directory: Any
    central_client: Any = None
    project_resolver: Any = None


class ContextRoute(Protocol):
    route_scope: str
    subscriptions: frozenset[str]

    def accepts(self, event: ContextEvent) -> bool: ...

    def run_event(
        self,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]: ...


class DurableWorkRoute(ContextRoute, Protocol):
    """Optional Route contract for resuming already-admitted durable work.

    This is intentionally not a ContextEvent subscription.  The common
    maintenance scheduler may ask a Route to drain work whose durable retry
    time is due without rediscovering history or coupling a timer event to any
    particular Route.
    """

    def drain_due_work(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]: ...


RouteFactory = Callable[[LocalState, RouteRuntimeServices], ContextRoute]


class RouteRegistry:
    """Composition registry. Dispatchers depend on this contract, never concrete routes."""

    def __init__(self, routes: Iterable[ContextRoute] = ()):
        self._routes: list[ContextRoute] = []
        for route in routes:
            self.register(route)

    def register(self, route: ContextRoute) -> None:
        scope = str(getattr(route, "route_scope", "")).strip()
        if not scope:
            raise ValueError("route_scope_required")
        if any(existing.route_scope == scope for existing in self._routes):
            raise ValueError(f"duplicate_route_scope:{scope}")
        subscriptions = getattr(route, "subscriptions", None)
        if not isinstance(subscriptions, frozenset):
            raise ValueError(f"route_subscriptions_must_be_frozenset:{scope}")
        unknown_events = sorted(event_name for event_name in subscriptions if EVENT_DEFINITIONS.get(event_name) is None)
        if unknown_events:
            raise ValueError(f"route_subscribes_unknown_events:{scope}:{','.join(unknown_events)}")
        self._routes.append(route)

    def all_routes(self) -> tuple[ContextRoute, ...]:
        return tuple(self._routes)

    def route_scopes(self) -> list[str]:
        return [route.route_scope for route in self._routes]

    def durable_work_routes(self) -> tuple[DurableWorkRoute, ...]:
        return tuple(
            route
            for route in self._routes
            if callable(getattr(route, "drain_due_work", None))
        )  # type: ignore[return-value]

    def is_subscribed(self, route: ContextRoute, event_name: str) -> bool:
        return event_name in route.subscriptions


def build_route_registry(
    state: LocalState,
    services: RouteRuntimeServices,
    factories: Iterable[RouteFactory],
) -> RouteRegistry:
    return RouteRegistry(factory(state, services) for factory in factories)
