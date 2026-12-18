from __future__ import annotations

import os
from pathlib import Path

import orjson

from ..contracts.utils import stable_id

TRANSCRIPT_TAIL_BYTES = 1024 * 1024
TRANSCRIPT_ROOTS = ("antigravity", "antigravity-cli", "antigravity-ide")
USER_REQUEST_END = "</USER_REQUEST>"
USER_REQUEST_START = "<USER_REQUEST>"


def antigravity_turn(
    *, session_id: str, locator: str, prompt: str,
) -> tuple[str, str]:
    if not session_id or not locator or not prompt.strip():
        return "", ""
    try:
        path = Path(locator).expanduser().resolve()
        if not is_conversation_transcript(path, session_id):
            return "", ""
    except (OSError, RuntimeError, ValueError):
        return "", ""

    turn_ref, final = read_turn_tail(path, prompt)
    if final:
        return turn_ref, final
    full_path = path.with_name("transcript_full.jsonl")
    try:
        if full_path.resolve() != full_path:
            return turn_ref, ""
    except (OSError, RuntimeError, ValueError):
        return turn_ref, ""
    full_ref, full_final = read_turn_tail(full_path, prompt)
    if turn_ref and full_ref == turn_ref:
        return turn_ref, full_final
    return turn_ref, ""


def is_conversation_transcript(path: Path, session_id: str) -> bool:
    configured_root = os.environ.get("SHARED_CONTEXT_ANTIGRAVITY_DATA_ROOT")
    roots = (
        [Path(configured_root).expanduser()]
        if configured_root
        else [Path.home() / ".gemini" / name for name in TRANSCRIPT_ROOTS]
    )
    expected = ("brain", session_id, ".system_generated", "logs", "transcript.jsonl")
    for root in roots:
        resolved_root = root.resolve()
        if path.is_relative_to(resolved_root) and path.relative_to(resolved_root).parts == expected:
            return True
    return False


def read_turn_tail(path: Path, prompt: str) -> tuple[str, str]:
    try:
        if not path.is_file():
            return "", ""
        with path.open("rb") as stream:
            offset = max(0, stream.seek(0, os.SEEK_END) - TRANSCRIPT_TAIL_BYTES)
            stream.seek(offset)
            data = stream.read(TRANSCRIPT_TAIL_BYTES)
    except OSError:
        return "", ""
    lines = data.split(b"\n")
    if offset:
        lines = lines[1:]
    if lines and not lines[-1]:
        lines.pop()
    latest_reply = ""
    planner_seen = False
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            record = orjson.loads(line)
        except orjson.JSONDecodeError:
            return "", ""
        if not isinstance(record, dict):
            continue
        kind, source = record.get("type"), record.get("source")
        if kind == "USER_INPUT":
            if source != "USER_EXPLICIT":
                return "", ""
            text = record.get("content")
            if not isinstance(text, str) or visible_prompt(text)[:12_000].strip() != prompt.strip():
                return "", ""
            created_at, index = record.get("created_at"), record.get("step_index")
            if not isinstance(created_at, str) or not created_at or type(index) is not int:
                return "", ""
            return stable_id("agyturn", f"{created_at}:{index}:{prompt}"), latest_reply
        if kind == "PLANNER_RESPONSE" and not planner_seen:
            planner_seen = True
            text = record.get("content")
            truncated = record.get("truncated_fields") or []
            if (
                source == "MODEL"
                and isinstance(text, str)
                and record.get("status", "DONE") == "DONE"
                and not record.get("tool_calls")
                and isinstance(truncated, list)
                and not any(field in truncated for field in ("content", "tool_calls"))
            ):
                latest_reply = text.strip()
    return "", ""


def visible_prompt(text: str) -> str:
    value = text.strip()
    if value.startswith(USER_REQUEST_START) and USER_REQUEST_END in value:
        return value[len(USER_REQUEST_START):].split(USER_REQUEST_END, 1)[0].strip()
    return value
