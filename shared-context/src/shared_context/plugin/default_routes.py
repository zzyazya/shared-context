from __future__ import annotations

from .extraction import ProjectContextAssetExtractionEngine
from .design_thinking import DesignThinkingRouteEngine
from .route_registry import RouteRegistry, RouteRuntimeServices, build_route_registry
from .state import LocalState


def project_context_assets_route(state: LocalState, services: RouteRuntimeServices) -> ProjectContextAssetExtractionEngine:
    return ProjectContextAssetExtractionEngine(
        state,
        publish_manifest_ids=services.publish_manifest_ids,
    )


def design_thinking_route(state: LocalState, services: RouteRuntimeServices) -> DesignThinkingRouteEngine:
    return DesignThinkingRouteEngine(state, services=services)


DEFAULT_ROUTE_FACTORIES = (project_context_assets_route, design_thinking_route)


def build_default_route_registry(state: LocalState, services: RouteRuntimeServices) -> RouteRegistry:
    return build_route_registry(state, services, DEFAULT_ROUTE_FACTORIES)
