from __future__ import annotations

from .extraction import ProjectContextAssetExtractionEngine
from .design_thinking import DesignThinkingRouteEngine
from .design_thinking.artifacts import DesignArtifactIndexer
from .public_project_work_progress import PublicProjectWorkProgressRoute
from .user_distillation import UserDistillationRouteEngine
from .user_distillation.adapters import UserArtifactRegistryAdapter, UserGeneratedAssetAdapter
from .route_registry import RouteRegistry, RouteRuntimeServices, build_route_registry
from .state import LocalState


def project_context_assets_route(state: LocalState, services: RouteRuntimeServices) -> ProjectContextAssetExtractionEngine:
    return ProjectContextAssetExtractionEngine(
        state,
        scope_directory=services.scope_directory,
    )


def design_thinking_route(state: LocalState, services: RouteRuntimeServices) -> DesignThinkingRouteEngine:
    return DesignThinkingRouteEngine(
        state,
        conversation_runtime=services.conversation_runtime,
        generated_assets=services.generated_repository,
        generated_proposals=services.generated_outboxes["design_thinking"],
        artifact_registry=services.artifact_registry,
        scope_directory=services.scope_directory,
        artifact_indexer=DesignArtifactIndexer(
            state,
            artifact_registry=services.artifact_registry,
            scope_directory=services.scope_directory,
            inbox=services.artifact_inbox,
        ),
    )


def user_distillation_route(
    state: LocalState,
    services: RouteRuntimeServices,
) -> UserDistillationRouteEngine:
    return UserDistillationRouteEngine(
        state,
        conversation_runtime=services.conversation_runtime,
        generated_assets=UserGeneratedAssetAdapter(
            services.generated_repository,
            services.generated_outboxes["user_distillation"],
        ),
        scope_directory=services.scope_directory,
        artifact_registry=UserArtifactRegistryAdapter(
            services.artifact_registry,
            state,
            services.scope_directory,
        ),
    )


def public_project_work_progress_route(
    state: LocalState,
    services: RouteRuntimeServices,
) -> PublicProjectWorkProgressRoute:
    return PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=services.conversation_runtime,
        background_port=services.public_project_work_background,
    )


DEFAULT_ROUTE_FACTORIES = (
    project_context_assets_route,
    design_thinking_route,
    user_distillation_route,
    public_project_work_progress_route,
)


def build_default_route_registry(state: LocalState, services: RouteRuntimeServices) -> RouteRegistry:
    return build_route_registry(state, services, DEFAULT_ROUTE_FACTORIES)
