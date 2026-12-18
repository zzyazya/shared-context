"""Standalone LAN preview for the Shared Context workspace."""

import argparse
import json
import re
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from demo import demo_inbox, workspace
from sources import SOURCES, handoff_source


STATIC = Path(__file__).with_name("static")
ASSETS = {
    "index.html": "text/html",
    "app.js": "text/javascript",
    "icons.js": "text/javascript",
    "styles.css": "text/css",
    "landscape.svg": "image/svg+xml",
    "mark.svg": "image/svg+xml",
    "tracking.png": "image/png",
    "tracking.webm": "video/webm",
    "tracking.html": "text/html",
}


class PreviewHandler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "SharedContextPreview"
    sys_version = ""

    def do_GET(self):
        self.serve_resource(body=True)

    def do_HEAD(self):
        self.serve_resource(body=False)

    def serve_resource(self, *, body):
        try:
            path = urlsplit(self.path).path
        except ValueError:
            self.send_error(400)
            return
        resource = self.server.resources.get(path)
        if resource is None:
            self.send_error(404)
            return
        content_type, data = resource
        size = len(data)
        partial = content_type.startswith("video/") and self.headers.get("Range")
        if partial:
            match = re.fullmatch(r"bytes=(\d{0,16})-(\d{0,16})", partial)
            start, end = match.groups() if match else ("", "")
            first = int(start) if start else max(0, size - int(end or 0))
            last = min(size - 1, int(end)) if start and end else size - 1
            if first > last:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            data = data[first:last + 1]
        self.send_response(206 if partial else 200)
        if content_type.startswith("video/"):
            self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
        self.send_header("Content-Type", content_type if content_type.startswith(("image/", "video/")) else f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'",
        )
        self.end_headers()
        if body:
            self.wfile.write(data)


def make_server(host="127.0.0.1", port=8767):
    resources = {
        "/" + name: (mime, (STATIC / name).read_bytes())
        for name, mime in ASSETS.items()
    }
    resources["/"] = resources["/index.html"]
    resources["/health"] = ("application/json", b'{"status":"ok","mode":"demo"}')
    payload = workspace()
    for project in payload["projects"]:
        originals = SOURCES[project["id"]]
        for item in project["items"]:
            source = originals.get(item["id"])
            if not source or item["kind"] not in {"work", "docs", "designs"}:
                continue
            if item["kind"] == "docs" and item["extra"]:
                continue
            item["source_format"] = source["format"]
            path = f"/api/demo/source/{project['id']}/{item['id']}"
            resources[path] = ("application/json", json.dumps(source, ensure_ascii=False).encode())
    resources["/api/demo"] = ("application/json", json.dumps(payload, ensure_ascii=False).encode())
    inbox = demo_inbox()
    for project_id, items in inbox["projects"].items():
        for item in items:
            source = handoff_source(item)
            item["source_format"] = source["format"]
            item["material_kinds"] = [entry["kind"] for entry in source["materials"]]
            path = f"/api/demo/source/{project_id}/{item['id']}"
            resources[path] = ("application/json", json.dumps(source, ensure_ascii=False).encode())
    resources["/api/demo/inbox"] = ("application/json", json.dumps(inbox, ensure_ascii=False).encode())
    server = ThreadingHTTPServer((host, port), PreviewHandler, bind_and_activate=False)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            server.allow_reuse_address = False
            server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        server.resources = resources
        server.server_bind()
        server.server_activate()
        return server
    except BaseException:
        server.server_close()
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8767)
    args = parser.parse_args()
    with make_server(args.host, args.port) as preview:
        address, bound_port = preview.server_address
        print(f"Shared Context (demo) http://{address}:{bound_port}/", flush=True)
        try:
            preview.serve_forever()
        except KeyboardInterrupt:
            pass
