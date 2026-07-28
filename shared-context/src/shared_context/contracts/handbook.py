from __future__ import annotations

import re
from typing import Any, Mapping


USER_HANDBOOK_READ_SELECTOR_VERSION = "user_handbook_read_selector.v1"
CENTRAL_USER_HANDBOOK_INDEX_VERSION = "user_collaboration_handbook_index.v11"
LOCAL_USER_HANDBOOK_INDEX_VERSION = "local_user_handbook_index.v6"
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$")
_CONTENT_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")

_CENTRAL_FIELDS = frozenset(
    {
        "selector_version",
        "source",
        "owner_user_id",
        "canonical_resource_id",
        "exact_revision",
        "expected_content_hash",
        "scope_ref",
        "grant_id",
    }
)
_LOCAL_FIELDS = frozenset(
    {
        "selector_version",
        "source",
        "owner_user_id",
        "local_resource_id",
        "local_revision",
        "local_content_hash",
    }
)


def validate_user_handbook_read_selector(
    value: Mapping[str, Any] | Any,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("user_handbook_read_selector_object_required")
    selector = dict(value)
    if selector.get("selector_version") != USER_HANDBOOK_READ_SELECTOR_VERSION:
        raise ValueError("user_handbook_read_selector_version_invalid")
    source = selector.get("source")
    expected_fields = {
        "central": _CENTRAL_FIELDS,
        "local": _LOCAL_FIELDS,
    }.get(source)
    if expected_fields is None:
        raise ValueError("user_handbook_read_selector_source_invalid")
    if set(selector) != expected_fields:
        raise ValueError("user_handbook_read_selector_schema_invalid")
    owner_user_id = str(selector.get("owner_user_id", ""))
    if _SAFE_ID.fullmatch(owner_user_id) is None:
        raise ValueError("user_handbook_read_selector_owner_invalid")
    selector["owner_user_id"] = owner_user_id
    if source == "central":
        canonical_id = str(selector.get("canonical_resource_id", ""))
        revision = selector.get("exact_revision")
        content_hash = str(selector.get("expected_content_hash", ""))
        scope_ref = str(selector.get("scope_ref", ""))
        grant_id = str(selector.get("grant_id", ""))
        if _SAFE_ID.fullmatch(canonical_id) is None:
            raise ValueError("user_handbook_read_selector_canonical_id_invalid")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise ValueError("user_handbook_read_selector_revision_invalid")
        if _CONTENT_HASH.fullmatch(content_hash) is None:
            raise ValueError("user_handbook_read_selector_hash_invalid")
        if bool(scope_ref) != bool(grant_id):
            raise ValueError("user_handbook_read_selector_scope_grant_invalid")
        selector.update(
            {
                "canonical_resource_id": canonical_id,
                "exact_revision": revision,
                "expected_content_hash": content_hash,
                "scope_ref": scope_ref,
                "grant_id": grant_id,
            }
        )
    else:
        local_id = str(selector.get("local_resource_id", ""))
        revision = selector.get("local_revision")
        content_hash = str(selector.get("local_content_hash", ""))
        if _SAFE_ID.fullmatch(local_id) is None:
            raise ValueError("user_handbook_read_selector_local_id_invalid")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise ValueError("user_handbook_read_selector_revision_invalid")
        if _CONTENT_HASH.fullmatch(content_hash) is None:
            raise ValueError("user_handbook_read_selector_hash_invalid")
        selector.update(
            {
                "local_resource_id": local_id,
                "local_revision": revision,
                "local_content_hash": content_hash,
            }
        )
    return selector


__all__ = [
    "CENTRAL_USER_HANDBOOK_INDEX_VERSION",
    "LOCAL_USER_HANDBOOK_INDEX_VERSION",
    "USER_HANDBOOK_READ_SELECTOR_VERSION",
    "validate_user_handbook_read_selector",
]
