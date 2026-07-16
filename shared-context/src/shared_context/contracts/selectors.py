from __future__ import annotations

import json
import re
from typing import Any, Mapping

from .models import ResourceManifest
from .utils import sha256_text, to_plain


EXACT_RESOURCE_SELECTOR_VERSION = "exact_resource_selector.v1"
EXACT_RESOURCE_PLANES = frozenset(
    {"generic", "artifact", "generated", "local_generated"}
)
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")


def exact_resource_selector(resource: ResourceManifest) -> dict[str, Any]:
    """Build the closed immutable selector carried from discovery to read."""

    metadata = dict(resource.source.metadata)
    identity_kind = str(metadata.get("identity_kind", ""))
    common = {
        "selector_version": EXACT_RESOURCE_SELECTOR_VERSION,
        "resource_id": resource.resource_id,
    }
    if identity_kind == "canonical_artifact":
        selector = {
            **common,
            "plane": "artifact",
            "canonical_resource_id": str(
                metadata.get("canonical_resource_id", "")
            ),
            "canonical_view_id": str(metadata.get("canonical_view_id", "")),
            "canonical_record_revision": int(
                metadata.get("canonical_record_revision", 0) or 0
            ),
            "canonical_view_revision": int(
                metadata.get("canonical_view_revision", 0) or 0
            ),
            "content_digest": str(metadata.get("full_content_digest", "")),
            "scope_ref": str(metadata.get("governed_scope_ref", "")),
        }
    elif identity_kind == "canonical_generated_asset":
        selector = {
            **common,
            "plane": "generated",
            "canonical_resource_id": str(
                metadata.get("canonical_resource_id", "")
            ),
            "canonical_revision": int(
                metadata.get("exact_canonical_revision", 0) or 0
            ),
            "content_digest": str(
                metadata.get("exact_canonical_content_hash", "")
            ),
            "scope_ref": str(metadata.get("governed_scope_ref", "")),
            "grant_id": str(metadata.get("grant_id", "")),
        }
    elif identity_kind == "local_generated_asset":
        revision_ref = metadata.get("revision_ref", {})
        if not isinstance(revision_ref, Mapping):
            revision_ref = {}
        selector = {
            **common,
            "plane": "local_generated",
            "local_revision": int(revision_ref.get("local_revision", 0) or 0),
            "content_digest": str(
                revision_ref.get("local_content_hash", "")
                or resource.source.last_known_hash
            ),
        }
    else:
        manifest_digest = resource_manifest_digest(resource)
        selector = {
            **common,
            "plane": "generic",
            "manifest_digest": manifest_digest,
            # Reference-only Generic resources may have no independently
            # versioned body.  In that case the closed manifest digest is the
            # exact selected content boundary as well.
            "content_digest": str(resource.source.last_known_hash)
            or manifest_digest,
        }
    return validate_exact_resource_selector(
        selector,
        expected_resource_id=resource.resource_id,
    )


def validate_exact_resource_selector(
    value: Mapping[str, Any],
    *,
    expected_resource_id: str = "",
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("exact_resource_selector_object_required")
    plane = str(value.get("plane", ""))
    if plane not in EXACT_RESOURCE_PLANES:
        raise ValueError("exact_resource_selector_plane_invalid")
    required_by_plane = {
        "generic": {
            "selector_version",
            "plane",
            "resource_id",
            "manifest_digest",
            "content_digest",
        },
        "artifact": {
            "selector_version",
            "plane",
            "resource_id",
            "canonical_resource_id",
            "canonical_view_id",
            "canonical_record_revision",
            "canonical_view_revision",
            "content_digest",
            "scope_ref",
        },
        "generated": {
            "selector_version",
            "plane",
            "resource_id",
            "canonical_resource_id",
            "canonical_revision",
            "content_digest",
            "scope_ref",
            "grant_id",
        },
        "local_generated": {
            "selector_version",
            "plane",
            "resource_id",
            "local_revision",
            "content_digest",
        },
    }
    expected_fields = required_by_plane[plane]
    if set(value) != expected_fields:
        raise ValueError("exact_resource_selector_fields_invalid")
    result = {key: value[key] for key in expected_fields}
    if result["selector_version"] != EXACT_RESOURCE_SELECTOR_VERSION:
        raise ValueError("exact_resource_selector_version_invalid")
    resource_id = str(result["resource_id"])
    if not resource_id or (expected_resource_id and resource_id != expected_resource_id):
        raise ValueError("exact_resource_selector_resource_mismatch")
    result["resource_id"] = resource_id
    digest_fields = {"content_digest"}
    if plane == "generic":
        digest_fields.add("manifest_digest")
    for field in digest_fields:
        digest = str(result[field])
        if not _SHA256.fullmatch(digest):
            raise ValueError(f"exact_resource_selector_{field}_invalid")
        result[field] = digest
    if plane == "artifact":
        if (
            str(result["canonical_view_id"]) != resource_id
            or not resource_id.startswith("cview_")
            or not str(result["canonical_resource_id"]).startswith("cart_")
        ):
            raise ValueError("exact_resource_selector_artifact_identity_invalid")
        for field in ("canonical_record_revision", "canonical_view_revision"):
            result[field] = _positive_int(result[field], field)
        result["canonical_resource_id"] = str(result["canonical_resource_id"])
        result["canonical_view_id"] = str(result["canonical_view_id"])
        result["scope_ref"] = str(result["scope_ref"])
    elif plane == "generated":
        if str(result["canonical_resource_id"]) != resource_id:
            raise ValueError("exact_resource_selector_generated_identity_invalid")
        result["canonical_resource_id"] = resource_id
        result["canonical_revision"] = _positive_int(
            result["canonical_revision"], "canonical_revision"
        )
        result["scope_ref"] = str(result["scope_ref"])
        result["grant_id"] = str(result["grant_id"])
        if bool(result["scope_ref"]) != bool(result["grant_id"]):
            raise ValueError("exact_resource_selector_scope_grant_pair_invalid")
    elif plane == "local_generated":
        result["local_revision"] = _positive_int(
            result["local_revision"], "local_revision"
        )
    return result


def exact_selector_matches_manifest(
    selector: Mapping[str, Any],
    resource: ResourceManifest,
) -> bool:
    try:
        expected = exact_resource_selector(resource)
        actual = validate_exact_resource_selector(
            selector,
            expected_resource_id=resource.resource_id,
        )
    except (TypeError, ValueError):
        return False
    return actual == expected


def resource_manifest_digest(resource: ResourceManifest) -> str:
    encoded = json.dumps(
        to_plain(resource),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256_text(encoded)


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"exact_resource_selector_{field}_invalid")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"exact_resource_selector_{field}_invalid"
        ) from exc
    if parsed < 1:
        raise ValueError(f"exact_resource_selector_{field}_invalid")
    return parsed
