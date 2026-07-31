from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time

from .agent_identity import canonical_agent_name
from .hook_wire import (
    DEFAULT_HOOK_IPC_TIMEOUT_SECONDS,
    HOOK_LIFECYCLE_PATHS,
    MAX_HOOK_NATIVE_PAYLOAD_BYTES,
    MAX_HOOK_RESPONSE_BYTES,
    NATIVE_HOOK_WIRE_RESULT_SCHEMA,
    NATIVE_HOOK_WIRE_SCHEMA,
    hook_lifecycle,
)


MAX_HTTP_HEADER_BYTES = 16 * 1024


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="shared-context-hook-adapter")
    parser.add_argument("--agent", required=True)
    parser.add_argument("--event", required=True)
    parser.add_argument("--workspace-path", default="")
    parser.add_argument("--home", default="")
    parser.add_argument("--timeout-ms", type=int, default=0)
    parser.add_argument("--print-result", action="store_true")
    args = parser.parse_args(argv)

    observed_order = time.time_ns()
    raw_text = read_bounded_stdin()
    payload = parse_stdin_json(raw_text)
    try:
        result = dispatch_hook(
            agent_name=args.agent,
            native_hook_event=args.event,
            native_payload=payload,
            workspace_path=args.workspace_path,
            observed_order=observed_order,
            home=args.home,
            timeout_seconds=(
                (args.timeout_ms / 1000.0) if args.timeout_ms > 0 else None
            ),
        )
    except Exception as exc:
        result = {
            "schema": "assist_hook_client_result.v1",
            "status": "hook_adapter_error",
            "lifecycle": safe_hook_lifecycle(args.agent, args.event),
            "host_output": fallback_hook_output(args.agent, args.event),
            "host_delivery": "fail_open",
            "sidecar_result": {},
            "endpoint_source": "unresolved",
            "elapsed_ms": 0.0,
            "error_type": type(exc).__name__,
            "error": bounded_string(exc, 320),
            "payload_keys": sorted(str(key) for key in payload),
            "raw_text_included": False,
        }
    if args.print_result:
        result["diagnostic"] = hook_diagnostic_payload(
            args.agent,
            args.event,
            args.workspace_path,
            raw_text,
            payload,
            result,
        )
    output = result if args.print_result else result["host_output"]
    print(json.dumps(output, ensure_ascii=False))
    return 0


def configure_utf8_stdio() -> None:
    """Use the Hook JSON wire encoding instead of the Windows console code page."""

    for stream, errors in (
        (sys.stdin, "replace"),
        (sys.stdout, "backslashreplace"),
        (sys.stderr, "backslashreplace"),
    ):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors=errors)
        except (OSError, ValueError):
            continue


def safe_hook_lifecycle(agent_name: str, native_hook_event: str) -> str:
    try:
        return hook_lifecycle(agent_name, native_hook_event)
    except ValueError:
        return "unsupported"


def dispatch_hook(
    *,
    agent_name: str,
    native_hook_event: str,
    native_payload: dict[str, object],
    workspace_path: str,
    observed_order: int,
    home: str = "",
    timeout_seconds: float | None = None,
) -> dict[str, object]:
    started = time.monotonic()
    agent = canonical_agent_name(agent_name)
    lifecycle = hook_lifecycle(agent, native_hook_event)
    wire_payload = {
        "schema": NATIVE_HOOK_WIRE_SCHEMA,
        "agent_name": agent,
        "native_hook_event": bounded_string(native_hook_event, 160),
        "workspace_path": bounded_string(workspace_path, 4096),
        "observed_order": int(observed_order),
        "native_payload": native_payload,
    }
    endpoint_source = "unresolved"
    error_type = ""
    error = ""
    sidecar_result: dict[str, object] = {}
    try:
        host, port, token = discover_sidecar_endpoint(home)
        endpoint_source = "service_record"
        sidecar_result = post_wire_request(
            host=host,
            port=port,
            token=token,
            lifecycle=lifecycle,
            payload=wire_payload,
            timeout_seconds=hook_ipc_timeout_seconds(timeout_seconds),
        )
        host_output = sidecar_result.get("host_output")
        if not isinstance(host_output, dict):
            raise ValueError("hook_wire_host_output_object_required")
        status = "ok"
        host_delivery = str(sidecar_result.get("host_delivery", ""))
    except Exception as exc:
        host_output = fallback_hook_output(agent, native_hook_event)
        status = "sidecar_unavailable"
        host_delivery = "fail_open"
        error_type = type(exc).__name__
        error = bounded_string(exc, 320)
    return {
        "schema": "assist_hook_client_result.v1",
        "status": status,
        "lifecycle": lifecycle,
        "host_output": host_output,
        "host_delivery": host_delivery,
        "sidecar_result": sidecar_result,
        "endpoint_source": endpoint_source,
        "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
        "error_type": error_type,
        "error": error,
        "payload_keys": sorted(str(key) for key in native_payload),
        "raw_text_included": False,
    }


def discover_sidecar_endpoint(explicit_home: str = "") -> tuple[str, int, str]:
    root = shared_context_home(explicit_home)
    record = read_small_json(
        os.path.join(root, "runtime", "services", "sidecar.json")
    )
    host = loopback_connect_host(str(record.get("host", "")))
    try:
        port = int(record.get("port", 0) or 0)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("sidecar_service_record_port_invalid") from exc
    if port <= 0 or port > 65535:
        raise RuntimeError("sidecar_service_record_endpoint_missing")
    auth = read_small_json(os.path.join(root, "auth.json"))
    token = str(auth.get("token", "")).strip()
    if not token or "\r" in token or "\n" in token:
        raise RuntimeError("sidecar_hook_token_missing")
    return host, port, token


def shared_context_home(explicit_home: str = "") -> str:
    configured = explicit_home or os.environ.get("SHARED_CONTEXT_HOME", "")
    if not configured:
        configured = os.path.join(os.path.expanduser("~"), ".shared-context")
    return os.path.abspath(os.path.expanduser(configured))


def read_small_json(path: str, max_bytes: int = 64 * 1024) -> dict[str, object]:
    try:
        if os.path.getsize(path) > max_bytes:
            raise RuntimeError("sidecar_runtime_file_too_large")
        with open(path, encoding="utf-8-sig") as handle:
            value = json.load(handle)
    except FileNotFoundError as exc:
        raise RuntimeError("sidecar_runtime_file_missing") from exc
    except (OSError, ValueError) as exc:
        raise RuntimeError("sidecar_runtime_file_invalid") from exc
    if not isinstance(value, dict):
        raise RuntimeError("sidecar_runtime_file_object_required")
    return value


def loopback_connect_host(host: str) -> str:
    normalized = str(host or "").strip().strip("[]").casefold()
    if normalized in {"", "0.0.0.0", "*", "localhost", "127.0.0.1"}:
        return "127.0.0.1"
    if normalized in {"::", "::1", "0:0:0:0:0:0:0:1"}:
        return "::1"
    if normalized.startswith("127."):
        return normalized
    raise RuntimeError("sidecar_service_record_not_local")


def hook_ipc_timeout_seconds(explicit_timeout: float | None = None) -> float:
    if explicit_timeout is not None:
        value = float(explicit_timeout)
    else:
        raw = os.environ.get("SHARED_CONTEXT_HOOK_IPC_TIMEOUT_MS", "350")
        try:
            value = int(raw) / 1000.0
        except ValueError:
            value = DEFAULT_HOOK_IPC_TIMEOUT_SECONDS
    return max(0.05, min(2.0, value))


def post_wire_request(
    *,
    host: str,
    port: int,
    token: str,
    lifecycle: str,
    payload: dict[str, object],
    timeout_seconds: float,
) -> dict[str, object]:
    path = HOOK_LIFECYCLE_PATHS.get(lifecycle)
    if not path:
        raise ValueError("hook_lifecycle_invalid")
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(body) > MAX_HOOK_NATIVE_PAYLOAD_BYTES + 64 * 1024:
        raise ValueError("hook_wire_request_too_large")
    host_header = f"[{host}]" if ":" in host else host
    head = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: {host_header}:{port}\r\n"
        f"Authorization: Bearer {token}\r\n"
        "Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    deadline = time.monotonic() + timeout_seconds
    with socket.create_connection((host, int(port)), timeout=timeout_seconds) as connection:
        set_remaining_socket_timeout(connection, deadline)
        connection.sendall(head + body)
        raw_body = read_http_response(connection, deadline)
    value = json.loads(raw_body.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("hook_wire_response_object_required")
    if value.get("schema") != NATIVE_HOOK_WIRE_RESULT_SCHEMA:
        raise ValueError("hook_wire_response_schema_invalid")
    return value


def read_http_response(connection: socket.socket, deadline: float) -> bytes:
    received = bytearray()
    header_end = -1
    while header_end < 0:
        if len(received) > MAX_HTTP_HEADER_BYTES:
            raise ValueError("hook_wire_http_headers_too_large")
        set_remaining_socket_timeout(connection, deadline)
        chunk = connection.recv(4096)
        if not chunk:
            raise ValueError("hook_wire_http_response_incomplete")
        received.extend(chunk)
        header_end = received.find(b"\r\n\r\n")
    raw_headers = bytes(received[:header_end]).decode("iso-8859-1")
    body = bytearray(received[header_end + 4 :])
    lines = raw_headers.split("\r\n")
    status_parts = lines[0].split(" ", 2)
    if len(status_parts) < 2 or not status_parts[1].isdigit():
        raise ValueError("hook_wire_http_status_invalid")
    status_code = int(status_parts[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        headers[name.strip().casefold()] = value.strip()
    if "transfer-encoding" in headers:
        raise ValueError("hook_wire_chunked_response_not_supported")
    try:
        content_length = int(headers.get("content-length", ""))
    except ValueError as exc:
        raise ValueError("hook_wire_content_length_invalid") from exc
    if content_length < 0 or content_length > MAX_HOOK_RESPONSE_BYTES:
        raise ValueError("hook_wire_response_too_large")
    while len(body) < content_length:
        set_remaining_socket_timeout(connection, deadline)
        chunk = connection.recv(min(16 * 1024, content_length - len(body)))
        if not chunk:
            raise ValueError("hook_wire_http_body_incomplete")
        body.extend(chunk)
    if status_code != 200:
        raise RuntimeError(f"sidecar_hook_http_status:{status_code}")
    return bytes(body[:content_length])


def set_remaining_socket_timeout(connection: socket.socket, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("hook_ipc_deadline_exceeded")
    connection.settimeout(remaining)


def read_bounded_stdin() -> str:
    raw = sys.stdin.read(MAX_HOOK_NATIVE_PAYLOAD_BYTES + 1)
    if len(raw.encode("utf-8", errors="replace")) > MAX_HOOK_NATIVE_PAYLOAD_BYTES:
        return json.dumps(
            {
                "stdin_parse_error": "payload_too_large",
                "stdin_length_lower_bound": len(raw),
            }
        )
    return raw


def parse_stdin_json(raw_text: str) -> dict[str, object]:
    if not raw_text.strip():
        return {}
    try:
        payload = json.loads(raw_text)
    except ValueError:
        return {"stdin_parse_error": "invalid_json", "stdin_length": len(raw_text)}
    return (
        utf8_safe_json_value(payload)
        if isinstance(payload, dict)
        else {"stdin_type": type(payload).__name__}
    )

def utf8_safe_json_value(value: object) -> object:
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(value, list):
        return [utf8_safe_json_value(item) for item in value]
    if isinstance(value, dict):
        return {
            str(key).encode("utf-8", errors="replace").decode("utf-8"): utf8_safe_json_value(item)
            for key, item in value.items()
        }
    return value


def fallback_hook_output(
    agent_name: str,
    native_hook_event: str,
) -> dict[str, object]:
    try:
        lifecycle = hook_lifecycle(agent_name, native_hook_event)
    except ValueError:
        return {}
    if lifecycle == "turn_start":
        return {"continue": True}
    return {}


def bounded_string(value: object, limit: int) -> str:
    text = str(value or "")
    return text if len(text) <= limit else text[:limit]


def hook_diagnostic_payload(
    agent_name: str,
    native_hook_event: str,
    workspace_path: str,
    raw_stdin: str,
    payload: dict[str, object],
    result: dict[str, object],
) -> dict[str, object]:
    sidecar_result = result.get("sidecar_result", {})
    governance = (
        sidecar_result.get("governance", {})
        if isinstance(sidecar_result, dict)
        else {}
    )
    return {
        "schema_version": "hook_adapter_diagnostic.v3",
        "agent_name": agent_name,
        "native_hook_event": native_hook_event,
        "workspace_path_arg": workspace_path,
        "stdin_length": len(raw_stdin),
        "payload_keys": sorted(str(key) for key in payload),
        "result_status": str(result.get("status", "")),
        "result_reason": str(result.get("error", "")),
        "error_type": str(result.get("error_type", "")),
        "lifecycle": str(result.get("lifecycle", "")),
        "host_delivery": str(result.get("host_delivery", "")),
        "assist_status": (
            str(sidecar_result.get("assist_status", ""))
            if isinstance(sidecar_result, dict)
            else ""
        ),
        "governance_status": (
            str(governance.get("status", ""))
            if isinstance(governance, dict)
            else ""
        ),
        "does_not_cache_raw_text": True,
    }


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
