from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping

from .text_quality import require_clean_canonical_text


MEDIA_HANDOFF_PATH = "/work-intents/media-handoff"
MEDIA_DOWNLOAD_PATH = "/work-intents/media-download"
MEDIA_MAX_BYTES = 256 * 1024 * 1024
MEDIA_TOTAL_BYTES = 512 * 1024 * 1024
MEDIA_CHUNK_BYTES = 1024 * 1024
MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".zip": "application/zip",
}


def validate_media_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("work_intent_media_id_invalid")
    return value


def normalize_media(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > 8:
        raise ValueError("work_intent_media_invalid")
    normalized = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"media_id", "file_name", "size_bytes"}:
            raise ValueError("work_intent_media_invalid")
        media_id = validate_media_id(item["media_id"])
        name, size = item["file_name"], item["size_bytes"]
        if (
            not isinstance(name, str) or not 1 <= len(name) <= 240
            or re.search(r'[/\\:\x00-\x1f]', name)
            or Path(name).suffix.casefold() not in MEDIA_TYPES
            or type(size) is not int or not 1 <= size <= MEDIA_MAX_BYTES
            or media_id in seen
        ):
            raise ValueError("work_intent_media_invalid")
        require_clean_canonical_text(name, error_prefix="work_intent_media_name")
        seen.add(media_id)
        normalized.append({"media_id": media_id, "file_name": name, "size_bytes": size})
    if sum(item["size_bytes"] for item in normalized) > MEDIA_TOTAL_BYTES:
        raise ValueError("work_intent_media_total_limit")
    return normalized


def receive_media(
    stream: BinaryIO,
    root: Path,
    size: int,
    expected_digest: str = "",
    *,
    suffix: str = "",
    verify: Callable[[], None] | None = None,
    deadline: float | None = None,
) -> tuple[str, Path]:
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=root, suffix=".part", delete=False) as output:
            temporary = Path(output.name)
            remaining = size
            while remaining:
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("work_intent_media_timeout")
                chunk = stream.read(min(MEDIA_CHUNK_BYTES, remaining))
                if not chunk:
                    raise ValueError("work_intent_media_incomplete")
                digest.update(chunk)
                output.write(chunk)
                remaining -= len(chunk)
        media_id = digest.hexdigest()
        if expected_digest and media_id != expected_digest:
            raise ValueError("work_intent_media_digest_mismatch")
        if verify is not None:
            verify()
        target = root / (media_id + suffix)
        os.replace(temporary, target)
        return media_id, target
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
