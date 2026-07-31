from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from shared_context.contracts.public_project_work import (
    PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
    PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
    validate_public_project_work_selector,
    validate_public_project_work_target_selector,
)
from shared_context.contracts.selectors import validate_exact_resource_selector
from shared_context.contracts.serde import manifest_from_dict
from shared_context.contracts.utils import now_iso, sha256_text
from shared_context.plugin.artifact_registry import stable_full_file_version
from shared_context.plugin.source_reader import LocalSourceReader

from ..composer.contracts import (
    AUTHORIZED_SOURCE_HANDLE_SCHEMA,
    CATALOG_SNAPSHOT_SCHEMA,
    AllowedRange,
    AuthorizedSourceHandle,
    CatalogSnapshot,
    ResolveContext,
    SourceReadResult,
    canonical_json,
    content_digest,
)
from ..composer.resolvers import SourceResolutionError
from .catalog_composer_local_authority import (
    DEFAULT_EXTERNAL_HANDLE_TTL_SECONDS,
    SEALED_AUTHORITY_READ_SCHEMA,
    SQLiteComposerSourceAuthority,
    composer_source_authority_database_path,
    semantic_source_handle_id,
    source_handle_semantic_material,
)


_MAX_CATALOG_ITEMS = 100_000
_MAX_CATALOG_PAGES = 1_000


class ComposerAdapterError(RuntimeError):
    pass


class SidecarStatePort(Protocol):
    def get_identity(self) -> Any: ...

    def find_workspace(self, workspace_id: str | None = None, **kwargs: Any) -> Any: ...

    def get_policies(self) -> Any: ...


class ComposerSidecarPort(Protocol):
    state: SidecarStatePort
    local_artifact_registry: Any

    def get_public_project_work_context(self, **kwargs: Any) -> Mapping[str, Any]: ...

    def read_public_project_work_item(
        self, selector: Mapping[str, Any], **kwargs: Any
    ) -> Mapping[str, Any]: ...

    def inspect_context_resource(
        self, resource_id: str, **kwargs: Any
    ) -> Mapping[str, Any]: ...

    def check_context_access(
        self, resource_id: str, **kwargs: Any
    ) -> Mapping[str, Any]: ...

    def read_context_resource(
        self, resource_id: str, **kwargs: Any
    ) -> Mapping[str, Any]: ...

    def apply_public_project_work_catalog(
        self, **kwargs: Any
    ) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class SidecarPrincipalContext:
    """Authenticated local identity used by all Composer adapters.

    The fingerprint intentionally includes the team and endpoint.  A handle
    minted for another endpoint therefore cannot be replayed against this
    Sidecar even when the user id is the same.
    """

    user_id: str
    team_id: str
    endpoint_id: str
    fingerprint: str

    @classmethod
    def load(cls, sidecar: ComposerSidecarPort) -> "SidecarPrincipalContext":
        identity = sidecar.state.get_identity()
        if identity is None:
            raise ComposerAdapterError("composer_identity_required")
        user_id = str(getattr(identity, "user_id", "")).strip()
        team_id = str(getattr(identity, "team_id", "")).strip()
        endpoint_id = str(getattr(identity, "local_device_id", "")).strip()
        if not user_id or not team_id or not endpoint_id:
            raise ComposerAdapterError("composer_identity_invalid")
        material = {
            "endpoint_id": endpoint_id,
            "team_id": team_id,
            "user_id": user_id,
        }
        return cls(
            user_id,
            team_id,
            endpoint_id,
            sha256_text("assist-principal:" + canonical_json(material)),
        )

    def require(self, expected_fingerprint: str) -> None:
        if self.fingerprint != expected_fingerprint:
            raise SourceResolutionError(
                "composer_authenticated_principal_changed",
                category="permission_denied",
            )


def require_workspace(
    sidecar: ComposerSidecarPort,
    workspace_id: str,
) -> Any:
    workspace = sidecar.state.find_workspace(workspace_id=workspace_id)
    if (
        workspace is None
        or str(getattr(workspace, "workspace_id", "")) != workspace_id
        or not bool(getattr(workspace, "enabled", False))
        or not str(getattr(workspace, "root_path", ""))
    ):
        raise ComposerAdapterError("composer_workspace_not_enabled")
    return workspace


def load_project_context(
    sidecar: ComposerSidecarPort,
    *,
    workspace_id: str,
    project_id: str,
    principal_fingerprint: str,
) -> tuple[Any, SidecarPrincipalContext, dict[str, Any]]:
    principal = SidecarPrincipalContext.load(sidecar)
    principal.require(principal_fingerprint)
    workspace = require_workspace(sidecar, workspace_id)
    result = dict(
        sidecar.get_public_project_work_context(
            workspace_path=str(workspace.root_path),
            query="",
            limit=20,
            include_authorized_source_handles=False,
        )
    )
    if str(result.get("status", "")) not in {"ok", "partial"}:
        raise ComposerAdapterError(
            _safe_adapter_reason(
                result.get("reason") or result.get("status"),
                "composer_project_context_unavailable",
            )
        )
    project = _mapping(result.get("project"), "composer_project_context_project")
    if str(project.get("project_id", "")) != project_id:
        raise ComposerAdapterError("composer_project_binding_mismatch")
    return workspace, principal, result


class SidecarAuthorizedSourceHandleIssuer:
    """Mint sealed Composer handles only from existing read authorities.

    The issuer is an internal Sidecar adapter, not an MCP surface.  Callers
    never provide a locator or a bare resource id.  Progress handles are
    minted only for an exact selector present in the role-authorized context
    response that the Sidecar just produced.  Central handles are minted only
    after exact inspect plus the existing read-access check succeeds. Both
    are then written to the local external-handle authority with a bounded
    TTL. Artifact handles use a semantic id and the Registry exact seal.

    Host current-turn anchors and Conversation slices intentionally are not
    minted here.  Their owners must attest their nonces/cursors and retain the
    corresponding bounded content; substituting a generic Sidecar issuer
    would create an authority bypass.
    """

    def __init__(
        self,
        sidecar: ComposerSidecarPort,
        *,
        source_authority: SQLiteComposerSourceAuthority | None = None,
        external_handle_ttl_seconds: int = (
            DEFAULT_EXTERNAL_HANDLE_TTL_SECONDS
        ),
    ) -> None:
        self._sidecar = sidecar
        self._source_authority = source_authority or (
            SQLiteComposerSourceAuthority(
                composer_source_authority_database_path(sidecar)
            )
        )
        if (
            isinstance(external_handle_ttl_seconds, bool)
            or not isinstance(external_handle_ttl_seconds, int)
            or external_handle_ttl_seconds < 1
        ):
            raise ComposerAdapterError(
                "composer_external_handle_ttl_invalid"
            )
        self._external_handle_ttl_seconds = external_handle_ttl_seconds

    @property
    def source_authority(self) -> SQLiteComposerSourceAuthority:
        return self._source_authority

    def issue_progress_item_from_context(
        self,
        *,
        workspace_id: str,
        project_id: str,
        project_context: Mapping[str, Any],
        exact_selector: Mapping[str, Any],
        allowed_ranges: Sequence[Mapping[str, Any] | AllowedRange] | None = None,
    ) -> AuthorizedSourceHandle:
        principal = SidecarPrincipalContext.load(self._sidecar)
        require_workspace(self._sidecar, workspace_id)
        context = _require_authorized_project_context(
            project_context,
            project_id=project_id,
        )
        selector = validate_public_project_work_selector(
            exact_selector,
            expected_project_id=project_id,
        )
        if not any(
            isinstance(item, Mapping)
            and canonical_json(item.get("exact_selector", {}))
            == canonical_json(selector)
            for item in _sequence(context.get("relevant_work_items"), 50)
        ):
            raise ComposerAdapterError(
                "composer_progress_selector_not_in_authorized_context"
            )
        project = _mapping(context.get("project"), "composer_issuer_project")
        if (
            str(selector["governed_scope_ref"])
            != str(project.get("governed_scope_ref", ""))
            or int(selector["acl_version"])
            != _positive_integer(project.get("acl_version"), "composer_issuer_acl")
            or int(selector["lifecycle_epoch"])
            != _positive_integer(
                project.get("lifecycle_epoch"),
                "composer_issuer_lifecycle",
            )
        ):
            raise ComposerAdapterError(
                "composer_progress_selector_project_fence_stale"
            )
        ranges = _issuer_ranges(
            allowed_ranges,
            allowed_kinds=frozenset({"full", "line_range"}),
        )
        return self._handle(
            kind="public_work_item",
            principal=principal,
            workspace_id=workspace_id,
            project_id=project_id,
            authorization_basis="progress_exact_read_grant",
            actor_attribution_basis="formal_resource_author",
            version_fence={"exact_selector": selector},
            source_digest=str(selector["object_read_digest"]),
            ranges=ranges,
        )

    def issue_central_exact_resource(
        self,
        *,
        workspace_id: str,
        project_id: str,
        exact_selector: Mapping[str, Any],
        allowed_ranges: Sequence[Mapping[str, Any] | AllowedRange] | None = None,
        authorized_project_context: Mapping[str, Any] | None = None,
    ) -> AuthorizedSourceHandle:
        if authorized_project_context is None:
            current_principal = SidecarPrincipalContext.load(self._sidecar)
            workspace, principal, project_context = load_project_context(
                self._sidecar,
                workspace_id=workspace_id,
                project_id=project_id,
                principal_fingerprint=current_principal.fingerprint,
            )
        else:
            principal = SidecarPrincipalContext.load(self._sidecar)
            workspace = require_workspace(self._sidecar, workspace_id)
            project_context = dict(
                _require_authorized_project_context(
                    authorized_project_context,
                    project_id=project_id,
                )
            )
        selector = validate_exact_resource_selector(exact_selector)
        resource_id = str(selector["resource_id"])
        inspected = dict(
            self._sidecar.inspect_context_resource(
                resource_id=resource_id,
                workspace_path=str(workspace.root_path),
                exact_selector=selector,
            )
        )
        if str(inspected.get("status", "")) != "ok":
            raise ComposerAdapterError(
                _safe_adapter_reason(
                    inspected.get("reason") or inspected.get("status"),
                    "composer_central_issuer_inspect_failed",
                )
            )
        if canonical_json(inspected.get("exact_selector", {})) != canonical_json(
            selector
        ):
            raise ComposerAdapterError(
                "composer_central_issuer_selector_changed"
            )
        access = dict(
            self._sidecar.check_context_access(
                resource_id=resource_id,
                workspace_path=str(workspace.root_path),
                exact_selector=selector,
            )
        )
        if str(access.get("status", "")) != "readable_now":
            raise ComposerAdapterError(
                _safe_adapter_reason(
                    access.get("reason") or access.get("status"),
                    "composer_central_issuer_read_not_authorized",
                )
            )
        if canonical_json(access.get("exact_selector", {})) != canonical_json(
            selector
        ):
            raise ComposerAdapterError(
                "composer_central_issuer_access_selector_changed"
            )
        if bool(access.get("requires_user_confirmation", False)):
            raise ComposerAdapterError(
                "composer_central_issuer_confirmation_required"
            )
        ranges = _issuer_ranges(
            allowed_ranges,
            allowed_kinds=frozenset({"full", "line_range"}),
        )
        required_operations = {
            "full_text" if item.range_kind == "full" else "line_range"
            for item in ranges
        }
        allowed_operations = {
            str(item)
            for item in _sequence(access.get("allowed_operations"), 32)
        }
        if not required_operations.issubset(allowed_operations):
            raise ComposerAdapterError(
                "composer_central_issuer_operation_not_authorized"
            )
        resource = _mapping(
            inspected.get("resource"), "composer_central_issuer_resource"
        )
        project = _mapping(
            project_context.get("project"), "composer_central_issuer_project"
        )
        fence = _central_fence_from_resource(selector, resource, project)
        route_scope = str(fence["route_scope"])
        attribution = _central_default_attribution(route_scope)
        return self._handle(
            kind="central_exact_resource",
            principal=principal,
            workspace_id=workspace_id,
            project_id=project_id,
            authorization_basis="central_exact_read_grant",
            actor_attribution_basis=attribution,
            version_fence=fence,
            source_digest=str(selector["content_digest"]),
            ranges=ranges,
        )

    def issue_artifact_view(
        self,
        *,
        workspace_id: str,
        project_id: str,
        artifact_view_id: str,
        allowed_ranges: Sequence[Mapping[str, Any] | AllowedRange] | None = None,
    ) -> AuthorizedSourceHandle:
        """Mint an Artifact handle from current Registry authority only.

        The public input is intentionally limited to the workspace/project
        binding, an opaque Artifact view id, and closed ranges.  Every
        locator, principal, grant, revision, digest, and version-fence field
        is re-derived from the enabled Sidecar and LocalArtifactRegistry.
        """

        view_id = str(artifact_view_id).strip()
        if not view_id:
            raise ComposerAdapterError("composer_artifact_view_id_required")
        current_principal = SidecarPrincipalContext.load(self._sidecar)
        _, principal, project_context = load_project_context(
            self._sidecar,
            workspace_id=workspace_id,
            project_id=project_id,
            principal_fingerprint=current_principal.fingerprint,
        )
        project = _mapping(
            project_context.get("project"), "composer_artifact_issuer_project"
        )
        governed_scope_ref = str(
            project.get("governed_scope_ref", "")
        ).strip()
        acl_version = _positive_integer(
            project.get("acl_version"), "composer_artifact_issuer_acl"
        )
        lifecycle_epoch = _positive_integer(
            project.get("lifecycle_epoch"),
            "composer_artifact_issuer_lifecycle",
        )
        if not governed_scope_ref:
            raise ComposerAdapterError(
                "composer_artifact_issuer_project_scope_required"
            )
        ranges = _issuer_ranges(
            allowed_ranges,
            allowed_kinds=frozenset({"full", "line_range"}),
        )
        required_operations = _artifact_range_operations(ranges)

        registry = self._sidecar.local_artifact_registry
        if registry is None:
            raise ComposerAdapterError(
                "composer_artifact_registry_unavailable"
            )
        view = registry.get_route_view(view_id)
        if not isinstance(view, Mapping):
            raise ComposerAdapterError("composer_artifact_view_not_found")
        local_id = str(view.get("local_artifact_id", "")).strip()
        if not local_id:
            raise ComposerAdapterError(
                "composer_artifact_view_record_binding_missing"
            )
        record = registry.get_record(local_id)
        canonical = registry.get_canonical_view_binding(view_id)
        if not isinstance(record, Mapping):
            raise ComposerAdapterError("composer_artifact_record_not_found")
        if not isinstance(canonical, Mapping):
            raise ComposerAdapterError(
                "composer_artifact_canonical_binding_missing"
            )
        grant = registry.get_active_scope_read_grant(
            view_id,
            governed_scope_ref=governed_scope_ref,
            acl_version=acl_version,
            scope_lifecycle_epoch=lifecycle_epoch,
            required_operations=sorted(required_operations),
        )
        if not isinstance(grant, Mapping):
            raise ComposerAdapterError(
                "composer_artifact_active_grant_required"
            )
        _verify_artifact_issuance_authority(
            workspace_id=workspace_id,
            governed_scope_ref=governed_scope_ref,
            principal=principal,
            record=record,
            view=view,
            canonical=canonical,
            grant=grant,
            required_operations=required_operations,
        )

        policies = self._sidecar.state.get_policies()
        decisions = []
        for operation in sorted(required_operations):
            decision = registry.authorize_read(
                local_id,
                operation,
                str(grant["scope_ref"]),
                acl_version,
                lifecycle_epoch,
                str(grant["grant_id"]),
                int(grant["grant_revision"]),
                canonical_resource_id=str(
                    canonical["canonical_resource_id"]
                ),
                canonical_view_id=str(canonical["canonical_view_id"]),
                canonical_view_revision=int(
                    canonical["canonical_view_revision"]
                ),
                artifact_view_id=view_id,
                artifact_view_revision=int(view["view_revision"]),
                route_scope=str(view["route_scope"]),
                governed_scope_ref=governed_scope_ref,
                workspace_index_enabled=bool(
                    policies.workspace_index_enabled
                ),
                artifact_index_enabled=bool(
                    policies.artifact_index_enabled
                ),
                owner_read_through_enabled=bool(
                    policies.owner_read_through_enabled
                ),
            )
            if not bool(decision.allowed):
                raise ComposerAdapterError(
                    "composer_artifact_read_not_authorized:"
                    + _safe_adapter_reason(
                        decision.reason,
                        "artifact_read_denied",
                    )
                )
            decisions.append(decision)
        binding_ids = {str(item.binding_id) for item in decisions}
        if binding_ids != {str(grant["local_binding_id"])}:
            raise ComposerAdapterError(
                "composer_artifact_issuer_binding_changed"
            )
        decision_digests = {
            str(item.full_content_digest) for item in decisions
        }
        source_digest = str(grant["full_content_digest"])
        if decision_digests != {source_digest}:
            raise ComposerAdapterError(
                "composer_artifact_issuer_digest_changed"
            )

        # The path remains Registry-owned.  Reading it here prevents minting
        # a handle when the file has already changed but the next observation
        # has not yet advanced the Registry record.
        locator = str(
            registry.resolve_locator(local_id, str(grant["local_binding_id"]))
        )
        if not locator:
            raise ComposerAdapterError(
                "composer_artifact_issuer_locator_unavailable"
            )
        current_version = stable_full_file_version(Path(locator))
        if current_version.full_content_digest != source_digest:
            raise ComposerAdapterError(
                "composer_artifact_issuer_source_digest_stale"
            )

        fence = {
            "local_artifact_id": local_id,
            "artifact_view_id": view_id,
            "artifact_view_revision": int(view["view_revision"]),
            "record_revision": int(record["record_revision"]),
            "binding_id": str(grant["local_binding_id"]),
            "grant_id": str(grant["grant_id"]),
            "grant_revision": int(grant["grant_revision"]),
            "scope_ref": str(grant["scope_ref"]),
            "acl_version": acl_version,
            "lifecycle_epoch": lifecycle_epoch,
            "canonical_resource_id": str(
                canonical["canonical_resource_id"]
            ),
            "canonical_view_id": str(canonical["canonical_view_id"]),
            "canonical_view_revision": int(
                canonical["canonical_view_revision"]
            ),
            "route_scope": str(view["route_scope"]),
            "governed_scope_ref": governed_scope_ref,
        }
        handle = self._handle(
            kind="artifact_view",
            principal=principal,
            workspace_id=workspace_id,
            project_id=project_id,
            authorization_basis="artifact_exact_view_grant",
            actor_attribution_basis=_artifact_default_attribution(
                route_scope=str(view["route_scope"]),
                project_role=str(project.get("role", "")),
            ),
            version_fence=fence,
            source_digest=source_digest,
            ranges=ranges,
            semantic_created_at=str(view.get("updated_at", "")),
        )
        registry.seal_composer_artifact_handle(
            handle_id=handle.handle_id,
            artifact_view_id=view_id,
            principal_fingerprint=principal.fingerprint,
            project_id=project_id,
            handle_digest=sha256_text(canonical_json(handle.to_dict())),
            expires_at_epoch=(
                self._source_authority.external_expiry_epoch(
                    self._external_handle_ttl_seconds
                )
            ),
        )
        return handle

    def _handle(
        self,
        *,
        kind: str,
        principal: SidecarPrincipalContext,
        workspace_id: str,
        project_id: str,
        authorization_basis: str,
        actor_attribution_basis: str,
        version_fence: Mapping[str, Any],
        source_digest: str,
        ranges: tuple[AllowedRange, ...],
        semantic_created_at: str = "",
    ) -> AuthorizedSourceHandle:
        if kind in {"central_exact_resource", "public_work_item"}:
            return self._source_authority.issue_external_handle(
                handle_kind=kind,
                principal_fingerprint=principal.fingerprint,
                workspace_id=workspace_id,
                project_id=project_id,
                authorization_basis=authorization_basis,
                actor_attribution_basis=actor_attribution_basis,
                version_fence=version_fence,
                source_digest=source_digest,
                allowed_ranges=ranges,
                expires_at_epoch=(
                    self._source_authority.external_expiry_epoch(
                        self._external_handle_ttl_seconds
                    )
                ),
            )
        if kind != "artifact_view" or not semantic_created_at:
            raise ComposerAdapterError(
                "composer_artifact_semantic_timestamp_required"
            )
        attribution = {
            "actor_attribution_basis": actor_attribution_basis
        }
        semantic = source_handle_semantic_material(
            handle_kind=kind,
            principal_fingerprint=principal.fingerprint,
            workspace_id=workspace_id,
            project_id=project_id,
            authorization_basis=authorization_basis,
            version_fence=version_fence,
            source_digest=source_digest,
            allowed_ranges=ranges,
            attribution=attribution,
        )
        semantic_digest = sha256_text(canonical_json(semantic))
        return AuthorizedSourceHandle.from_dict(
            {
                "handle_schema": AUTHORIZED_SOURCE_HANDLE_SCHEMA,
                "handle_kind": kind,
                "handle_id": semantic_source_handle_id(
                    kind, semantic_digest
                ),
                "principal_fingerprint": principal.fingerprint,
                "project_binding": project_id,
                "authorization_basis": authorization_basis,
                "actor_attribution_basis": actor_attribution_basis,
                "version_fence": dict(version_fence),
                "content_digest": source_digest,
                "allowed_ranges": [item.to_dict() for item in ranges],
                "created_at": semantic_created_at,
            }
        )


class SealedAuthoritySourceReader:
    """Adapter for Host and Conversation authority-owned exact readers.

    There is deliberately no fallback to a locator, transcript database, or
    Sidecar private method.  The owning subsystem returns this closed envelope
    only after it has revalidated its own grant and version fence.
    """

    _FIELDS = frozenset(
        {
            "read_schema",
            "handle_id",
            "handle_kind",
            "principal_fingerprint",
            "workspace_id",
            "project_id",
            "content",
            "source_content_digest",
            "actual_version_fence",
            "actor_attribution_basis",
            "actor_user_id",
            "authority_class",
            "route_scope",
            "observed_at",
            "resolved_ranges",
        }
    )

    def __init__(
        self,
        sidecar: ComposerSidecarPort,
        callback: Callable[
            [AuthorizedSourceHandle, ResolveContext], Mapping[str, Any]
        ],
    ) -> None:
        self._sidecar = sidecar
        self._callback = callback

    def __call__(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> SourceReadResult:
        SidecarPrincipalContext.load(self._sidecar).require(
            context.principal_fingerprint
        )
        require_workspace(self._sidecar, context.workspace_id)
        raw = self._callback(handle, context)
        value = _closed_mapping(
            raw, self._FIELDS, "composer_authority_read"
        )
        if value["read_schema"] != SEALED_AUTHORITY_READ_SCHEMA:
            raise ComposerAdapterError("composer_authority_read_schema_invalid")
        expected = {
            "handle_id": handle.handle_id,
            "handle_kind": handle.handle_kind,
            "principal_fingerprint": context.principal_fingerprint,
            "workspace_id": context.workspace_id,
            "project_id": context.project_id,
        }
        if any(str(value[key]) != expected[key] for key in expected):
            raise ComposerAdapterError("composer_authority_read_binding_mismatch")
        _assert_no_locator_fields(value)
        ranges = tuple(
            AllowedRange.from_dict(
                _mapping(item, "composer_authority_read_range")
            )
            for item in _sequence(value["resolved_ranges"], 64)
        )
        return SourceReadResult(
            content=value["content"],
            source_content_digest=str(value["source_content_digest"]),
            resolved_content_digest=content_digest(value["content"]),
            actual_version_fence=dict(
                _mapping(
                    value["actual_version_fence"],
                    "composer_authority_read_fence",
                )
            ),
            actor_attribution_basis=str(value["actor_attribution_basis"]),
            actor_user_id=str(value["actor_user_id"]),
            authority_class=str(value["authority_class"]),
            route_scope=str(value["route_scope"]),
            observed_at=str(value["observed_at"]),
            resolved_ranges=ranges,
        )


class SidecarProgressExactReader:
    def __init__(self, sidecar: ComposerSidecarPort) -> None:
        self._sidecar = sidecar

    def __call__(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> SourceReadResult:
        workspace, _, project_context = load_project_context(
            self._sidecar,
            workspace_id=context.workspace_id,
            project_id=context.project_id,
            principal_fingerprint=context.principal_fingerprint,
        )
        selector = validate_public_project_work_selector(
            _mapping(
                handle.version_fence.get("exact_selector"),
                "composer_progress_selector",
            ),
            expected_project_id=context.project_id,
        )
        if str(selector["object_read_digest"]) != handle.content_digest:
            raise SourceResolutionError(
                "composer_progress_source_digest_mismatch",
                category="digest_mismatch",
                handle_id=handle.handle_id,
            )
        content = self._read_ranges(
            selector,
            handle.allowed_ranges,
            workspace_path=str(workspace.root_path),
        )
        project = _mapping(
            project_context.get("project"), "composer_progress_project"
        )
        return SourceReadResult(
            content=content,
            source_content_digest=str(selector["object_read_digest"]),
            resolved_content_digest=content_digest(content),
            actual_version_fence={"exact_selector": selector},
            actor_attribution_basis=handle.actor_attribution_basis,
            actor_user_id="",
            authority_class="formal_project_resource",
            route_scope="public_project_work_progress",
            observed_at=now_iso(),
            resolved_ranges=handle.allowed_ranges,
        )

    def _read_ranges(
        self,
        selector: Mapping[str, Any],
        ranges: tuple[AllowedRange, ...],
        *,
        workspace_path: str,
    ) -> Any:
        segments: list[dict[str, Any]] = []
        for allowed in ranges:
            if allowed.range_kind == "full":
                content = self._read_full(selector, workspace_path)
            elif allowed.range_kind == "line_range":
                if allowed.start < 1 or allowed.end <= allowed.start:
                    raise ComposerAdapterError(
                        "composer_progress_line_range_invalid"
                    )
                response = dict(
                    self._sidecar.read_public_project_work_item(
                        selector=selector,
                        workspace_path=workspace_path,
                        operation="line_range",
                        query="",
                        start_line=allowed.start,
                        line_count=allowed.end - allowed.start,
                    )
                )
                content = _require_progress_read(response, selector)["content"]
            else:
                raise ComposerAdapterError(
                    "composer_progress_range_kind_unsupported"
                )
            segments.append(
                {"range": allowed.to_dict(), "content": content}
            )
        if len(segments) == 1 and ranges[0].range_kind == "full":
            return segments[0]["content"]
        return {"segments": segments}

    def _read_full(
        self, selector: Mapping[str, Any], workspace_path: str
    ) -> Any:
        kind = str(selector["object_kind"])
        operation = "summary" if kind == "feature" else "full_text"
        if kind != "catalog":
            response = dict(
                self._sidecar.read_public_project_work_item(
                    selector=selector,
                    workspace_path=workspace_path,
                    operation=operation,
                    query="",
                )
            )
            return _require_progress_read(response, selector)["content"]

        start = 1
        items: list[dict[str, Any]] = []
        base: dict[str, Any] | None = None
        total_count: int | None = None
        for _page_number in range(_MAX_CATALOG_PAGES):
            response = dict(
                self._sidecar.read_public_project_work_item(
                    selector=selector,
                    workspace_path=workspace_path,
                    operation="full_text",
                    query="",
                    start_line=start,
                    line_count=100,
                )
            )
            exact = _require_progress_read(response, selector)
            page = _mapping(exact["content"], "composer_catalog_page")
            page_items = _sequence(page.get("items"), 100)
            continuation = _mapping(
                page.get("continuation"), "composer_catalog_continuation"
            )
            page_start = continuation.get("start_line")
            returned_count = continuation.get("returned_count")
            reported_total = continuation.get("total_count")
            if (
                isinstance(page_start, bool)
                or not isinstance(page_start, int)
                or page_start != start
                or isinstance(returned_count, bool)
                or not isinstance(returned_count, int)
                or returned_count != len(page_items)
                or isinstance(reported_total, bool)
                or not isinstance(reported_total, int)
                or not 0 <= reported_total <= _MAX_CATALOG_ITEMS
            ):
                raise ComposerAdapterError(
                    "composer_catalog_continuation_counts_invalid"
                )
            if total_count is None:
                total_count = reported_total
            elif total_count != reported_total:
                raise ComposerAdapterError(
                    "composer_catalog_total_count_changed"
                )
            if len(items) + len(page_items) > _MAX_CATALOG_ITEMS:
                raise ComposerAdapterError("composer_catalog_too_many_items")
            items.extend(
                dict(_mapping(item, "composer_catalog_item"))
                for item in page_items
            )
            current_base = {
                key: value
                for key, value in page.items()
                if key not in {"items", "continuation"}
            }
            if base is None:
                base = current_base
            elif canonical_json(base) != canonical_json(current_base):
                raise ComposerAdapterError(
                    "composer_catalog_page_metadata_changed"
                )
            if not bool(continuation.get("has_more", False)):
                if len(items) != reported_total:
                    raise ComposerAdapterError(
                        "composer_catalog_completion_count_mismatch"
                    )
                break
            next_start = continuation.get("next_start_line")
            if (
                isinstance(next_start, bool)
                or not isinstance(next_start, int)
                or next_start != start + len(page_items)
                or not page_items
            ):
                raise ComposerAdapterError(
                    "composer_catalog_continuation_invalid"
                )
            start = next_start
        else:
            raise ComposerAdapterError("composer_catalog_page_limit_exceeded")
        assert base is not None
        return {
            **base,
            "items": items,
            "continuation": {
                "start_line": 1,
                "returned_count": len(items),
                "total_count": len(items),
                "has_more": False,
                "next_start_line": None,
            },
        }


class SidecarCatalogContextProvider:
    """Load the complete current Catalog through its exact selector."""

    def __init__(self, sidecar: ComposerSidecarPort) -> None:
        self._sidecar = sidecar
        self._progress = SidecarProgressExactReader(sidecar)

    def load_exact_catalog(
        self,
        *,
        workspace_id: str,
        project_id: str,
        principal_fingerprint: str,
    ) -> CatalogSnapshot:
        workspace, _, context = load_project_context(
            self._sidecar,
            workspace_id=workspace_id,
            project_id=project_id,
            principal_fingerprint=principal_fingerprint,
        )
        catalog_item = next(
            (
                dict(item)
                for item in _sequence(
                    context.get("relevant_work_items"), 50
                )
                if isinstance(item, Mapping)
                and str(item.get("object_kind", "")) == "catalog"
            ),
            None,
        )
        if catalog_item is None:
            raise ComposerAdapterError("composer_exact_catalog_selector_missing")
        selector = validate_public_project_work_selector(
            _mapping(
                catalog_item.get("exact_selector"),
                "composer_exact_catalog_selector",
            ),
            expected_project_id=project_id,
        )
        if selector["object_kind"] != "catalog":
            raise ComposerAdapterError("composer_catalog_selector_kind_invalid")
        content = self._progress._read_full(
            selector, str(workspace.root_path)
        )
        catalog = _mapping(content, "composer_exact_catalog_content")
        if int(catalog.get("catalog_revision", -1)) != int(
            selector["catalog_revision"]
        ):
            raise ComposerAdapterError("composer_catalog_revision_mismatch")

        workstreams: list[dict[str, Any]] = []
        features: list[dict[str, Any]] = []
        packages: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for raw in _sequence(catalog.get("items"), _MAX_CATALOG_ITEMS):
            item = dict(_mapping(raw, "composer_exact_catalog_item"))
            kind = str(item.pop("object_kind", ""))
            id_field = {
                "workstream": "workstream_id",
                "feature": "feature_id",
                "work_package": "work_package_id",
            }.get(kind)
            if id_field is None or not str(item.get(id_field, "")):
                raise ComposerAdapterError("composer_catalog_item_identity_invalid")
            identity = (kind, str(item[id_field]))
            if identity in seen:
                raise ComposerAdapterError("composer_catalog_item_duplicate")
            seen.add(identity)
            if kind == "workstream":
                workstreams.append(item)
            elif kind == "feature":
                features.append(item)
            else:
                packages.append(item)

        targets: dict[str, dict[str, Any]] = {}
        for feature in features:
            feature_id = str(feature["feature_id"])
            targets[feature_id] = _target_selector(
                selector, feature_id=feature_id
            )
        for package in packages:
            feature_id = str(package.get("feature_id", ""))
            package_id = str(package["work_package_id"])
            if not feature_id:
                raise ComposerAdapterError(
                    "composer_work_package_parent_feature_missing"
                )
            if package_id in targets:
                raise ComposerAdapterError(
                    "composer_catalog_target_identity_collision"
                )
            targets[package_id] = _target_selector(
                selector,
                feature_id=feature_id,
                work_package_id=package_id,
            )

        project = _mapping(context.get("project"), "composer_catalog_project")
        capabilities = _mapping(
            context.get("principal_capabilities"),
            "composer_catalog_capabilities",
        )
        return CatalogSnapshot(
            snapshot_schema=CATALOG_SNAPSHOT_SCHEMA,
            project_id=project_id,
            principal_fingerprint=principal_fingerprint,
            catalog_revision=int(selector["catalog_revision"]),
            governed_scope_ref=str(project["governed_scope_ref"]),
            acl_version=int(project["acl_version"]),
            lifecycle_epoch=int(project["lifecycle_epoch"]),
            exact_catalog_selector=selector,
            can_manage_catalog=bool(capabilities.get("can_manage_catalog", False)),
            workstreams=tuple(workstreams),
            features=tuple(features),
            work_packages=tuple(packages),
            target_selectors=targets,
        )


class SidecarCentralExactReader:
    """Read an exact central resource without accepting a bare resource id."""

    def __init__(self, sidecar: ComposerSidecarPort) -> None:
        self._sidecar = sidecar

    def __call__(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> SourceReadResult:
        workspace, _, project_context = load_project_context(
            self._sidecar,
            workspace_id=context.workspace_id,
            project_id=context.project_id,
            principal_fingerprint=context.principal_fingerprint,
        )
        fence = handle.version_fence
        selector = validate_exact_resource_selector(
            _mapping(fence.get("exact_selector"), "composer_exact_selector")
        )
        resource_id = str(selector["resource_id"])
        if resource_id != str(fence.get("resource_id", "")):
            raise ComposerAdapterError("composer_central_resource_identity_mismatch")
        if selector["content_digest"] != handle.content_digest:
            raise SourceResolutionError(
                "composer_central_source_digest_mismatch",
                category="digest_mismatch",
                handle_id=handle.handle_id,
            )
        if sha256_text(canonical_json(selector)) != str(
            fence.get("exact_selector_digest", "")
        ):
            raise ComposerAdapterError("composer_central_selector_digest_mismatch")

        inspected = dict(
            self._sidecar.inspect_context_resource(
                resource_id=resource_id,
                workspace_path=str(workspace.root_path),
                exact_selector=selector,
            )
        )
        if str(inspected.get("status", "")) != "ok":
            raise SourceResolutionError(
                _safe_adapter_reason(
                    inspected.get("reason") or inspected.get("status"),
                    "composer_central_inspect_failed",
                ),
                category=_read_failure_category(inspected),
                handle_id=handle.handle_id,
            )
        if canonical_json(inspected.get("exact_selector", {})) != canonical_json(
            selector
        ):
            raise ComposerAdapterError("composer_central_selected_resource_changed")
        resource = _mapping(
            inspected.get("resource"), "composer_central_resource"
        )
        source = _mapping(resource.get("source"), "composer_central_source")
        metadata = _mapping(
            source.get("metadata", {}), "composer_central_source_metadata"
        )
        project = _mapping(
            project_context.get("project"), "composer_central_project"
        )
        _verify_central_fence(fence, selector, metadata, project)
        route_scope = str(fence["route_scope"])
        content = _read_context_ranges(
            self._sidecar,
            resource_id=resource_id,
            selector=selector,
            workspace_path=str(workspace.root_path),
            allowed_ranges=handle.allowed_ranges,
            expected_source_digest=handle.content_digest,
        )
        attribution = handle.actor_attribution_basis
        if attribution not in {
            "formal_resource_author",
            "unattributed_supporting",
        }:
            raise ComposerAdapterError(
                "composer_central_actor_attribution_invalid"
            )
        authority = _central_authority_class(route_scope, attribution)
        actor_user_id = ""
        if attribution == "formal_resource_author":
            actor_user_id = str(resource.get("owner_user_id", ""))
            if not actor_user_id:
                raise ComposerAdapterError("composer_central_actor_missing")
        return SourceReadResult(
            content=content,
            source_content_digest=handle.content_digest,
            resolved_content_digest=content_digest(content),
            actual_version_fence=dict(fence),
            actor_attribution_basis=handle.actor_attribution_basis,
            actor_user_id=actor_user_id,
            authority_class=authority,
            route_scope=route_scope,
            observed_at=str(resource.get("updated_at") or now_iso()),
            resolved_ranges=handle.allowed_ranges,
        )


class ArtifactRegistryHandleSealVerifier:
    """Verify the exact Artifact issuance seal before any Artifact read."""

    handle_kind = "artifact_view"

    def __init__(self, sidecar: ComposerSidecarPort) -> None:
        self._sidecar = sidecar

    def verify(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> None:
        if handle.handle_kind != self.handle_kind:
            raise SourceResolutionError(
                "composer_artifact_handle_kind_mismatch",
                category="invalid_handle",
                handle_id=handle.handle_id,
            )
        SidecarPrincipalContext.load(self._sidecar).require(
            context.principal_fingerprint
        )
        require_workspace(self._sidecar, context.workspace_id)
        semantic = source_handle_semantic_material(
            handle_kind=handle.handle_kind,
            principal_fingerprint=handle.principal_fingerprint,
            workspace_id=context.workspace_id,
            project_id=handle.project_binding,
            authorization_basis=handle.authorization_basis,
            version_fence=handle.version_fence,
            source_digest=handle.content_digest,
            allowed_ranges=handle.allowed_ranges,
            attribution={
                "actor_attribution_basis": handle.actor_attribution_basis
            },
        )
        semantic_digest = sha256_text(canonical_json(semantic))
        if handle.handle_id != semantic_source_handle_id(
            handle.handle_kind, semantic_digest
        ):
            raise SourceResolutionError(
                "composer_artifact_handle_semantic_mismatch",
                category="invalid_handle",
                handle_id=handle.handle_id,
            )
        registry = self._sidecar.local_artifact_registry
        if registry is None or not bool(
            registry.verify_composer_artifact_handle(
                handle_id=handle.handle_id,
                artifact_view_id=str(
                    handle.version_fence["artifact_view_id"]
                ),
                principal_fingerprint=context.principal_fingerprint,
                project_id=context.project_id,
                handle_digest=sha256_text(
                    canonical_json(handle.to_dict())
                ),
            )
        ):
            raise SourceResolutionError(
                "composer_artifact_handle_not_issued",
                category="invalid_handle",
                handle_id=handle.handle_id,
            )


class SidecarArtifactExactReader:
    """Resolve a governed local Artifact view through Registry authority."""

    def __init__(self, sidecar: ComposerSidecarPort) -> None:
        self._sidecar = sidecar

    def __call__(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> SourceReadResult:
        workspace, principal, project_context = load_project_context(
            self._sidecar,
            workspace_id=context.workspace_id,
            project_id=context.project_id,
            principal_fingerprint=context.principal_fingerprint,
        )
        fence = handle.version_fence
        registry = self._sidecar.local_artifact_registry
        local_id = str(fence["local_artifact_id"])
        view_id = str(fence["artifact_view_id"])
        record = registry.get_record(local_id)
        view = registry.get_route_view(view_id)
        canonical = registry.get_canonical_view_binding(view_id)
        if not isinstance(record, Mapping) or not isinstance(view, Mapping):
            raise FileNotFoundError("composer_artifact_view_not_found")
        if not isinstance(canonical, Mapping):
            raise SourceResolutionError(
                "composer_artifact_canonical_binding_missing",
                category="stale",
                handle_id=handle.handle_id,
            )
        _verify_artifact_principal_and_projection(
            workspace_id=context.workspace_id,
            governed_scope_ref=str(fence["governed_scope_ref"]),
            principal=principal,
            record=record,
            view=view,
        )
        _verify_artifact_rows(fence, handle, record, view, canonical)
        project = _mapping(
            project_context.get("project"), "composer_artifact_project"
        )
        if str(project.get("governed_scope_ref", "")) != str(
            fence["governed_scope_ref"]
        ):
            raise ComposerAdapterError("composer_artifact_project_scope_mismatch")
        if (
            int(fence["acl_version"])
            != _positive_integer(
                project.get("acl_version"), "composer_artifact_project_acl"
            )
            or int(fence["lifecycle_epoch"])
            != _positive_integer(
                project.get("lifecycle_epoch"),
                "composer_artifact_project_lifecycle",
            )
        ):
            raise SourceResolutionError(
                "composer_artifact_project_fence_stale",
                category="stale",
                handle_id=handle.handle_id,
            )
        expected_attribution = _artifact_default_attribution(
            route_scope=str(fence["route_scope"]),
            project_role=str(project.get("role", "")),
        )
        if handle.actor_attribution_basis != expected_attribution:
            raise SourceResolutionError(
                "composer_artifact_attribution_changed",
                category="permission_denied",
                handle_id=handle.handle_id,
            )

        policies = self._sidecar.state.get_policies()
        requested_operations = {
            (
                "full_text"
                if item.range_kind == "full"
                else "line_range"
                if item.range_kind == "line_range"
                else ""
            )
            for item in handle.allowed_ranges
        }
        if "" in requested_operations:
            raise ComposerAdapterError(
                "composer_artifact_range_operations_invalid"
            )
        decisions = []
        for grant_operation in sorted(requested_operations):
            decision = registry.authorize_read(
                local_id,
                grant_operation,
                str(fence["scope_ref"]),
                int(fence["acl_version"]),
                int(fence["lifecycle_epoch"]),
                str(fence["grant_id"]),
                int(fence["grant_revision"]),
                canonical_resource_id=str(fence["canonical_resource_id"]),
                canonical_view_id=str(fence["canonical_view_id"]),
                canonical_view_revision=int(fence["canonical_view_revision"]),
                artifact_view_id=view_id,
                artifact_view_revision=int(fence["artifact_view_revision"]),
                route_scope=str(fence["route_scope"]),
                governed_scope_ref=str(fence["governed_scope_ref"]),
                workspace_index_enabled=bool(policies.workspace_index_enabled),
                artifact_index_enabled=bool(policies.artifact_index_enabled),
                owner_read_through_enabled=bool(
                    policies.owner_read_through_enabled
                ),
            )
            if not bool(decision.allowed):
                raise PermissionError(str(decision.reason))
            decisions.append(decision)
        binding_ids = {str(item.binding_id) for item in decisions}
        if binding_ids != {str(fence["binding_id"])}:
            raise SourceResolutionError(
                "composer_artifact_binding_changed",
                category="stale",
                handle_id=handle.handle_id,
            )
        locator = str(
            registry.resolve_locator(local_id, str(fence["binding_id"]))
        )
        if not locator:
            raise FileNotFoundError("composer_artifact_locator_unavailable")
        before = stable_full_file_version(Path(locator))
        if before.full_content_digest != handle.content_digest:
            raise SourceResolutionError(
                "composer_artifact_digest_changed",
                category="digest_mismatch",
                handle_id=handle.handle_id,
            )
        resource = manifest_from_dict(dict(view["projection"]))
        resource.source.locator = locator
        content = _read_local_artifact_ranges(
            resource,
            workspace,
            policies,
            handle.allowed_ranges,
            expected_source_digest=handle.content_digest,
        )
        after = stable_full_file_version(Path(locator))
        if (
            after.full_content_digest != before.full_content_digest
            or after.stable_read_proof != before.stable_read_proof
        ):
            raise SourceResolutionError(
                "composer_artifact_changed_during_read",
                category="stale",
                handle_id=handle.handle_id,
            )
        route_scope = str(fence["route_scope"])
        role = str(
            _mapping(project_context.get("project"), "composer_artifact_project").get(
                "role", ""
            )
        )
        authority = _artifact_authority_class(
            route_scope=route_scope,
            attribution=handle.actor_attribution_basis,
            owner_user_id=str(record.get("principal_user_id", "")),
            principal_user_id=principal.user_id,
            project_role=role,
        )
        return SourceReadResult(
            content=content,
            source_content_digest=handle.content_digest,
            resolved_content_digest=content_digest(content),
            actual_version_fence=dict(fence),
            actor_attribution_basis=handle.actor_attribution_basis,
            actor_user_id=str(record.get("principal_user_id", "")),
            authority_class=authority,
            route_scope=route_scope,
            observed_at=str(view.get("updated_at") or now_iso()),
            resolved_ranges=handle.allowed_ranges,
        )


def _read_local_artifact_ranges(
    resource: Any,
    workspace: Any,
    policies: Any,
    ranges: tuple[AllowedRange, ...],
    *,
    expected_source_digest: str,
) -> Any:
    reader = LocalSourceReader(policies)

    def read(operation: str, start: int, count: int) -> dict[str, Any]:
        return dict(
            reader.read_source_resource_slice(
                resource,
                workspace,
                operation=operation,
                query="",
                start_line=start,
                line_count=count,
                max_results=20,
            )
        )

    return _read_text_ranges(
        read,
        ranges,
        expected_source_digest=expected_source_digest,
    )


def _read_context_ranges(
    sidecar: ComposerSidecarPort,
    *,
    resource_id: str,
    selector: Mapping[str, Any],
    workspace_path: str,
    allowed_ranges: tuple[AllowedRange, ...],
    expected_source_digest: str,
) -> Any:
    def read(operation: str, start: int, count: int) -> dict[str, Any]:
        return dict(
            sidecar.read_context_resource(
                resource_id=resource_id,
                operation=operation,
                query="",
                start_line=start,
                line_count=count,
                max_results=20,
                workspace_path=workspace_path,
                exact_selector=selector,
                issue_composer_handle=False,
            )
        )

    return _read_text_ranges(
        read,
        allowed_ranges,
        expected_source_digest=expected_source_digest,
    )


def _read_text_ranges(
    read: Callable[[str, int, int], dict[str, Any]],
    ranges: tuple[AllowedRange, ...],
    *,
    expected_source_digest: str,
) -> Any:
    segments: list[dict[str, Any]] = []
    for allowed in ranges:
        if allowed.range_kind == "full":
            start = 1
            chunks: list[str] = []
            while True:
                result = _require_text_read(
                    read("full_text", start, 400),
                    expected_source_digest,
                )
                chunks.append(str(result.get("content", "")))
                if bool(result.get("at_source_end", False)) or bool(
                    result.get("content_complete", False)
                ):
                    break
                if not bool(result.get("truncated", False)):
                    raise ComposerAdapterError(
                        "composer_source_completion_proof_missing"
                    )
                next_start = result.get("next_start_line")
                if (
                    isinstance(next_start, bool)
                    or not isinstance(next_start, int)
                    or next_start <= start
                ):
                    raise ComposerAdapterError(
                        "composer_source_continuation_invalid"
                    )
                start = next_start
            content: Any = "\n".join(
                chunk for chunk in chunks if chunk
            )
        elif allowed.range_kind == "line_range":
            if allowed.start < 1 or allowed.end <= allowed.start:
                raise ComposerAdapterError("composer_source_line_range_invalid")
            result = _require_text_read(
                read("line_range", allowed.start, allowed.end - allowed.start),
                expected_source_digest,
            )
            if result.get("range_complete") is False:
                raise ComposerAdapterError("composer_source_range_incomplete")
            content = str(result.get("content", ""))
        else:
            raise ComposerAdapterError("composer_source_range_kind_unsupported")
        segments.append({"range": allowed.to_dict(), "content": content})
    if len(segments) == 1 and ranges[0].range_kind == "full":
        return segments[0]["content"]
    return {"segments": segments}


def _require_text_read(
    result: Mapping[str, Any], expected_source_digest: str
) -> dict[str, Any]:
    value = dict(result)
    if str(value.get("status", "")) != "readable_now":
        raise SourceResolutionError(
            _safe_adapter_reason(
                value.get("reason") or value.get("status"),
                "composer_source_read_failed",
            ),
            category=_read_failure_category(value),
        )
    if str(value.get("content_hash", "")) != expected_source_digest:
        raise SourceResolutionError(
            "composer_source_digest_mismatch", category="digest_mismatch"
        )
    if not isinstance(value.get("content"), str):
        raise ComposerAdapterError("composer_source_text_required")
    _assert_no_locator_fields(
        {key: item for key, item in value.items() if key != "content"}
    )
    return value


def _require_progress_read(
    result: Mapping[str, Any], selector: Mapping[str, Any]
) -> dict[str, Any]:
    value = dict(result)
    if str(value.get("status", "")) != "readable_now":
        raise SourceResolutionError(
            _safe_adapter_reason(
                value.get("reason") or value.get("status"),
                "composer_progress_read_failed",
            ),
            category=_read_failure_category(value),
        )
    if canonical_json(value.get("exact_selector", {})) != canonical_json(
        selector
    ):
        raise SourceResolutionError(
            "composer_progress_selector_stale", category="stale"
        )
    if str(value.get("project_id", "")) != str(selector["project_id"]):
        raise ComposerAdapterError("composer_progress_project_mismatch")
    if str(value.get("route_scope", "")) != PUBLIC_PROJECT_WORK_ROUTE_SCOPE:
        raise ComposerAdapterError("composer_progress_route_scope_mismatch")
    expected_outer: dict[str, Any] = {
        "object_kind": selector["object_kind"],
        "catalog_revision": selector["catalog_revision"],
    }
    if selector["object_kind"] in {"feature", "work_package"}:
        expected_outer["feature_id"] = selector["feature_id"]
    if selector["object_kind"] == "feature":
        expected_outer["feature_progress_revision"] = selector[
            "feature_progress_revision"
        ]
    if selector["object_kind"] == "work_package":
        expected_outer["work_package_id"] = selector["work_package_id"]
    if any(
        str(value.get(field, "")) != str(expected)
        for field, expected in expected_outer.items()
    ):
        raise SourceResolutionError(
            "composer_progress_response_fence_stale", category="stale"
        )
    if "content" not in value:
        raise ComposerAdapterError("composer_progress_content_missing")
    _assert_no_locator_fields(
        {key: item for key, item in value.items() if key != "content"}
    )
    return value


def _target_selector(
    catalog_selector: Mapping[str, Any],
    *,
    feature_id: str,
    work_package_id: str = "",
) -> dict[str, Any]:
    return validate_public_project_work_target_selector(
        {
            "selector_version": PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
            "project_id": str(catalog_selector["project_id"]),
            "governed_scope_ref": str(
                catalog_selector["governed_scope_ref"]
            ),
            "acl_version": int(catalog_selector["acl_version"]),
            "lifecycle_epoch": int(catalog_selector["lifecycle_epoch"]),
            "catalog_revision": int(catalog_selector["catalog_revision"]),
            "feature_id": feature_id,
            "work_package_id": work_package_id,
        }
    )


def _verify_artifact_rows(
    fence: Mapping[str, Any],
    handle: AuthorizedSourceHandle,
    record: Mapping[str, Any],
    view: Mapping[str, Any],
    canonical: Mapping[str, Any],
) -> None:
    checks = {
        "record_revision": record.get("record_revision"),
        "artifact_view_revision": view.get("view_revision"),
        "canonical_view_revision": canonical.get("canonical_view_revision"),
        "local_artifact_id": record.get("local_artifact_id"),
        "artifact_view_id": view.get("artifact_view_id"),
        "route_scope": view.get("route_scope"),
        "scope_ref": view.get("scope_ref"),
        "canonical_resource_id": canonical.get("canonical_resource_id"),
        "canonical_view_id": canonical.get("canonical_view_id"),
    }
    if any(str(fence[key]) != str(actual) for key, actual in checks.items()):
        raise SourceResolutionError(
            "composer_artifact_version_fence_stale",
            category="stale",
            handle_id=handle.handle_id,
        )
    if (
        str(record.get("lifecycle_status", "")) != "active"
        or str(view.get("lifecycle_status", "")) != "active"
        or str(canonical.get("status", "")) != "bound"
    ):
        raise SourceResolutionError(
            "composer_artifact_not_active",
            category="stale",
            handle_id=handle.handle_id,
        )
    source_version = _mapping(
        record.get("source_version"), "composer_artifact_source_version"
    )
    if (
        str(source_version.get("full_content_digest", ""))
        != handle.content_digest
        or str(view.get("full_content_digest", ""))
        != handle.content_digest
        or str(canonical.get("canonical_content_digest", ""))
        != handle.content_digest
    ):
        raise SourceResolutionError(
            "composer_artifact_digest_mismatch",
            category="digest_mismatch",
            handle_id=handle.handle_id,
        )


def _verify_artifact_issuance_authority(
    *,
    workspace_id: str,
    governed_scope_ref: str,
    principal: SidecarPrincipalContext,
    record: Mapping[str, Any],
    view: Mapping[str, Any],
    canonical: Mapping[str, Any],
    grant: Mapping[str, Any],
    required_operations: set[str],
) -> None:
    _verify_artifact_principal_and_projection(
        workspace_id=workspace_id,
        governed_scope_ref=governed_scope_ref,
        principal=principal,
        record=record,
        view=view,
    )
    if (
        str(record.get("lifecycle_status", "")) != "active"
        or str(view.get("lifecycle_status", "")) != "active"
        or str(canonical.get("status", "")) != "bound"
        or str(grant.get("installation_state", "")) != "active"
    ):
        raise ComposerAdapterError(
            "composer_artifact_issuer_authority_not_active"
        )

    local_id = str(record.get("local_artifact_id", ""))
    view_id = str(view.get("artifact_view_id", ""))
    route_scope = str(view.get("route_scope", ""))
    identities = {
        "view_local_artifact_id": (
            view.get("local_artifact_id"),
            local_id,
        ),
        "canonical_local_artifact_id": (
            canonical.get("local_artifact_id"),
            local_id,
        ),
        "grant_local_artifact_id": (
            grant.get("local_artifact_id"),
            local_id,
        ),
        "canonical_artifact_view_id": (
            canonical.get("artifact_view_id"),
            view_id,
        ),
        "grant_artifact_view_id": (
            grant.get("artifact_view_id"),
            view_id,
        ),
        "canonical_route_scope": (
            canonical.get("route_scope"),
            route_scope,
        ),
        "grant_route_scope": (grant.get("route_scope"), route_scope),
        "view_scope_ref": (view.get("scope_ref"), governed_scope_ref),
        "canonical_view_scope_ref": (
            canonical.get("view_scope_ref"),
            governed_scope_ref,
        ),
        "grant_scope_ref": (grant.get("scope_ref"), governed_scope_ref),
        "grant_governed_scope_ref": (
            grant.get("governed_scope_ref"),
            governed_scope_ref,
        ),
        "grant_canonical_resource_id": (
            grant.get("canonical_resource_id"),
            canonical.get("canonical_resource_id"),
        ),
        "grant_canonical_view_id": (
            grant.get("canonical_view_id"),
            canonical.get("canonical_view_id"),
        ),
        "grant_source_binding_id": (
            grant.get("source_binding_id"),
            canonical.get("source_binding_id"),
        ),
    }
    if any(str(actual) != str(expected) for actual, expected in identities.values()):
        raise ComposerAdapterError(
            "composer_artifact_issuer_authority_binding_mismatch"
        )
    if not str(grant.get("local_binding_id", "")):
        raise ComposerAdapterError(
            "composer_artifact_issuer_local_binding_required"
        )

    record_revision = _positive_integer(
        record.get("record_revision"),
        "composer_artifact_issuer_record_revision",
    )
    view_revision = _positive_integer(
        view.get("view_revision"),
        "composer_artifact_issuer_view_revision",
    )
    canonical_view_revision = _positive_integer(
        canonical.get("canonical_view_revision"),
        "composer_artifact_issuer_canonical_view_revision",
    )
    canonical_binding = _mapping(
        record.get("canonical_binding"),
        "composer_artifact_issuer_record_canonical_binding",
    )
    revision_checks = {
        "view_source_record_revision": (
            view.get("source_record_revision"),
            record_revision,
        ),
        "canonical_artifact_view_revision": (
            canonical.get("artifact_view_revision"),
            view_revision,
        ),
        "canonical_accepted_local_record_revision": (
            canonical.get("accepted_local_record_revision"),
            record_revision,
        ),
        "grant_artifact_view_revision": (
            grant.get("artifact_view_revision"),
            view_revision,
        ),
        "grant_local_record_revision": (
            grant.get("local_record_revision"),
            record_revision,
        ),
        "grant_canonical_view_revision": (
            grant.get("canonical_view_revision"),
            canonical_view_revision,
        ),
        "record_canonical_record_revision": (
            canonical_binding.get("canonical_record_revision"),
            canonical.get("canonical_record_revision"),
        ),
        "record_canonical_local_record_revision": (
            canonical_binding.get("accepted_local_record_revision"),
            record_revision,
        ),
        "record_source_binding_revision": (
            canonical_binding.get("source_binding_revision"),
            canonical.get("source_binding_revision"),
        ),
        "grant_source_binding_revision": (
            grant.get("source_binding_revision"),
            canonical.get("source_binding_revision"),
        ),
    }
    if any(str(actual) != str(expected) for actual, expected in revision_checks.values()):
        raise ComposerAdapterError(
            "composer_artifact_issuer_revision_stale"
        )
    if (
        str(canonical_binding.get("status", "")) != "bound"
        or str(canonical_binding.get("canonical_resource_id", ""))
        != str(canonical.get("canonical_resource_id", ""))
        or str(canonical_binding.get("source_binding_id", ""))
        != str(canonical.get("source_binding_id", ""))
    ):
        raise ComposerAdapterError(
            "composer_artifact_issuer_record_binding_stale"
        )

    source_version = _mapping(
        record.get("source_version"),
        "composer_artifact_issuer_source_version",
    )
    digest = str(source_version.get("full_content_digest", ""))
    if not digest or any(
        str(value) != digest
        for value in (
            view.get("full_content_digest"),
            canonical.get("canonical_content_digest"),
            canonical_binding.get("canonical_content_digest"),
            grant.get("full_content_digest"),
        )
    ):
        raise ComposerAdapterError(
            "composer_artifact_issuer_digest_stale"
        )
    operations = {
        str(item) for item in _sequence(grant.get("operations"), 32)
    }
    if not required_operations.issubset(operations):
        raise ComposerAdapterError(
            "composer_artifact_issuer_operation_not_authorized"
        )


def _verify_artifact_principal_and_projection(
    *,
    workspace_id: str,
    governed_scope_ref: str,
    principal: SidecarPrincipalContext,
    record: Mapping[str, Any],
    view: Mapping[str, Any],
) -> None:
    if (
        str(record.get("principal_user_id", "")) != principal.user_id
        or str(record.get("principal_endpoint_id", ""))
        != principal.endpoint_id
    ):
        raise SourceResolutionError(
            "composer_artifact_principal_mismatch",
            category="permission_denied",
        )
    try:
        resource = manifest_from_dict(
            dict(_mapping(view.get("projection"), "composer_artifact_projection"))
        )
    except (TypeError, ValueError) as exc:
        raise ComposerAdapterError(
            "composer_artifact_projection_invalid"
        ) from exc
    metadata = _mapping(
        resource.source.metadata,
        "composer_artifact_projection_metadata",
    )
    expected = {
        "workspace_id": (resource.workspace_id, workspace_id),
        "owner_user_id": (resource.owner_user_id, principal.user_id),
        "local_artifact_id": (
            metadata.get("local_artifact_id"),
            record.get("local_artifact_id"),
        ),
        "artifact_view_id": (
            metadata.get("artifact_view_id"),
            view.get("artifact_view_id"),
        ),
        "route_scope": (
            metadata.get("route_scope"),
            view.get("route_scope"),
        ),
        "governed_scope_ref": (
            metadata.get("governed_view_scope_ref"),
            governed_scope_ref,
        ),
    }
    if any(str(actual) != str(wanted) for actual, wanted in expected.values()):
        raise ComposerAdapterError(
            "composer_artifact_projection_binding_mismatch"
        )


def _artifact_range_operations(
    ranges: tuple[AllowedRange, ...],
) -> set[str]:
    operations = {
        "full_text" if item.range_kind == "full" else "line_range"
        for item in ranges
    }
    if not operations:
        raise ComposerAdapterError(
            "composer_artifact_issuer_operation_required"
        )
    return operations


def _artifact_default_attribution(
    *,
    route_scope: str,
    project_role: str,
) -> str:
    if (
        route_scope in {"design_thinking", "project_context_assets"}
        and project_role == "maintainer"
    ):
        return "maintainer_authored_material"
    return "authenticated_attachment"


def _require_authorized_project_context(
    value: Mapping[str, Any],
    *,
    project_id: str,
) -> Mapping[str, Any]:
    context = _mapping(value, "composer_issuer_project_context")
    if str(context.get("status", "")) not in {"ok", "partial"}:
        raise ComposerAdapterError(
            "composer_issuer_project_context_not_authorized"
        )
    if str(context.get("route_scope", "")) != PUBLIC_PROJECT_WORK_ROUTE_SCOPE:
        raise ComposerAdapterError(
            "composer_issuer_project_context_route_invalid"
        )
    project = _mapping(
        context.get("project"), "composer_issuer_project_context_project"
    )
    if str(project.get("project_id", "")) != project_id:
        raise ComposerAdapterError(
            "composer_issuer_project_context_project_mismatch"
        )
    capabilities = _mapping(
        context.get("principal_capabilities"),
        "composer_issuer_project_context_capabilities",
    )
    if capabilities.get("can_read") is not True:
        raise ComposerAdapterError(
            "composer_issuer_project_context_read_not_authorized"
        )
    return context


def _issuer_ranges(
    values: Sequence[Mapping[str, Any] | AllowedRange] | None,
    *,
    allowed_kinds: frozenset[str],
) -> tuple[AllowedRange, ...]:
    raw_values: Sequence[Mapping[str, Any] | AllowedRange] = (
        values
        if values is not None
        else (
            {
                "range_kind": "full",
                "range_ref": "full",
                "start": 0,
                "end": 0,
            },
        )
    )
    if isinstance(raw_values, (str, bytes, bytearray)) or not isinstance(
        raw_values, Sequence
    ):
        raise ComposerAdapterError("composer_issuer_ranges_array_required")
    if not raw_values or len(raw_values) > 64:
        raise ComposerAdapterError("composer_issuer_ranges_count_invalid")
    result = tuple(
        AllowedRange.from_dict(
            item.to_dict()
            if isinstance(item, AllowedRange)
            else _mapping(item, "composer_issuer_allowed_range")
        )
        for item in raw_values
    )
    if any(item.range_kind not in allowed_kinds for item in result):
        raise ComposerAdapterError("composer_issuer_range_kind_unsupported")
    if len({canonical_json(item.to_dict()) for item in result}) != len(result):
        raise ComposerAdapterError("composer_issuer_range_duplicate")
    return result


def _central_fence_from_resource(
    selector: Mapping[str, Any],
    resource: Mapping[str, Any],
    project: Mapping[str, Any],
) -> dict[str, Any]:
    plane = str(selector["plane"])
    if plane not in {"artifact", "generated", "generic"}:
        raise ComposerAdapterError(
            "composer_central_issuer_selector_plane_unsupported"
        )
    source = _mapping(resource.get("source"), "composer_central_issuer_source")
    metadata = _mapping(
        source.get("metadata", {}), "composer_central_issuer_metadata"
    )
    route_scope = str(metadata.get("route_scope", "")).strip()
    governed_scope = str(
        metadata.get("governed_scope_ref")
        or metadata.get("grant_scope_ref")
        or metadata.get("scope_ref")
        or selector.get("scope_ref", "")
    ).strip()
    if not route_scope or not governed_scope:
        raise ComposerAdapterError(
            "composer_central_issuer_governed_route_required"
        )
    if plane == "artifact":
        acl_version = _positive_integer(
            metadata.get("grant_acl_version"),
            "composer_central_issuer_acl",
        )
        lifecycle_epoch = _positive_integer(
            metadata.get("grant_scope_lifecycle_epoch"),
            "composer_central_issuer_lifecycle",
        )
        grant_id = str(metadata.get("artifact_grant_id", "")).strip()
        grant_revision = _positive_integer(
            metadata.get("artifact_grant_revision"),
            "composer_central_issuer_grant_revision",
        )
        resource_revision = int(selector["canonical_record_revision"])
    elif plane == "generated":
        acl_version = _positive_integer(
            metadata.get("expected_acl_version"),
            "composer_central_issuer_acl",
        )
        lifecycle_epoch = _positive_integer(
            metadata.get("expected_scope_lifecycle_epoch"),
            "composer_central_issuer_lifecycle",
        )
        grant_id = str(selector.get("grant_id", "")).strip()
        grant_revision = _positive_integer(
            metadata.get("grant_revision"),
            "composer_central_issuer_grant_revision",
        )
        resource_revision = int(selector["canonical_revision"])
    else:
        acl_version = _positive_integer(
            metadata.get("acl_version"),
            "composer_central_issuer_acl",
        )
        lifecycle_epoch = _positive_integer(
            metadata.get("lifecycle_epoch"),
            "composer_central_issuer_lifecycle",
        )
        grant_id = str(metadata.get("grant_id", "")).strip()
        grant_revision = _positive_integer(
            metadata.get("grant_revision"),
            "composer_central_issuer_grant_revision",
        )
        resource_revision = _positive_integer(
            metadata.get("resource_revision"),
            "composer_central_issuer_resource_revision",
        )
    if not grant_id:
        raise ComposerAdapterError("composer_central_issuer_grant_required")
    fence = {
        "selector_schema": str(selector["selector_version"]),
        "exact_selector": dict(selector),
        "exact_selector_digest": sha256_text(canonical_json(selector)),
        "route_scope": route_scope,
        "governed_scope_ref": governed_scope,
        "acl_version": acl_version,
        "lifecycle_epoch": lifecycle_epoch,
        "grant_id": grant_id,
        "grant_revision": grant_revision,
        "resource_id": str(selector["resource_id"]),
        "resource_revision": resource_revision,
    }
    _verify_central_fence(fence, selector, metadata, project)
    return fence


def _verify_central_fence(
    fence: Mapping[str, Any],
    selector: Mapping[str, Any],
    metadata: Mapping[str, Any],
    project: Mapping[str, Any],
) -> None:
    plane = str(selector["plane"])
    if str(fence.get("selector_schema", "")) != str(
        selector["selector_version"]
    ):
        raise ComposerAdapterError("composer_central_selector_schema_mismatch")
    route_scope = str(metadata.get("route_scope", ""))
    if route_scope != str(fence["route_scope"]):
        raise ComposerAdapterError("composer_central_route_scope_mismatch")
    governed_scope = str(
        metadata.get("governed_scope_ref")
        or metadata.get("grant_scope_ref")
        or metadata.get("scope_ref")
        or selector.get("scope_ref", "")
    )
    if (
        governed_scope != str(fence["governed_scope_ref"])
        or governed_scope != str(project.get("governed_scope_ref", ""))
    ):
        raise ComposerAdapterError("composer_central_project_scope_mismatch")
    if plane == "artifact":
        actual = {
            "acl_version": metadata.get("grant_acl_version"),
            "lifecycle_epoch": metadata.get(
                "grant_scope_lifecycle_epoch"
            ),
            "grant_id": metadata.get("artifact_grant_id"),
            "grant_revision": metadata.get("artifact_grant_revision"),
            "resource_revision": selector.get("canonical_record_revision"),
        }
    elif plane == "generated":
        actual = {
            "acl_version": metadata.get("expected_acl_version"),
            "lifecycle_epoch": metadata.get(
                "expected_scope_lifecycle_epoch"
            ),
            "grant_id": selector.get("grant_id"),
            "grant_revision": metadata.get("grant_revision"),
            "resource_revision": selector.get("canonical_revision"),
        }
    else:
        actual = {
            "acl_version": metadata.get("acl_version"),
            "lifecycle_epoch": metadata.get("lifecycle_epoch"),
            "grant_id": metadata.get("grant_id"),
            "grant_revision": metadata.get("grant_revision"),
            "resource_revision": metadata.get("resource_revision"),
        }
    if any(
        str(fence[key]) != str(value)
        for key, value in actual.items()
    ):
        raise SourceResolutionError(
            "composer_central_version_fence_stale", category="stale"
        )
    if (
        int(fence["acl_version"])
        != _positive_integer(project.get("acl_version"), "composer_project_acl")
        or int(fence["lifecycle_epoch"])
        != _positive_integer(
            project.get("lifecycle_epoch"), "composer_project_lifecycle"
        )
    ):
        raise SourceResolutionError(
            "composer_central_project_fence_stale", category="stale"
        )


def _central_default_attribution(route_scope: str) -> str:
    if route_scope in {
        "design_thinking",
        "project_context_assets",
        "user_distillation",
        "professional_lens",
        "handbook",
    }:
        return "formal_resource_author"
    return "unattributed_supporting"


def _artifact_authority_class(
    *,
    route_scope: str,
    attribution: str,
    owner_user_id: str,
    principal_user_id: str,
    project_role: str,
) -> str:
    if route_scope in {"user_distillation", "professional_lens", "handbook"}:
        return "handbook_non_authoritative"
    if attribution == "formal_resource_author" and route_scope in {
        "design_thinking",
        "project_context_assets",
    }:
        return "formal_project_resource"
    if (
        attribution in {
            "maintainer_authored_material",
            "authenticated_attachment",
        }
        and owner_user_id == principal_user_id
        and project_role == "maintainer"
    ):
        return "maintainer_authored_material"
    if (
        attribution == "member_self_statement"
        and owner_user_id == principal_user_id
    ):
        return "member_self_statement"
    return "supporting_only"


def _central_authority_class(
    route_scope: str,
    attribution: str,
) -> str:
    if route_scope in {"user_distillation", "professional_lens", "handbook"}:
        return "handbook_non_authoritative"
    if (
        attribution == "formal_resource_author"
        and route_scope in {"design_thinking", "project_context_assets"}
    ):
        return "formal_project_resource"
    return "supporting_only"


def _read_failure_category(result: Mapping[str, Any]) -> str:
    status = str(result.get("status", "")).casefold()
    reason = str(result.get("reason", "")).casefold()
    material = status + ":" + reason
    if any(token in material for token in ("permission", "forbidden", "identity")):
        return "permission_denied"
    if any(token in material for token in ("stale", "revision", "generation")):
        return "stale"
    if "not_found" in material or "missing" in material:
        return "stale"
    return "unavailable"


def _safe_adapter_reason(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    if (
        text
        and len(text) <= 192
        and all(
            character.islower()
            or character.isdigit()
            or character in "_:.-,"
            for character in text
        )
    ):
        return text
    if not text:
        return fallback
    return fallback + ":" + sha256_text(text).removeprefix("sha256:")[:16]


def _assert_no_locator_fields(value: Any) -> None:
    forbidden = {
        "locator",
        "absolute_path",
        "local_absolute_path",
        "workspace_path",
        "path",
    }
    if isinstance(value, Mapping):
        if any(str(key).casefold() in forbidden for key in value):
            raise ComposerAdapterError("composer_authority_locator_forbidden")
        for item in value.values():
            _assert_no_locator_fields(item)
    elif isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        for item in value:
            _assert_no_locator_fields(item)


def _closed_mapping(
    value: Any, fields: frozenset[str], label: str
) -> Mapping[str, Any]:
    result = _mapping(value, label)
    if set(result) != fields:
        raise ComposerAdapterError(label + "_fields_invalid")
    return result


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or any(
        not isinstance(key, str) for key in value
    ):
        raise ComposerAdapterError(label + "_mapping_required")
    return value


def _positive_integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ComposerAdapterError(label + "_positive_integer_required")
    return value


def _sequence(value: Any, maximum: int) -> Sequence[Any]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(
        value, Sequence
    ):
        raise ComposerAdapterError("composer_array_required")
    if len(value) > maximum:
        raise ComposerAdapterError("composer_array_too_many_items")
    return value


__all__ = [
    "ArtifactRegistryHandleSealVerifier",
    "ComposerAdapterError",
    "ComposerSidecarPort",
    "SEALED_AUTHORITY_READ_SCHEMA",
    "SealedAuthoritySourceReader",
    "SidecarAuthorizedSourceHandleIssuer",
    "SidecarArtifactExactReader",
    "SidecarCatalogContextProvider",
    "SidecarCentralExactReader",
    "SidecarPrincipalContext",
    "SidecarProgressExactReader",
    "load_project_context",
    "require_workspace",
]
