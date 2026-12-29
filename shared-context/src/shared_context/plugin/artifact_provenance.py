from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from ..agent_identity import canonical_agent_name

PATCH_HEADER = re.compile(r"^\*\*\*\s+(Add|Update|Delete)\s+File:\s+(.+?)\s*$", re.MULTILINE)
MOVE_HEADER = re.compile(r"^\*\*\*\s+Move\s+to:\s+(.+?)\s*$", re.MULTILINE | re.IGNORECASE)
MUTATING_TOOL_NAMES = frozenset(
    {
        "write",
        "edit",
        "multiedit",
        "notebookedit",
        "applypatch",
        "createfile",
        "deletefile",
        "movefile",
        "renamefile",
        "writefile",
        "editfile",
        "writetofile",
        "replacefilecontent",
        "multireplacefilecontent",
    }
)


def transcript_artifact_observations(
    path: Path,
    agent_name: str,
    *,
    start_offset: int = 0,
    history_since_at: str = "",
    workspace_root: Path | None = None,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    observations: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            handle.seek(max(0, int(start_offset or 0)))
            for line in handle:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                timestamp = str(item.get("timestamp") or item.get("created_at") or "")
                if history_since_at and not timestamp_is_recent(timestamp, history_since_at):
                    continue
                for observation in record_artifact_observations(item, agent_name, timestamp):
                    normalized = normalize_observation_path(observation, workspace_root)
                    if normalized:
                        observations.append(normalized)
                    if len(observations) >= max(1, limit):
                        return dedupe_observations(observations)
    except OSError:
        return []
    return dedupe_observations(observations)


def record_artifact_observations(record: dict[str, Any], agent_name: str, timestamp: str = "") -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    canonical_agent = canonical_agent_name(agent_name)
    provenance = (
        "codex_transcript"
        if canonical_agent == "codex"
        else "antigravity_transcript"
        if canonical_agent == "antigravity"
        else "claude_tool_history"
    )

    for value in find_values(record, {"modified_files", "file_paths"}):
        if isinstance(value, list):
            for path in value:
                cleaned = clean_tool_path(path)
                if cleaned and is_design_document_path(cleaned):
                    result.append(observation(cleaned, "modified", provenance, timestamp, agent_name))

    for node in walk_dicts(record):
        tool_name = compact_tool_name(node.get("name") or node.get("tool_name") or node.get("toolName"))
        node_type = str(node.get("type", "")).casefold()
        if tool_name not in MUTATING_TOOL_NAMES and node_type not in {"tool_use", "tooluse"}:
            continue
        tool_input = node.get("input") or node.get("tool_input") or node.get("arguments") or node.get("args")
        if isinstance(tool_input, str):
            parsed = parse_json_object(tool_input)
            if parsed:
                tool_input = parsed
        effective_name = tool_name
        if not effective_name and isinstance(tool_input, dict):
            effective_name = compact_tool_name(tool_input.get("name") or tool_input.get("tool_name"))
        if effective_name not in MUTATING_TOOL_NAMES:
            continue
        if effective_name == "applypatch":
            patch_text = tool_input if isinstance(tool_input, str) else first_string(tool_input, ["patch", "input", "content"])
            result.extend(patch_observations(patch_text, provenance, timestamp, agent_name))
            continue
        if isinstance(tool_input, dict):
            for key in ["file_path", "path", "Path", "TargetFile", "target_file", "AbsolutePath", "new_path", "destination"]:
                cleaned = clean_tool_path(tool_input.get(key))
                if cleaned and is_design_document_path(cleaned):
                    result.append(observation(cleaned, tool_change_kind(effective_name), provenance, timestamp, agent_name))
            for key in ["file_paths", "modified_files", "files"]:
                values = tool_input.get(key)
                if isinstance(values, list):
                    for value in values:
                        cleaned = clean_tool_path(value)
                        if cleaned and is_design_document_path(cleaned):
                            result.append(observation(cleaned, tool_change_kind(effective_name), provenance, timestamp, agent_name))

    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    payload_name = compact_tool_name(payload.get("name") or payload.get("tool_name"))
    if payload_name == "applypatch":
        patch_value = payload.get("arguments") or payload.get("input") or payload.get("patch")
        if isinstance(patch_value, str):
            parsed = parse_json_object(patch_value)
            patch_value = first_string(parsed, ["patch", "input", "content"]) if parsed else patch_value
        result.extend(patch_observations(str(patch_value or ""), provenance, timestamp, agent_name))
    return dedupe_observations(result)


def patch_observations(patch_text: str, provenance: str, timestamp: str, agent_name: str) -> list[dict[str, Any]]:
    kinds = {"add": "created", "update": "modified", "delete": "deleted"}
    result = [
        observation(path.strip(), kinds[action.casefold()], provenance, timestamp, agent_name)
        for action, path in PATCH_HEADER.findall(str(patch_text or ""))
        if is_design_document_path(path.strip())
    ]
    result.extend(
        observation(path.strip(), "modified", provenance, timestamp, agent_name)
        for path in MOVE_HEADER.findall(str(patch_text or ""))
        if is_design_document_path(path.strip())
    )
    return dedupe_observations(result)


def observation(path: str, change_kind: str, provenance: str, timestamp: str, agent_name: str) -> dict[str, Any]:
    return {
        "file_path": path,
        "change_kind": change_kind,
        "provenance": provenance,
        "observed_at": timestamp,
        "agent_name": canonical_agent_name(agent_name),
        "coverage": "transcript_tool_headers_only",
        "patch_content_stored": False,
    }


def normalize_observation_path(observation_value: dict[str, Any], workspace_root: Path | None) -> dict[str, Any]:
    raw = str(observation_value.get("file_path", "")).strip().strip('"').strip("'")
    if not raw or not is_design_document_path(raw):
        return {}
    if workspace_root is None:
        return dict(observation_value)
    root = workspace_root.resolve()
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        relative = candidate.resolve(strict=False).relative_to(root).as_posix()
    except (OSError, ValueError):
        return {}
    return {**observation_value, "relative_path": relative, "file_path": "", "absolute_path_stored": False}


def walk_dicts(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from walk_dicts(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from walk_dicts(nested)


def find_values(value: Any, keys: set[str]) -> Iterable[Any]:
    if isinstance(value, dict):
        for key, nested in value.items():
            if key in keys:
                yield nested
            yield from find_values(nested, keys)
    elif isinstance(value, list):
        for nested in value:
            yield from find_values(nested, keys)


def parse_json_object(value: str) -> dict[str, Any]:
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def first_string(value: Any, keys: list[str]) -> str:
    if not isinstance(value, dict):
        return ""
    for key in keys:
        item = value.get(key)
        if isinstance(item, str) and item:
            return item
    return ""


def compact_tool_name(value: Any) -> str:
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def clean_tool_path(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        try:
            decoded = json.loads(raw)
            if isinstance(decoded, str):
                raw = decoded.strip()
        except ValueError:
            raw = raw.strip('"')
    return raw.strip("'").strip()


def tool_change_kind(tool_name: str) -> str:
    if tool_name in {"write", "createfile", "writefile", "writetofile"}:
        return "created"
    if tool_name == "deletefile":
        return "deleted"
    return "modified"


def is_design_document_path(value: str) -> bool:
    return Path(str(value or "").strip()).suffix.casefold() in {".md", ".mdc"}


def dedupe_observations(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in values:
        path = str(item.get("relative_path") or item.get("file_path") or "").casefold()
        key = (path, str(item.get("change_kind", "")), str(item.get("observed_at", "")))
        if not path or key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result

def timestamp_is_recent(timestamp: str, boundary: str) -> bool:
    if not boundary:
        return True
    try:
        observed = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        minimum = datetime.fromisoformat(str(boundary).replace("Z", "+00:00"))
    except ValueError:
        return False
    if observed.tzinfo is None and minimum.tzinfo is not None:
        observed = observed.replace(tzinfo=minimum.tzinfo)
    if minimum.tzinfo is None and observed.tzinfo is not None:
        minimum = minimum.replace(tzinfo=observed.tzinfo)
    return observed >= minimum
