from __future__ import annotations

import json
from dataclasses import dataclass
from ipaddress import ip_address
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from shutil import copyfileobj
from typing import Any, Callable
from urllib.parse import urlsplit

from .auth import AuthManager
from .utils import to_plain

MAX_JSON_REQUEST_BYTES = 8 * 1024 * 1024


def is_server_local_address(peer: str, local: str) -> bool:
    try:
        peer_address = ip_address(peer.split("%", 1)[0])
        local_address = ip_address(local.split("%", 1)[0])
    except ValueError:
        return False
    peer_address = getattr(peer_address, "ipv4_mapped", None) or peer_address
    local_address = getattr(local_address, "ipv4_mapped", None) or local_address
    return peer_address.is_loopback or peer_address == local_address


class RequestEntityTooLarge(ValueError):
    pass


class HttpConflictError(ValueError):
    response_status = "conflict"


@dataclass(frozen=True)
class BinaryFileResponse:
    path: Path
    size: int


class JsonHandler(BaseHTTPRequestHandler):
    server_version = "shared-context-json/1.0"

    def do_GET(self) -> None:  # noqa: N802
        path_only = urlsplit(self.path).path
        stream_get_routes = getattr(self.server, "stream_get_routes", {})
        if path_only in stream_get_routes:
            self._handle(
                lambda payload: stream_get_routes[path_only](self, payload),
                read_json=False,
            )
            return
        route_get = getattr(self.server, "route_get")
        self._handle(lambda payload: route_get(self.path, payload), read_json=False)

    def do_POST(self) -> None:  # noqa: N802
        path_only = urlsplit(self.path).path
        stream_routes = getattr(self.server, "stream_post_routes", {})
        if path_only in stream_routes:
            self._handle(lambda payload: stream_routes[path_only](self, payload), read_json=False)
            return
        route_post = getattr(self.server, "route_post")
        self._handle(lambda payload: route_post(self.path, payload))

    def log_message(self, _format: str, *args: Any) -> None:
        return

    def _is_local_only_path(self) -> bool:
        path_only = urlsplit(self.path).path
        if path_only in getattr(self.server, "local_only_paths", ()):
            return True
        prefixes = getattr(self.server, "local_only_prefixes", ())
        return any(path_only == p or path_only.startswith(p) for p in prefixes)

    def _handle(
        self, callback: Callable[[dict[str, Any]], dict[str, Any] | BinaryFileResponse | None],
        *, read_json: bool = True,
    ) -> None:
        auth: AuthManager = getattr(self.server, "auth_manager")
        if not auth.verify_header(self.headers.get("Authorization", "")):
            self._send({"status": "unauthorized", "reason": "missing_or_invalid_bearer_token"}, HTTPStatus.UNAUTHORIZED)
            return
        if self._is_local_only_path() and not is_server_local_address(
            self.client_address[0], self.connection.getsockname()[0]
        ):
            self._send(
                {"status": "forbidden", "reason": "server_local_control_required"},
                HTTPStatus.FORBIDDEN,
            )
            return
        try:
            payload = self._read_json() if read_json else {}
            principal_factory = getattr(self.server, "principal_factory", None)
            if principal_factory is not None:
                principal = principal_factory(self.path, self.headers)
                if principal is not None:
                    payload["_authenticated_principal"] = to_plain(principal)
            result = callback(payload)
        except RequestEntityTooLarge as exc:
            self._send(
                {
                    "status": "invalid_request",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
        except PermissionError as exc:
            self._send(
                {"status": "unauthorized", "error_type": type(exc).__name__, "error": str(exc)},
                HTTPStatus.UNAUTHORIZED,
            )
        except HttpConflictError as exc:
            self._send(
                {
                    "status": str(
                        getattr(exc, "response_status", "conflict")
                    ),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                HTTPStatus.CONFLICT,
            )
        except (KeyError, ValueError) as exc:
            self._send(
                {"status": "invalid_request", "error_type": type(exc).__name__, "error": str(exc)},
                HTTPStatus.BAD_REQUEST,
            )
        except Exception as exc:
            self._send({"status": "error", "error_type": type(exc).__name__, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            if result is None:
                return
            if isinstance(result, BinaryFileResponse):
                self.connection.settimeout(30)
                try:
                    with result.path.open("rb") as source:
                        self.send_response(HTTPStatus.OK.value)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(result.size))
                        self.end_headers()
                        copyfileobj(source, self.wfile, length=1024 * 1024)
                except (ConnectionError, TimeoutError):
                    self.close_connection = True
                return
            # A control-plane shutdown must not interrupt its own response.
            # Only a successfully serialized and flushed response can trigger
            # the optional server callback.
            self._send(result, HTTPStatus.OK)
            after_response = getattr(self.server, "after_response", None)
            if after_response is not None:
                after_response(self.path, result)

    def _read_json(self) -> dict[str, Any]:
        raw_length = str(self.headers.get("Content-Length", "0") or "0").strip()
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ValueError("content_length_invalid") from exc
        if length < 0:
            raise ValueError("content_length_invalid")
        if length > MAX_JSON_REQUEST_BYTES:
            raise RequestEntityTooLarge("json_request_body_too_large")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _send(self, payload: dict[str, Any], status: HTTPStatus) -> None:
        data = json.dumps(to_plain(payload), ensure_ascii=False).encode("utf-8")
        self.send_response(status.value)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()


