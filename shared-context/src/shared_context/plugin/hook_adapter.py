from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts.utils import now_iso, stable_id
from .event_definitions import event_default_interval, prepare_event_payload

HOOK_ADAPTER_VERSION = "agent_hooks.v1"
_OBSERVED_ORDER_LOCK = threading.Lock()
_LAST_OBSERVED_ORDER = 0


@dataclass(frozen=True)
class NormalizedAgentHookEvent:
    event_name: str
    workspace_path: str
    activation: str
    min_interval_seconds: int
    payload: dict[str, Any]


TEXT_KEYS = {
    "prompt",
    "text",
    "content",
    "output",
    "compact_summary",
    "summary",
    "reasoning",
    "agent_message",
    "user_message",
}
PATH_KEYS = {
    "cwd",
    "file_path",
    "path",
    "transcript_path",
    "agent_transcript_path",
    "workspace_path",
}
DOC_SUFFIXES = {".md", ".mdc"}


def normalize_agent_hook(
    agent_name: str,
    native_hook_event: str,
    raw_input: dict[str, Any] | None = None,
    workspace_path: str = "",
    observed_order: int | None = None,
) -> list[NormalizedAgentHookEvent]:
    agent = normalize_agent_name(agent_name)
    native_event = (native_hook_event or "").strip()
    payload = raw_input or {}
    workspace = infer_workspace_path(payload, workspace_path)
    common = common_payload(
        agent,
        native_event,
        payload,
        workspace,
        observed_order=observed_order,
    )
    key = canonical_event_key(native_event)
    events: list[NormalizedAgentHookEvent] = []

    def add(event_name: str, extra: dict[str, Any] | None = None, activation: str = "observed_context") -> None:
        body = prepare_event_payload(event_name, {
            **common,
            **(extra or {}),
        })
        events.append(
            NormalizedAgentHookEvent(
                event_name=event_name,
                workspace_path=workspace,
                activation=activation,
                min_interval_seconds=event_default_interval(event_name),
                payload=body,
            )
        )

    if key == "setup":
        add("agent_setup_observed", pick_scalars(payload, ["source", "status", "mode"]))
    elif key in {"userpromptsubmit", "beforesubmitprompt"}:
        add(
            "agent_user_input_observed",
            {
                "input_length_bucket": text_length_bucket(first_text(payload, ["prompt", "text", "input"])),
                "attachment_count": len(payload.get("attachments", []) or []) if isinstance(payload.get("attachments", []), list) else 0,
            },
        )
    elif key == "userpromptexpansion":
        add(
            "agent_prompt_expansion_observed",
            {
                "expansion_length_bucket": text_length_bucket(first_text(payload, ["prompt", "text", "content"])),
                **pick_scalars(payload, ["source", "status"]),
            },
        )
    elif key == "sessionstart":
        add("agent_session_started", {**opaque_conversation_refs(agent, workspace, payload), **pick_scalars(payload, ["composer_mode", "is_background_agent"])})
    elif key == "sessionend":
        add("agent_session_ended", {**opaque_conversation_refs(agent, workspace, payload), **pick_scalars(payload, ["reason", "duration_ms", "final_status"])})
    elif key == "stop":
        add("agent_turn_completed", {**opaque_conversation_refs(agent, workspace, payload), **pick_scalars(payload, ["status", "loop_count", "model"])})
    elif key == "precompact":
        add("agent_conversation_compacting", pick_scalars(payload, ["trigger", "context_usage_percent", "context_tokens", "message_count", "messages_to_compact", "is_first_compaction"]))
    elif key == "postcompact":
        add(
            "agent_conversation_compacted",
            {
                **pick_scalars(payload, ["trigger", "is_first_compaction", "message_count"]),
                "compact_summary_length_bucket": text_length_bucket(payload.get("compact_summary")),
                "compact_summary_available": bool(payload.get("compact_summary")),
            },
        )
    elif key in {"afteragentresponse", "messagedisplay"}:
        add("agent_response_observed", {"response_length_bucket": text_length_bucket(first_text(payload, ["text", "message", "content"]))})
    elif key == "afteragentthought":
        add("agent_thought_observed", {"thought_length_bucket": text_length_bucket(payload.get("text")), **pick_scalars(payload, ["duration_ms"])})
    elif key == "subagentstart":
        add("agent_subagent_started", pick_scalars(payload, ["subagent_type", "description", "model", "is_parallel_worker", "git_branch"]))
    elif key in {"subagentstop", "subagentend"}:
        add(
            "agent_subagent_completed",
            {
                **pick_scalars(payload, ["subagent_type", "status", "duration_ms", "message_count", "tool_call_count", "loop_count"]),
                "summary_length_bucket": text_length_bucket(payload.get("summary")),
                "modified_file_count": len(payload.get("modified_files", []) or []) if isinstance(payload.get("modified_files", []), list) else 0,
            },
        )
        for file_path in extract_file_paths(payload):
            maybe_add_file_events(add, workspace, file_path, native_event)
    elif key == "taskcreated":
        add("agent_task_created", pick_scalars(payload, ["task_id", "description", "model", "is_parallel_worker"]))
    elif key == "taskcompleted":
        add(
            "agent_task_completed",
            {
                **pick_scalars(payload, ["task_id", "status", "duration_ms", "message_count", "tool_call_count"]),
                "summary_length_bucket": text_length_bucket(payload.get("summary")),
                "modified_file_count": len(payload.get("modified_files", []) or []) if isinstance(payload.get("modified_files", []), list) else 0,
            },
        )
        for file_path in extract_file_paths(payload):
            maybe_add_file_events(add, workspace, file_path, native_event)
    elif key in {"posttooluse", "posttoolusefailure", "posttoolbatch", "pretooluse", "permissionrequest"}:
        extra = tool_payload(payload)
        event_name = "agent_tool_failure_observed" if key == "posttoolusefailure" else "agent_tool_use_observed"
        add(event_name, extra)
        if key in {"posttooluse", "posttoolbatch"} and tool_payload_reports_file_mutation(payload):
            for file_path in extract_file_paths(payload):
                maybe_add_file_events(
                    add,
                    workspace,
                    file_path,
                    native_event,
                    change_kind=tool_change_kind(payload),
                    provenance="agent_tool_mutation",
                )
    elif key == "permissiondenied":
        add("agent_permission_denied_observed", tool_payload(payload))
    elif key == "notification":
        add(
            "agent_notification_observed",
            {
                **pick_scalars(payload, ["level", "kind", "title"]),
                "message_length_bucket": text_length_bucket(first_text(payload, ["message", "text", "content"])),
            },
        )
    elif key in {"beforeshellexecution", "aftershellexecution"}:
        add(
            "agent_shell_command_observed",
            {
                "phase": "before" if key.startswith("before") else "after",
                "command_length_bucket": text_length_bucket(payload.get("command")),
                **pick_scalars(payload, ["duration", "sandbox"]),
            },
        )
    elif key in {"beforemcpexecution", "aftermcpexecution"}:
        add(
            "agent_mcp_tool_observed",
            {
                "phase": "before" if key.startswith("before") else "after",
                **pick_scalars(payload, ["tool_name", "duration"]),
                "tool_input_length_bucket": text_length_bucket(payload.get("tool_input")),
                "result_length_bucket": text_length_bucket(payload.get("result_json")),
            },
        )
    elif key in {"beforereadfile", "beforetabfileread"}:
        for file_path in extract_file_paths(payload):
            add_file_event(add, workspace, file_path, native_event, event_name="agent_file_read_observed")
    elif key in {"afterfileedit", "aftertabfileedit"}:
        for file_path in extract_file_paths(payload):
            add_file_event(add, workspace, file_path, native_event, event_name="agent_file_edit_observed")
            maybe_add_document_candidate(
                add,
                workspace,
                file_path,
                native_event,
                change_kind="modified",
                provenance="agent_after_file_edit_hook",
            )
    elif key == "workspaceopen":
        add("workspace_opened", {"workspace_root_count": len(payload.get("workspace_roots", []) or []) if isinstance(payload.get("workspace_roots", []), list) else 0})
    elif key == "cwdchanged":
        add("agent_cwd_changed", pick_scalars(payload, ["old_cwd", "new_cwd", "cwd"]))
    elif key == "instructionsloaded":
        add("agent_instructions_loaded", {"instruction_count": numeric_count(payload, ["instructions", "files", "paths"])})
    elif key == "configchange":
        add("agent_config_change_observed", pick_scalars(payload, ["source", "setting", "operation", "scope"]))
    elif key == "teammateidle":
        add("agent_teammate_idle_observed", pick_scalars(payload, ["teammate_id", "idle_seconds", "session_id"]))
    elif key == "worktreeremove":
        add("agent_worktree_removed", pick_scalars(payload, ["worktree_path", "branch", "status"]))
    elif key == "elicitation":
        add("agent_elicitation_observed", {"prompt_length_bucket": text_length_bucket(first_text(payload, ["prompt", "message", "text"]))})
    elif key == "elicitationresult":
        add(
            "agent_elicitation_result_observed",
            {
                **pick_scalars(payload, ["status", "choice", "selected_option"]),
                "response_length_bucket": text_length_bucket(first_text(payload, ["response", "text", "content"])),
            },
        )
    elif key == "filechanged":
        for file_path in extract_file_paths(payload):
            add_file_event(add, workspace, file_path, native_event, event_name="workspace_file_change_hint")
            maybe_add_document_candidate(
                add,
                workspace,
                file_path,
                native_event,
                provenance="workspace_change_hint_unverified",
            )

    return events


def infer_workspace_path(payload: dict[str, Any], explicit_workspace_path: str = "") -> str:
    if explicit_workspace_path:
        return explicit_workspace_path
    for key in ["workspace_path", "cwd", "project_dir", "current_working_directory"]:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    roots = payload.get("workspace_roots")
    if isinstance(roots, list):
        for item in roots:
            if isinstance(item, str) and item.strip():
                return item
    return "."


def common_payload(
    agent_name: str,
    native_hook_event: str,
    payload: dict[str, Any],
    workspace_path: str,
    *,
    observed_order: int | None = None,
) -> dict[str, Any]:
    return {
        "adapter_version": HOOK_ADAPTER_VERSION,
        "agent_name": agent_name,
        "native_hook_event": native_hook_event,
        "event_source": f"{agent_name}_hook",
        "observed_at": now_iso(),
        "observed_order": (
            int(observed_order)
            if observed_order is not None and int(observed_order) > 0
            else next_observed_order()
        ),
        "workspace_path_hint": workspace_path,
        "native_payload_keys": sorted(str(key) for key in payload.keys()),
        "raw_text_included": False,
        "text_fields_summarized_only": True,
        **opaque_conversation_refs(agent_name, workspace_path, payload),
    }


def opaque_conversation_refs(agent_name: str, workspace_path: str, payload: dict[str, Any]) -> dict[str, Any]:
    session_value = first_scalar(payload, ["session_id", "sessionId", "conversation_id", "conversationId"])
    window_value = first_scalar(payload, ["window_id", "windowId", "conversation_id", "conversationId", "session_id", "sessionId"])
    transcript_value = first_scalar(payload, ["transcript_path", "agent_transcript_path", "transcriptPath"])
    cursor_value = first_scalar(payload, ["last_message_cursor", "message_cursor", "generation_id", "generationId"])
    # A native conversation keeps the same identity when it changes cwd or
    # touches another enabled workspace.  Workspace membership is tracked by
    # WindowActivityTracker and must never participate in the identity hash.
    seed = agent_name
    return {
        "session_id_hash": stable_id("session", f"{seed}:{session_value or window_value or 'unknown'}"),
        "window_id_hash": stable_id("window", f"{seed}:{window_value or session_value or 'default'}"),
        "transcript_ref_id": stable_id("transcript", f"{agent_name}:{transcript_value}") if transcript_value else "",
        "conversation_cursor_hash": stable_id("cursor", f"{agent_name}:{cursor_value}") if cursor_value else "",
        "session_identity_reliable": bool(session_value),
        "window_identity_reliable": bool(window_value or session_value),
        "raw_identifiers_included": False,
    }


def next_observed_order() -> int:
    """Return a high-resolution order with process-local monotonicity.

    SQLite applies it as a stale-write fence.  Wall-clock nanoseconds make
    independently spawned hook processes comparable in normal operation, but
    this is not advertised as a distributed total-order clock.
    """

    global _LAST_OBSERVED_ORDER
    candidate = time.time_ns()
    with _OBSERVED_ORDER_LOCK:
        _LAST_OBSERVED_ORDER = max(candidate, _LAST_OBSERVED_ORDER + 1)
        return _LAST_OBSERVED_ORDER


def first_scalar(payload: dict[str, Any], keys: list[str]) -> str:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value)
    return ""


def normalize_agent_name(agent_name: str) -> str:
    value = (agent_name or "unknown").strip().lower().replace("_", "-")
    aliases = {
        "claude": "claude-code",
        "claudecode": "claude-code",
        "claude_code": "claude-code",
    }
    return aliases.get(value, value)


def canonical_event_key(native_hook_event: str) -> str:
    return "".join(ch for ch in native_hook_event.lower() if ch.isalnum())


def first_text(payload: dict[str, Any], keys: list[str]) -> Any:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def text_length_bucket(value: Any) -> str:
    if not isinstance(value, str) or value == "":
        return "absent"
    length = len(value)
    if length <= 80:
        return "short"
    if length <= 800:
        return "medium"
    if length <= 4000:
        return "long"
    return "very_long"


def pick_scalars(payload: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in keys:
        value = payload.get(key)
        if isinstance(value, (str, int, float, bool)) or value is None:
            result[key] = value
    return result


def numeric_count(payload: dict[str, Any], keys: list[str]) -> int:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return len(value)
        if isinstance(value, dict):
            return len(value)
    return 0


def tool_payload(payload: dict[str, Any]) -> dict[str, Any]:
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, str):
        parsed = parse_json_object(tool_input)
        tool_input_keys = sorted(parsed) if parsed else []
    elif isinstance(tool_input, dict):
        tool_input_keys = sorted(tool_input)
    else:
        tool_input_keys = []
    return {
        **pick_scalars(payload, ["tool_name", "duration", "status"]),
        "tool_input_keys": tool_input_keys,
        "tool_input_length_bucket": text_length_bucket(tool_input),
        "result_length_bucket": text_length_bucket(payload.get("result_json") or payload.get("tool_response")),
    }


def parse_json_object(value: str) -> dict[str, Any]:
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def extract_file_paths(payload: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ["file_path", "path"]:
        value = payload.get(key)
        if isinstance(value, str) and value:
            paths.append(value)
    for key in ["file_paths", "modified_files", "files"]:
        value = payload.get(key)
        if isinstance(value, list):
            paths.extend(item for item in value if isinstance(item, str) and item)
    for key in ["tool_input", "input"]:
        value = payload.get(key)
        nested = parse_json_object(value) if isinstance(value, str) else value if isinstance(value, dict) else {}
        if isinstance(nested, dict):
            for nested_key in ["file_path", "path"]:
                nested_value = nested.get(nested_key)
                if isinstance(nested_value, str) and nested_value:
                    paths.append(nested_value)
    return dedupe(paths)


def dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def add_file_event(
    add: Any,
    workspace_path: str,
    file_path: str,
    native_hook_event: str,
    event_name: str,
) -> None:
    add(
        event_name,
        {
            "file_path": file_path,
            "relative_path": relative_path_hint(workspace_path, file_path),
            "file_suffix": Path(file_path).suffix.lower(),
            "native_file_event": native_hook_event,
        },
    )


def maybe_add_file_events(
    add: Any,
    workspace_path: str,
    file_path: str,
    native_hook_event: str,
    *,
    change_kind: str = "unknown",
    provenance: str = "agent_reported_modified_files",
) -> None:
    add_file_event(add, workspace_path, file_path, native_hook_event, event_name="agent_file_edit_observed")
    maybe_add_document_candidate(
        add,
        workspace_path,
        file_path,
        native_hook_event,
        change_kind=change_kind,
        provenance=provenance,
    )


def maybe_add_document_candidate(
    add: Any,
    workspace_path: str,
    file_path: str,
    native_hook_event: str,
    *,
    change_kind: str = "unknown",
    provenance: str = "agent_hook",
) -> None:
    suffix = Path(file_path).suffix.lower()
    if suffix not in DOC_SUFFIXES:
        return
    add(
        "agent_document_candidate_changed",
        {
            "file_path": file_path,
            "relative_path": relative_path_hint(workspace_path, file_path),
            "file_suffix": suffix,
            "candidate_kind": "markdown_context_candidate",
            "native_file_event": native_hook_event,
            "change_kind": change_kind,
            "agent_change_provenance": provenance,
        },
    )


def tool_payload_reports_file_mutation(payload: dict[str, Any]) -> bool:
    modified = payload.get("modified_files")
    if isinstance(modified, list) and any(isinstance(item, str) and item for item in modified):
        return True
    tool_name = str(payload.get("tool_name") or payload.get("name") or "").casefold()
    if not tool_name:
        nested = payload.get("tool_input")
        if isinstance(nested, str):
            nested = parse_json_object(nested)
        if isinstance(nested, dict):
            tool_name = str(nested.get("tool_name") or nested.get("name") or "").casefold()
    compact = "".join(ch for ch in tool_name if ch.isalnum())
    return compact in {
        "write",
        "edit",
        "multiedit",
        "notebookedit",
        "applypatch",
        "createfile",
        "deletefile",
        "movefile",
        "renamefile",
    }


def tool_change_kind(payload: dict[str, Any]) -> str:
    tool_name = str(payload.get("tool_name") or payload.get("name") or "").casefold()
    compact = "".join(ch for ch in tool_name if ch.isalnum())
    if compact in {"write", "createfile"}:
        return "created"
    if compact in {"deletefile"}:
        return "deleted"
    return "modified"


def relative_path_hint(workspace_path: str, file_path: str) -> str:
    try:
        root = Path(workspace_path).resolve()
        path = Path(file_path).resolve()
        return str(path.relative_to(root))
    except (OSError, ValueError):
        return ""


def no_op_hook_output(native_hook_event: str) -> dict[str, Any]:
    key = canonical_event_key(native_hook_event)
    if key in {"userpromptsubmit", "beforesubmitprompt"}:
        return {"continue": True}
    return {}
