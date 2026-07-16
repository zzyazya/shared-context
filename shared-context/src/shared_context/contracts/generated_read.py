from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .query import SEARCH_QUERY_MAX_CHARS


CANONICAL_GENERATED_EXACT_READ_RESPONSE_VERSION = (
    "canonical_generated_exact_read_response.v1"
)
CANONICAL_GENERATED_READ_OPERATIONS = frozenset(
    {"summary", "search", "line_range", "full_text"}
)
CANONICAL_GENERATED_QUERY_MAX_CHARS = SEARCH_QUERY_MAX_CHARS
CANONICAL_GENERATED_CONTENT_MAX_BYTES = 262_144

_RESPONSE_FIELDS = frozenset(
    {
        "status",
        "canonical_resource_id",
        "resolved_head",
        "resolved_revision",
        "content_hash",
        "scope_ref",
        "grant_id",
        "operation",
        "content",
        "stale_warning",
    }
)
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")


def validate_canonical_generated_exact_read_response(
    response: Mapping[str, Any],
    *,
    canonical_resource_id: str,
    exact_revision: int,
    expected_content_hash: str,
    scope_ref: str,
    grant_id: str,
    operation: str,
) -> bool:
    """Validate the sole central exact-read success response.

    Central errors travel as HTTP errors.  A mapping returned by an adapter is
    therefore accepted only when it is the complete success contract; denied
    or malformed mappings cannot smuggle body text through extra fields.
    """

    if not isinstance(response, Mapping) or set(response) != _RESPONSE_FIELDS:
        return False
    revision = response.get("resolved_revision")
    content = response.get("content")
    if (
        operation not in CANONICAL_GENERATED_READ_OPERATIONS
        or response.get("status") != "readable_now"
        or response.get("canonical_resource_id") != canonical_resource_id
        or response.get("resolved_head") != ""
        or isinstance(revision, bool)
        or revision != exact_revision
        or response.get("content_hash") != expected_content_hash
        or _SHA256.fullmatch(str(response.get("content_hash", ""))) is None
        or response.get("scope_ref") != scope_ref
        or response.get("grant_id") != grant_id
        or response.get("operation") != operation
        or not isinstance(content, str)
        or response.get("stale_warning")
        not in {"", "published_revision_needs_refresh"}
    ):
        return False
    try:
        return len(content.encode("utf-8")) <= CANONICAL_GENERATED_CONTENT_MAX_BYTES
    except UnicodeEncodeError:
        return False


__all__ = [
    "CANONICAL_GENERATED_EXACT_READ_RESPONSE_VERSION",
    "CANONICAL_GENERATED_CONTENT_MAX_BYTES",
    "CANONICAL_GENERATED_QUERY_MAX_CHARS",
    "CANONICAL_GENERATED_READ_OPERATIONS",
    "validate_canonical_generated_exact_read_response",
]
