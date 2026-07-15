from __future__ import annotations

from .models import ResourceManifest


ARTIFACT_REGISTRY_REQUIRED_REASON = "artifact_registry_command_required"
GENERATED_ASSET_PROPOSAL_REQUIRED_REASON = "generated_asset_proposal_required"
GENERATED_ASSET_OWNER_CONTROL_REQUIRED_REASON = (
    "generated_asset_owner_control_required"
)
GENERATED_ASSET_EXACT_READ_REQUIRED_REASON = (
    "generated_asset_exact_read_required"
)

ARTIFACT_IDENTITY_KINDS = frozenset(
    {"local_artifact", "canonical_artifact"}
)
ARTIFACT_RESOURCE_ID_PREFIXES = ("lart_", "aview_", "cart_", "cview_")
FORBIDDEN_GENERIC_FILE_SOURCE_TYPES = frozenset(
    {"local_file", "owner_local_file"}
)
FORBIDDEN_GENERIC_CONTENT_MODES = frozenset(
    {"source_read", "owner_read_through", "snapshot_authorized"}
)
GENERATED_ASSET_IDENTITY_KINDS = frozenset(
    {"local_generated_asset", "canonical_generated_asset"}
)
GENERATED_ASSET_MANIFEST_KIND = "generated_route_asset"
GENERATED_ASSET_RESOURCE_ID_PREFIX = "canonical_"


def is_artifact_registry_resource_id(resource_id: str) -> bool:
    return str(resource_id).strip().casefold().startswith(
        ARTIFACT_RESOURCE_ID_PREFIXES
    )


def is_artifact_registry_projection(resource: ResourceManifest) -> bool:
    identity_kind = str(
        resource.source.metadata.get("identity_kind", "")
    ).strip().casefold()
    source_type = str(resource.source.source_type).strip().casefold()
    return (
        is_artifact_registry_resource_id(resource.resource_id)
        or identity_kind in ARTIFACT_IDENTITY_KINDS
        or source_type in ARTIFACT_IDENTITY_KINDS
    )


def is_forbidden_generic_file_projection(resource: ResourceManifest) -> bool:
    return (
        not is_artifact_registry_projection(resource)
        and (
            str(resource.source.source_type).strip().casefold()
            in FORBIDDEN_GENERIC_FILE_SOURCE_TYPES
            or str(resource.content_strategy.mode).strip().casefold()
            in FORBIDDEN_GENERIC_CONTENT_MODES
        )
    )


def is_generated_asset_resource_id(resource_id: str) -> bool:
    return str(resource_id).strip().casefold().startswith(
        GENERATED_ASSET_RESOURCE_ID_PREFIX
    )


def is_generated_asset_projection(resource: ResourceManifest) -> bool:
    metadata = resource.source.metadata
    identity_kind = str(metadata.get("identity_kind", "")).strip().casefold()
    manifest_kind = str(metadata.get("manifest_kind", "")).strip().casefold()
    source_type = str(resource.source.source_type).strip().casefold()
    return (
        is_generated_asset_resource_id(resource.resource_id)
        or identity_kind in GENERATED_ASSET_IDENTITY_KINDS
        or manifest_kind == GENERATED_ASSET_MANIFEST_KIND
        or source_type == GENERATED_ASSET_MANIFEST_KIND
    )
