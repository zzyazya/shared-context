from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable

from .auth import AuthManager
from .utils import to_plain

class JsonHandler(BaseHTTPRequestHandler):
    server_version = "shared-context-json/1.0"

    def do_GET(self) -> None:  # noqa: N802
        route_get = getattr(self.server, "route_get")
        self._handle(lambda payload: route_get(self.path, payload))

    def do_POST(self) -> None:  # noqa: N802
        route_post = getattr(self.server, "route_post")
        self._handle(lambda payload: route_post(self.path, payload))

    def log_message(self, _format: str, *args: Any) -> None:
        return

    def _handle(self, callback: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        auth: AuthManager = getattr(self.server, "auth_manager")
        if not auth.verify_header(self.headers.get("Authorization", "")):
            self._send({"status": "unauthorized", "reason": "missing_or_invalid_bearer_token"}, HTTPStatus.UNAUTHORIZED)
            return
        try:
            payload = self._read_json()
            result = callback(payload)
            self._send(result, HTTPStatus.OK)
        except Exception as exc:
            self._send({"status": "error", "error_type": type(exc).__name__, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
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


