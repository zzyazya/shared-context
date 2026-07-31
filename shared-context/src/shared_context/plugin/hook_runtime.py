from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any

from ..agent_identity import canonical_agent_name
from ..contracts.utils import stable_id, utf8_safe_json_value
from ..hook_wire import (
    MAX_HOOK_NATIVE_PAYLOAD_BYTES,
    NATIVE_HOOK_WIRE_FIELDS,
    NATIVE_HOOK_WIRE_RESULT_SCHEMA,
    NATIVE_HOOK_WIRE_SCHEMA,
    SESSION_END_EVENT_KEYS,
    canonical_hook_event,
    hook_lifecycle,
)
from .assist_runtime.application.contracts import (
    REPORTED_CONFLICTS_AGENT_GUIDANCE,
)
from .hook_adapter import (
    extract_file_paths,
    first_scalar,
    infer_workspace_path,
    opaque_conversation_refs,
    text_length_bucket,
    tool_payload_reports_file_mutation,
)
from .hook_ingress import (
    DEFAULT_MAX_DELIVERY_ATTEMPTS,
    DEFAULT_RAW_PAYLOAD_RETENTION_SECONDS,
    HOOK_GOVERNANCE_INGRESS_SCHEMA,
    DurableHookGovernanceIngress,
    GovernanceHookJob,
)


HOOK_REQUEST_SCHEMA = "assist_host_hook_request.v1"
HOOK_EVENT_SCHEMA = "assist_hook_event.v1"
HOOK_RESULT_SCHEMA = "assist_host_hook_result.v1"
HOST_CAPABILITY_SCHEMA = "assist_host_capability.v2"
CHECKPOINT_DIRECTIVE_SCHEMA = "assist_checkpoint_directive.v1"
ASSIST_TICKET_SCHEMA = "assist_ticket.v1"
HOOK_ADAPTER_VERSION = "assist_native_hook.v1"

MAX_CHECKPOINT_INSTRUCTION_CHARS = 12_000
MAX_EXPLICIT_CHECKPOINT_INSTRUCTION_CHARS = 2_000
ASSIST_MAINTENANCE_INTERVAL_SECONDS = 5 * 60
SINGLE_OCCURRENCE_LIFECYCLE_EVENT_KEYS = frozenset(
    {
        "setup",
        "sessionstart",
        "sessionend",
        "workspaceopen",
    }
)

HOOK_REQUEST_FIELDS = {
    "schema",
    "request_id",
    "conversation_identity_reliable",
    "agent_name",
    "native_hook_event",
    "lifecycle",
    "workspace_path",
    "observed_order",
    "session_ref",
    "window_ref",
    "host_task_ref",
    "conversation_cursor_ref",
    "event",
    "capability_report",
    "governance_input",
}


@dataclass(frozen=True)
class HostCapability:
    agent_name: str
    contract_status: str
    probe_verified: bool
    capability_level: str
    same_turn_injection: bool
    directive_transport: str
    turn_start_events: tuple[str, ...]
    observes_pre_tool_use: bool
    injects_at_pre_tool_use: bool
    completion_check_before_answer: bool
    degradation: str

    def __post_init__(self) -> None:
        if not isinstance(self.probe_verified, bool):
            raise ValueError("host_capability_probe_verified_boolean_required")
        if self.contract_status not in {
            "verified",
            "candidate_unverified",
            "unsupported",
        }:
            raise ValueError("host_capability_contract_status_invalid")
        if self.probe_verified != (self.contract_status == "verified"):
            raise ValueError("host_capability_probe_status_mismatch")
        if not self.probe_verified and (
            self.capability_level != "E"
            or self.same_turn_injection
            or self.directive_transport != "explicit_mcp_only"
            or self.injects_at_pre_tool_use
            or self.completion_check_before_answer
        ):
            raise ValueError("unverified_host_capability_must_degrade")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": HOST_CAPABILITY_SCHEMA,
            "adapter_version": HOOK_ADAPTER_VERSION,
            "agent_name": self.agent_name,
            "contract_status": self.contract_status,
            "probe_verified": self.probe_verified,
            "capability_level": self.capability_level,
            "same_turn_injection": self.same_turn_injection,
            "directive_transport": self.directive_transport,
            "turn_start_events": list(self.turn_start_events),
            "observable_event_support": True,
            "stop_support": True,
            "observes_pre_tool_use": self.observes_pre_tool_use,
            "injects_at_pre_tool_use": self.injects_at_pre_tool_use,
            "completion_check_before_answer": self.completion_check_before_answer,
            "degradation": self.degradation,
        }


class AgentHostAdapter:
    capability: HostCapability

    def capability_report(self) -> dict[str, Any]:
        return self.capability.to_dict()

    def turn_start(
        self,
        native_hook_event: str,
        sidecar_result: dict[str, Any],
    ) -> tuple[dict[str, Any], str]:
        instruction = checkpoint_instruction(sidecar_result)
        if not instruction or not self.capability.same_turn_injection:
            status = (
                "pending_explicit_degradation"
                if instruction and not self.capability.same_turn_injection
                else "no_directive"
            )
            return self.no_op(native_hook_event), status
        return self.inject_turn_start(native_hook_event, instruction), "injected_same_turn"

    def observable_event(
        self,
        native_hook_event: str,
        _sidecar_result: dict[str, Any],
    ) -> tuple[dict[str, Any], str]:
        return self.no_op(native_hook_event), "observed_no_injection"

    def stop(
        self,
        native_hook_event: str,
        _sidecar_result: dict[str, Any],
    ) -> tuple[dict[str, Any], str]:
        return self.no_op(native_hook_event), "post_answer_stop_no_injection"

    def inject_turn_start(
        self,
        native_hook_event: str,
        instruction: str,
    ) -> dict[str, Any]:
        del native_hook_event, instruction
        return {}

    def no_op(self, native_hook_event: str) -> dict[str, Any]:
        try:
            lifecycle = hook_lifecycle(
                self.capability.agent_name,
                native_hook_event,
            )
        except ValueError:
            return {}
        if lifecycle == "turn_start":
            return {"continue": True}
        return {}


class CursorHostAdapter(AgentHostAdapter):
    capability = HostCapability(
        agent_name="cursor",
        contract_status="candidate_unverified",
        probe_verified=False,
        capability_level="E",
        same_turn_injection=False,
        directive_transport="explicit_mcp_only",
        turn_start_events=("beforeSubmitPrompt",),
        observes_pre_tool_use=False,
        injects_at_pre_tool_use=False,
        completion_check_before_answer=False,
        degradation="host_probe_required_explicit_mcp_and_resumable",
    )


class ClaudeCodeHostAdapter(AgentHostAdapter):
    capability = HostCapability(
        agent_name="claude-code",
        contract_status="candidate_unverified",
        probe_verified=False,
        capability_level="E",
        same_turn_injection=False,
        directive_transport="explicit_mcp_only",
        turn_start_events=("UserPromptSubmit",),
        observes_pre_tool_use=False,
        injects_at_pre_tool_use=False,
        completion_check_before_answer=False,
        degradation="host_probe_required_explicit_mcp_and_resumable",
    )


class CodexHostAdapter(AgentHostAdapter):
    capability = HostCapability(
        agent_name="codex",
        contract_status="verified",
        probe_verified=True,
        capability_level="A",
        same_turn_injection=True,
        directive_transport="hookSpecificOutput.additionalContext",
        turn_start_events=("SessionStart", "UserPromptSubmit"),
        observes_pre_tool_use=True,
        injects_at_pre_tool_use=True,
        completion_check_before_answer=True,
        degradation="none",
    )

    def inject_turn_start(
        self,
        native_hook_event: str,
        instruction: str,
    ) -> dict[str, Any]:
        return {
            "continue": True,
            "hookSpecificOutput": {
                "hookEventName": native_hook_event,
                "additionalContext": instruction,
            },
        }

    def observable_event(
        self,
        native_hook_event: str,
        sidecar_result: dict[str, Any],
    ) -> tuple[dict[str, Any], str]:
        directive = sidecar_result.get("checkpoint_directive")
        checkpoint_type = (
            str(directive.get("checkpoint_type", ""))
            if isinstance(directive, dict)
            else ""
        )
        if checkpoint_type == "verify":
            # ``verify`` is a latent completion gate.  Repeating it on every
            # Pre/PostToolUse adds prompt noise throughout the implementation
            # loop; Codex receives it at Stop (and turn boundaries) instead.
            return self.no_op(native_hook_event), "verification_deferred_to_stop"
        instruction = checkpoint_instruction(sidecar_result)
        if not instruction:
            return self.no_op(native_hook_event), "observed_no_injection"
        if canonical_hook_event(native_hook_event) not in {
            "sessionstart",
            "pretooluse",
            "posttooluse",
        }:
            return self.no_op(native_hook_event), "directive_transport_unsupported"
        # PreToolUse does not support the common `continue` field. Returning
        # only hookSpecificOutput is valid for SessionStart, PreToolUse and
        # PostToolUse and lets Codex add the directive to the same turn.
        return (
            {
                "hookSpecificOutput": {
                    "hookEventName": native_hook_event,
                    "additionalContext": instruction,
                }
            },
            "injected_same_turn",
        )

    def stop(
        self,
        native_hook_event: str,
        sidecar_result: dict[str, Any],
    ) -> tuple[dict[str, Any], str]:
        directive = sidecar_result.get("checkpoint_directive")
        checkpoint_type = (
            str(directive.get("checkpoint_type", ""))
            if isinstance(directive, dict)
            else ""
        )
        instruction = checkpoint_instruction(sidecar_result)
        if checkpoint_type != "verify" or not instruction:
            return self.no_op(native_hook_event), "stop_no_verification_required"
        # Codex turns this reason into a continuation prompt. Assist Core
        # suppresses a second continuation using stop_hook_active and clears
        # the pending checkpoint after a successful verify call.
        return (
            {"decision": "block", "reason": instruction},
            "continued_for_verify",
        )


class UnknownHostAdapter(AgentHostAdapter):
    def __init__(self, agent_name: str):
        self.capability = HostCapability(
            agent_name=canonical_agent_name(agent_name),
            contract_status="unsupported",
            probe_verified=False,
            capability_level="E",
            same_turn_injection=False,
            directive_transport="explicit_mcp_only",
            turn_start_events=(),
            observes_pre_tool_use=False,
            injects_at_pre_tool_use=False,
            completion_check_before_answer=False,
            degradation="no_reliable_native_hook_contract",
        )


def host_adapter(agent_name: str) -> AgentHostAdapter:
    normalized = canonical_agent_name(agent_name)
    if normalized == "cursor":
        return CursorHostAdapter()
    if normalized == "claude-code":
        return ClaudeCodeHostAdapter()
    if normalized == "codex":
        return CodexHostAdapter()
    return UnknownHostAdapter(normalized)


def checkpoint_instruction(sidecar_result: dict[str, Any]) -> str:
    if sidecar_result.get("assist_status") == "explicit_checkpoint_required":
        explicit = sidecar_result.get("agent_instruction")
        if not isinstance(explicit, str) or not explicit.strip():
            return ""
        bounded = explicit.strip()[:MAX_EXPLICIT_CHECKPOINT_INSTRUCTION_CHARS]
        return (
            "[shared-context explicit checkpoint required]\n"
            f"{bounded}\n{REPORTED_CONFLICTS_AGENT_GUIDANCE}"
        )
    ticket = sidecar_result.get("assist_ticket")
    directive = sidecar_result.get("checkpoint_directive")
    if not isinstance(ticket, dict) or not isinstance(directive, dict):
        return ""
    if ticket.get("assist_ticket_schema") != ASSIST_TICKET_SCHEMA:
        return ""
    if directive.get("schema") != CHECKPOINT_DIRECTIVE_SCHEMA:
        return ""
    if directive.get("checkpoint_required") is not True:
        return ""
    ticket_nonce = str(ticket.get("directive_nonce", ""))
    directive_nonce = str(directive.get("directive_nonce", ""))
    if not ticket_nonce or ticket_nonce != directive_nonce:
        return ""
    checkpoint_type = str(directive.get("checkpoint_type", "plan"))
    if checkpoint_type not in {"plan", "replan", "verify"}:
        return ""
    agent_instruction = str(directive.get("agent_instruction", "")).strip()
    ticket_json = json.dumps(ticket, ensure_ascii=False, separators=(",", ":"))
    directive_for_agent = {
        "schema": CHECKPOINT_DIRECTIVE_SCHEMA,
        "checkpoint_type": checkpoint_type,
        "directive_nonce": directive_nonce,
        "checkpoint_required": True,
        "reason": str(directive.get("reason", "")),
    }
    action = {
        "plan": "before the first substantive action",
        "replan": "before continuing after the observed task change",
        "verify": "before completing the final answer",
    }[checkpoint_type]
    instruction = (
        "[shared-context assist checkpoint]\n"
        "After understanding the complete conversation, call "
        f"assist_checkpoint_tool {action}. "
        "Return the ticket identity and directive nonce exactly; do not call "
        "once per tool step. Recheck only when the tool returns a matching "
        "recheck condition.\n"
        f"{REPORTED_CONFLICTS_AGENT_GUIDANCE}\n"
        f"assist_ticket={ticket_json}\n"
        "checkpoint_directive="
        f"{json.dumps(directive_for_agent, ensure_ascii=False, separators=(',', ':'))}"
    )
    if agent_instruction:
        instruction += f"\nsidecar_instruction={agent_instruction}"
    if len(instruction) > MAX_CHECKPOINT_INSTRUCTION_CHARS:
        return ""
    return instruction


def build_hook_request(
    *,
    agent_name: str,
    native_hook_event: str,
    native_payload: dict[str, Any],
    workspace_path: str,
    observed_order: int,
) -> dict[str, Any]:
    payload = utf8_safe_json_value(native_payload)
    if not isinstance(payload, dict):
        raise ValueError("hook_native_payload_object_required")
    agent = canonical_agent_name(agent_name)
    workspace = infer_workspace_path(payload, workspace_path)
    refs = opaque_conversation_refs(agent, workspace, payload)
    event_key = canonical_hook_event(native_hook_event)
    native_request_id = first_scalar(
        payload,
        [
            "hook_event_id",
            "request_id",
            "requestId",
            "tool_use_id",
            "toolUseId",
        ],
    )
    lifecycle = hook_lifecycle(agent, native_hook_event)
    if not native_request_id and lifecycle in {"turn_start", "stop"}:
        native_request_id = first_scalar(
            payload,
            ["turn_id", "turnId", "generation_id", "generationId"],
        )
    task_value = first_scalar(
        payload,
        ["task_id", "taskId", "thread_id", "threadId"],
    )
    stable_lifecycle_identity = ""
    if not native_request_id and event_key in SINGLE_OCCURRENCE_LIFECYCLE_EVENT_KEYS:
        if refs.get("session_identity_reliable"):
            stable_lifecycle_identity = (
                f"session:{refs['session_id_hash']}:task:{task_value}"
            )
        elif refs.get("window_identity_reliable"):
            stable_lifecycle_identity = (
                f"window:{refs['window_id_hash']}:task:{task_value}"
            )
        elif task_value:
            stable_lifecycle_identity = f"task:{task_value}"
    stop_pass = (
        ":continued" if lifecycle == "stop" and payload.get("stop_hook_active") is True
        else ":initial" if lifecycle == "stop"
        else ""
    )
    request_seed = (
        f"{agent}:{native_hook_event}:{refs['window_id_hash']}:{native_request_id}"
        if native_request_id
        else (
            f"{agent}:{native_hook_event}:{stable_lifecycle_identity}"
            f":workspace:{workspace}"
            if stable_lifecycle_identity
            else f"{agent}:{native_hook_event}:{refs['window_id_hash']}:{observed_order}"
        )
    ) + stop_pass
    # A turn/generation id identifies one host invocation, not the durable
    # development task.  Feeding it into host_task_ref would split one Agent
    # window into a fresh AssistTaskAggregate on every user turn and would
    # make later PostToolUse/Stop events unable to find the Aggregate.  Only
    # host identities whose contract is stable for the whole task/thread are
    # allowed to refine task correlation; otherwise the Orchestrator uses the
    # opaque session/window binding.
    conversation_identity_reliable = bool(
        (
            refs.get("session_identity_reliable")
            and refs.get("window_identity_reliable")
        )
        or task_value
    )
    file_paths = [bounded_string(item, 1024) for item in extract_file_paths(payload)[:32]]
    event_hints = explicit_event_hints(native_hook_event, payload)
    event = {
        "native_payload_keys": sorted(str(key) for key in payload),
        "file_paths": file_paths,
        "file_path_count": len(file_paths),
        "tool_name": bounded_string(
            first_scalar(payload, ["tool_name", "toolName", "name"]),
            160,
        ),
        "status": bounded_string(first_scalar(payload, ["status", "final_status"]), 80),
        "error_type": bounded_string(first_scalar(payload, ["error_type", "errorType"]), 160),
        "prompt_length_bucket": text_length_bucket(
            payload.get("prompt") or payload.get("text") or payload.get("input")
        ),
        "result_length_bucket": text_length_bucket(
            payload.get("result_json")
            or payload.get("tool_response")
            or payload.get("output")
        ),
        "attachment_count": bounded_collection_count(payload.get("attachments")),
        "modified_file_count": bounded_collection_count(payload.get("modified_files")),
        **event_hints,
        "raw_text_included": False,
    }
    return {
        "schema": HOOK_REQUEST_SCHEMA,
        "request_id": stable_id("hookreq", request_seed),
        "conversation_identity_reliable": conversation_identity_reliable,
        "agent_name": agent,
        "native_hook_event": bounded_string(native_hook_event, 160),
        "lifecycle": lifecycle,
        "workspace_path": bounded_string(workspace, 4096),
        "observed_order": int(observed_order),
        "session_ref": str(refs["session_id_hash"]),
        "window_ref": str(refs["window_id_hash"]),
        "host_task_ref": stable_id("hosttask", f"{agent}:{task_value}") if task_value else "",
        "conversation_cursor_ref": str(refs["conversation_cursor_hash"]),
        "event": event,
        "capability_report": host_adapter(agent).capability_report(),
        # This field is consumed only by the persistent governance worker and
        # is removed before the Assist facade sees the request. It preserves
        # the existing local-only conversation capture without giving Assist
        # Core complete prompts, commands, results, or transcripts.
        "governance_input": payload,
    }


def bounded_collection_count(value: Any) -> int:
    if isinstance(value, (list, tuple, dict)):
        return min(len(value), 10_000)
    return 0


def bounded_string(value: Any, limit: int) -> str:
    text = str(value or "")
    return text if len(text) <= limit else text[:limit]


def explicit_event_hints(
    native_hook_event: str,
    payload: dict[str, Any],
) -> dict[str, bool]:
    """Return closed booleans; Assist Core never infers from free text/keys."""

    event_key = canonical_hook_event(native_hook_event)
    payload_keys = {str(key).casefold() for key in payload}
    tool_name = canonical_hook_event(
        first_scalar(payload, ["tool_name", "toolName", "name"])
    )
    status = canonical_hook_event(
        first_scalar(payload, ["status", "final_status", "outcome"])
    )
    error_type = first_scalar(payload, ["error_type", "errorType"])

    file_mutation_observed = event_key in {
        "afterfileedit",
        "aftertabfileedit",
        "filechanged",
    } or (
        event_key in {"pretooluse", "posttooluse", "posttoolbatch"}
        and tool_payload_reports_file_mutation(payload)
    )
    error_observed = bool(error_type) or event_key in {
        "posttoolusefailure",
        "permissiondenied",
    } or status in {"error", "failed", "failure", "denied"}
    work_state_observed = event_key in {
        "taskcreated",
        "taskcompleted",
    } or bool(
        payload_keys.intersection(
            {
                "work_view_token",
                "work_package_id",
                "work_item_id",
                "catalog_revision",
                "verification_id",
            }
        )
    ) or any(
        marker in tool_name
        for marker in (
            "publicprojectwork",
            "workcatalog",
            "workpackage",
        )
    )
    permission_state_observed = event_key in {
        "permissionrequest",
        "permissiondenied",
    } or bool(
        payload_keys.intersection(
            {
                "permission_changed",
                "permission_revision",
                "acl_revision",
                "grant_revision",
            }
        )
    )
    return {
        "file_mutation_observed": file_mutation_observed,
        "error_observed": error_observed,
        "work_state_observed": work_state_observed,
        "permission_state_observed": permission_state_observed,
        "session_end_observed": event_key in SESSION_END_EVENT_KEYS,
        "stop_hook_active": payload.get("stop_hook_active") is True,
    }


class PersistentHookIngress:
    """Fast Assist gate plus durable governance delivery.

    Route-neutral window activity is committed first, then governance is
    durably published before the synchronous Assist call. A slow or failed
    downstream step therefore cannot hide the native activity or erase the
    original Hook observation. One worker claims durable rows with a lease and
    retries transient governance failures.
    """

    def __init__(
        self,
        sidecar: Any,
        *,
        root: Any | None = None,
        poll_interval_seconds: float = 0.05,
        lease_seconds: int = 30,
        governance_max_delivery_attempts: int = (
            DEFAULT_MAX_DELIVERY_ATTEMPTS
        ),
        governance_raw_payload_retention_seconds: int = (
            DEFAULT_RAW_PAYLOAD_RETENTION_SECONDS
        ),
    ) -> None:
        self.sidecar = sidecar
        selected_root = root
        if selected_root is None:
            paths = getattr(sidecar, "paths", None)
            selected_root = getattr(paths, "root", None)
        if selected_root is None:
            raise ValueError("hook_governance_ingress_root_required")
        self.governance_store = DurableHookGovernanceIngress(
            selected_root,
            max_delivery_attempts=governance_max_delivery_attempts,
            raw_payload_retention_seconds=(
                governance_raw_payload_retention_seconds
            ),
        )
        self.poll_interval_seconds = max(
            0.01, min(1.0, float(poll_interval_seconds))
        )
        self.lease_seconds = max(5, min(300, int(lease_seconds)))
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._lock = threading.Lock()
        self._accepted_count = 0
        self._completed_count = 0
        self._duplicate_count = 0
        self._error_count = 0
        self._last_error_type = ""
        self._shutdown_fence_error_type = ""
        self._closed = False
        self._next_assist_maintenance_at = 0.0
        self._worker = threading.Thread(
            target=self._run_governance_worker,
            name="shared-context-hook-governance",
            daemon=True,
        )
        self._worker.start()

    def turn_start(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._handle("turn_start", payload)

    def observable_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._handle("observable_event", payload)

    def stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._handle("stop", payload)

    def status(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        assist_status: dict[str, Any]
        try:
            assist_status = self._call_assist_facade(
                "assist_hook_status",
                dict(payload or {}),
            )
        except Exception as exc:
            assist_status = {
                "status": "error",
                "error_type": type(exc).__name__,
            }
        governance = self.metrics()
        runtime_status = str(governance["status"])
        return {
            "schema": "assist_hook_status.v1",
            "status": (
                "ok"
                if runtime_status == "running"
                else "blocked"
                if runtime_status == "blocked"
                else "draining"
            ),
            "assist": assist_status,
            "governance": governance,
        }

    def handle_native(
        self,
        expected_lifecycle: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        started = time.monotonic()
        wire = validate_native_hook_wire(payload, expected_lifecycle)
        request = build_hook_request(
            agent_name=str(wire["agent_name"]),
            native_hook_event=str(wire["native_hook_event"]),
            native_payload=dict(wire["native_payload"]),
            workspace_path=str(wire["workspace_path"]),
            observed_order=int(wire["observed_order"]),
        )
        internal_result = getattr(self, expected_lifecycle)(request)
        adapter = host_adapter(str(request["agent_name"]))
        renderer = getattr(adapter, expected_lifecycle)
        host_output, delivery_status = renderer(
            str(request["native_hook_event"]),
            internal_result,
        )
        return {
            "schema": NATIVE_HOOK_WIRE_RESULT_SCHEMA,
            "status": str(internal_result.get("status", "ok")),
            "request_id": str(internal_result.get("request_id", "")),
            "lifecycle": expected_lifecycle,
            "host_output": host_output,
            "host_delivery": delivery_status,
            "capability_report": adapter.capability_report(),
            "assist_status": str(internal_result.get("assist_status", "")),
            "assist_error_type": str(
                internal_result.get("assist_error_type", "")
            ),
            "governance": dict(internal_result.get("governance", {})),
            "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
            "raw_text_returned": False,
        }

    def _handle(self, lifecycle: str, payload: dict[str, Any]) -> dict[str, Any]:
        request, governance_input = validate_hook_request(payload, lifecycle)
        governance = self._publish_governance(
            GovernanceHookJob(
                request_id=str(request["request_id"]),
                agent_name=str(request["agent_name"]),
                native_hook_event=str(request["native_hook_event"]),
                workspace_path=str(request["workspace_path"]),
                observed_order=int(request["observed_order"]),
                native_payload=governance_input,
            )
        )
        if governance.get("status") in {"accepted", "duplicate"}:
            durable_job = self.governance_store.get(
                str(request["request_id"])
            )
            if durable_job is None:
                activity_committed = False
                window_activity = self._activity_unavailable(
                    str(request["request_id"]),
                    "hook_governance_activity_job_missing",
                    "RuntimeError",
                )
            else:
                activity_committed, window_activity = (
                    self._ensure_window_activity(durable_job)
                )
        else:
            activity_committed = False
            window_activity = self._activity_unavailable(
                str(request["request_id"]),
                "hook_governance_publish_not_accepted",
                "HookGovernancePublishRejected",
            )
        if not activity_committed:
            self._wake_event.set()
        facade_name = {
            "turn_start": "assist_hook_turn_start",
            "observable_event": "assist_hook_observable_event",
            "stop": "assist_hook_stop",
        }[lifecycle]
        assist_payload = {
            key: value
            for key, value in request.items()
            if key != "governance_input"
        }
        assist_payload["schema"] = HOOK_EVENT_SCHEMA
        assist_payload["workspace_id"] = self._resolve_workspace_id(
            str(request["workspace_path"])
        )
        capability_report = dict(request["capability_report"])
        if capability_report.get("probe_verified") is not True:
            # An unverified Native contract is observation-only.  Creating a
            # hidden Ticket that the Host cannot reliably inject would leave
            # an unreachable Aggregate and could later duplicate an explicit
            # MCP task.  Probe promotion therefore requires a clean contract
            # cutover before Native Hook events may enter Assist Core.
            assist_result = {
                "status": "ignored",
                "reason": "assist_host_probe_unverified",
                "capability_report": capability_report,
            }
            assist_status = "ignored"
            assist_error_type = ""
        else:
            try:
                # The Orchestrator owns every externally retryable Assist
                # decision, including the workspace-not-enabled no-op.
                # Calling it with an empty workspace_id lets the unified
                # request receipt linearize that result instead of allowing a
                # later retry to create a task after mutable workspace state
                # has changed.
                assist_result = self._call_assist_facade(
                    facade_name,
                    assist_payload,
                )
                assist_status = str(assist_result.get("status", "ok"))
                assist_error_type = ""
            except Exception as exc:
                assist_result = {}
                assist_status = "error"
                assist_error_type = type(exc).__name__
        ticket = assist_result.get("assist_ticket", {})
        directive = assist_result.get("checkpoint_directive", {})
        if not isinstance(ticket, dict):
            ticket = {}
        if not isinstance(directive, dict):
            directive = {}
        agent_instruction = ""
        if assist_status == "explicit_checkpoint_required":
            raw_instruction = assist_result.get("agent_instruction")
            if isinstance(raw_instruction, str):
                agent_instruction = raw_instruction.strip()[
                    :MAX_EXPLICIT_CHECKPOINT_INSTRUCTION_CHARS
                ]
        return {
            "schema": HOOK_RESULT_SCHEMA,
            "status": "ok" if assist_status != "error" else "partial",
            "request_id": str(request["request_id"]),
            "lifecycle": lifecycle,
            "assist_status": assist_status,
            "assist_error_type": assist_error_type,
            "assist_ticket": ticket,
            "checkpoint_directive": directive,
            "agent_instruction": agent_instruction,
            "capability_report": dict(request["capability_report"]),
            "window_activity": window_activity,
            "governance": governance,
        }

    @staticmethod
    def _activity_unavailable(
        request_id: str,
        reason: str,
        error_type: str,
    ) -> dict[str, Any]:
        return {
            "status": "unavailable",
            "request_id": request_id,
            "reason": reason,
            "activity_recorded": False,
            "fail_open": True,
            "error_type": error_type,
            "raw_text_returned": False,
        }

    def _ensure_window_activity(
        self,
        job: dict[str, Any],
    ) -> tuple[bool, dict[str, Any]]:
        """Replay-safe activity commit, acknowledged by the ingress receipt."""

        request_id = str(job["request_id"])
        if str(job.get("activity_status", "")) == "committed":
            stored = job.get("activity_result", {})
            return True, dict(stored) if isinstance(stored, dict) else {}
        if str(job.get("delivery_status", "")) == "terminal_failed":
            return False, self._activity_unavailable(
                request_id,
                "hook_governance_activity_terminal",
                "HookGovernanceActivityTerminal",
            )

        try:
            recorder = getattr(self.sidecar, "record_agent_hook_activity")
            result = recorder(
                agent_name=str(job["agent_name"]),
                native_hook_event=str(job["native_hook_event"]),
                raw_input=dict(job["native_payload"]),
                workspace_path=str(job["workspace_path"]),
                observed_order=int(job["observed_order"]),
                observation_id=request_id,
                observation_digest=str(job["payload_digest"]),
            )
            if not isinstance(result, dict):
                raise TypeError("sidecar_window_activity_result_object_required")
            if not self.governance_store.mark_activity_committed(
                request_id=request_id,
                activity_result=result,
            ):
                current = self.governance_store.get(request_id)
                if (
                    current is not None
                    and str(current.get("activity_status", "")) == "committed"
                ):
                    stored = current.get("activity_result", {})
                    return (
                        True,
                        dict(stored) if isinstance(stored, dict) else {},
                    )
                raise RuntimeError("hook_governance_activity_ack_lost")
            return True, dict(result)
        except Exception as exc:
            with self._lock:
                self._error_count += 1
                self._last_error_type = type(exc).__name__
            return False, self._activity_unavailable(
                request_id,
                "window_activity_commit_failed",
                type(exc).__name__,
            )

    def _call_assist_facade(
        self,
        method_name: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        method = getattr(self.sidecar, method_name, None)
        if not callable(method):
            raise RuntimeError(f"sidecar_{method_name}_facade_missing")
        result = method(payload)
        if not isinstance(result, dict):
            raise TypeError(f"sidecar_{method_name}_result_object_required")
        return result

    def _resolve_workspace_id(self, workspace_path: str) -> str:
        state = getattr(self.sidecar, "state", None)
        resolver = getattr(state, "find_enabled_hook_workspace", None)
        if not callable(resolver):
            return ""
        try:
            workspace = resolver(workspace_path)
        except (OSError, ValueError):
            return ""
        if workspace is None:
            return ""
        if isinstance(workspace, dict):
            return str(workspace.get("workspace_id", ""))
        return str(getattr(workspace, "workspace_id", ""))

    def _publish_governance(self, job: GovernanceHookJob) -> dict[str, Any]:
        with self._lock:
            closed = self._closed
        if closed:
            return {
                "status": "unavailable",
                "request_id": job.request_id,
                "reason": "hook_governance_ingress_closed",
                "fail_open": True,
                "raw_text_returned": False,
            }
        try:
            result = self.governance_store.publish(job)
        except Exception as exc:
            with self._lock:
                self._error_count += 1
                self._last_error_type = type(exc).__name__
            return {
                "status": "unavailable",
                "request_id": job.request_id,
                "fail_open": True,
                "error_type": type(exc).__name__,
                "raw_text_returned": False,
            }
        with self._lock:
            if result["status"] == "accepted":
                self._accepted_count += 1
            elif result["status"] == "duplicate":
                self._duplicate_count += 1
            elif result["status"] == "conflict":
                self._error_count += 1
                self._last_error_type = "HookGovernancePayloadConflict"
        if result["status"] in {"accepted", "duplicate"} and result.get(
            "delivery_status"
        ) != "completed":
            self._wake_event.set()
        return result

    def _run_governance_worker(self) -> None:
        while not self._stop_event.is_set():
            monotonic_now = time.monotonic()
            if monotonic_now >= self._next_assist_maintenance_at:
                self._next_assist_maintenance_at = (
                    monotonic_now + ASSIST_MAINTENANCE_INTERVAL_SECONDS
                )
                try:
                    self._run_assist_maintenance()
                except Exception as exc:
                    self._record_worker_error(exc)
            try:
                claims = self.governance_store.claim_due(
                    limit=8,
                    lease_seconds=self.lease_seconds,
                )
            except Exception as exc:
                self._record_worker_error(exc)
                self._wake_event.wait(self.poll_interval_seconds)
                self._wake_event.clear()
                continue
            if not claims:
                self._wake_event.wait(self.poll_interval_seconds)
                self._wake_event.clear()
                continue
            for job in claims:
                request_id = str(job["request_id"])
                lease_token = str(job["lease_token"])
                activity_committed, activity_result = (
                    self._ensure_window_activity(job)
                )
                if not activity_committed:
                    try:
                        self.governance_store.fail(
                            request_id=request_id,
                            lease_token=lease_token,
                            error_type=str(
                                activity_result.get(
                                    "error_type",
                                    "HookWindowActivityUnavailable",
                                )
                            ),
                        )
                    except Exception as store_exc:
                        self._record_worker_error(store_exc)
                    continue
                try:
                    self.sidecar.emit_agent_hook_events(
                        agent_name=str(job["agent_name"]),
                        native_hook_event=str(job["native_hook_event"]),
                        raw_input=dict(job["native_payload"]),
                        workspace_path=str(job["workspace_path"]),
                        observed_order=int(job["observed_order"]),
                        window_activity_pre_recorded=True,
                    )
                except Exception as exc:
                    try:
                        self.governance_store.fail(
                            request_id=request_id,
                            lease_token=lease_token,
                            error_type=type(exc).__name__,
                        )
                    except Exception as store_exc:
                        self._record_worker_error(store_exc)
                    self._record_worker_error(exc)
                else:
                    try:
                        completed = self.governance_store.complete(
                            request_id=request_id,
                            lease_token=lease_token,
                        )
                    except Exception as exc:
                        self._record_worker_error(exc)
                    else:
                        if not completed:
                            self._record_worker_error(
                                RuntimeError("hook_governance_lease_lost")
                            )
                            continue
                        with self._lock:
                            self._completed_count += 1

    def _run_assist_maintenance(self) -> None:
        result = self.sidecar.assist_runtime_maintenance(limit=64)
        if not isinstance(result, dict) or result.get("status") != "ok":
            raise RuntimeError("assist_runtime_maintenance_failed")
        ingress_result = self.governance_store.prune_receipts(limit=64)
        if not isinstance(ingress_result, dict):
            raise RuntimeError("hook_governance_maintenance_failed")

    def _record_worker_error(self, exc: Exception) -> None:
        with self._lock:
            self._error_count += 1
            self._last_error_type = type(exc).__name__

    def metrics(self) -> dict[str, Any]:
        durable = self.governance_store.status_summary()
        with self._lock:
            closed = self._closed
            shutdown_fence_error_type = self._shutdown_fence_error_type
            if not closed:
                runtime_status = "running"
            elif self._worker.is_alive():
                runtime_status = "draining"
            elif (
                shutdown_fence_error_type
                or int(durable.get("redactions_pending", 0)) > 0
            ):
                runtime_status = "blocked"
            else:
                runtime_status = "closed"
            return {
                "schema": HOOK_GOVERNANCE_INGRESS_SCHEMA,
                "status": runtime_status,
                "accepting_new_hooks": not closed,
                "shutdown_fence_error_type": shutdown_fence_error_type,
                "durable": durable,
                "accepted_count": self._accepted_count,
                "completed_count": self._completed_count,
                "duplicate_count": self._duplicate_count,
                "error_count": self._error_count,
                "last_error_type": self._last_error_type,
                "raw_payload_logged": False,
            }

    def wait_until_idle(self, timeout_seconds: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        while time.monotonic() < deadline:
            counts = self.governance_store.status_summary()["counts"]
            if not any(
                int(counts.get(status, 0))
                for status in ("pending", "retryable", "running")
            ):
                return True
            self._wake_event.set()
            time.sleep(0.01)
        return False

    def close(self, timeout_seconds: float = 1.0) -> bool:
        with self._lock:
            first_close = not self._closed
            self._closed = True
        if first_close:
            self._stop_event.set()
            self._wake_event.set()
        self._worker.join(timeout=max(0.0, timeout_seconds))
        if self._worker.is_alive():
            return False
        try:
            redaction = self.governance_store.retry_pending_redactions()
        except Exception as exc:
            self._record_worker_error(exc)
            with self._lock:
                self._shutdown_fence_error_type = type(exc).__name__
            return False
        ready = int(redaction.get("redactions_pending", 0)) == 0
        with self._lock:
            self._shutdown_fence_error_type = (
                "" if ready else "HookGovernanceRedactionPending"
            )
        return ready

    def prepare_shutdown(self, timeout_seconds: float = 5.0) -> dict[str, Any]:
        """Fence new governance work and prove physical redaction is clear."""

        ready = self.close(timeout_seconds=timeout_seconds)
        pending = self.governance_store.pending_redaction_count()
        return {
            "status": "ready" if ready and pending == 0 else "blocked",
            "worker_stopped": not self._worker.is_alive(),
            "redactions_pending": pending,
            "reason": (
                ""
                if ready and pending == 0
                else "hook_governance_shutdown_fence_incomplete"
            ),
        }

    def wait_closed(self) -> None:
        """Wait until the sole governance worker has relinquished its lease."""

        self._worker.join()
        while True:
            try:
                result = self.governance_store.retry_pending_redactions()
            except Exception as exc:
                self._record_worker_error(exc)
                time.sleep(0.1)
                continue
            if int(result.get("redactions_pending", 0)) == 0:
                return
            time.sleep(0.1)


def validate_hook_request(
    payload: dict[str, Any],
    expected_lifecycle: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ValueError("hook_request_object_required")
    if set(payload) != HOOK_REQUEST_FIELDS:
        unknown = sorted(set(payload) - HOOK_REQUEST_FIELDS)
        missing = sorted(HOOK_REQUEST_FIELDS - set(payload))
        reason = unknown or missing
        raise ValueError(f"hook_request_fields_invalid:{','.join(reason)}")
    if payload.get("schema") != HOOK_REQUEST_SCHEMA:
        raise ValueError("hook_request_schema_invalid")
    if payload.get("lifecycle") != expected_lifecycle:
        raise ValueError("hook_request_lifecycle_mismatch")
    if hook_lifecycle(
        str(payload.get("agent_name", "")),
        str(payload.get("native_hook_event", "")),
    ) != expected_lifecycle:
        raise ValueError("hook_native_event_lifecycle_mismatch")
    for field_name in (
        "request_id",
        "agent_name",
        "native_hook_event",
        "workspace_path",
        "session_ref",
        "window_ref",
        "host_task_ref",
        "conversation_cursor_ref",
    ):
        if not isinstance(payload.get(field_name), str):
            raise ValueError(f"hook_request_{field_name}_string_required")
    if not payload["request_id"] or not payload["agent_name"]:
        raise ValueError("hook_request_identity_required")
    if not isinstance(payload.get("conversation_identity_reliable"), bool):
        raise ValueError("hook_conversation_identity_reliability_boolean_required")
    if not isinstance(payload.get("observed_order"), int) or int(payload["observed_order"]) <= 0:
        raise ValueError("hook_request_observed_order_positive_integer_required")
    event = payload.get("event")
    capability = payload.get("capability_report")
    governance_input = payload.get("governance_input")
    if not isinstance(event, dict):
        raise ValueError("hook_request_event_object_required")
    for hint_name in (
        "file_mutation_observed",
        "error_observed",
        "work_state_observed",
        "permission_state_observed",
        "session_end_observed",
        "stop_hook_active",
    ):
        if not isinstance(event.get(hint_name), bool):
            raise ValueError(f"hook_request_{hint_name}_boolean_required")
    if not isinstance(capability, dict) or capability.get("schema") != HOST_CAPABILITY_SCHEMA:
        raise ValueError("hook_request_capability_report_invalid")
    if canonical_agent_name(str(capability.get("agent_name", ""))) != canonical_agent_name(
        str(payload["agent_name"])
    ):
        raise ValueError("hook_request_capability_agent_mismatch")
    expected_capability = host_adapter(str(payload["agent_name"])).capability_report()
    if capability != expected_capability:
        raise ValueError("hook_request_capability_report_mismatch")
    if not isinstance(governance_input, dict):
        raise ValueError("hook_request_governance_input_object_required")
    encoded = json.dumps(governance_input, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_HOOK_NATIVE_PAYLOAD_BYTES:
        raise ValueError("hook_request_governance_input_too_large")
    return dict(payload), dict(governance_input)


def validate_native_hook_wire(
    payload: dict[str, Any],
    expected_lifecycle: str,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("native_hook_wire_object_required")
    if set(payload) != NATIVE_HOOK_WIRE_FIELDS:
        unknown = sorted(set(payload) - NATIVE_HOOK_WIRE_FIELDS)
        missing = sorted(NATIVE_HOOK_WIRE_FIELDS - set(payload))
        raise ValueError(
            f"native_hook_wire_fields_invalid:{','.join(unknown or missing)}"
        )
    if payload.get("schema") != NATIVE_HOOK_WIRE_SCHEMA:
        raise ValueError("native_hook_wire_schema_invalid")
    for field_name in (
        "agent_name",
        "native_hook_event",
        "workspace_path",
    ):
        if not isinstance(payload.get(field_name), str):
            raise ValueError(f"native_hook_wire_{field_name}_string_required")
    if not str(payload["agent_name"]).strip() or not str(
        payload["native_hook_event"]
    ).strip():
        raise ValueError("native_hook_wire_identity_required")
    if hook_lifecycle(
        str(payload["agent_name"]),
        str(payload["native_hook_event"]),
    ) != expected_lifecycle:
        raise ValueError("native_hook_wire_lifecycle_mismatch")
    observed_order = payload.get("observed_order")
    if not isinstance(observed_order, int) or observed_order <= 0:
        raise ValueError("native_hook_wire_observed_order_invalid")
    native_payload = payload.get("native_payload")
    if not isinstance(native_payload, dict):
        raise ValueError("native_hook_wire_payload_object_required")
    encoded = json.dumps(native_payload, ensure_ascii=False).encode(
        "utf-8",
        errors="replace",
    )
    if len(encoded) > MAX_HOOK_NATIVE_PAYLOAD_BYTES:
        raise ValueError("native_hook_wire_payload_too_large")
    return dict(payload)
