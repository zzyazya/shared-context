from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ArtifactPrincipal:
    user_id: str
    endpoint_id: str

    @property
    def subject(self) -> str:
        return f"user:{self.user_id}:endpoint:{self.endpoint_id}"


@dataclass(frozen=True)
class ArtifactObservation:
    principal: ArtifactPrincipal
    resolver_kind: str
    source_namespace_id: str
    locator: str
    binding_display: str
    source_kind: str = "local_file"


@dataclass(frozen=True)
class ArtifactVersion:
    full_content_digest: str
    bytes_hashed: int
    file_size: int
    mtime_ns: int
    stable_read_proof: str
    file_identity_key: str


@dataclass(frozen=True)
class ArtifactRouteClaim:
    route_scope: str
    claim_type: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ArtifactRouteView:
    """One governed interpretation of an Artifact.

    The Artifact record owns file identity and version.  A view owns the
    route-specific semantics and ACL.  Keeping the two separate prevents a
    workspace-shared route from widening an owner-private route (or vice
    versa) when both observe the same physical file.
    """

    route_scope: str
    scope_ref: str
    projection: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ArtifactHandle:
    local_artifact_id: str
    record_revision: int
    binding_id: str
    full_content_digest: str = ""
    resolution_action: str = "unchanged"


@dataclass(frozen=True)
class ArtifactCommandHandle:
    command_id: str
    command_payload_hash: str
    status: str
    local_artifact_id: str


@dataclass(frozen=True)
class ReadThroughDecision:
    allowed: bool
    reason: str
    canonical_resource_id: str
    canonical_view_id: str
    canonical_view_revision: int
    artifact_view_id: str
    artifact_view_revision: int
    route_scope: str
    governed_scope_ref: str
    grant_scope_ref: str
    binding_id: str
    full_content_digest: str
    grant_id: str
    grant_revision: int
    scope_lifecycle_epoch: int


class ArtifactRegistryError(RuntimeError):
    pass


class ArtifactRecordConflict(ArtifactRegistryError):
    pass


class ArtifactPermissionDenied(ArtifactRegistryError):
    pass


class ArtifactStableReadError(ArtifactRegistryError):
    pass
