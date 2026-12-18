from __future__ import annotations

import json
import time
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any

from .contracts.auth import bearer_header
from .contracts.paths import ContextPaths
from .hook_wire import NATIVE_HOOK_WIRE_SCHEMA, canonical_hook_event

HOOK_TEXT_LIMIT = 12_000
HOOK_DELIVERY_TIMEOUT = 0.45
HOOK_ENDPOINTS = {"turn_start": "/assist/turn-start", "stop": "/assist/stop"}


def conversation_hook_observation(
    agent: str,
    event: str,
    payload: dict[str, Any],
    workspace_path: str,
) -> tuple[str, dict[str, Any]] | None:
    key = canonical_hook_event(event)
    workspace = workspace_path or payload.get("cwd")
    if not isinstance(workspace, str) or len(workspace) > 4096 or not Path(workspace).is_absolute():
        return None

    if agent == "antigravity" and key == "stop":
        session = payload.get("conversationId")
        root = payload.get("rootConversationId")
        if (
            payload.get("fullyIdle") is not True
            or payload.get("continuationActive") is True
            or (root and root != session)
        ):
            return None
        locator = payload.get("transcriptPath")
        fields = {
            "fullyIdle": True,
            "lastUserInput": bounded_text(payload.get("lastUserInput")),
            "transcriptPath": locator if isinstance(locator, str) and len(locator) <= 4096 else "",
        }
    elif agent == "codemaker" and key in {"userpromptsubmit", "stop"}:
        session = payload.get("session_id")
        turn = payload.get("turn_id")
        if not valid_native_id(turn):
            return None
        text_field = "prompt" if key == "userpromptsubmit" else "last_assistant_message"
        fields = {"turn_id": turn, text_field: bounded_text(payload.get(text_field))}
    else:
        return None

    if not valid_native_id(session):
        return None
    return workspace, {"session_id": session, **fields}


def bounded_text(value: Any) -> str:
    return value[:HOOK_TEXT_LIMIT] if isinstance(value, str) else ""


def valid_native_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


def forward_conversation_hook(
    *,
    home: str,
    agent: str,
    event: str,
    lifecycle: str,
    workspace: str,
    payload: dict[str, Any],
) -> str:
    paths = ContextPaths(Path(home))
    services = paths.runtime / "services"
    try:
        record = json.loads((services / "sidecar.json").read_text(encoding="utf-8"))
        port = record["port"]
        if (
            record.get("mode") != "sidecar"
            or record.get("auth_scope") != "sidecar"
            or Path(record["home"]).resolve() != paths.root
            or type(port) is not int
            or not 1 <= port <= 65535
        ):
            return "sidecar_unavailable"
        auth = json.loads((services / "sidecar-auth" / "auth.json").read_text(encoding="utf-8"))
        token = auth["token"]
        if not isinstance(token, str) or not token.strip():
            return "sidecar_unavailable"

        wire = {
            "schema": NATIVE_HOOK_WIRE_SCHEMA,
            "agent_name": agent,
            "native_hook_event": event,
            "workspace_path": workspace,
            "observed_order": time.time_ns(),
            "native_payload": payload,
        }
        body = json.dumps(wire).encode("utf-8")
        connection = HTTPConnection("127.0.0.1", port=port, timeout=HOOK_DELIVERY_TIMEOUT)
        try:
            connection.request(
                "POST",
                HOOK_ENDPOINTS[lifecycle],
                body=body,
                headers={**bearer_header(token), "Content-Type": "application/json"},
            )
            with connection.getresponse() as response:
                if response.status != 200:
                    return "sidecar_unavailable"
                response_body = json.loads(response.read(65_537))
                status = response_body["governance"]["status"]
                return "forwarded" if status in {"accepted", "duplicate"} else "not_queued"
        finally:
            connection.close()
    except (OSError, HTTPException, ValueError, TypeError, KeyError, AttributeError):
        return "sidecar_unavailable"
