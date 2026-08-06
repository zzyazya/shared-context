from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import re
from typing import Any


SHA256_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,191}$")
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,511}$")
MAX_OUTPUT_TARGET_LENGTH = 256


class AssistDomainError(ValueError):
    """A closed assist-runtime domain contract was violated."""


def require_exact_fields(
    value: Mapping[str, Any],
    expected: set[str] | frozenset[str],
    label: str,
) -> None:
    actual = set(value)
    if actual != set(expected):
        missing = sorted(set(expected) - actual)
        unknown = sorted(actual - set(expected))
        detail = []
        if missing:
            detail.append("missing=" + ",".join(missing))
        if unknown:
            detail.append("unknown=" + ",".join(unknown))
        raise AssistDomainError(
            f"{label}_fields_invalid" + (":" + ";".join(detail) if detail else "")
        )


def require_mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise AssistDomainError(f"{label}_mapping_required")
    if any(not isinstance(key, str) for key in value):
        raise AssistDomainError(f"{label}_string_keys_required")
    return value


def bounded_text(
    value: Any,
    label: str,
    *,
    maximum: int,
    required: bool = False,
) -> str:
    if not isinstance(value, str):
        raise AssistDomainError(f"{label}_string_required")
    normalized = value.strip()
    if required and not normalized:
        raise AssistDomainError(f"{label}_required")
    if len(normalized) > maximum:
        raise AssistDomainError(f"{label}_too_long")
    return normalized


def opaque_id(value: Any, label: str, *, required: bool = True) -> str:
    normalized = bounded_text(value, label, maximum=192, required=required)
    if normalized and ID_PATTERN.fullmatch(normalized) is None:
        raise AssistDomainError(f"{label}_invalid")
    return normalized


def public_project_id(value: Any, *, required: bool = True) -> str:
    """Validate the authoritative Progress printable-Unicode project id."""

    normalized = bounded_text(
        value,
        "project_id",
        maximum=192,
        required=required,
    )
    if normalized != value or (normalized and not normalized.isprintable()):
        raise AssistDomainError("project_id_invalid")
    try:
        encoded = normalized.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AssistDomainError("project_id_invalid") from exc
    if len(encoded) > 192:
        raise AssistDomainError("project_id_too_long")
    return normalized


def workspace_identifier(value: Any, *, required: bool = True) -> str:
    """Validate the authoritative local WorkspaceRecord identifier.

    Workspace ids are produced from real directory names and may therefore
    contain printable Unicode.  Treating them as protocol tokens breaks the
    existing WorkspaceRecord contract for non-ASCII projects.
    """

    normalized = bounded_text(
        value,
        "workspace_id",
        maximum=192,
        required=required,
    )
    if normalized != value or (normalized and not normalized.isprintable()):
        raise AssistDomainError("workspace_id_invalid")
    try:
        encoded = normalized.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AssistDomainError("workspace_id_invalid") from exc
    if len(encoded) > 512:
        raise AssistDomainError("workspace_id_too_long")
    return normalized


def bounded_token(
    value: Any,
    label: str,
    *,
    required: bool = True,
) -> str:
    normalized = bounded_text(value, label, maximum=512, required=required)
    if normalized and TOKEN_PATTERN.fullmatch(normalized) is None:
        raise AssistDomainError(f"{label}_invalid")
    return normalized


def sha256_digest(value: Any, label: str, *, required: bool = True) -> str:
    normalized = bounded_text(value, label, maximum=71, required=required)
    if normalized and SHA256_PATTERN.fullmatch(normalized) is None:
        raise AssistDomainError(f"{label}_invalid")
    return normalized


def positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise AssistDomainError(f"{label}_positive_integer_required")
    return value


def nonnegative_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AssistDomainError(f"{label}_nonnegative_integer_required")
    return value


def boolean(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise AssistDomainError(f"{label}_boolean_required")
    return value


def string_tuple(
    value: Any,
    label: str,
    *,
    maximum_items: int,
    item_maximum: int = 192,
    allow_empty: bool = True,
) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise AssistDomainError(f"{label}_array_required")
    if len(value) > maximum_items:
        raise AssistDomainError(f"{label}_too_many_items")
    items = tuple(
        bounded_text(
            item,
            f"{label}_item",
            maximum=item_maximum,
            required=True,
        )
        for item in value
    )
    if not allow_empty and not items:
        raise AssistDomainError(f"{label}_required")
    if len(set(items)) != len(items):
        raise AssistDomainError(f"{label}_duplicates_forbidden")
    return items


def ensure_json_value(
    value: Any,
    label: str,
    *,
    max_bytes: int = 64_000,
    max_depth: int = 12,
) -> Any:
    _walk_json(value, label=label, depth=0, max_depth=max_depth)
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise AssistDomainError(f"{label}_json_invalid") from exc
    if len(encoded) > max_bytes:
        raise AssistDomainError(f"{label}_too_large")
    return json.loads(encoded.decode("utf-8"))


def json_mapping(
    value: Any,
    label: str,
    *,
    max_bytes: int = 64_000,
    allow_empty: bool = True,
) -> dict[str, Any]:
    mapping = require_mapping(value, label)
    if not allow_empty and not mapping:
        raise AssistDomainError(f"{label}_required")
    normalized = ensure_json_value(mapping, label, max_bytes=max_bytes)
    if not isinstance(normalized, dict):
        raise AssistDomainError(f"{label}_mapping_required")
    return normalized


def _walk_json(value: Any, *, label: str, depth: int, max_depth: int) -> None:
    if depth > max_depth:
        raise AssistDomainError(f"{label}_too_deep")
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if value != value or value in {float("inf"), float("-inf")}:
            raise AssistDomainError(f"{label}_nonfinite_number_forbidden")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise AssistDomainError(f"{label}_string_keys_required")
            _walk_json(item, label=label, depth=depth + 1, max_depth=max_depth)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _walk_json(item, label=label, depth=depth + 1, max_depth=max_depth)
        return
    raise AssistDomainError(f"{label}_json_type_invalid")


__all__ = [
    "AssistDomainError",
    "boolean",
    "bounded_text",
    "bounded_token",
    "ensure_json_value",
    "json_mapping",
    "nonnegative_int",
    "opaque_id",
    "positive_int",
    "public_project_id",
    "require_exact_fields",
    "require_mapping",
    "sha256_digest",
    "string_tuple",
    "workspace_identifier",
]
