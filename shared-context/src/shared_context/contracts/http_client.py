from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
import math
from http.client import HTTPConnection, HTTPSConnection
import socket
from threading import Event, Lock
import time
from typing import Any, Callable, Iterator
from urllib.request import Request, HTTPHandler, HTTPSHandler, build_opener

from .auth import bearer_header


DEFAULT_MAX_JSON_RESPONSE_BYTES = 8 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024


def _create_service_connection(
    address: tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: Any = None,
) -> socket.socket:
    deadline = (
        time.monotonic() + float(timeout)
        if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT and timeout is not None
        else None
    )
    addresses = socket.getaddrinfo(address[0], address[1], 0, socket.SOCK_STREAM)
    addresses.sort(key=lambda item: item[0] != socket.AF_INET)
    error: OSError | None = None
    for family, kind, protocol, _canonical_name, target in addresses:
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise TimeoutError("http_connect_deadline_exceeded")
        connection = socket.socket(family, kind, protocol)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                connection.settimeout(remaining if deadline is not None else timeout)
            if source_address:
                connection.bind(source_address)
            connection.connect(target)
            return connection
        except OSError as failure:
            error = failure
            connection.close()
    if error is not None:
        raise error
    raise OSError("http_address_resolution_empty")


class _ServiceHTTPConnection(HTTPConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _create_service_connection


class _ServiceHTTPSConnection(HTTPSConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _create_service_connection


class _ServiceHTTPHandler(HTTPHandler):
    def http_open(self, request: Request) -> Any:
        return self.do_open(_ServiceHTTPConnection, request)


class _ServiceHTTPSHandler(HTTPSHandler):
    def https_open(self, request: Request) -> Any:
        return self.do_open(
            _ServiceHTTPSConnection, request,
            context=self._context,
        )


def urlopen(request: Request, *, timeout: float) -> Any:
    return build_opener(_ServiceHTTPHandler(), _ServiceHTTPSHandler()).open(
        request, timeout=timeout
    )


class RequestBudgetExceeded(TimeoutError):
    """One request exhausted or cancelled its shared wall-clock budget."""

    def __init__(self, reason: str) -> None:
        self.reason = str(reason).strip() or "request_budget_exhausted"
        super().__init__(self.reason)


class RequestBudget:
    """Thread-safe absolute deadline shared by one end-to-end request.

    Every serial and parallel authority read receives the same object, so a
    later HTTP operation receives only the time left by earlier work.
    Cancellation is cooperative: queued work is cancelled by the executor and
    running HTTP work observes this object at connect/read boundaries.
    """

    def __init__(
        self,
        deadline_monotonic: float,
        *,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        deadline = float(deadline_monotonic)
        if not math.isfinite(deadline):
            raise ValueError("request_budget_deadline_invalid")
        self.deadline_monotonic = deadline
        self._monotonic = monotonic or time.monotonic
        self._cancelled = Event()
        self._cancel_lock = Lock()
        self._cancel_reason = ""

    @classmethod
    def after_seconds(
        cls,
        timeout_seconds: float,
        *,
        monotonic: Callable[[], float] | None = None,
    ) -> "RequestBudget":
        clock = monotonic or time.monotonic
        timeout = float(timeout_seconds)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("request_budget_timeout_invalid")
        return cls(clock() + timeout, monotonic=clock)

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    @property
    def cancel_reason(self) -> str:
        with self._cancel_lock:
            return self._cancel_reason

    def remaining_seconds(self) -> float:
        if self.cancelled:
            return 0.0
        return max(0.0, self.deadline_monotonic - float(self._monotonic()))

    def cancel(self, reason: str) -> bool:
        selected = str(reason).strip()
        if not selected:
            raise ValueError("request_budget_cancel_reason_required")
        with self._cancel_lock:
            if self._cancelled.is_set():
                return False
            self._cancel_reason = selected
            self._cancelled.set()
            return True

    def raise_if_exhausted(self) -> None:
        if self.cancelled:
            raise RequestBudgetExceeded(
                self.cancel_reason or "request_budget_cancelled"
            )
        if self.remaining_seconds() <= 0:
            self.cancel("request_deadline_exceeded")
            raise RequestBudgetExceeded(self.cancel_reason)

    def bounded_timeout(self, local_timeout_seconds: float) -> float:
        local_timeout = float(local_timeout_seconds)
        if not math.isfinite(local_timeout) or local_timeout <= 0:
            raise ValueError("http_timeout_required")
        self.raise_if_exhausted()
        remaining = min(local_timeout, self.remaining_seconds())
        if remaining <= 0:
            self.raise_if_exhausted()
        return remaining


_CURRENT_REQUEST_BUDGET: ContextVar[RequestBudget | None] = ContextVar(
    "shared_context_request_budget",
    default=None,
)


@contextmanager
def request_budget_scope(budget: RequestBudget) -> Iterator[None]:
    """Make a propagated budget visible to all nested HTTP client calls."""

    if not isinstance(budget, RequestBudget):
        raise TypeError("request_budget_required")
    token = _CURRENT_REQUEST_BUDGET.set(budget)
    try:
        budget.raise_if_exhausted()
        yield
        budget.raise_if_exhausted()
    finally:
        _CURRENT_REQUEST_BUDGET.reset(token)


def current_request_budget() -> RequestBudget | None:
    return _CURRENT_REQUEST_BUDGET.get()


def _effective_budget(explicit: RequestBudget | None) -> RequestBudget | None:
    return explicit if explicit is not None else current_request_budget()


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
    budget: RequestBudget | None = None,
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
        if budget is not None:
            budget.raise_if_exhausted()
            remaining = min(remaining, budget.remaining_seconds())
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

    if budget is not None:
        budget.raise_if_exhausted()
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
    budget: RequestBudget | None = None,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        **(bearer_header(token) if token else {}),
        **dict(extra_headers or {}),
    }
    request = Request(url, data=data, headers=headers, method="POST")
    selected_budget = _effective_budget(budget)
    effective_timeout = (
        selected_budget.bounded_timeout(timeout)
        if selected_budget is not None
        else float(timeout)
    )
    started = time.monotonic()
    with urlopen(request, timeout=effective_timeout) as response:
        return read_json_response(
            response,
            timeout_seconds=effective_timeout,
            started_monotonic=started,
            budget=selected_budget,
        )


def get_json(
    url: str,
    token: str = "",
    timeout: float = 10.0,
    extra_headers: dict[str, str] | None = None,
    budget: RequestBudget | None = None,
) -> dict[str, Any]:
    request = Request(
        url,
        headers={**(bearer_header(token) if token else {}), **dict(extra_headers or {})},
        method="GET",
    )
    selected_budget = _effective_budget(budget)
    effective_timeout = (
        selected_budget.bounded_timeout(timeout)
        if selected_budget is not None
        else float(timeout)
    )
    started = time.monotonic()
    with urlopen(request, timeout=effective_timeout) as response:
        return read_json_response(
            response,
            timeout_seconds=effective_timeout,
            started_monotonic=started,
            budget=selected_budget,
        )


__all__ = [
    "DEFAULT_MAX_JSON_RESPONSE_BYTES",
    "RequestBudget",
    "RequestBudgetExceeded",
    "current_request_budget",
    "get_json",
    "post_json",
    "read_json_response",
    "request_budget_scope",
]
