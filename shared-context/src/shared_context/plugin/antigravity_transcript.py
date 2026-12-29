from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import orjson

from ..contracts.utils import stable_id
from .artifact_provenance import (
    dedupe_observations,
    normalize_observation_path,
    record_artifact_observations,
)

TRANSCRIPT_TAIL_BYTES = 2 * 1024 * 1024
TRANSCRIPT_ROOTS = ("antigravity", "antigravity-cli", "antigravity-ide")
TRANSCRIPT_FILENAMES = frozenset({"transcript.jsonl", "transcript_full.jsonl"})
USER_REQUEST_END = "</USER_REQUEST>"
USER_REQUEST_START = "<USER_REQUEST>"


def antigravity_data_roots() -> list[Path]:
    configured_root = os.environ.get("SHARED_CONTEXT_ANTIGRAVITY_DATA_ROOT")
    if configured_root:
        return [Path(configured_root).expanduser()]
    return [Path.home() / ".gemini" / name for name in TRANSCRIPT_ROOTS]


def _safe_session_id(session_id: str) -> str:
    clean = str(session_id or "").strip()
    if not clean or "/" in clean or "\\" in clean or clean in {".", ".."}:
        return ""
    return clean


def resolve_antigravity_transcript(session_id: str, locator: str = "") -> Path | None:
    clean_sid = _safe_session_id(session_id)
    if not clean_sid:
        return None
    if locator:
        try:
            candidate = Path(locator).expanduser().resolve()
            if is_conversation_transcript(candidate, clean_sid) and candidate.is_file():
                return candidate
        except (OSError, RuntimeError, ValueError):
            pass
    for root in antigravity_data_roots():
        try:
            resolved_root = root.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        logs_dir = resolved_root / "brain" / clean_sid / ".system_generated" / "logs"
        for filename in ("transcript.jsonl", "transcript_full.jsonl"):
            candidate = logs_dir / filename
            try:
                resolved = candidate.resolve()
                if resolved.is_file() and is_conversation_transcript(resolved, clean_sid):
                    return resolved
            except (OSError, RuntimeError, ValueError):
                continue
    return None


def antigravity_turn(
    *, session_id: str, locator: str, prompt: str,
) -> tuple[str, str]:
    if not session_id or not prompt.strip():
        return "", ""
    path = resolve_antigravity_transcript(session_id, locator)
    if path is None:
        return "", ""

    turn_ref, final = read_turn_tail(path, prompt)
    if final:
        return turn_ref, final
    if path.name == "transcript_full.jsonl":
        return turn_ref, ""
    full_path = path.with_name("transcript_full.jsonl")
    try:
        if not full_path.is_file() or full_path.resolve() != full_path:
            return turn_ref, ""
    except (OSError, RuntimeError, ValueError):
        return turn_ref, ""
    full_ref, full_final = read_turn_tail(full_path, prompt)
    if full_ref and (not turn_ref or full_ref == turn_ref):
        return full_ref, full_final
    return turn_ref, ""


def antigravity_turn_artifact_observations(
    *,
    session_id: str,
    locator: str,
    prompt: str,
    workspace_root: Path | None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    if not session_id or not prompt.strip():
        return []
    path = resolve_antigravity_transcript(session_id, locator)
    if path is None:
        return []
    full_path = path.with_name("transcript_full.jsonl")
    scan_path = full_path if full_path.is_file() else path
    lines = _read_tail_lines(scan_path)
    if not lines:
        return []
    target_prompt = _normalize_prompt_compare(prompt)
    turn_records: list[dict[str, Any]] = []
    matched_user = False
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            record = orjson.loads(line)
        except orjson.JSONDecodeError:
            break
        if not isinstance(record, dict):
            continue
        if record.get("type") == "USER_INPUT":
            if record.get("source") != "USER_EXPLICIT":
                break
            text = record.get("content")
            if isinstance(text, str) and _normalize_prompt_compare(visible_prompt(text)[:12_000]) == target_prompt:
                matched_user = True
            break
        turn_records.append(record)
    if not matched_user:
        return []
    observations: list[dict[str, Any]] = []
    for record in reversed(turn_records):
        timestamp = str(record.get("created_at") or record.get("timestamp") or "")
        for item in record_artifact_observations(record, "antigravity", timestamp):
            normalized = normalize_observation_path(item, workspace_root)
            if normalized:
                observations.append(normalized)
            if len(observations) >= max(1, limit):
                return dedupe_observations(observations)
    return dedupe_observations(observations)


def is_conversation_transcript(path: Path, session_id: str) -> bool:
    clean_sid = _safe_session_id(session_id)
    if not clean_sid:
        return False
    for root in antigravity_data_roots():
        try:
            resolved_root = root.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if not path.is_relative_to(resolved_root):
            continue
        parts = path.relative_to(resolved_root).parts
        if (
            len(parts) == 5
            and parts[0] == "brain"
            and parts[1] == clean_sid
            and parts[2] == ".system_generated"
            and parts[3] == "logs"
            and parts[4] in TRANSCRIPT_FILENAMES
        ):
            return True
    return False


def _read_tail_lines(path: Path) -> list[bytes]:
    try:
        if not path.is_file():
            return []
        with path.open("rb") as stream:
            offset = max(0, stream.seek(0, os.SEEK_END) - TRANSCRIPT_TAIL_BYTES)
            stream.seek(offset)
            data = stream.read(TRANSCRIPT_TAIL_BYTES)
    except OSError:
        return []
    lines = data.split(b"\n")
    if offset:
        lines = lines[1:]
    if lines and not lines[-1]:
        lines.pop()
    return lines


def _normalize_prompt_compare(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def read_turn_tail(path: Path, prompt: str) -> tuple[str, str]:
    lines = _read_tail_lines(path)
    if not lines:
        return "", ""
    target_prompt = _normalize_prompt_compare(prompt)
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
            if not isinstance(text, str) or _normalize_prompt_compare(visible_prompt(text)[:12_000]) != target_prompt:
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
