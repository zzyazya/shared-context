from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


IRREVERSIBLE_MOJIBAKE_MARKERS = ("\ufffd", "锟斤拷", "ï¿½")


def invalid_text_quality_reason(value: Any, *, path: str = "root") -> str:
    """Return the first irreversible text corruption in a JSON-like value."""

    if isinstance(value, str):
        for marker in IRREVERSIBLE_MOJIBAKE_MARKERS:
            if marker in value:
                return f"mojibake_marker:{path}"
        if any(
            (ord(character) < 32 and character not in "\t\n\r")
            or 0xD800 <= ord(character) <= 0xDFFF
            for character in value
        ):
            return f"invalid_unicode_or_control_character:{path}"
        return ""
    if isinstance(value, Mapping):
        for key, item in value.items():
            reason = invalid_text_quality_reason(
                item,
                path=f"{path}.{key}",
            )
            if reason:
                return reason
        return ""
    if isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        for index, item in enumerate(value):
            reason = invalid_text_quality_reason(
                item,
                path=f"{path}[{index}]",
            )
            if reason:
                return reason
    return ""


def require_clean_canonical_text(value: Any, *, error_prefix: str) -> None:
    reason = invalid_text_quality_reason(value)
    if reason:
        raise ValueError(f"{error_prefix}:{reason}")


__all__ = [
    "IRREVERSIBLE_MOJIBAKE_MARKERS",
    "invalid_text_quality_reason",
    "require_clean_canonical_text",
]
