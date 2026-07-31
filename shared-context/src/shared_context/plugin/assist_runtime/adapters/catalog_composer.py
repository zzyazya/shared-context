from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from ..composer import (
    ArtifactViewResolver,
    CentralExactResourceResolver,
    CompositionSessionStore,
    ConversationSliceResolver,
    CurrentTurnAnchorResolver,
    EvidenceGraphBuilder,
    ExistingProgressCatalogCompiler,
    PublicWorkItemResolver,
    SourceResolverRegistry,
    WorkCatalogComposerService,
    WorkFactExtractorPort,
)
from ..composer.contracts import HANDLE_KINDS
from ..composer.resolvers import CallbackHandleSealVerifier
from .catalog_composer_extraction import AuthorizedEvidenceWorkFactExtractor
from .catalog_composer_local_authority import SQLiteComposerSourceAuthority
from .catalog_composer_sources import (
    ArtifactRegistryHandleSealVerifier,
    ComposerAdapterError,
    ComposerSidecarPort,
    SealedAuthoritySourceReader,
    SidecarArtifactExactReader,
    SidecarCatalogContextProvider,
    SidecarCentralExactReader,
    SidecarPrincipalContext,
    SidecarProgressExactReader,
    load_project_context,
)


CatalogBusinessCompiler = Callable[..., Mapping[str, Any]]


_BUSINESS_FIELDS = frozenset(
    {
        "expected_catalog_revision",
        "workstream_creates",
        "workstream_updates",
        "feature_creates",
        "feature_updates",
        "work_package_creates",
        "work_package_updates",
        "proposal_acceptances",
        "proposal_rejections",
    }
)

_BUSINESS_MAPPING_ARRAY_FIELDS = _BUSINESS_FIELDS - {
    "expected_catalog_revision",
    "proposal_acceptances",
}


@dataclass(frozen=True)
class SidecarWorkCatalogComposerRuntime:
    """Composition-root facade with no Catalog commit capability."""

    sidecar: ComposerSidecarPort
    service: WorkCatalogComposerService
    source_authority: SQLiteComposerSourceAuthority
    session_store: CompositionSessionStore

    @property
    def principal_fingerprint(self) -> str:
        return SidecarPrincipalContext.load(self.sidecar).fingerprint

    def compose(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        # Production retention is tied to real Composer traffic and remains
        # bounded.  Expired authority content is removed before any replay or
        # new source resolution; open Composition Sessions are never pruned.
        self.maintain(max_rows=256)
        return self.service.compose(
            payload,
            principal_fingerprint=self.principal_fingerprint,
        )

    def maintain(self, *, max_rows: int = 256) -> dict[str, Any]:
        if (
            isinstance(max_rows, bool)
            or not isinstance(max_rows, int)
            or not 1 <= max_rows <= 1_000
        ):
            raise ValueError("composer_runtime_maintenance_limit_invalid")
        return {
            "source_authority": self.source_authority.prune_expired(
                limit=max_rows
            ),
            "artifact_seals": (
                self.sidecar.local_artifact_registry
                .prune_composer_artifact_handle_seals(limit=max_rows)
            ),
            "composition_store": self.session_store.prune(
                max_rows=max_rows
            ),
        }


def build_sidecar_work_catalog_composer(
    *,
    sidecar: ComposerSidecarPort,
    session_store: CompositionSessionStore,
    work_fact_extractor: WorkFactExtractorPort | None = None,
    compile_catalog_business_request: CatalogBusinessCompiler,
    source_authority: SQLiteComposerSourceAuthority,
) -> SidecarWorkCatalogComposerRuntime:
    """Build the final local Source-to-Work application.

    Host anchors and Conversation slices are resolved only through the
    mandatory SQLite source authority. Artifact handles must match their
    Registry issuance seal; Central and Progress handles must match the
    external exact-handle seal in that same local authority. The factory
    never falls back to a raw message, locator, path, or unsealed handle.

    Artifact, central resource, Progress, Catalog context and dry-run adapters
    use their existing authorities.  No commit callback is accepted here;
    the returned application can only produce business arguments for the
    existing, separately confirmed Catalog command.
    """

    if not isinstance(session_store, CompositionSessionStore):
        raise ComposerAdapterError("composer_session_store_required")
    if not isinstance(source_authority, SQLiteComposerSourceAuthority):
        raise ComposerAdapterError("composer_source_authority_required")
    if not callable(compile_catalog_business_request):
        raise ComposerAdapterError("composer_catalog_compiler_required")
    extractor = work_fact_extractor or AuthorizedEvidenceWorkFactExtractor()
    if not hasattr(extractor, "extract"):
        raise ComposerAdapterError("composer_work_fact_extractor_required")

    # Fail during composition-root construction instead of accepting an
    # identity-less runtime that could mint unstable handles later.
    SidecarPrincipalContext.load(sidecar)
    sealed_anchor = SealedAuthoritySourceReader(
        sidecar, source_authority.resolve_current_turn_anchor
    )
    sealed_conversation = SealedAuthoritySourceReader(
        sidecar, source_authority.resolve_conversation_slice
    )
    source_resolvers = SourceResolverRegistry(
        [
            CurrentTurnAnchorResolver(sealed_anchor),
            ConversationSliceResolver(sealed_conversation),
            ArtifactViewResolver(SidecarArtifactExactReader(sidecar)),
            CentralExactResourceResolver(
                SidecarCentralExactReader(sidecar)
            ),
            PublicWorkItemResolver(SidecarProgressExactReader(sidecar)),
        ],
        seal_verifiers=[
            CallbackHandleSealVerifier(
                "current_turn_anchor",
                source_authority.verify_current_turn_anchor,
            ),
            CallbackHandleSealVerifier(
                "conversation_slice",
                source_authority.verify_conversation_slice,
            ),
            ArtifactRegistryHandleSealVerifier(sidecar),
            CallbackHandleSealVerifier(
                "central_exact_resource",
                source_authority.verify_central_exact_resource,
            ),
            CallbackHandleSealVerifier(
                "public_work_item",
                source_authority.verify_public_work_item,
            ),
        ],
    )
    if (
        set(source_resolvers.registered_kinds) != set(HANDLE_KINDS)
        or set(source_resolvers.seal_verifier_kinds) != set(HANDLE_KINDS)
    ):
        raise ComposerAdapterError(
            "composer_source_seal_verifier_coverage_incomplete"
        )

    def compile_business_request(
        *,
        workspace_id: str,
        project_id: str,
        principal_fingerprint: str,
        business_args: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        _, principal, _ = load_project_context(
            sidecar,
            workspace_id=workspace_id,
            project_id=project_id,
            principal_fingerprint=principal_fingerprint,
        )
        request = _closed_business_args(business_args)
        return compile_catalog_business_request(
            project_id=project_id,
            principal_user_id=principal.user_id,
            request=request,
        )

    def dry_run_business_request(
        *,
        workspace_id: str,
        project_id: str,
        principal_fingerprint: str,
        business_args: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        workspace, _, _ = load_project_context(
            sidecar,
            workspace_id=workspace_id,
            project_id=project_id,
            principal_fingerprint=principal_fingerprint,
        )
        request = _closed_business_args(business_args)
        # dry_run=True is the only Catalog application call present in this
        # module.  confirmed_by_user is deliberately false and no commit path
        # is retained by the runtime.
        return sidecar.apply_public_project_work_catalog(
            workspace_path=str(workspace.root_path),
            confirmed_by_user=False,
            dry_run=True,
            **request,
        )

    compiler = ExistingProgressCatalogCompiler(
        compile_business_request=compile_business_request,
        dry_run_business_request=dry_run_business_request,
    )
    service = WorkCatalogComposerService(
        store=session_store,
        source_resolvers=source_resolvers,
        evidence_graph_builder=EvidenceGraphBuilder(extractor),
        catalog_context=SidecarCatalogContextProvider(sidecar),
        catalog_compiler=compiler,
    )
    return SidecarWorkCatalogComposerRuntime(
        sidecar,
        service,
        source_authority,
        session_store,
    )


def _closed_business_args(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != _BUSINESS_FIELDS:
        raise ComposerAdapterError("composer_catalog_business_fields_invalid")
    result = dict(value)
    revision = result["expected_catalog_revision"]
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ComposerAdapterError("composer_catalog_revision_invalid")
    for field in _BUSINESS_FIELDS - {"expected_catalog_revision"}:
        items = result[field]
        if not isinstance(items, list):
            raise ComposerAdapterError(
                "composer_catalog_business_array_required:" + field
            )
        if field == "proposal_acceptances":
            if any(not isinstance(item, str) or not item.strip() for item in items):
                raise ComposerAdapterError(
                    "composer_catalog_acceptance_id_invalid"
                )
            result[field] = list(items)
            continue
        if field not in _BUSINESS_MAPPING_ARRAY_FIELDS or any(
            not isinstance(item, Mapping)
            or any(not isinstance(key, str) for key in item)
            for item in items
        ):
            raise ComposerAdapterError(
                "composer_catalog_business_item_mapping_required:" + field
            )
        result[field] = [dict(item) for item in items]
    return result


__all__ = [
    "CatalogBusinessCompiler",
    "SidecarWorkCatalogComposerRuntime",
    "build_sidecar_work_catalog_composer",
]
