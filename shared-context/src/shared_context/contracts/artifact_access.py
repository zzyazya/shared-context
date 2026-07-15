from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from .utils import sha256_text


def artifact_read_grant_id(
    owner_user_id: str,
    canonical_resource_id: str,
    canonical_view_id: str,
    scope_ref: str,
) -> str:
    """Return the sole deterministic identity for one exact Artifact view grant."""

    if (
        not owner_user_id
        or not canonical_resource_id
        or not canonical_view_id
        or not scope_ref
    ):
        raise ValueError("artifact_read_grant_identity_incomplete")
    return sha256_text(
        "artifact-read-grant.v2:"
        f"{owner_user_id}:{canonical_resource_id}:{canonical_view_id}:{scope_ref}"
    ).replace("sha256:", "agrant_")


def artifact_read_grant_directive_payload(
    *,
    grant_id: str,
    grant_revision: int,
    canonical_resource_id: str,
    canonical_view_id: str,
    canonical_view_revision: int,
    artifact_view_id: str,
    expected_artifact_view_revision: int,
    route_scope: str,
    governed_scope_ref: str,
    source_binding_id: str,
    owner_endpoint_id: str,
    scope_ref: str,
    acl_version: int,
    scope_lifecycle_epoch: int,
    operations: Sequence[str],
    expected_source_binding_revision: int,
    expected_local_record_revision: int,
    expected_full_content_digest: str,
) -> dict[str, Any]:
    normalized_operations = sorted({str(item) for item in operations})
    payload = {
        "grant_id": grant_id,
        "grant_revision": int(grant_revision),
        "canonical_resource_id": canonical_resource_id,
        "canonical_view_id": canonical_view_id,
        "canonical_view_revision": int(canonical_view_revision),
        "artifact_view_id": artifact_view_id,
        "expected_artifact_view_revision": int(
            expected_artifact_view_revision
        ),
        "route_scope": route_scope,
        "governed_scope_ref": governed_scope_ref,
        "source_binding_id": source_binding_id,
        "owner_endpoint_id": owner_endpoint_id,
        "scope_ref": scope_ref,
        "acl_version": int(acl_version),
        "scope_lifecycle_epoch": int(scope_lifecycle_epoch),
        "operations": normalized_operations,
        "expected_source_binding_revision": int(
            expected_source_binding_revision
        ),
        "expected_local_record_revision": int(
            expected_local_record_revision
        ),
        "expected_full_content_digest": expected_full_content_digest,
    }
    if (
        not grant_id
        or int(grant_revision) < 1
        or not canonical_resource_id
        or not canonical_view_id
        or int(canonical_view_revision) < 1
        or not artifact_view_id
        or int(expected_artifact_view_revision) < 1
        or not route_scope
        or not governed_scope_ref
        or not source_binding_id
        or not owner_endpoint_id
        or not scope_ref
        or int(acl_version) < 1
        or int(scope_lifecycle_epoch) < 1
        or not normalized_operations
        or int(expected_source_binding_revision) < 1
        or int(expected_local_record_revision) < 1
        or not expected_full_content_digest.startswith("sha256:")
    ):
        raise ValueError("artifact_read_grant_directive_incomplete")
    return payload


def artifact_read_grant_directive_digest(**values: Any) -> str:
    return sha256_text(_canonical_json(artifact_read_grant_directive_payload(**values)))


def artifact_read_installation_proof_digest(
    proof: Mapping[str, Any],
) -> str:
    """Digest the exact persisted local installation facts.

    This is not an alternate authority.  The authenticated endpoint, current
    central grant and acknowledged central binding remain mandatory.  The
    digest only prevents a loose ``installed=true`` assertion from satisfying
    the installation contract.
    """

    fields = {
        key: proof.get(key)
        for key in (
            "grant_id",
            "grant_revision",
            "canonical_resource_id",
            "canonical_view_id",
            "canonical_view_revision",
            "artifact_view_id",
            "artifact_view_revision",
            "route_scope",
            "governed_scope_ref",
            "source_binding_id",
            "source_binding_revision",
            "local_artifact_id",
            "local_binding_id",
            "local_record_revision",
            "full_content_digest",
            "scope_ref",
            "acl_version",
            "scope_lifecycle_epoch",
            "operations",
            "directive_digest",
            "installation_state",
        )
    }
    return sha256_text(_canonical_json(fields))


def artifact_read_grant_withdrawal_digest(
    *,
    grant_id: str,
    grant_revision: int,
    canonical_resource_id: str,
    canonical_view_id: str,
    canonical_view_revision: int,
    artifact_view_id: str,
    artifact_view_revision: int,
    route_scope: str,
    governed_scope_ref: str,
    scope_ref: str,
    source_binding_id: str,
    owner_endpoint_id: str,
) -> str:
    if (
        not grant_id
        or int(grant_revision) < 1
        or not canonical_resource_id
        or not canonical_view_id
        or int(canonical_view_revision) < 1
        or not artifact_view_id
        or int(artifact_view_revision) < 1
        or not route_scope
        or not governed_scope_ref
        or not scope_ref
        or not source_binding_id
        or not owner_endpoint_id
    ):
        raise ValueError("artifact_read_grant_withdrawal_incomplete")
    return sha256_text(
        _canonical_json(
            {
                "action": "withdraw",
                "grant_id": grant_id,
                "grant_revision": int(grant_revision),
                "canonical_resource_id": canonical_resource_id,
                "canonical_view_id": canonical_view_id,
                "canonical_view_revision": int(canonical_view_revision),
                "artifact_view_id": artifact_view_id,
                "artifact_view_revision": int(artifact_view_revision),
                "route_scope": route_scope,
                "governed_scope_ref": governed_scope_ref,
                "scope_ref": scope_ref,
                "source_binding_id": source_binding_id,
                "owner_endpoint_id": owner_endpoint_id,
            }
        )
    )


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


__all__ = [
    "artifact_read_grant_directive_digest",
    "artifact_read_grant_directive_payload",
    "artifact_read_grant_id",
    "artifact_read_grant_withdrawal_digest",
    "artifact_read_installation_proof_digest",
]
