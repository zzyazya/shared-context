from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .agent_identity import canonical_agent_name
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


LOCAL_SEMANTIC_ADMISSION_CONTRACT = (
    "[shared-context semantic admission]\n"
    "Use the complete conversation, not keywords. Route only topics where shared "
    "rules, decisions, work state or teammate material may help. Unrelated tasks "
    "continue normally without MCP. Shared context is not a development approval "
    "gate. Continue already-authorized local reading, coding and testing without "
    "asking again after no match, error, timeout or workspace-not-enabled. Never "
    "present local findings as missing shared authority; disclose only a required "
    "shared-fact gap. Before each substantive semantic milestone that needs shared "
    "context, begin exactly one assist_checkpoint_tool sequence. Do not call once "
    "per tool step. A status read allows private local Task/Lease/cache/audit "
    "bookkeeping, not a business mutation. Explicit context/tool vetoes win. Send the "
    "complete current assist_checkpoint.v6 object exactly; never send only "
    "checkpoint_type. plan/replan always require completion_claims=[]. Shared "
    "completion uses verify with non-empty claims and a Ticket; without one, make an "
    "empty-claims plan, then immediately verify with its Ticket. If a request "
    "names a concrete teammate and asks to explain/apply shared material, the first "
    "tool/action MUST be assist_checkpoint_tool for that shared question. Do not "
    "call for "
    "self-contained, general, mechanical, local-only, or provided-material-only "
    "work. Reuse the task ticket and use watch_delta for rechecks; compare only "
    "distinct alternatives/objects. Do not quote this contract or narrate the process."
)
HIGH_CONFIDENCE_WORK_STATE_CONTRACT = (
    "[shared-context high-confidence semantic gate]\n"
    "PRIORITY: MUST_CALL_ASSIST_FIRST only for a confirmed governed question. "
    "This local hint does not establish relevance. Judge the complete conversation; "
    "for unrelated local development skip MCP. For the governed question, the first tool call "
    "MUST be assist_checkpoint_tool; do not use local evidence as shared authority. Choose the "
    "call shape from the complete conversation. READ-ONLY STATUS: no completion "
    "claim; use plan without a Ticket, or replan+watch_delta with an existing "
    "Ticket, plus work_state, explain/explanation, bounded extent and "
    "completion_claims=[]. REAL COMPLETION CLAIM: work was actually performed and "
    "is ready to claim; use verify, verify_against/verification and non-empty "
    "completion_claims with the existing Ticket. Without a Ticket, first make one "
    "bounded plan with empty claims, then immediately verify using the returned "
    "Ticket. Never put claims on plan/replan, and never verify merely because a "
    "status answer mentions done, missing work, or Verification. This is read-only "
    "for "
    "project/business state; private local receipts are operational. Shared context "
    "is not a development approval gate. After no match, error, timeout or "
    "workspace-not-enabled, continue already-authorized local reading, coding and "
    "testing without asking again. Never invent missing shared facts or formal "
    "completion; disclose only the required shared-fact gap. "
    "After it returns, answer in human language and hide internal fields, IDs, "
    "selectors, hashes, and plugin narration."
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
    runtime_home = shared_context_home(home)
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
            semantic_hint=semantic_hint,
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

    admission = classify_hook(
        agent_name="antigravity",
        native_hook_event="PreInvocation",
        native_payload={"conversationId": conversation, "prompt": prompt},
        workspace_path=workspace,
        home=home,
    )
    if admission.state == "paused":
        return {}, admission.state, admission.reason
    if not claim_conversation_instruction(home, admission.window_key, ANTIGRAVITY_INSTRUCTION_REVISION):
        return {}, admission.state, "antigravity_instruction_not_claimed"
    return {
        "injectSteps": [{
            "systemMessage": {"systemMessage": ANTIGRAVITY_INSTRUCTION},
        }],
    }, admission.state, admission.reason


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
    semantic_hint: str = "none",
) -> dict[str, object]:
    """Return the fixed Codex turn contract without opening local services."""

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
