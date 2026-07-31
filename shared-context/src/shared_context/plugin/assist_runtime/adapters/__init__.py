"""Infrastructure adapters for the assist runtime."""

from .catalog_composer import (
    SidecarWorkCatalogComposerRuntime,
    build_sidecar_work_catalog_composer,
)
from .catalog_composer_extraction import (
    AuthorizedEvidenceWorkFactExtractor,
    WorkFactAnalysisCallback,
    work_fact_analysis_schema,
)
from .catalog_composer_local_authority import (
    COMPOSER_SOURCE_AUTHORITY_SCHEMA,
    DEFAULT_EXTERNAL_HANDLE_TTL_SECONDS,
    ComposerSourceAuthorityConflict,
    ComposerSourceAuthorityError,
    SQLiteComposerSourceAuthority,
    SealedSourceAttribution,
    composer_source_authority_database_path,
)
from .catalog_composer_sources import (
    ArtifactRegistryHandleSealVerifier,
    ComposerAdapterError,
    SEALED_AUTHORITY_READ_SCHEMA,
    SealedAuthoritySourceReader,
    SidecarAuthorizedSourceHandleIssuer,
    SidecarArtifactExactReader,
    SidecarCatalogContextProvider,
    SidecarCentralExactReader,
    SidecarPrincipalContext,
    SidecarProgressExactReader,
)
from .catalog_source_collector import (
    AGENT_CURRENT_TURN_DECLARATION_SCHEMA,
    WORK_CATALOG_SOURCE_COLLECTION_RESULT_SCHEMA,
    WORK_CATALOG_SOURCE_COLLECTION_SCHEMA,
    WorkCatalogSourceCollectionRequest,
    WorkCatalogSourceCollector,
    WorkCatalogSourceCollectorError,
    source_collection_failure,
)

__all__ = [
    "ArtifactRegistryHandleSealVerifier",
    "AGENT_CURRENT_TURN_DECLARATION_SCHEMA",
    "COMPOSER_SOURCE_AUTHORITY_SCHEMA",
    "ComposerAdapterError",
    "ComposerSourceAuthorityConflict",
    "ComposerSourceAuthorityError",
    "DEFAULT_EXTERNAL_HANDLE_TTL_SECONDS",
    "AuthorizedEvidenceWorkFactExtractor",
    "SEALED_AUTHORITY_READ_SCHEMA",
    "SealedAuthoritySourceReader",
    "SidecarAuthorizedSourceHandleIssuer",
    "SidecarArtifactExactReader",
    "SidecarCatalogContextProvider",
    "SidecarCentralExactReader",
    "SidecarPrincipalContext",
    "SidecarProgressExactReader",
    "SidecarWorkCatalogComposerRuntime",
    "SQLiteComposerSourceAuthority",
    "SealedSourceAttribution",
    "WorkFactAnalysisCallback",
    "WORK_CATALOG_SOURCE_COLLECTION_RESULT_SCHEMA",
    "WORK_CATALOG_SOURCE_COLLECTION_SCHEMA",
    "WorkCatalogSourceCollectionRequest",
    "WorkCatalogSourceCollector",
    "WorkCatalogSourceCollectorError",
    "build_sidecar_work_catalog_composer",
    "composer_source_authority_database_path",
    "source_collection_failure",
    "work_fact_analysis_schema",
]
