from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def utf8_safe_text(value: str) -> str:
    """Replace unpaired Unicode surrogates at external text boundaries.

    Native Agent hooks can occasionally carry a lone UTF-16 surrogate in a
    JSON string.  Python can represent that value, but hashing or persisting
    it as UTF-8 raises ``UnicodeEncodeError``.  Replacing only invalid scalar
    values preserves all valid Unicode while keeping downstream identities
    and JSONL files valid UTF-8.
    """

    return str(value).encode("utf-8", errors="replace").decode("utf-8")


def utf8_safe_json_value(value: Any) -> Any:
    """Recursively normalize an untrusted JSON-compatible value to UTF-8."""

    if isinstance(value, str):
        return utf8_safe_text(value)
    if isinstance(value, list):
        return [utf8_safe_json_value(item) for item in value]
    if isinstance(value, tuple):
        return [utf8_safe_json_value(item) for item in value]
    if isinstance(value, dict):
        return {
            utf8_safe_text(str(key)): utf8_safe_json_value(item)
            for key, item in value.items()
        }
    return value


def make_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


def stable_id(prefix: str, value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, max_bytes: int | None = None) -> str:
    hasher = hashlib.sha256()
    remaining = max_bytes
    with path.open("rb") as handle:
        while True:
            size = 64 * 1024 if remaining is None else min(64 * 1024, remaining)
            if size <= 0:
                break
            chunk = handle.read(size)
            if not chunk:
                break
            hasher.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return "sha256:" + hasher.hexdigest()


def to_plain(value: Any) -> Any:
    if is_dataclass(value):
        return {key: to_plain(item) for key, item in asdict(value).items()}
    if isinstance(value, list):
        return [to_plain(item) for item in value]
    if isinstance(value, tuple):
        return [to_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: to_plain(item) for key, item in value.items()}
    if isinstance(value, Path):
        return str(value)
    return value


def compact_text(text: str, limit: int = 240) -> str:
    normalized = re.sub(r"\s+", " ", text).strip()
    if len(normalized) <= limit:
        return normalized
    return normalized[: max(0, limit - 1)].rstrip() + "..."


def text_summary(text: str, limit: int = 320) -> str:
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(("#", "---", "```")):
            continue
        lines.append(line)
        if len(" ".join(lines)) >= limit:
            break
    return compact_text(" ".join(lines) or text, limit)


def safe_name(value: str, fallback: str = "default") -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value).strip("_")
    return safe or fallback
