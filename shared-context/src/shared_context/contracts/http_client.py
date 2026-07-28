from __future__ import annotations

import json
import time
from typing import Any
from urllib.request import Request, urlopen

from .auth import bearer_header


DEFAULT_MAX_JSON_RESPONSE_BYTES = 8 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024


def _set_response_socket_timeout(response: Any, timeout_seconds: float) -> None:
    """Apply the remaining wall-clock budget to urllib's underlying socket."""

    try:
        response.fp.raw._sock.settimeout(timeout_seconds)
    except (AttributeError, OSError, ValueError):
        # HTTPResponse exposes this path on CPython. Test doubles and alternate
        # handlers may not; deadline checks still protect each chunk boundary.
        return


def read_json_response(
    response: Any,
    *,
    timeout_seconds: float,
    started_monotonic: float,
    max_bytes: int = DEFAULT_MAX_JSON_RESPONSE_BYTES,
) -> dict[str, Any]:
    """Read one bounded JSON object under a total wall-clock deadline.

    ``urllib``'s timeout is a socket-operation timeout, not a deadline for the
    complete response body. Reapplying the remaining budget before each
    ``read1`` prevents a slowly streamed response from occupying an LLM worker
    and its durable lease indefinitely.
    """

    timeout = float(timeout_seconds)
    limit = int(max_bytes)
    if timeout <= 0:
        raise ValueError("http_response_timeout_required")
    if limit <= 0:
        raise ValueError("http_response_max_bytes_required")

    chunks: list[bytes] = []
    total_bytes = 0
    while True:
        remaining = timeout - (time.monotonic() - started_monotonic)
        if remaining <= 0:
            raise TimeoutError("http_response_deadline_exceeded")
        _set_response_socket_timeout(response, remaining)
        try:
            chunk = response.read1(
                min(_READ_CHUNK_BYTES, limit - total_bytes + 1)
            )
        except TimeoutError as exc:
            raise TimeoutError("http_response_deadline_exceeded") from exc
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > limit:
            raise ValueError("http_response_size_exceeded")
        chunks.append(chunk)

    if time.monotonic() - started_monotonic > timeout:
        raise TimeoutError("http_response_deadline_exceeded")
    decoded = json.loads(b"".join(chunks).decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("http_response_json_object_required")
    return decoded


def post_json(
    url: str,
    payload: dict[str, Any],
    token: str = "",
    timeout: float = 10.0,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        **(bearer_header(token) if token else {}),
        **dict(extra_headers or {}),
    }
    request = Request(url, data=data, headers=headers, method="POST")
    started = time.monotonic()
    with urlopen(request, timeout=timeout) as response:
        return read_json_response(
            response,
            timeout_seconds=timeout,
            started_monotonic=started,
        )


def get_json(
    url: str,
    token: str = "",
    timeout: float = 10.0,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    request = Request(
        url,
        headers={**(bearer_header(token) if token else {}), **dict(extra_headers or {})},
        method="GET",
    )
    started = time.monotonic()
    with urlopen(request, timeout=timeout) as response:
        return read_json_response(
            response,
            timeout_seconds=timeout,
            started_monotonic=started,
        )
