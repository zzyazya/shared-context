from __future__ import annotations

from .agent_identity import canonical_agent_name


NATIVE_HOOK_WIRE_SCHEMA = "assist_native_hook_wire.v1"
NATIVE_HOOK_WIRE_RESULT_SCHEMA = "assist_native_hook_wire_result.v1"
MAX_HOOK_NATIVE_PAYLOAD_BYTES = 1024 * 1024
MAX_HOOK_RESPONSE_BYTES = 128 * 1024
DEFAULT_HOOK_IPC_TIMEOUT_SECONDS = 0.35

HOST_TURN_START_EVENT_KEYS = {
    "cursor": frozenset({"beforesubmitprompt"}),
    "claude-code": frozenset({"userpromptsubmit"}),
    "codex": frozenset({"sessionstart", "userpromptsubmit"}),
}
STOP_EVENT_KEYS = {"stop"}
SESSION_END_EVENT_KEYS = frozenset({"sessionend"})
OBSERVABLE_EVENT_KEYS = {
    "setup",
    "sessionstart",
    "userpromptexpansion",
    "pretooluse",
    "posttooluse",
    "posttoolusefailure",
    "posttoolbatch",
    "permissionrequest",
    "permissiondenied",
    "precompact",
    "postcompact",
    "afteragentresponse",
    "messagedisplay",
    "afteragentthought",
    "subagentstart",
    "subagentstop",
    "subagentend",
    "taskcreated",
    "taskcompleted",
    "notification",
    "beforeshellexecution",
    "aftershellexecution",
    "beforemcpexecution",
    "aftermcpexecution",
    "beforereadfile",
    "beforetabfileread",
    "afterfileedit",
    "aftertabfileedit",
    "workspaceopen",
    "cwdchanged",
    "instructionsloaded",
    "configchange",
    "teammateidle",
    "worktreeremove",
    "elicitation",
    "elicitationresult",
    "filechanged",
}.union(SESSION_END_EVENT_KEYS)
HOOK_LIFECYCLE_PATHS = {
    "turn_start": "/assist/turn-start",
    "observable_event": "/assist/event",
    "stop": "/assist/stop",
}
NATIVE_HOOK_WIRE_FIELDS = {
    "schema",
    "agent_name",
    "native_hook_event",
    "workspace_path",
    "observed_order",
    "native_payload",
}


def canonical_hook_event(native_hook_event: str) -> str:
    return "".join(ch for ch in str(native_hook_event).casefold() if ch.isalnum())


def hook_lifecycle(agent_name: str, native_hook_event: str) -> str:
    agent = canonical_agent_name(agent_name)
    key = canonical_hook_event(native_hook_event)
    if key in HOST_TURN_START_EVENT_KEYS.get(agent, frozenset()):
        return "turn_start"
    if key in STOP_EVENT_KEYS:
        return "stop"
    if key in OBSERVABLE_EVENT_KEYS:
        return "observable_event"
    raise ValueError("native_hook_event_unsupported")
