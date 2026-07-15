from __future__ import annotations

from pathlib import Path
from typing import Any

from ...contracts.utils import stable_id
from .models import ArtifactObservation, ArtifactPrincipal


WORKSPACE_FILE_RESOLVER_KIND = "workspace_file"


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
    if not display:
        display = source.relative_to(root).as_posix()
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
