from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from ...contracts.utils import stable_id
from .models import ArtifactObservation, ArtifactPrincipal


WORKSPACE_FILE_RESOLVER_KIND = "workspace_file"
LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY = (
    "local_workspace_artifact_view.v1"
)
CENTRAL_GOVERNED_ARTIFACT_VIEW_AUTHORITY = (
    "central_governed_artifact_view.v1"
)
LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX = "local-workspace-view_"


def local_workspace_artifact_view_ref(workspace_id: str) -> str:
    """Return a local-only view partition that is never a GovernedScope.

    Route 1 needs an ``aview`` for same-machine discovery before a central
    Project fact exists.  The explicit namespace keeps that local use
    boundary distinguishable from opaque central ``scope_*`` authorities.
    """

    workspace_key = str(workspace_id).strip()
    if not workspace_key:
        raise ValueError("local_workspace_artifact_view_workspace_required")
    return stable_id("local-workspace-view", workspace_key)


def is_local_workspace_artifact_view(
    scope_ref: str,
    projection: dict[str, Any],
) -> bool:
    """Validate the closed authority marker for a local-only Route 1 view."""

    if not str(scope_ref).startswith(
        LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX
    ):
        return False
    owner_user_id = str(projection.get("owner_user_id", ""))
    workspace_id = str(projection.get("workspace_id", ""))
    source = projection.get("source", {})
    relative_path = (
        str(source.get("relative_path", ""))
        if isinstance(source, dict)
        else ""
    )
    if (
        not owner_user_id
        or not workspace_id
        or projection.get("space") != "workspace"
        or projection.get("visibility") != "private"
        or projection.get("status") != "private"
    ):
        return False
    metadata = source.get("metadata", {}) if isinstance(source, dict) else {}
    if not isinstance(metadata, dict):
        return False
    local_workspace_id = str(metadata.get("local_workspace_id", ""))
    access = projection.get("access", {})
    strategy = projection.get("content_strategy", {})
    if (
        not isinstance(access, dict)
        or access
        != {
            "discover": [f"user:{owner_user_id}"],
            "read": [f"user:{owner_user_id}"],
            "publish_state": "private",
            "permission_hint": "local_workspace_owner_only",
            "expires_at": "",
        }
        or not isinstance(strategy, dict)
        or strategy.get("mode") != "source_read"
        or strategy.get("allowed_load_modes")
        != ["summary", "search", "line_range", "full_text"]
        or not isinstance(source, dict)
        or source.get("source_type") != "local_artifact"
        or not str(source.get("owner_endpoint_id", ""))
        or not is_safe_workspace_relative_path(
            relative_path,
            str(source.get("path_display", "")),
        )
        or str(source.get("locator", ""))
    ):
        return False
    return bool(
        metadata.get("artifact_view_authority")
        == LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY
        and local_workspace_id == workspace_id
        and str(scope_ref)
        == local_workspace_artifact_view_ref(local_workspace_id)
        and metadata.get("local_workspace_view_ref") == scope_ref
        and not str(metadata.get("governed_view_scope_ref", ""))
        and metadata.get("identity_kind") == "local_artifact"
        and str(metadata.get("local_artifact_id", ""))
        and not str(metadata.get("grant_scope_ref", ""))
        and int(metadata.get("grant_acl_version", 0) or 0) == 0
        and int(
            metadata.get("grant_scope_lifecycle_epoch", 0) or 0
        )
        == 0
    )


def is_safe_workspace_relative_path(
    relative_path: str,
    path_display: str,
) -> bool:
    normalized = str(relative_path).replace("\\", "/")
    display = str(path_display).replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    return bool(
        normalized
        and display == normalized
        and not PurePosixPath(normalized).is_absolute()
        and not Path(str(relative_path)).is_absolute()
        and ".." not in parts
    )


def workspace_file_namespace(principal: ArtifactPrincipal) -> str:
    """Return the endpoint filesystem namespace used by every Route.

    Workspace ids and repository fingerprints describe governance/project
    context, not physical file identity.  They therefore must not participate
    in the binding namespace.  The principal is already part of the registry
    lookup key; including the endpoint here makes the namespace self-describing
    without coupling it to any Route or workspace registration.
    """

    if not principal.endpoint_id:
        raise ValueError("workspace_file_namespace_endpoint_required")
    return stable_id("workspace-file-namespace", principal.endpoint_id)


def workspace_file_observation(
    *,
    principal: ArtifactPrincipal,
    workspace_root: Path,
    path: Path,
    binding_display: str,
) -> ArtifactObservation:
    root = Path(workspace_root).expanduser().resolve()
    source = Path(path).expanduser().resolve()
    try:
        source.relative_to(root)
    except ValueError as exc:
        raise ValueError("workspace_file_outside_workspace") from exc
    display = str(binding_display).replace("\\", "/").strip("/")
    canonical_display = source.relative_to(root).as_posix()
    if not display:
        display = canonical_display
    if display != canonical_display:
        raise ValueError("workspace_file_binding_display_mismatch")
    return ArtifactObservation(
        principal=principal,
        resolver_kind=WORKSPACE_FILE_RESOLVER_KIND,
        source_namespace_id=workspace_file_namespace(principal),
        locator=str(source),
        binding_display=display,
        source_kind="local_file",
    )


def workspace_file_observation_payload(
    *,
    principal: ArtifactPrincipal,
    workspace_root: Path,
    path: Path,
    binding_display: str,
) -> dict[str, Any]:
    observation = workspace_file_observation(
        principal=principal,
        workspace_root=workspace_root,
        path=path,
        binding_display=binding_display,
    )
    return {
        "principal_user_id": observation.principal.user_id,
        "principal_endpoint_id": observation.principal.endpoint_id,
        "resolver_kind": observation.resolver_kind,
        "source_namespace_id": observation.source_namespace_id,
        "locator": observation.locator,
        "binding_display": observation.binding_display,
        "source_kind": observation.source_kind,
    }


def workspace_file_canonical_key(
    repo_fingerprint: str,
    binding_display: str,
) -> str:
    """Canonical base identity shared by every semantic Route view."""

    repository = str(repo_fingerprint).strip()
    display = str(binding_display).replace("\\", "/").strip("/")
    if not repository or not display:
        raise ValueError("workspace_file_canonical_identity_required")
    return stable_id(
        "artifact_base_key",
        f"workspace-file:{repository}:{display}",
    )
