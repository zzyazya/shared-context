from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote

from .selectors import validate_exact_resource_selector
from .query import SEARCH_QUERY_MAX_CHARS


DESIGN_MEMBER_READ_CONTRACT_VERSION = "design_member_read.v1"
DESIGN_MEMBER_OPERATIONS = frozenset(
    {"availability", "summary", "search", "line_range", "full_text"}
)
DESIGN_MEMBER_READ_OPERATIONS = frozenset(
    {"summary", "search", "line_range", "full_text"}
)
DESIGN_MEMBER_QUERY_MAX_CHARS = SEARCH_QUERY_MAX_CHARS
DESIGN_MEMBER_CONTENT_MAX_BYTES = 262_144
DESIGN_MEMBER_FAILURE_REASONS = frozenset(
    {
        "design_member_parent_stale",
        "design_member_parent_permission_required",
        "design_member_artifact_not_visible",
        "design_member_artifact_exact_selector_invalid",
        "design_member_artifact_exact_contract_mismatch",
        "design_member_artifact_permission_required",
        "design_member_artifact_binding_stale",
        "design_member_artifact_owner_offline",
        "design_member_artifact_missing",
        "design_member_owner_read_binding_stale",
        "design_member_owner_endpoint_offline",
        "design_member_owner_read_missing",
        "design_member_owner_read_not_authorized",
    }
)

_PARENT_FAILURE_ENVELOPE_FIELDS = frozenset(
    {
        "status",
        "reason",
        "parent_exact_selector",
        "member_canonical_view_id",
        "operation",
        "result",
        "parent_body_read",
    }
)
_RESOLVED_ENVELOPE_FIELDS = frozenset(
    {
        "status",
        "parent_exact_selector",
        "member",
        "artifact_exact_selector",
        "operation",
        "result",
        "parent_body_read",
    }
)
_MEMBER_FIELDS = frozenset(
    {
        "canonical_resource_id",
        "canonical_view_id",
        "full_version_digest",
        "governed_scope_ref",
        "title",
        "document_role",
        "binding_display",
        "module_terms",
    }
)
_FAILURE_RESULT_FIELDS = frozenset(
    {
        "status",
        "availability_state",
        "reason",
        "resource_id",
        "operation",
        "content_loaded",
    }
)
_AVAILABILITY_RESULT_FIELDS = frozenset(
    {
        "status",
        "availability_state",
        "resource_id",
        "operation",
        "available_read_operations",
        "content_loaded",
    }
)
_READ_RESULT_BASE_FIELDS = frozenset(
    {
        "status",
        "availability_state",
        "resource_id",
        "operation",
        "content_hash",
        "content",
        "loaded_mode",
        "source_boundary",
        "content_loaded",
    }
)
_READ_RESULT_FIELDS = {
    "summary": _READ_RESULT_BASE_FIELDS,
    "full_text": _READ_RESULT_BASE_FIELDS,
    "search": _READ_RESULT_BASE_FIELDS
    | frozenset({"query", "matches", "match_count"}),
    "line_range": _READ_RESULT_BASE_FIELDS
    | frozenset({"start_line", "end_line", "line_count", "lines"}),
}
_FAILURE_STATES = {
    "needs_permission": "permission_required",
    "stale": "stale",
    "owner_offline": "owner_offline",
    "missing": "missing",
}
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")


def safe_design_member_binding_display(value: Any) -> str:
    """Return one bounded, unambiguous relative display path or redact it.

    The value is metadata only, but an Agent may still mistake it for a path or
    URI.  Reject traversal, URI/drive schemes, UNC/absolute forms, control
    characters and ambiguous empty/dot segments before the value is disclosed.
    """

    display = str(value or "").strip().replace("\\", "/")
    if not display:
        return ""
    decoded = unquote(display).replace("\\", "/")
    # ``binding_display`` is produced from a local relative path, not a URI.
    # Reject encoded forms instead of leaving downstream Agents to decide how
    # many times to decode them (for example ``%252e%252e``).
    if decoded != display:
        return ""
    if (
        decoded.startswith("/")
        or ":" in decoded
        or any(ord(character) < 32 for character in decoded)
    ):
        return ""
    segments = decoded.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        return ""
    return display[:512]


def validate_design_member_response(
    response: Mapping[str, Any],
    *,
    parent: Mapping[str, Any],
    member_canonical_view_id: str,
    operation: str,
    query: str = "",
    start_line: int = 1,
    line_count: int = 80,
    max_results: int = 20,
) -> bool:
    """Validate the complete closed Design-member response contract.

    This validator is deliberately strict because the result is returned to an
    Agent unchanged.  A denied or availability-only response therefore cannot
    smuggle text through an unrecognized field such as ``matches`` or ``lines``.
    """

    if operation not in DESIGN_MEMBER_OPERATIONS or not isinstance(
        response, Mapping
    ):
        return False
    if (
        response.get("parent_exact_selector") != dict(parent)
        or response.get("operation") != operation
        or response.get("parent_body_read") is not False
    ):
        return False
    nested = response.get("result")
    if not isinstance(nested, Mapping):
        return False
    if (
        nested.get("resource_id") != member_canonical_view_id
        or nested.get("operation") != operation
    ):
        return False

    if set(response) == _PARENT_FAILURE_ENVELOPE_FIELDS:
        if (
            response.get("member_canonical_view_id")
            != member_canonical_view_id
            or response.get("status") not in _FAILURE_STATES
            or response.get("reason") != nested.get("reason")
        ):
            return False
        return _validate_failure_result(nested)

    if set(response) != _RESOLVED_ENVELOPE_FIELDS:
        return False
    if response.get("status") != "ok":
        return False
    member = response.get("member")
    selector_raw = response.get("artifact_exact_selector")
    if not _validate_member(member, member_canonical_view_id):
        return False
    if not isinstance(selector_raw, Mapping):
        return False
    try:
        selector = validate_exact_resource_selector(
            selector_raw,
            expected_resource_id=member_canonical_view_id,
        )
    except (TypeError, ValueError):
        return False
    if (
        dict(selector_raw) != selector
        or selector["plane"] != "artifact"
        or member.get("canonical_resource_id")
        != selector["canonical_resource_id"]
        or member.get("full_version_digest") != selector["content_digest"]
        or member.get("governed_scope_ref") != selector["scope_ref"]
    ):
        return False

    if operation == "availability":
        if nested.get("status") == "available":
            return _validate_availability_result(nested)
        return _validate_failure_result(nested)
    if nested.get("status") != "readable_now":
        return _validate_failure_result(nested)
    return validate_design_member_read_result(
        nested,
        member_canonical_view_id=member_canonical_view_id,
        operation=operation,
        content_digest=str(selector["content_digest"]),
        query=query,
        start_line=start_line,
        line_count=line_count,
        max_results=max_results,
    )


def validate_design_member_read_result(
    result: Mapping[str, Any],
    *,
    member_canonical_view_id: str,
    operation: str,
    content_digest: str,
    query: str = "",
    start_line: int = 1,
    line_count: int = 80,
    max_results: int = 20,
) -> bool:
    if operation not in DESIGN_MEMBER_READ_OPERATIONS:
        return False
    if set(result) != _READ_RESULT_FIELDS[operation]:
        return False
    if (
        result.get("status") != "readable_now"
        or result.get("availability_state") != "available"
        or result.get("resource_id") != member_canonical_view_id
        or result.get("operation") != operation
        or result.get("content_hash") != content_digest
        or _SHA256.fullmatch(str(result.get("content_hash", ""))) is None
        or result.get("loaded_mode") != operation
        or result.get("source_boundary") != "owner_side_read_through"
        or result.get("content_loaded") is not True
        or not isinstance(result.get("content"), str)
        or not _bounded_utf8(
            result.get("content"),
            DESIGN_MEMBER_CONTENT_MAX_BYTES,
        )
    ):
        return False
    if operation == "search":
        return _validate_search_result(
            result,
            query=query,
            max_results=max_results,
        )
    if operation == "line_range":
        return _validate_line_range_result(
            result,
            start_line=start_line,
            line_count=line_count,
        )
    return True


def _validate_failure_result(result: Mapping[str, Any]) -> bool:
    status = str(result.get("status", ""))
    reason = result.get("reason")
    return (
        set(result) == _FAILURE_RESULT_FIELDS
        and status in _FAILURE_STATES
        and result.get("availability_state") == _FAILURE_STATES[status]
        and isinstance(reason, str)
        and reason in DESIGN_MEMBER_FAILURE_REASONS
        and result.get("content_loaded") is False
    )


def _validate_availability_result(result: Mapping[str, Any]) -> bool:
    operations = result.get("available_read_operations")
    return (
        set(result) == _AVAILABILITY_RESULT_FIELDS
        and result.get("status") == "available"
        and result.get("availability_state") == "available"
        and result.get("operation") == "availability"
        and result.get("content_loaded") is False
        and isinstance(operations, list)
        and operations == sorted(set(operations))
        and all(item in DESIGN_MEMBER_READ_OPERATIONS for item in operations)
        and bool(operations)
    )


def _validate_member(value: Any, canonical_view_id: str) -> bool:
    if not isinstance(value, Mapping) or set(value) != _MEMBER_FIELDS:
        return False
    display = value.get("binding_display")
    terms = value.get("module_terms")
    return bool(
        value.get("canonical_view_id") == canonical_view_id
        and isinstance(display, str)
        and safe_design_member_binding_display(display) == display
        and isinstance(value.get("title"), str)
        and len(str(value.get("title", ""))) <= 500
        and isinstance(value.get("document_role"), str)
        and len(str(value.get("document_role", ""))) <= 128
        and isinstance(terms, list)
        and len(terms) <= 12
        and all(isinstance(item, str) and len(item) <= 200 for item in terms)
    )


def _validate_search_result(
    result: Mapping[str, Any],
    *,
    query: str,
    max_results: int,
) -> bool:
    matches = result.get("matches")
    if (
        result.get("query") != query.strip()
        or not isinstance(matches, list)
        or isinstance(result.get("match_count"), bool)
        or result.get("match_count") != len(matches)
        or len(matches) > max_results
    ):
        return False
    normalized: list[tuple[int, str]] = []
    for item in matches:
        if not isinstance(item, Mapping) or set(item) != {
            "line_number",
            "text",
        }:
            return False
        line_number = item.get("line_number")
        text = item.get("text")
        if (
            isinstance(line_number, bool)
            or not isinstance(line_number, int)
            or line_number < 1
            or not isinstance(text, str)
        ):
            return False
        normalized.append((line_number, text))
    expected_content = "\n".join(
        f"{line_number}: {text}" for line_number, text in normalized
    )
    return result.get("content") == expected_content


def _validate_line_range_result(
    result: Mapping[str, Any],
    *,
    start_line: int,
    line_count: int,
) -> bool:
    lines = result.get("lines")
    if (
        result.get("start_line") != start_line
        or not isinstance(lines, list)
        or isinstance(result.get("line_count"), bool)
        or result.get("line_count") != len(lines)
        or len(lines) > line_count
        or isinstance(result.get("end_line"), bool)
        or not isinstance(result.get("end_line"), int)
        or int(result.get("end_line", -1)) < 0
    ):
        return False
    normalized: list[tuple[int, str]] = []
    for offset, item in enumerate(lines):
        if not isinstance(item, Mapping) or set(item) != {
            "line_number",
            "text",
        }:
            return False
        line_number = item.get("line_number")
        text = item.get("text")
        if (
            isinstance(line_number, bool)
            or line_number != start_line + offset
            or not isinstance(text, str)
        ):
            return False
        normalized.append((int(line_number), text))
    if lines and result.get("end_line") != normalized[-1][0]:
        return False
    if not lines and int(result.get("end_line", 0)) >= start_line:
        return False
    expected_content = "\n".join(
        f"{line_number}: {text}" for line_number, text in normalized
    )
    return result.get("content") == expected_content


def _bounded_utf8(value: Any, maximum: int) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return len(value.encode("utf-8")) <= maximum
    except UnicodeEncodeError:
        return False


__all__ = [
    "DESIGN_MEMBER_READ_CONTRACT_VERSION",
    "DESIGN_MEMBER_FAILURE_REASONS",
    "DESIGN_MEMBER_CONTENT_MAX_BYTES",
    "DESIGN_MEMBER_OPERATIONS",
    "DESIGN_MEMBER_QUERY_MAX_CHARS",
    "DESIGN_MEMBER_READ_OPERATIONS",
    "safe_design_member_binding_display",
    "validate_design_member_read_result",
    "validate_design_member_response",
]
