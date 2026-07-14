from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Protocol

from ..contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from .event_definitions import EVENT_DEFINITIONS
from .state import LocalState


PublishManifestIds = Callable[[list[str], Identity], dict[str, Any]]
PublishGeneratedRevisionIds = Callable[[list[str], Identity], dict[str, Any]]
RecoverGeneratedResources = Callable[[Identity, WorkspaceRecord], dict[str, Any]]
RevokeManifestIds = Callable[[list[str], Identity], dict[str, Any]]


@dataclass(frozen=True)
class RouteRuntimeServices:
    publish_manifest_ids: PublishManifestIds | None = None
    publish_generated_revision_ids: PublishGeneratedRevisionIds | None = None
    recover_generated_resources: RecoverGeneratedResources | None = None
    revoke_manifest_ids: RevokeManifestIds | None = None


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

    def is_subscribed(self, route: ContextRoute, event_name: str) -> bool:
        return event_name in route.subscriptions


def build_route_registry(
    state: LocalState,
    services: RouteRuntimeServices,
    factories: Iterable[RouteFactory],
) -> RouteRegistry:
    return RouteRegistry(factory(state, services) for factory in factories)
