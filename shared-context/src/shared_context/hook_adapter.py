from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .agent_identity import canonical_agent_name
from .contracts.llm_transport import is_internal_llm_call
from .contracts.paths import ContextPaths
from .conversation_hook_transport import (
    conversation_hook_observation,
    forward_conversation_hook,
    valid_native_id,
)
from .hook_admission import claim_conversation_instruction, classify_hook
from .hook_wire import (
    MAX_HOOK_NATIVE_PAYLOAD_BYTES,
    canonical_hook_event,
    hook_lifecycle,
)
from .plugin.collaboration_state import CollaborationLocalStore


LOCAL_SEMANTIC_ADMISSION_CONTRACT = (
    "[shared-context semantic admission]\n"
    "Judge from the full conversation, not keywords. Call consult_context ONLY when "
    "shared project rules, design history, or teammates' proven workflows/playbooks and "
    "pitfalls may help (no teammate name needed; or get_module_brief when onboarding a "
    "module; or shared_context_help when asked what shared-context can do, switching accounts, "
    "or diagnosing/clearing local cache). Skip self-contained or purely local trivial work. "
    "Shared context is advisory, never a development approval gate: after no match, error, "
    "timeout, or workspace-not-enabled, continue already-authorized local reading, coding, and "
    "testing without asking again; disclose only a required shared-fact gap. Explicit "
    "context/tool vetoes win. Answer in plain human language; never expose internal IDs or tool "
    "internals, but when shared context actually helped, add a brief 1-3 line credit noting the "
    "reused team rule/design/teammate workflow."
)
HIGH_CONFIDENCE_WORK_STATE_CONTRACT = (
    "[shared-context work-state gate]\n"
    "Confirm from the full conversation whether this asks about governed project state "
    "(status, dependencies, blockers, verification, or completion). Skip for unrelated "
    "local work. If governed, call consult_context(domains=['work_state']) first: "
    "use mode='consult' for read-only status, or mode='verify' with completion_claims "
    "only when work is actually done and ready to claim. Do not treat local files/Git as "
    "missing central authority; after empty/error/workspace-not-enabled, continue authorized "
    "local work and disclose only the shared-fact gap. Hide internal IDs and narration."
)
ANTIGRAVITY_INSTRUCTION_REVISION = "antigravity_semantic_admission.v1"
ANTIGRAVITY_INSTRUCTION = (
    LOCAL_SEMANTIC_ADMISSION_CONTRACT
    + "\nApply this guidance to later turns in the same conversation. If the user "
    "pauses shared-context, keep it paused until an explicit request to use it again."
)


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="shared-context-hook-adapter")
    parser.add_argument("--agent", required=True)
    parser.add_argument("--event", required=True)
    parser.add_argument("--workspace-path", default="")
    parser.add_argument("--home", default="")
    parser.add_argument("--print-result", action="store_true")
    args = parser.parse_args(argv)

    raw_text = read_bounded_stdin()
    payload = parse_stdin_json(raw_text)
    try:
        result = dispatch_hook(
            agent_name=args.agent,
            native_hook_event=args.event,
            native_payload=payload,
            workspace_path=args.workspace_path,
            home=args.home,
        )
    except Exception as exc:
        result = {
            "schema": "assist_hook_client_result.v1",
            "status": "hook_adapter_error",
            "lifecycle": safe_hook_lifecycle(args.agent, args.event),
            "host_output": fallback_hook_output(args.agent, args.event),
            "host_delivery": "fail_open",
            "endpoint_source": "not_contacted",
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
    home: str = "",
) -> dict[str, object]:
    started = time.monotonic()
    agent = canonical_agent_name(agent_name)
    lifecycle = hook_lifecycle(agent, native_hook_event)
    if is_internal_llm_call():
        return {
            "schema": "assist_hook_client_result.v1",
            "status": "local_no_op",
            "lifecycle": lifecycle,
            "host_output": {},
            "host_delivery": "local_gate_no_op",
            "endpoint_source": "not_contacted",
            "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
            "error_type": "",
            "error": "",
            "payload_keys": sorted(str(key) for key in native_payload),
            "raw_text_included": False,
            "admission_state": "suppressed",
            "admission_reason": "internal_llm_call_suppressed",
            "semantic_hint": "none",
        }
    runtime_home = shared_context_home(home)
    _record_hook_session_anchor(
        runtime_home=runtime_home,
        agent=agent,
        native_payload=native_payload,
        workspace_path=workspace_path,
    )
    if agent == "antigravity" and canonical_hook_event(native_hook_event) == "preinvocation":
        host_output, admission_state, admission_reason = antigravity_pre_invocation(
            native_payload, workspace_path, runtime_home,
        )
        semantic_hint = "none"
    else:
        admission = classify_hook(
            agent_name=agent,
            native_hook_event=native_hook_event,
            native_payload=native_payload,
            workspace_path=workspace_path,
            home=runtime_home,
        )
        admission_state = admission.state
        admission_reason = admission.reason
        semantic_hint = admission.semantic_hint
        host_output = local_gate_output(
            agent,
            native_hook_event,
            admission_state=admission_state,
            admission_reason=admission_reason,
            semantic_hint=semantic_hint,
        )
        if canonical_hook_event(native_hook_event) == "userpromptsubmit":
            host_output = _attach_pending_collaboration_context(
                runtime_home=runtime_home,
                agent=agent,
                native_hook_event=native_hook_event,
                native_payload=native_payload,
                workspace_path=workspace_path,
                host_output=host_output,
            )
    observation_result = "not_applicable"
    observation = conversation_hook_observation(
        agent, native_hook_event, native_payload, workspace_path,
    )
    if observation is not None:
        workspace, fields = observation
        observation_result = forward_conversation_hook(
            home=runtime_home,
            agent=agent,
            event=native_hook_event,
            lifecycle=lifecycle,
            workspace=workspace,
            payload=fields,
        )
    contract_injected = "hookSpecificOutput" in host_output or "injectSteps" in host_output
    return {
        "schema": "assist_hook_client_result.v1",
        "status": (
            "local_contract_injected" if contract_injected else "local_no_op"
        ),
        "lifecycle": lifecycle,
        "host_output": host_output,
        "host_delivery": (
            "injected_local_contract"
            if contract_injected
            else "local_gate_no_op"
        ),
        "endpoint_source": "local_sidecar" if observation is not None else "not_contacted",
        **({"observation_delivery": observation_result} if observation is not None else {}),
        "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
        "error_type": "",
        "error": "",
        "payload_keys": sorted(str(key) for key in native_payload),
        "raw_text_included": False,
        "admission_state": admission_state,
        "admission_reason": admission_reason,
        "semantic_hint": semantic_hint,
    }


def _extract_hook_session_fields(
    payload: dict[str, object],
    workspace_path: str,
) -> tuple[str, str, str]:
    session_id = ""
    for key in ("conversationId", "session_id", "sessionId", "thread_id", "threadId"):
        raw = payload.get(key)
        if isinstance(raw, str) and valid_native_id(raw):
            session_id = raw.strip()
            break
    ws = workspace_path or (payload.get("cwd") if isinstance(payload.get("cwd"), str) else "")
    transcript = ""
    for key in ("transcriptPath", "transcript_path", "agent_transcript_path"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            transcript = raw.strip()
            break
    return session_id, str(ws or "").strip(), transcript


def _record_hook_session_anchor(
    *,
    runtime_home: str,
    agent: str,
    native_payload: dict[str, object],
    workspace_path: str,
) -> None:
    session_id, ws, transcript = _extract_hook_session_fields(native_payload, workspace_path)
    if not session_id:
        return
    try:
        CollaborationLocalStore(ContextPaths(Path(runtime_home))).record_active_session(
            agent=agent,
            session_id=session_id,
            workspace_path=ws,
            transcript_path=transcript,
        )
    except Exception:
        return


def _attach_pending_collaboration_context(
    *,
    runtime_home: str,
    agent: str,
    native_hook_event: str,
    native_payload: dict[str, object],
    workspace_path: str,
    host_output: dict[str, object],
) -> dict[str, object]:
    session_id, ws, _ = _extract_hook_session_fields(native_payload, workspace_path)
    if not session_id and not ws:
        return host_output
    try:
        claimed = CollaborationLocalStore(ContextPaths(Path(runtime_home))).claim_session_injections(
            agent=agent,
            session_id=session_id,
            workspace_path=ws,
        )
    except Exception:
        return host_output
    if not claimed:
        return host_output
    reply_block = "\n\n".join(str(item.get("prompt_text") or "").strip() for item in claimed if item.get("prompt_text"))
    if not reply_block:
        return host_output
    updated = dict(host_output)
    updated.setdefault("continue", True)
    hook_out = dict(updated.get("hookSpecificOutput") or {}) if isinstance(updated.get("hookSpecificOutput"), dict) else {}
    existing_ctx = str(hook_out.get("additionalContext") or "").strip()
    hook_out["hookEventName"] = str(hook_out.get("hookEventName") or native_hook_event)
    hook_out["additionalContext"] = (f"{existing_ctx}\n\n{reply_block}" if existing_ctx else reply_block)
    updated["hookSpecificOutput"] = hook_out
    return updated


def antigravity_pre_invocation(
    payload: dict[str, object], workspace_path: str, home: str,
) -> tuple[dict[str, object], str, str]:
    invocation = payload.get("invocationNum")
    conversation = payload.get("conversationId")
    root = payload.get("rootConversationId")
    workspace = workspace_path or payload.get("cwd")
    prompt = payload.get("lastUserInput")
    if (
        type(invocation) is not int or invocation != 0
        or not valid_native_id(conversation)
        or (root and root != conversation)
        or not isinstance(workspace, str) or not Path(workspace).is_absolute()
        or not isinstance(prompt, str) or not prompt.strip()
    ):
        return {}, "cold", "antigravity_pre_invocation_not_admitted"

    # Check for pending cross-endpoint collaboration replies bound to this exact conversation
    # (works on Turn 1 as well as Turn 2+ even after the one-time admission instruction was claimed).
    injected_steps: list[dict[str, object]] = []
    try:
        claimed_replies = CollaborationLocalStore(ContextPaths(Path(home))).claim_session_injections(
            agent="antigravity",
            session_id=str(conversation),
            workspace_path=workspace,
        )
    except Exception:
        claimed_replies = []

    admission = classify_hook(
        agent_name="antigravity",
        native_hook_event="PreInvocation",
        native_payload={"conversationId": conversation, "prompt": prompt},
        workspace_path=workspace,
        home=home,
    )
    if admission.state != "paused" and claim_conversation_instruction(
        home, admission.window_key, ANTIGRAVITY_INSTRUCTION_REVISION
    ):
        injected_steps.append({"systemMessage": {"systemMessage": ANTIGRAVITY_INSTRUCTION}})
    for item in claimed_replies:
        reply_text = str(item.get("prompt_text") or "").strip()
        if reply_text:
            injected_steps.append({"systemMessage": {"systemMessage": reply_text}})
    if not injected_steps:
        if admission.state == "paused":
            return {}, admission.state, admission.reason
        return {}, admission.state, "antigravity_instruction_not_claimed"
    return (
        {"injectSteps": injected_steps},
        admission.state,
        "collaboration_reply_injected" if claimed_replies else admission.reason,
    )


def shared_context_home(explicit_home: str = "") -> str:
    configured = explicit_home or os.environ.get("SHARED_CONTEXT_HOME", "")
    if not configured:
        configured = os.path.join(os.path.expanduser("~"), ".shared-context")
    return os.path.abspath(os.path.expanduser(configured))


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
    if canonical_agent_name(agent_name) == "antigravity":
        return {}
    try:
        lifecycle = hook_lifecycle(agent_name, native_hook_event)
    except ValueError:
        return {}
    if lifecycle == "turn_start":
        return {"continue": True}
    return {}


def local_gate_output(
    agent_name: str,
    native_hook_event: str,
    *,
    admission_state: str,
    admission_reason: str = "",
    semantic_hint: str = "none",
) -> dict[str, object]:
    """Return the fixed Codex/CodeMaker turn contract without opening local services."""

    agent = canonical_agent_name(agent_name)
    event = canonical_hook_event(native_hook_event)
    if (
        agent == "codex"
        and event == "userpromptsubmit"
        and admission_state != "paused"
    ):
        contract = (
            HIGH_CONFIDENCE_WORK_STATE_CONTRACT
            if semantic_hint == "work_state"
            else LOCAL_SEMANTIC_ADMISSION_CONTRACT
        )
        return {
            "continue": True,
            "hookSpecificOutput": {
                "hookEventName": native_hook_event,
                "additionalContext": contract,
            },
        }
    if (
        agent == "codemaker"
        and event == "userpromptsubmit"
        and admission_state != "paused"
        and (
            admission_reason in {"agent_semantic_admission", "explicit_resume"}
            or semantic_hint == "work_state"
        )
    ):
        contract = (
            HIGH_CONFIDENCE_WORK_STATE_CONTRACT
            if semantic_hint == "work_state"
            else LOCAL_SEMANTIC_ADMISSION_CONTRACT
        )
        return {
            "continue": True,
            "hookSpecificOutput": {
                "hookEventName": native_hook_event,
                "additionalContext": contract,
            },
        }
    return fallback_hook_output(agent, native_hook_event)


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
    return {
        "schema_version": "hook_adapter_diagnostic.v4",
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
        "endpoint_source": str(result.get("endpoint_source", "not_contacted")),
        "admission_state": str(result.get("admission_state", "")),
        "admission_reason": str(result.get("admission_reason", "")),
        "semantic_hint": str(result.get("semantic_hint", "none")),
        "does_not_cache_raw_text": True,
    }


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
