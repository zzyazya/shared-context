from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
import multiprocessing
import os
from pathlib import Path
import queue
import sqlite3
import threading
import time
import traceback
from types import SimpleNamespace
from typing import Any

import pytest

from shared_context.contracts.query import validate_search_query
from shared_context.contracts.utils import sha256_text, stable_id
from shared_context.plugin.assist_runtime.application.assist_orchestrator import (
    AssistOrchestrator,
)
from shared_context.plugin.assist_runtime.application.consumption_kernel import (
    BoundedExecutor,
    ConsumptionKernel,
)
from shared_context.plugin.assist_runtime.application.contracts import (
    CheckpointDeclaration,
)
from shared_context.plugin.assist_runtime.application.task_scope import (
    declaration_applicability_scope,
)
from shared_context.plugin.assist_runtime.application.verification_sweep import (
    advance_verification_sweep,
    prepare_verification_sweep,
    verification_policy_proof,
    verification_target_key,
)
from shared_context.plugin.assist_runtime.domain import (
    ApplicationCursor,
    AssistDomainError,
    AssistTaskAggregate,
    BindingSourceApplicability,
    ConsumptionEnvelope,
    ContextLease,
    EvidenceBinding,
    EvidenceClaim,
    EvidenceClaimsPayload,
    ModeInstance,
    ModeTargets,
    ProfessionalLensModePayload,
    PublicWorkPulseCursorPayload,
    VerificationSweepCursorPayload,
    WorkViewToken,
)
from shared_context.plugin.assist_runtime.ports.consumption import (
    ProgressDeltaResponse,
    RecallResponse,
    UsagePorts,
)
from shared_context.plugin.assist_runtime.profiles.consumption_profiles import (
    ConsumptionProfileRegistry,
    DESIGN_DECISION_PROFILE,
    DEFAULT_PROFILES,
    PROFESSIONAL_LENS_PROFILE,
    PROJECT_CONTEXT_PROFILE,
)
from shared_context.plugin.assist_runtime.route_adapters.base import (
    AdapterResult,
    BaseRouteAdapter,
    MatchResult,
    QueryPlan,
    VerificationSweepAdvance,
)
from shared_context.plugin.assist_runtime.route_adapters.shared import (
    make_binding,
)
from shared_context.plugin.assist_runtime.domain.receipts import MutationSummary
from shared_context.plugin.assist_runtime.ports.task_store import MutationRequest
from shared_context.plugin.assist_runtime.adapters.persistence import (
    SQLiteAssistTaskStore,
)
from shared_context.plugin.hook_runtime import HOOK_EVENT_SCHEMA, build_hook_request


NOW = "2026-07-29T10:00:00+08:00"


def _workspace_fingerprint(path: str) -> str:
    return sha256_text(os.path.normcase(str(Path(path).resolve())))


class RecallStub:
    def __init__(self, candidates: tuple[dict[str, Any], ...] = ()) -> None:
        self.candidates = candidates
        self.calls = 0

    def recall(self, request: Any) -> RecallResponse:
        del request
        self.calls += 1
        return RecallResponse(
            status="ok",
            candidates=self.candidates,
            freshness="current",
        )


class RaisingRecall:
    def __init__(self) -> None:
        self.calls = 0

    def recall(self, request: Any) -> RecallResponse:
        del request
        self.calls += 1
        raise RuntimeError("central recall must degrade to partial")


class SlowRecall(RecallStub):
    def __init__(self, delay_seconds: float) -> None:
        super().__init__()
        self.delay_seconds = delay_seconds

    def recall(self, request: Any) -> RecallResponse:
        del request
        self.calls += 1
        time.sleep(self.delay_seconds)
        return RecallResponse(
            status="ok",
            candidates=self.candidates,
            freshness="current",
        )


class ExactReadStub:
    def __init__(self) -> None:
        self.calls = 0

    def read(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.calls += 1
        return {
            "status": "ok",
            "summary": "Retries require an idempotency key.",
        }


class BlockingExactReadStub(ExactReadStub):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def read(self, **kwargs: Any) -> dict[str, Any]:
        self.entered.set()
        if not self.release.wait(timeout=10):
            raise RuntimeError("blocking_exact_read_release_timeout")
        return super().read(**kwargs)


class ExactReadSequence(ExactReadStub):
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        super().__init__()
        self.responses = responses

    def read(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.calls += 1
        return self.responses.pop(0)


class HandbookStub:
    def __init__(self, *, advance_revision: bool = True) -> None:
        self.revision = 0
        self.calls = 0
        self.advance_revision = advance_revision

    def consume(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.calls += 1
        if self.advance_revision or self.revision == 0:
            self.revision += 1
        return {
            "status": "ok",
            "selected_card": {
                "resource_id": "card_user_a",
                "resource_type": "user_method_playbook",
                "handbook_read_selector": {
                    "canonical_resource_id": "card_user_a",
                    "canonical_revision": self.revision,
                    "grant_id": "grant_user_a",
                    "grant_revision": 2,
                    "scope_lifecycle_epoch": 1,
                },
            },
            "answer": {
                "steps": [
                    f"Review boundaries before implementation revision {self.revision}."
                ]
            },
        }

    def read_exact(self, **kwargs: Any) -> dict[str, Any]:
        selector = dict(kwargs["selector"])
        return {
            "status": "ok",
            "handbook_read_selector": selector,
            "summary": "Review the shared method boundaries before implementation.",
        }


class ProgressStub:
    def __init__(self) -> None:
        self.responses: list[ProgressDeltaResponse] = []
        self.query_requests: list[Any] = []
        self.read_calls = 0
        self.exact_responses: list[dict[str, Any]] = []

    def query_delta(self, request: Any) -> ProgressDeltaResponse:
        self.query_requests.append(request)
        return self.responses.pop(0)

    def read_exact(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.read_calls += 1
        if self.exact_responses:
            return self.exact_responses.pop(0)
        return {
            "status": "ok",
            "content": "Work package is ready for review.",
            "work_package_status": "done",
            "verification_status": "passed",
            "review_state": "current",
            "conflict_fields": [],
        }


class SlowProgressStub(ProgressStub):
    def __init__(self, delay_seconds: float) -> None:
        super().__init__()
        self.delay_seconds = delay_seconds

    def query_delta(self, request: Any) -> ProgressDeltaResponse:
        time.sleep(self.delay_seconds)
        return super().query_delta(request)


def _ports(
    *,
    recall: RecallStub | None = None,
    exact: ExactReadStub | None = None,
    handbook: HandbookStub | None = None,
    progress: ProgressStub | None = None,
) -> UsagePorts:
    return UsagePorts(
        recall=recall or RecallStub(),
        exact_read=exact or ExactReadStub(),
        handbook=handbook or HandbookStub(),
        progress=progress or ProgressStub(),
    )


def _declaration(
    *,
    request_id: str,
    task_id: str = "task_1",
    task_generation: int = 1,
    expected_revision: int = 1,
    directive_nonce: str = "nonce_1",
    checkpoint_type: str = "plan",
    goal: str = "Implement safe retries",
    files: tuple[str, ...] = (),
    modules: tuple[str, ...] = (),
    context_needs: tuple[str, ...] = (),
    mode_commands: tuple[dict[str, Any], ...] = (),
    work_focus: tuple[dict[str, Any], ...] = (),
    completion_claims: tuple[str, ...] = (),
    window_ref: str = "window_1",
    memory_status: str = "active",
    workspace_id: str = "workspace_1",
    project_id: str = "project_1",
    workspace_path: str = "D:/project",
    capabilities: tuple[str, ...] = ("apply", "verify_against"),
    max_context_tokens: int = 2500,
) -> CheckpointDeclaration:
    return CheckpointDeclaration.from_dict(
        {
            "schema": "assist_checkpoint.v2",
            "request_id": request_id,
            "checkpoint_type": checkpoint_type,
            "task_id": task_id,
            "task_generation": task_generation,
            "expected_task_revision": expected_revision,
            "directive_nonce": directive_nonce,
            "workspace_ref": {
                "workspace_id": workspace_id,
                "project_id": project_id,
                "workspace_path": workspace_path,
            },
            "task_understanding": {
                "goal": goal,
                "task_phase": (
                    "verify" if checkpoint_type == "verify" else "plan"
                ),
                "files": list(files),
                "modules": list(modules),
                "features": [],
                "users": [],
            },
            "planned_actions": ["Implement", "Verify"],
            "uncertainties": [],
            "known_evidence": [],
            "reported_conflicts": [],
            "context_needs": list(context_needs),
            "consumption_request": {
                "capabilities": list(capabilities),
                "output_target": "implementation_plan",
                "mode_commands": list(mode_commands),
                "work_focus_selectors": list(work_focus),
            },
            "conversation_coverage": {
                "window_ref": window_ref,
                "compaction_generation": 0,
                "memory_status": memory_status,
            },
            "limits": {
                "max_candidates": 8,
                "max_context_tokens": max_context_tokens,
            },
            "completion_claims": list(completion_claims),
        }
    )


def _empty_aggregate(task_id: str = "task_1") -> AssistTaskAggregate:
    return AssistTaskAggregate.new(
        task_id=task_id,
        agent_name="codex",
        session_ref="session_1",
        window_ref="window_1",
        workspace_id="workspace_1",
        workspace_path_fingerprint=_workspace_fingerprint("D:/project"),
        project_id="project_1",
        task_phase="plan",
        now=NOW,
    )


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    (
        ("request_id", "", "request_id_required"),
        ("request_id", "contains space", "request_id_invalid"),
        ("request_id", "r" * 193, "request_id_too_long"),
        ("task_id", "contains/slash", "assist_task_id_invalid"),
        ("directive_nonce", "contains space", "directive_nonce_invalid"),
    ),
)
def test_checkpoint_declaration_rejects_non_opaque_identity_fields(
    field: str,
    value: str,
    reason: str,
) -> None:
    payload = _declaration(request_id="valid_request").to_dict()
    payload[field] = value

    with pytest.raises(AssistDomainError, match=reason):
        CheckpointDeclaration.from_dict(payload)


@pytest.mark.parametrize(
    ("checkpoint_type", "task_id", "task_generation", "directive_nonce", "reason"),
    (
        ("plan", "task_1", 1, "", "assist_task_identity_incomplete"),
        ("plan", "", 0, "nonce_1", "assist_task_identity_incomplete"),
        ("replan", "", 0, "", "assist_existing_task_identity_required"),
        ("verify", "", 0, "", "assist_existing_task_identity_required"),
    ),
)
def test_checkpoint_declaration_allows_empty_identity_only_for_first_plan(
    checkpoint_type: str,
    task_id: str,
    task_generation: int,
    directive_nonce: str,
    reason: str,
) -> None:
    payload = _declaration(request_id="valid_request").to_dict()
    payload.update(
        {
            "checkpoint_type": checkpoint_type,
            "task_id": task_id,
            "task_generation": task_generation,
            "directive_nonce": directive_nonce,
            "completion_claims": (
                ["Implementation is complete."]
                if checkpoint_type == "verify"
                else []
            ),
        }
    )

    with pytest.raises(AssistDomainError, match=reason):
        CheckpointDeclaration.from_dict(payload)

    first_plan = _declaration(
        request_id="first_plan_without_hook",
        task_id="",
        task_generation=0,
        expected_revision=0,
        directive_nonce="",
    )
    assert first_plan.task_id == ""
    assert first_plan.directive_nonce == ""


def _binding(binding_id: str, coverage_key: str) -> EvidenceBinding:
    return EvidenceBinding(
        binding_id=binding_id,
        coverage_key=coverage_key,
        route_scope="public_project_work_progress",
        resource_kind="work_package",
        resource_id="wp_1",
        covered_context_types=("work_progress",),
        applicability_scope=declaration_applicability_scope(
            _declaration(request_id="binding_scope")
        ),
        source_applicability=BindingSourceApplicability(),
        exact_selector={
            "project_id": "project_1",
            "work_package_id": "wp_1",
            "catalog_revision": 1,
        },
        fragment_locator="public_work:exact_summary",
        usage_role="must_follow",
        content_fence=sha256_text(binding_id),
        permission_fence="grant:project_1:revision:1",
        lifecycle_fence="scope:project_1:epoch:1",
        invalidation_keys=(
            "work_view_token_changed",
            "permission_changed",
            "scope_changed",
        ),
    )


def _token(revision: int) -> WorkViewToken:
    return WorkViewToken(
        project_id="project_1",
        principal_fingerprint=sha256_text("user_1"),
        scope_lifecycle_epoch=1,
        acl_version=1,
        catalog_revision=revision,
        source_generation=revision,
        query_view_generation=revision,
        focus_digest=sha256_text("wp_1"),
        visible_object_digest=sha256_text(f"wp_1:{revision}"),
    )


def _unchanged_work_view(revision: int) -> ProgressDeltaResponse:
    return ProgressDeltaResponse(
        status="not_modified",
        work_view_token=_token(revision),
        context={"status": "not_modified"},
        relevant_items=(),
        coverage_complete=True,
        next_continuation=None,
        continuation_reset=False,
    )


def test_agent_instruction_never_truncates_delivered_envelopes_to_top_three() -> None:
    decision = SimpleNamespace(
        conflicts=(),
        envelopes=tuple(
            SimpleNamespace(action_delta=f"apply-action-{index}")
            for index in range(1, 6)
        ),
        lease=SimpleNamespace(bindings=()),
    )

    instruction = AssistOrchestrator._agent_instruction(decision, "plan")

    assert all(
        f"apply-action-{index}" in instruction for index in range(1, 6)
    )


@pytest.mark.parametrize(
    ("binding_states", "expected_text"),
    (
        (("valid",), "原权限与生命周期边界内复用"),
        (("dirty",), "正等待复核"),
        (("invalid",), "已失效或关闭"),
        (("closed",), "已失效或关闭"),
    ),
)
def test_agent_instruction_never_calls_non_valid_binding_covered(
    binding_states: tuple[str, ...], expected_text: str
) -> None:
    decision = SimpleNamespace(
        conflicts=(),
        envelopes=(),
        lease=SimpleNamespace(
            bindings=tuple(SimpleNamespace(state=state) for state in binding_states)
        ),
    )

    instruction = AssistOrchestrator._agent_instruction(decision, "replan")

    assert expected_text in instruction
    assert "已覆盖当前动作" not in instruction


def _assist_hook_payload(
    *,
    native_hook_event: str,
    native_payload: dict[str, Any],
    observed_order: int,
    agent_name: str = "cursor",
) -> dict[str, Any]:
    request = build_hook_request(
        agent_name=agent_name,
        native_hook_event=native_hook_event,
        native_payload=native_payload,
        workspace_path="D:/project",
        observed_order=observed_order,
    )
    payload = {
        key: value
        for key, value in request.items()
        if key != "governance_input"
    }
    payload["schema"] = HOOK_EVENT_SCHEMA
    payload["workspace_id"] = "workspace_1"
    return payload


def test_hook_ticket_checkpoint_and_clean_resume_share_one_aggregate(
    tmp_path: Path,
) -> None:
    first_hook = _assist_hook_payload(
        native_hook_event="beforeSubmitPrompt",
        native_payload={
            "session_id": "session-a",
            "thread_id": "thread-a",
            "turn_id": "turn-1",
        },
        observed_order=1,
    )
    candidate = {
        "resource_id": "rule_same_window",
        "resource_kind": "project_rule",
        "route_scope": "project_context_assets",
        "title": "Locally produced rule",
        "origin_window_id_hash": first_hook["window_ref"],
        "exact_selector": {"resource_id": "rule_same_window", "revision": 1},
    }
    recall = RecallStub((candidate,))
    exact = ExactReadStub()
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports(recall=recall, exact=exact)),
        clock=lambda: NOW,
    )

    started = orchestrator.hook_turn_start(first_hook)
    ticket = started["assist_ticket"]
    assert ticket["checkpoint_required"] is True

    checkpoint_payload = _declaration(
        request_id="req_hook_plan",
        task_id=ticket["task_id"],
        task_generation=ticket["task_generation"],
        expected_revision=ticket["expected_task_revision"],
        directive_nonce=ticket["directive_nonce"],
        context_needs=("module_constraints",),
        workspace_id="",
        # The Hook Ticket is intentionally minimal.  The Agent reports only
        # its memory coverage; the Orchestrator supplies the bound opaque
        # window from the Aggregate.
        window_ref="",
    ).to_dict()
    checkpoint = orchestrator.checkpoint(checkpoint_payload)
    assert checkpoint["status"] == "ok"
    assert checkpoint["schema"] == "assist_checkpoint_result.v3"
    assert checkpoint["intervention"] == "no_op"
    assert checkpoint["notification_decision"] == {
        "schema": "assist_notification_decision.v1",
        "delivery": "none",
        "required": False,
        "reason": "no_user_notification_needed",
        "message": "",
        "notice_items": [],
    }
    assert "user_message_if_needed" not in checkpoint
    assert exact.calls == 0
    assert any(item["reason"] == "same_window_echo" for item in checkpoint["skipped"])

    replay = orchestrator.checkpoint(checkpoint_payload)
    assert replay == checkpoint

    second_hook = _assist_hook_payload(
        native_hook_event="beforeSubmitPrompt",
        # Some hosts omit the otherwise stable thread id on later lifecycle
        # events.  The opaque conversation binding must still correlate them.
        native_payload={"session_id": "session-a", "turn_id": "turn-2"},
        observed_order=2,
    )
    resumed = orchestrator.hook_turn_start(second_hook)
    assert resumed["assist_ticket"]["task_id"] == ticket["task_id"]
    assert resumed["assist_ticket"]["expected_task_revision"] == checkpoint["task_revision"]
    assert resumed["assist_ticket"]["checkpoint_required"] is False
    assert resumed["checkpoint_directive"] == {}

    stopped = orchestrator.hook_stop(
        _assist_hook_payload(
            native_hook_event="Stop",
            native_payload={"session_id": "session-a", "status": "completed"},
            observed_order=3,
        )
    )
    assert stopped["status"] == "resumable"
    assert stopped["task_id"] == ticket["task_id"]

    # A delayed native retry is replayed exactly even though the task has
    # since closed; it cannot be reinterpreted as a new generation.
    assert orchestrator.hook_turn_start(second_hook) == resumed


def test_pre_tool_event_reissues_existing_pending_checkpoint_without_revision_churn(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: NOW,
    )
    started = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="beforeSubmitPrompt",
            native_payload={
                "session_id": "pending-session",
                "thread_id": "pending-thread",
                "turn_id": "pending-turn",
            },
            observed_order=1,
        )
    )
    ticket = started["assist_ticket"]

    pre_tool_payload = _assist_hook_payload(
        native_hook_event="PreToolUse",
        native_payload={
            "session_id": "pending-session",
            "thread_id": "pending-thread",
            "tool_use_id": "pending-tool",
        },
        observed_order=2,
    )
    carried = orchestrator.hook_observable_event(pre_tool_payload)

    assert carried["status"] == "ok"
    assert carried["assist_ticket"]["task_id"] == ticket["task_id"]
    assert carried["assist_ticket"]["expected_task_revision"] == ticket[
        "expected_task_revision"
    ]
    assert carried["checkpoint_directive"]["checkpoint_type"] == "plan"
    assert orchestrator.hook_observable_event(pre_tool_payload) == carried
    aggregate = store.load(ticket["task_id"], ticket["task_generation"])
    assert aggregate is not None
    assert aggregate.task_revision == ticket["expected_task_revision"]


def test_attention_control_is_cas_persistent_replayable_and_generation_local(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    store = SQLiteAssistTaskStore(home)
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: NOW,
    )
    planned = orchestrator.checkpoint(
        _declaration(
            request_id="attention_plan_1",
            task_id="",
            task_generation=0,
            expected_revision=0,
            directive_nonce="",
        ).to_dict()
    )
    ticket = planned["assist_ticket"]

    def command(
        request_id: str,
        *,
        expected_revision: int,
        directive_nonce: str,
        delivery_mode: str = "critical_only",
    ) -> dict[str, Any]:
        return {
            "schema": "assist_task_attention_command.v1",
            "request_id": request_id,
            "task_id": ticket["task_id"],
            "task_generation": ticket["task_generation"],
            "expected_task_revision": expected_revision,
            "directive_nonce": directive_nonce,
            "operation": "set_policy",
            "delivery_mode": delivery_mode,
            "allowed_notice_kinds": [],
            "notice_key": "",
            "control_source": "explicit_user_request",
            "control_evidence_ref": "message:attention-turn-1",
        }

    first_command = command(
        "attention_control_1",
        expected_revision=ticket["expected_task_revision"],
        directive_nonce=ticket["directive_nonce"],
    )
    controlled = orchestrator.control_attention(first_command)
    assert controlled["status"] == "ok"
    assert controlled["task_revision"] == ticket["expected_task_revision"] + 1
    assert controlled["attention_policy"]["delivery_mode"] == "critical_only"
    assert orchestrator.control_attention(first_command) == controlled

    conflicting = dict(first_command)
    conflicting["delivery_mode"] = "standard"
    assert orchestrator.control_attention(conflicting)["status"] == "conflict"

    no_op = orchestrator.control_attention(
        command(
            "attention_control_noop",
            expected_revision=controlled["task_revision"],
            directive_nonce=controlled["assist_ticket"]["directive_nonce"],
        )
    )
    assert no_op["status"] == "no_op"
    assert no_op["task_revision"] == controlled["task_revision"]

    stale = orchestrator.control_attention(
        command(
            "attention_control_stale",
            expected_revision=ticket["expected_task_revision"],
            directive_nonce=ticket["directive_nonce"],
        )
    )
    assert stale["status"] == "stale"
    assert stale["attention_policy"]["delivery_mode"] == "critical_only"

    restarted = AssistOrchestrator(
        SQLiteAssistTaskStore(home),
        ConsumptionKernel(_ports()),
        clock=lambda: NOW,
    )
    persisted = restarted.store.load(ticket["task_id"], 1)
    assert persisted is not None
    assert persisted.task_revision == controlled["task_revision"]
    assert persisted.attention_policy.delivery_mode == "critical_only"

    next_generation = restarted.checkpoint(
        _declaration(
            request_id="attention_plan_2",
            task_id=ticket["task_id"],
            task_generation=1,
            expected_revision=controlled["task_revision"],
            directive_nonce=controlled["assist_ticket"]["directive_nonce"],
            goal="Implement a different bounded task",
        ).to_dict()
    )
    assert next_generation["status"] == "ok"
    assert next_generation["task_generation"] == 2
    successor = restarted.store.load(ticket["task_id"], 2)
    assert successor is not None
    assert successor.attention_policy.delivery_mode == "standard"
    assert successor.attention_policy.notice_records == ()

    old_generation = restarted.control_attention(
        command(
            "attention_control_closed_generation",
            expected_revision=controlled["task_revision"],
            directive_nonce=controlled["assist_ticket"]["directive_nonce"],
        )
    )
    assert old_generation["status"] == "closed"


def test_verify_is_deferred_during_clean_tool_loop_and_delivered_at_stop(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: NOW,
    )
    started = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload={
                "session_id": "verify-loop-session",
                "thread_id": "verify-loop-thread",
                "turn_id": "verify-loop-turn",
            },
            observed_order=1,
            agent_name="codex",
        )
    )
    ticket = started["assist_ticket"]
    planned = orchestrator.checkpoint(
        _declaration(
            request_id="verify_loop_plan",
            task_id=ticket["task_id"],
            task_generation=ticket["task_generation"],
            expected_revision=ticket["expected_task_revision"],
            directive_nonce=ticket["directive_nonce"],
            workspace_id="",
            project_id="",
            mode_commands=(
                {
                    "operation": "activate",
                    "mode_kind": "professional_lens",
                    "subject_user_id": "user_a",
                    "allowed_uses": ["plan", "review"],
                    "activation_source": "explicit_user_request",
                    "activation_evidence_ref": "verify-loop-turn",
                },
            ),
        ).to_dict()
    )
    assert planned["assist_ticket"]["checkpoint_required"] is True
    assert store.load(ticket["task_id"], 1).pending_checkpoint == "verify"

    clean_tool = orchestrator.hook_observable_event(
        _assist_hook_payload(
            native_hook_event="PreToolUse",
            native_payload={
                "session_id": "verify-loop-session",
                "thread_id": "verify-loop-thread",
                "tool_use_id": "verify-loop-read",
                "tool_name": "Read",
            },
            observed_order=2,
            agent_name="codex",
        )
    )
    assert clean_tool == {
        "status": "no_op",
        "reason": "verification_deferred_to_completion_boundary",
    }
    aggregate = store.load(ticket["task_id"], 1)
    assert aggregate is not None
    assert aggregate.task_revision == planned["task_revision"]
    assert aggregate.pending_checkpoint == "verify"

    stopped = orchestrator.hook_stop(
        _assist_hook_payload(
            native_hook_event="Stop",
            native_payload={
                "session_id": "verify-loop-session",
                "thread_id": "verify-loop-thread",
                "status": "completed",
            },
            observed_order=3,
            agent_name="codex",
        )
    )
    assert stopped["status"] == "verification_required"
    assert stopped["checkpoint_directive"]["checkpoint_type"] == "verify"


def test_concurrent_first_events_for_one_host_alias_create_one_aggregate(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: NOW,
    )
    payloads = [
        _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload={
                "session_id": f"alias-session-{index}",
                "thread_id": "stable-host-task-alias",
                "turn_id": f"alias-turn-{index}",
            },
            observed_order=index + 1,
            agent_name="codex",
        )
        for index in range(8)
    ]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(orchestrator.hook_turn_start, payloads))

    assert {item["status"] for item in results}.issubset({"ok", "no_op"})
    assert any(item["status"] == "ok" for item in results)
    assert all(
        item.get("reason") == "assist_hook_observed_order_stale"
        for item in results
        if item["status"] == "no_op"
    )
    task_ids = {
        item["assist_ticket"]["task_id"]
        for item in results
        if item["status"] == "ok"
    }
    assert len(task_ids) == 1
    with sqlite3.connect(store.db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM assist_tasks").fetchone()[0] == 1
        assert db.execute(
            "SELECT COUNT(*) FROM host_task_bindings"
        ).fetchone()[0] == 1


def test_hook_identity_stripes_serialize_one_alias_but_not_other_windows(
    tmp_path: Path,
) -> None:
    orchestrator = AssistOrchestrator(
        SQLiteAssistTaskStore(tmp_path / "home"),
        ConsumptionKernel(_ports()),
        clock=lambda: NOW,
    )
    first = _assist_hook_payload(
        native_hook_event="UserPromptSubmit",
        native_payload={
            "session_id": "stripe-session-a",
            "thread_id": "stripe-host-alias-a",
            "turn_id": "stripe-turn-a",
        },
        observed_order=1,
        agent_name="codex",
    )
    same_alias = _assist_hook_payload(
        native_hook_event="UserPromptSubmit",
        native_payload={
            "session_id": "stripe-session-variant",
            "thread_id": "stripe-host-alias-a",
            "turn_id": "stripe-turn-variant",
        },
        observed_order=2,
        agent_name="codex",
    )
    first_lock = orchestrator._hook_identity_lock_for(first)
    assert orchestrator._hook_identity_lock_for(same_alias) is first_lock

    unrelated = None
    for index in range(1, 256):
        candidate = _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload={
                "session_id": f"stripe-session-{index}",
                "thread_id": f"stripe-host-alias-{index}",
                "turn_id": f"stripe-turn-{index}",
            },
            observed_order=100 + index,
            agent_name="codex",
        )
        if orchestrator._hook_identity_lock_for(candidate) is not first_lock:
            unrelated = candidate
            break
    assert unrelated is not None

    barrier = threading.Barrier(2)

    def reach_critical_section(
        payload: dict[str, Any],
        *,
        _retry_on_conflict: bool = True,
    ) -> dict[str, Any]:
        del _retry_on_conflict
        barrier.wait(timeout=2.0)
        return {"request_id": payload["request_id"]}

    orchestrator._hook_turn_start_locked = reach_critical_section  # type: ignore[method-assign]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(orchestrator.hook_turn_start, (first, unrelated))
        )

    assert {item["request_id"] for item in results} == {
        first["request_id"],
        unrelated["request_id"],
    }


def test_same_window_governance_echo_is_suppressed_before_exact_read() -> None:
    candidate = {
        "resource_id": "rule_1",
        "resource_kind": "project_rule",
        "route_scope": "project_context_assets",
        "title": "Retry rule",
        "origin_window_id_hash": "window_1",
        "exact_selector": {"resource_id": "rule_1", "revision": 1},
    }
    recall = RecallStub((candidate,))
    exact = ExactReadStub()
    kernel = ConsumptionKernel(_ports(recall=recall, exact=exact))
    decision = kernel.evaluate(
        _declaration(
            request_id="req_echo",
            files=("src/auth/login.py",),
            modules=("auth.login",),
            context_needs=("module_constraints",),
        ),
        _empty_aggregate(),
    )
    assert decision.envelopes == ()
    assert decision.intervention.intervention == "no_op"
    assert any(item["reason"] == "same_window_echo" for item in decision.skipped)
    assert exact.calls == 0

    authoritative = dict(candidate, new_authoritative_delta=True)
    exact2 = ExactReadStub()
    changed = ConsumptionKernel(
        _ports(recall=RecallStub((authoritative,)), exact=exact2)
    ).evaluate(
        _declaration(
            request_id="req_echo_authoritative",
            files=("src/auth/login.py",),
            modules=("auth.login",),
            context_needs=("module_constraints",),
        ),
        _empty_aggregate(),
    )
    assert len(changed.envelopes) == 1
    assert exact2.calls == 1


def test_permission_denial_reaches_kernel_as_typed_mandatory_signal() -> None:
    candidate = {
        "resource_id": "rule_permission_denied",
        "resource_kind": "project_rule",
        "route_scope": "project_context_assets",
        "title": "Restricted rule",
        "exact_selector": {
            "resource_id": "rule_permission_denied",
            "revision": 1,
        },
    }
    decision = ConsumptionKernel(
        _ports(
            recall=RecallStub((candidate,)),
            exact=ExactReadSequence(
                [{"status": "forbidden", "reason": "permission_denied"}]
            ),
        )
    ).evaluate(
        _declaration(
            request_id="req_permission_signal",
            context_needs=("module_constraints",),
        ),
        _empty_aggregate(),
    )
    assert decision.envelopes == ()
    assert len(decision.policy_signals) == 1
    assert decision.policy_signals[0].notice_kind == "permission_boundary"
    assert decision.policy_signals[0].required is True


def test_design_watch_revalidates_on_hook_invalidation_and_emits_only_revision_delta() -> None:
    candidate = {
        "resource_id": "design_retry",
        "resource_kind": "design_artifact",
        "route_scope": "design_thinking",
        "title": "Retry design",
        "exact_selector": {
            "resource_id": "design_retry",
            "canonical_revision": 1,
            "acl_version": 1,
            "lifecycle_epoch": 1,
        },
    }
    recall = RecallStub((candidate,))
    exact = ExactReadSequence(
        [
            {"status": "ok", "summary": "Retries require an idempotency key."},
            {"status": "ok", "summary": "Retries require an idempotency key."},
            {"status": "ok", "summary": "Retries require an idempotency key."},
            {
                "status": "ok",
                "summary": (
                    "Retries require an idempotency key. "
                    "Requests without a key must fail before retry."
                ),
            },
        ]
    )
    kernel = ConsumptionKernel(_ports(recall=recall, exact=exact))
    base = _empty_aggregate()
    declaration = _declaration(
        request_id="req_design_watch_start",
        context_needs=("current_design",),
        capabilities=("watch_delta",),
    )
    first = kernel.evaluate(declaration, base)
    assert first.envelopes[0].capability == "watch_delta"
    assert "建立 Design Watch" in first.envelopes[0].action_delta

    active = base.evolve(
        updated_at="2026-07-29T10:01:00+08:00",
        context_lease=first.lease,
        mode_instances=first.modes,
        application_cursors=first.cursors,
    )
    dirty_keys = kernel.invalidate(
        {"dirty_keys": ["conflict_changed"]},
        active,
    )
    assert dirty_keys == ("conflict_changed",)
    assert kernel.invalidate(
        {"file_mutation_observed": True},
        active,
    ) == ()
    dirty = active.mark_dirty(
        dirty_keys,
        updated_at="2026-07-29T10:02:00+08:00",
    )
    unchanged = kernel.evaluate(
        _declaration(
            request_id="req_design_watch_same",
            checkpoint_type="replan",
            context_needs=("current_design",),
            capabilities=("watch_delta",),
        ),
        dirty,
    )
    assert unchanged.envelopes == ()
    assert any(
        item["reason"] == "design_watch_not_modified"
        for item in unchanged.skipped
    )

    recall.candidates = (
        {
            **candidate,
            "exact_selector": {
                **candidate["exact_selector"],
                "canonical_revision": 2,
            },
        },
    )
    refreshed = dirty.evolve(
        updated_at="2026-07-29T10:03:00+08:00",
        context_lease=unchanged.lease,
        mode_instances=unchanged.modes,
        application_cursors=unchanged.cursors,
    ).mark_dirty(
        ("conflict_changed",),
        updated_at="2026-07-29T10:04:00+08:00",
    )
    changed = kernel.evaluate(
        _declaration(
            request_id="req_design_watch_changed",
            checkpoint_type="replan",
            context_needs=("current_design",),
            capabilities=("watch_delta",),
        ),
        refreshed,
    )
    assert len(changed.envelopes) == 1
    assert "1 项新增/变更" in changed.envelopes[0].action_delta
    assert changed.envelopes[0].payload.claims[0].claim == (
        "Requests without a key must fail before retry"
    )


def test_kernel_preserves_independent_route_result_when_recall_raises() -> None:
    recall = RaisingRecall()
    activate = {
        "operation": "activate",
        "mode_kind": "professional_lens",
        "subject_user_id": "user_a",
        "allowed_uses": ["plan", "review"],
        "activation_source": "explicit_user_request",
        "activation_evidence_ref": "partial-route-turn",
    }
    decision = ConsumptionKernel(
        _ports(recall=recall)  # type: ignore[arg-type]
    ).evaluate(
        _declaration(
            request_id="req_partial_recall",
            files=("src/auth/login.py",),
            modules=("auth.login",),
            context_needs=("module_constraints",),
            mode_commands=(activate,),
        ),
        _empty_aggregate(),
    )

    assert recall.calls == 1
    assert any(
        item.profile_id == "user_professional_lens.v1"
        for item in decision.envelopes
    )
    assert decision.intervention.intervention == "suggest"
    assert decision.query_statuses[0] == {
        "channel": "resource_recall",
        "status": "partial",
    }
    assert any(
        item["route_scope"] == "resource_recall"
        and item["reason"].startswith("resource_recall_unavailable")
        for item in decision.skipped
    )


def test_route1_verify_with_project_id_does_not_query_unrelated_public_work() -> None:
    base = _empty_aggregate()
    verification = _declaration(
        request_id="req_route1_verify_without_route4",
        checkpoint_type="verify",
        completion_claims=("Retry rule was verified.",),
        project_id="project_1",
    )
    route1_binding = EvidenceBinding(
        binding_id="binding_route1_verify",
        coverage_key="auth:rule:rule_retry",
        route_scope="project_context_assets",
        resource_kind="project_rule",
        resource_id="rule_retry",
        covered_context_types=("module_constraints",),
        applicability_scope=declaration_applicability_scope(verification),
        source_applicability=BindingSourceApplicability(),
        exact_selector={"resource_id": "rule_retry", "revision": 1},
        fragment_locator="project_context:exact_summary",
        usage_role="must_follow",
        content_fence=sha256_text("route1-content"),
        permission_fence="grant:route1:revision:1",
        lifecycle_fence="scope:route1:epoch:1",
        invalidation_keys=("selector_stale", "module_changed"),
    )
    aggregate = base.evolve(
        updated_at="2026-07-29T10:01:00+08:00",
        context_lease=base.context_lease.replace_bindings((route1_binding,)),
    )
    progress = ProgressStub()
    decision = ConsumptionKernel(
        _ports(progress=progress),
    ).evaluate(verification, aggregate)

    assert progress.query_requests == []
    assert all(
        item["channel"] != "progress_delta"
        for item in decision.query_statuses
    )


def test_professional_lens_reactivation_retires_old_instance_and_close_is_final(
    tmp_path: Path,
) -> None:
    handbook = HandbookStub()
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports(handbook=handbook)),
        clock=lambda: NOW,
    )
    activate = {
        "operation": "activate",
        "mode_kind": "professional_lens",
        "subject_user_id": "user_a",
        "allowed_uses": ["plan", "review"],
        "activation_source": "explicit_user_request",
        "activation_evidence_ref": "turn_1",
    }
    first_payload = _declaration(
        request_id="req_lens_1",
        task_id="",
        task_generation=0,
        expected_revision=0,
        directive_nonce="",
        mode_commands=(activate,),
    ).to_dict()
    first = orchestrator.checkpoint(first_payload)
    assert first["status"] == "ok"
    assert len(first["active_modes"]) == 1

    activate2 = dict(activate, activation_evidence_ref="turn_2")
    second_payload = _declaration(
        request_id="req_lens_2",
        task_id=first["task_id"],
        expected_revision=first["task_revision"],
        directive_nonce=first["assist_ticket"]["directive_nonce"],
        checkpoint_type="replan",
        mode_commands=(activate2,),
    ).to_dict()
    second = orchestrator.checkpoint(second_payload)
    assert second["status"] == "ok"
    assert len(second["active_modes"]) == 1
    aggregate = store.load(first["task_id"], 1)
    assert aggregate is not None
    assert [item.state for item in aggregate.mode_instances].count("active") == 1
    assert [item.state for item in aggregate.mode_instances].count("closed") == 1
    assert [item.state for item in aggregate.context_lease.bindings].count("valid") == 1
    assert [item.state for item in aggregate.context_lease.bindings].count("invalid") == 1

    close = {
        "operation": "close",
        "mode_kind": "professional_lens",
        "subject_user_id": "user_a",
        "allowed_uses": [],
        "activation_source": "",
        "activation_evidence_ref": "",
    }
    closed_result = orchestrator.checkpoint(
        _declaration(
            request_id="req_lens_close",
            task_id=first["task_id"],
            expected_revision=second["task_revision"],
            directive_nonce=second["assist_ticket"]["directive_nonce"],
            checkpoint_type="replan",
            mode_commands=(close,),
        ).to_dict()
    )
    assert closed_result["status"] == "ok"
    assert closed_result["active_modes"] == []
    aggregate = store.load(first["task_id"], 1)
    assert aggregate is not None
    assert {item.state for item in aggregate.mode_instances} == {"closed"}
    assert handbook.calls == 2


@pytest.mark.parametrize("capability", ("explain", "generate_from"))
def test_professional_lens_one_shot_consumes_exact_view_without_creating_mode(
    capability: str,
) -> None:
    handbook = HandbookStub(advance_revision=False)
    declaration = _declaration(
        request_id=f"req_lens_one_shot_{capability}",
    )
    declaration = replace(
        declaration,
        task_understanding=replace(
            declaration.task_understanding,
            users=("user_a",),
        ),
        consumption_request=replace(
            declaration.consumption_request,
            capabilities=(capability,),
            output_target="current_answer",
        ),
    )

    decision = ConsumptionKernel(_ports(handbook=handbook)).evaluate(
        declaration,
        _empty_aggregate(),
    )

    assert handbook.calls == 1
    assert len(decision.envelopes) == 1
    assert decision.envelopes[0].capability == capability
    assert decision.envelopes[0].output_target == "current_answer"
    assert decision.envelopes[0].payload.allowed_uses == (capability,)
    assert decision.modes == ()
    assert len(decision.new_bindings) == 1


def test_permission_invalidation_dirties_and_terminally_closes_professional_lens() -> None:
    handbook = HandbookStub(advance_revision=False)
    kernel = ConsumptionKernel(_ports(handbook=handbook))
    aggregate = _empty_aggregate("task_lens_permission")
    activate = {
        "operation": "activate",
        "mode_kind": "professional_lens",
        "subject_user_id": "user_a",
        "allowed_uses": ["plan", "review"],
        "activation_source": "explicit_user_request",
        "activation_evidence_ref": "permission-turn",
    }
    planned = kernel.evaluate(
        _declaration(
            request_id="req_lens_permission_plan",
            task_id=aggregate.task_id,
            mode_commands=(activate,),
        ),
        aggregate,
    )
    active = _apply_kernel_decision(aggregate, planned)
    dirty = active.mark_dirty(
        ("permission_changed",),
        updated_at="2026-07-29T10:01:00+08:00",
    )

    assert dirty.context_lease.bindings[0].state == "dirty"
    assert dirty.mode_instances[0].state == "dirty"

    class DeniedHandbook:
        def consume(self, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            return {"status": "forbidden", "reason": "permission_denied"}

    revalidated = ConsumptionKernel(
        _ports(handbook=DeniedHandbook())  # type: ignore[arg-type]
    ).evaluate(
        _declaration(
            request_id="req_lens_permission_replan",
            task_id=aggregate.task_id,
            checkpoint_type="replan",
        ),
        dirty,
    )

    assert all(item.state != "active" for item in revalidated.modes)
    assert revalidated.modes[-1].state == "closed"
    assert revalidated.lease.bindings[-1].state == "invalid"


def test_permission_revocation_chain_never_describes_invalid_guard_as_covered(
    tmp_path: Path,
) -> None:
    exact = ExactReadSequence(
        [
            {"status": "ok", "summary": "Use an idempotency key."},
            {"status": "forbidden", "reason": "permission_denied"},
        ]
    )
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(
            _ports(
                recall=RecallStub((_project_context_candidate(),)),
                exact=exact,
            )
        ),
        clock=Clock(),
    )
    identity = {
        "session_id": "permission-revocation-session",
        "thread_id": "permission-revocation-thread",
    }
    started = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload=identity,
            observed_order=1,
            agent_name="codex",
        )
    )
    ticket = started["assist_ticket"]
    planned = orchestrator.checkpoint(
        _declaration(
            request_id="permission_revocation_plan",
            task_id=ticket["task_id"],
            task_generation=ticket["task_generation"],
            expected_revision=ticket["expected_task_revision"],
            directive_nonce=ticket["directive_nonce"],
            modules=("auth.login",),
            context_needs=("module_constraints",),
            workspace_id="",
        ).to_dict()
    )
    assert planned["consumption_envelopes"]
    assert planned["active_modes"][0]["state"] == "active"

    invalidated = orchestrator.hook_observable_event(
        _assist_hook_payload(
            native_hook_event="PermissionRequest",
            native_payload={
                **identity,
                "tool_use_id": "permission-revocation-tool",
                "tool_name": "Bash",
            },
            observed_order=2,
            agent_name="codex",
        )
    )
    dirty_ticket = invalidated["assist_ticket"]
    assert invalidated["dirty_keys"] == ["permission_changed"]

    replanned = orchestrator.checkpoint(
        _declaration(
            request_id="permission_revocation_replan",
            task_id=dirty_ticket["task_id"],
            task_generation=dirty_ticket["task_generation"],
            expected_revision=dirty_ticket["expected_task_revision"],
            directive_nonce=dirty_ticket["directive_nonce"],
            checkpoint_type="replan",
            modules=("auth.login",),
            context_needs=("module_constraints",),
            workspace_id="",
        ).to_dict()
    )
    aggregate = store.load(
        dirty_ticket["task_id"], dirty_ticket["task_generation"]
    )

    assert replanned["consumption_envelopes"] == []
    assert replanned["lease_status"] == "invalidated"
    assert aggregate is not None
    assert aggregate.context_lease.state == "invalid"
    assert {item.state for item in aggregate.context_lease.bindings} == {"invalid"}
    assert {item.state for item in aggregate.mode_instances} == {"closed"}
    assert "已覆盖" not in replanned["agent_instruction"]
    assert "已失效或关闭" in replanned["agent_instruction"]
    notification = replanned["notification_decision"]
    assert notification["delivery"] == "deliver"
    assert notification["required"] is True
    assert {item["notice_kind"] for item in notification["notice_items"]} == {
        "permission_boundary"
    }


def test_work_cursor_not_modified_clears_dirty_and_changed_returns_delta() -> None:
    binding = _binding("binding_work_1", "wp_1:work_package:wp_1")
    cursor = ApplicationCursor(
        cursor_id="cursor_work_1",
        cursor_kind="public_work_pulse",
        state="dirty",
        payload=PublicWorkPulseCursorPayload(
            project_id="project_1",
            role_view="member",
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=("wp_1",),
            known_work_view_token=_token(1),
            last_delivered_fingerprint=sha256_text("old-work-view"),
            work_item_binding_ids=(binding.binding_id,),
        ),
    )
    aggregate = AssistTaskAggregate.new(
        task_id="task_work",
        agent_name="codex",
        session_ref="session_work",
        window_ref="window_work",
        workspace_id="workspace_1",
        workspace_path_fingerprint=_workspace_fingerprint("D:/project"),
        project_id="project_1",
        task_phase="implement",
        context_lease=ContextLease(
            lease_id="lease_work",
            state="valid",
            covered_context_types=("work_progress",),
            bindings=(binding,),
        ),
        now=NOW,
    ).evolve(
        updated_at=NOW,
        application_cursors=(cursor,),
    )
    progress = ProgressStub()
    progress.responses.append(
        ProgressDeltaResponse(
            status="not_modified",
            work_view_token=_token(1),
            context={"status": "not_modified"},
            relevant_items=(),
        )
    )
    kernel = ConsumptionKernel(_ports(progress=progress))
    no_delta = kernel.evaluate(
        _declaration(
            request_id="req_work_same",
            task_id="task_work",
            expected_revision=aggregate.task_revision,
            context_needs=("work_progress",),
            work_focus=({"object_kind": "work_package", "object_id": "wp_1"},),
        ),
        aggregate,
    )
    assert no_delta.envelopes == ()
    assert no_delta.cursors[0].state == "active"
    assert {
        "channel": "progress_delta",
        "status": "not_modified",
    } in no_delta.query_statuses
    assert progress.read_calls == 0

    refreshed = aggregate.evolve(
        updated_at="2026-07-29T10:01:00+08:00",
        context_lease=no_delta.lease,
        mode_instances=no_delta.modes,
        application_cursors=no_delta.cursors,
    )
    progress.responses.append(
        ProgressDeltaResponse(
            status="changed",
            work_view_token=_token(2),
            context={
                "project": {"project_id": "project_1", "role": "member"},
                "allowed_next_actions": [
                    "submit_contribution",
                    "decide_scope",
                    "verify",
                ],
            },
            relevant_items=(
                {
                    "object_kind": "work_package",
                    "work_package_id": "wp_1",
                    "compact": {
                        "title": "Retry implementation",
                        "summary": "Ready for implementation and review.",
                        "next_best_action": "Implement the retry fence.",
                        "decision_queue": ["Choose the retry ownership boundary."],
                        "verification_state": "ready_for_verification",
                    },
                    "exact_selector": {
                        "project_id": "project_1",
                        "work_package_id": "wp_1",
                        "catalog_revision": 2,
                    },
                },
            ),
        )
    )
    changed = kernel.evaluate(
        _declaration(
            request_id="req_work_changed",
            task_id="task_work",
            expected_revision=refreshed.task_revision,
            context_needs=("work_progress",),
            work_focus=(
                {"object_kind": "workstream", "object_id": "stream_1"},
                {"object_kind": "feature", "object_id": "feature_1"},
                {"object_kind": "work_package", "object_id": "wp_1"},
            ),
        ),
        refreshed,
    )
    assert len(changed.envelopes) == 1
    assert changed.envelopes[0].payload_type == "work_application_view"
    assert changed.cursors[0].state == "active"
    assert changed.cursors[0].payload.focus_workstream_ids == ("stream_1",)
    assert changed.cursors[0].payload.focus_feature_ids == ("feature_1",)
    assert changed.cursors[0].payload.focus_work_package_ids == ("wp_1",)
    assert changed.cursors[0].payload.known_work_view_token == _token(2)
    assert progress.query_requests[0].known_work_view_token == _token(1)
    assert progress.read_calls == 1
    assert {
        item.item_kind for item in changed.envelopes[0].payload.items
    } >= {
        "work_delta",
        "next_best_action",
        "decision_queue",
        "verification_queue",
    }

    active_binding_id = changed.cursors[0].payload.work_item_binding_ids[0]
    orphan_binding = _binding(
        "binding_work_orphan",
        "wp_orphan:work_package:wp_orphan",
    )
    lease_with_orphan = changed.lease.replace_bindings(
        (*changed.lease.bindings, orphan_binding)
    )
    changed_aggregate = refreshed.evolve(
        updated_at="2026-07-29T10:02:00+08:00",
        context_lease=lease_with_orphan,
        mode_instances=changed.modes,
        application_cursors=changed.cursors,
    )
    progress.responses.append(
        ProgressDeltaResponse(
            status="changed",
            work_view_token=_token(3),
            context={
                "project": {"project_id": "project_1", "role": "member"},
                "allowed_next_actions": [],
            },
            relevant_items=(),
        )
    )
    emptied = kernel.evaluate(
        _declaration(
            request_id="req_work_empty",
            task_id="task_work",
            expected_revision=changed_aggregate.task_revision,
            context_needs=("work_progress",),
            work_focus=(
                {"object_kind": "work_package", "object_id": "wp_1"},
            ),
        ),
        changed_aggregate,
    )
    assert emptied.envelopes == ()
    assert emptied.lease_status == "invalidated"
    assert emptied.cursors[0].payload.known_work_view_token == _token(3)
    assert emptied.cursors[0].payload.work_item_binding_ids == ()
    assert progress.read_calls == 1
    assert next(
        item
        for item in emptied.lease.bindings
        if item.binding_id == active_binding_id
    ).state == "invalid"
    assert next(
        item
        for item in emptied.lease.bindings
        if item.binding_id == orphan_binding.binding_id
    ).state == "invalid"
    assert emptied.lease.state == "invalid"


@pytest.mark.parametrize(
    ("max_workers", "expected_recall_calls"),
    ((1, 0), (2, 1)),
)
def test_slow_recall_does_not_starve_public_work_binding_lease_or_cursor(
    max_workers: int,
    expected_recall_calls: int,
) -> None:
    recall = SlowRecall(0.15)
    progress = SlowProgressStub(0.08)
    progress.responses.append(
        ProgressDeltaResponse(
            status="changed",
            work_view_token=_token(2),
            context={
                "project": {"project_id": "project_1", "role": "member"},
                "allowed_next_actions": ["implement", "verify"],
            },
            relevant_items=(
                {
                    "object_kind": "work_package",
                    "work_package_id": "wp_recall_isolation",
                    "status": "ready",
                    "compact": {
                        "title": "Recall-independent work package",
                        "summary": "Implement the isolated work pulse.",
                        "verification_state": "missing",
                    },
                    "exact_selector": {
                        "project_id": "project_1",
                        "work_package_id": "wp_recall_isolation",
                        "catalog_revision": 2,
                    },
                },
            ),
        )
    )
    executor = BoundedExecutor(max_workers=max_workers, max_pending=2)
    try:
        kernel = ConsumptionKernel(
            _ports(recall=recall, progress=progress),
            read_executor=executor,
            soft_timeout_seconds=0.04,
            hard_timeout_seconds=0.25,
        )
        aggregate = _empty_aggregate()
        decision = kernel.evaluate(
            _declaration(
                request_id="req_recall_isolation",
                files=("src/retry.py",),
                context_needs=("module_constraints", "work_progress"),
                work_focus=(
                    {
                        "object_kind": "work_package",
                        "object_id": "wp_recall_isolation",
                    },
                ),
            ),
            aggregate,
        )

        assert recall.calls == expected_recall_calls
        assert decision.lease_status == "established"
        assert any(
            item.route_scope == "public_project_work_progress"
            and item.resource_id == "wp_recall_isolation"
            for item in decision.lease.bindings
        )
        assert any(
            item.cursor_kind == "public_work_pulse" for item in decision.cursors
        )
        assert {"channel": "progress_delta", "status": "changed"} in (
            decision.query_statuses
        )
        assert {
            "channel": "resource_recall",
            "status": "partial",
        } in decision.query_statuses

        active = _apply_kernel_decision(aggregate, decision)
        progress.responses.append(
            ProgressDeltaResponse(
                status="not_modified",
                work_view_token=_token(2),
                context={"status": "not_modified"},
                relevant_items=(),
            )
        )
        follow_up = kernel.evaluate(
            _declaration(
                request_id="req_recall_isolation_reuse",
                task_id=active.task_id,
                checkpoint_type="replan",
                files=("src/retry.py",),
                context_needs=("work_progress",),
                work_focus=(
                    {
                        "object_kind": "work_package",
                        "object_id": "wp_recall_isolation",
                    },
                ),
            ),
            active,
        )

        assert progress.query_requests[-1].known_work_view_token == _token(2)
        assert progress.read_calls == 1
        assert {"channel": "progress_delta", "status": "not_modified"} in (
            follow_up.query_statuses
        )
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


def test_empty_project_work_delta_establishes_project_level_cursor() -> None:
    progress = ProgressStub()
    progress.responses.append(
        ProgressDeltaResponse(
            status="changed",
            work_view_token=_token(1),
            context={
                "project": {"project_id": "project_1", "role": "member"},
                "allowed_next_actions": [],
            },
            relevant_items=(),
        )
    )

    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_work_project_empty",
            goal=" ".join(f"work_term_{index}" for index in range(40)),
            context_needs=("work_progress",),
        ),
        _empty_aggregate(),
    )

    assert decision.envelopes == ()
    assert len(decision.cursors) == 1
    assert decision.cursors[0].payload.focus_work_package_ids == ()
    assert decision.cursors[0].payload.known_work_view_token == _token(1)
    assert decision.cursors[0].payload.work_item_binding_ids == ()
    assert {"channel": "progress_delta", "status": "changed"} in decision.query_statuses
    assert validate_search_query(
        progress.query_requests[0].query,
        allow_empty=False,
    ).value == progress.query_requests[0].query


class EnvelopeAdapter(BaseRouteAdapter):
    query_kind = "none"

    def __init__(self, profile: Any, index: int) -> None:
        self.profile = profile
        self.index = index
        self.compose_calls = 0

    def match(self, declaration: Any, aggregate: Any) -> MatchResult:
        del declaration, aggregate
        return MatchResult(True, ("test",))

    def plan_query(self, match: MatchResult) -> QueryPlan:
        del match
        return QueryPlan("none", False, "test")

    def consume(self, value: Any) -> AdapterResult:
        binding = EvidenceBinding(
            binding_id=f"binding_limit_{self.index}",
            coverage_key=f"limit:{self.index}",
            route_scope=self.profile.route_scope,
            resource_kind="context_asset",
            resource_id=f"resource_{self.index}",
            covered_context_types=(),
            applicability_scope=declaration_applicability_scope(
                value.declaration
            ),
            source_applicability=BindingSourceApplicability(),
            exact_selector={"resource_id": f"resource_{self.index}", "revision": 1},
            fragment_locator="claim:1",
            usage_role="reference",
            content_fence=sha256_text(f"content:{self.index}"),
            permission_fence=f"grant:{self.index}:revision:1",
            lifecycle_fence=f"scope:{self.index}:epoch:1",
            invalidation_keys=("selector_stale",),
        )
        claim = EvidenceClaim.from_evidence(
            exact_selector=binding.exact_selector,
            fragment_locator=binding.fragment_locator,
            claim=f"Claim {self.index}",
            role="reference",
        )
        envelope = ConsumptionEnvelope(
            envelope_id=f"envelope_limit_{self.index}",
            profile_id=self.profile.profile_id,
            payload_type="evidence_claims",
            evidence_binding_ids=(binding.binding_id,),
            capability="explain",
            output_target="implementation_plan",
            authority_domain=self.profile.authority_domain,
            freshness="current",
            confidence="high",
            applies_to=("workspace:workspace_1",),
            action_delta=f"Apply claim {self.index}",
            must_not_claim=(),
            conflict_keys=(),
            invalidation_keys=("selector_stale",),
            payload=EvidenceClaimsPayload((claim,)),
        )
        return AdapterResult(bindings=(binding,), envelopes=(envelope,))

    def compose(self, envelopes: Any, precedence_policy: Any) -> Any:
        self.compose_calls += 1
        assert tuple(precedence_policy["groups"])[0] == "must_follow"
        return super().compose(envelopes, precedence_policy)


def test_consumption_kernel_composes_every_matching_route_without_fixed_top_n() -> None:
    profiles = ConsumptionProfileRegistry()
    adapters = tuple(
        EnvelopeAdapter(profile, index)
        for index, profile in enumerate(DEFAULT_PROFILES, start=1)
    )
    decision = ConsumptionKernel(
        _ports(),
        profiles=profiles,
        adapters=adapters,
    ).evaluate(
        _declaration(request_id="req_limit"),
        _empty_aggregate(),
    )
    assert len(decision.envelopes) == len(DEFAULT_PROFILES)
    assert {item.profile_id for item in decision.envelopes} == {
        profile.profile_id for profile in DEFAULT_PROFILES
    }
    assert all(adapter.compose_calls == 1 for adapter in adapters)


def test_consumption_kernel_enforces_context_token_budget_deterministically() -> None:
    adapters = tuple(
        EnvelopeAdapter(profile, index)
        for index, profile in enumerate(DEFAULT_PROFILES, start=1)
    )
    declaration = _declaration(
        request_id="req_context_budget",
        max_context_tokens=256,
    )
    first = ConsumptionKernel(
        _ports(),
        adapters=adapters,
    ).evaluate(declaration, _empty_aggregate())
    second = ConsumptionKernel(
        _ports(),
        adapters=tuple(
            EnvelopeAdapter(profile, index)
            for index, profile in enumerate(DEFAULT_PROFILES, start=1)
        ),
    ).evaluate(declaration, _empty_aggregate())

    assert [item.envelope_id for item in first.envelopes] == [
        item.envelope_id for item in second.envelopes
    ]
    rejected = [
        item
        for item in first.skipped
        if item["reason"] == "context_token_budget_exceeded"
    ]
    assert rejected
    assert len(first.envelopes) < len(DEFAULT_PROFILES)
    delivered_binding_ids = {
        binding_id
        for envelope in first.envelopes
        for binding_id in envelope.evidence_binding_ids
    }
    assert {item.binding_id for item in first.new_bindings} == delivered_binding_ids
    assert any(
        item["channel"] == "context_budget"
        and item["status"].startswith("trimmed:")
        for item in first.query_statuses
    )


class SlowEnvelopeAdapter(EnvelopeAdapter):
    def consume(self, value: Any) -> AdapterResult:
        time.sleep(0.2)
        return super().consume(value)


def test_checkpoint_hard_deadline_returns_partial_without_blocking_agent() -> None:
    adapters = tuple(
        SlowEnvelopeAdapter(profile, index)
        for index, profile in enumerate(DEFAULT_PROFILES, start=1)
    )
    base = _empty_aggregate()
    checkpoint = _declaration(request_id="req_hard_timeout")
    retained = EvidenceBinding(
        binding_id="binding_timeout_retry",
        coverage_key="workspace:context_asset:timeout",
        route_scope="project_context_assets",
        resource_kind="context_asset",
        resource_id="timeout",
        covered_context_types=("module_constraints",),
        applicability_scope=declaration_applicability_scope(checkpoint),
        source_applicability=BindingSourceApplicability(),
        exact_selector={"resource_id": "timeout", "revision": 1},
        fragment_locator="claim:1",
        usage_role="reference",
        content_fence=sha256_text("timeout-content"),
        permission_fence="grant:timeout:revision:1",
        lifecycle_fence="scope:timeout:epoch:1",
        invalidation_keys=("selector_stale",),
        state="dirty",
    )
    aggregate = base.evolve(
        updated_at="2026-07-29T10:01:00+08:00",
        context_lease=base.context_lease.replace_bindings((retained,)),
    )
    started = time.monotonic()
    decision = ConsumptionKernel(
        _ports(),
        adapters=adapters,
        soft_timeout_seconds=0.01,
        hard_timeout_seconds=0.04,
    ).evaluate(
        checkpoint,
        aggregate,
    )
    elapsed = time.monotonic() - started

    assert elapsed < 0.15
    assert decision.envelopes == ()
    assert decision.intervention.intervention == "no_op"
    assert decision.lease.state == "dirty"
    assert decision.lease.bindings == (retained,)
    assert any(
        item["reason"] == "checkpoint_hard_timeout"
        for item in decision.skipped
    )
    assert {
        "channel": "checkpoint_budget",
        "status": "hard_timeout",
    } in decision.query_statuses


class CountingKernel:
    def __init__(self, delegate: ConsumptionKernel) -> None:
        self.delegate = delegate
        self.calls = 0

    def evaluate(self, declaration: Any, aggregate: Any) -> Any:
        self.calls += 1
        return self.delegate.evaluate(declaration, aggregate)

    def invalidate(self, event: Any, aggregate: Any) -> Any:
        return self.delegate.invalidate(event, aggregate)


class Clock:
    def __init__(self) -> None:
        self.minute = 0

    def __call__(self) -> str:
        value = f"2026-07-29T10:{self.minute:02d}:00+08:00"
        self.minute += 1
        return value


def _hook_payload(request_id: str, *, status: str = "") -> dict[str, Any]:
    return {
        "schema": "assist_hook_event.v1",
        "request_id": request_id,
        "conversation_identity_reliable": True,
        "agent_name": "codex",
        "native_hook_event": "SessionStop" if status else "SessionStart",
        "lifecycle": "stop" if status else "turn_start",
        "workspace_path": "D:/workspace/project",
        "workspace_id": "workspace_hook_1",
        "observed_order": 2 if status else 1,
        "session_ref": "session_hook_1",
        "window_ref": "window_hook_1",
        "host_task_ref": "host_task_1",
        "conversation_cursor_ref": "conversation_cursor_1",
        "event": ({"status": status} if status else {}),
        "capability_report": {"level": "A"},
    }


def test_orchestrator_stale_cas_exact_replay_and_stop_receipts(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    kernel = CountingKernel(ConsumptionKernel(_ports()))
    orchestrator = AssistOrchestrator(store, kernel, clock=Clock())  # type: ignore[arg-type]
    start_payload = _hook_payload("hook_start_1")
    started = orchestrator.hook_turn_start(start_payload)
    assert started["status"] == "ok"
    assert orchestrator.hook_turn_start(start_payload) == started

    ticket = started["assist_ticket"]
    checkpoint_payload = _declaration(
        request_id="checkpoint_1",
        task_id=ticket["task_id"],
        expected_revision=ticket["expected_task_revision"],
        directive_nonce=ticket["directive_nonce"],
        workspace_id="",
        workspace_path="D:/workspace/project",
    ).to_dict()
    first = orchestrator.checkpoint(checkpoint_payload)
    assert first["status"] == "ok"
    calls_after_first = kernel.calls
    replay = orchestrator.checkpoint(checkpoint_payload)
    assert replay == first
    assert kernel.calls == calls_after_first

    stale_payload = _declaration(
        request_id="checkpoint_stale",
        task_id=ticket["task_id"],
        expected_revision=ticket["expected_task_revision"],
        directive_nonce=ticket["directive_nonce"],
        checkpoint_type="replan",
        workspace_id="",
        workspace_path="D:/workspace/project",
    ).to_dict()
    stale = orchestrator.checkpoint(stale_payload)
    assert stale["status"] == "stale"
    assert stale["task_revision"] == first["task_revision"]
    assert kernel.calls == calls_after_first

    stop_payload = _hook_payload("hook_stop_1", status="completed")
    stopped = orchestrator.hook_stop(stop_payload)
    assert stopped["status"] == "resumable"
    assert orchestrator.hook_stop(stop_payload) == stopped
    usage = store.list_task_receipts(
        ticket["task_id"], 1, receipt_kind="usage"
    )
    resumes = store.list_task_receipts(
        ticket["task_id"], 1, receipt_kind="resume"
    )
    assert stopped["usage_receipt_id"] in {item.receipt_id for item in usage}
    assert stopped["resume_receipt_id"] in {item.receipt_id for item in resumes}
    aggregate = store.load(ticket["task_id"], 1)
    assert aggregate is not None and aggregate.status == "resumable"

    conflicting_stop = dict(stop_payload)
    conflicting_stop["event"] = {"status": "failed"}
    assert orchestrator.hook_stop(conflicting_stop) == {
        "status": "conflict",
        "reason": "assist_request_id_payload_conflict",
    }


def test_plan_starts_one_atomic_semantic_generation_and_replan_stays_in_it(
    tmp_path: Path,
) -> None:
    handbook = HandbookStub()
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports(handbook=handbook)),
        clock=Clock(),
    )
    hook = _assist_hook_payload(
        native_hook_event="beforeSubmitPrompt",
        native_payload={"session_id": "semantic-s", "thread_id": "semantic-w"},
        observed_order=1,
    )
    started = orchestrator.hook_turn_start(hook)
    first_ticket = started["assist_ticket"]
    activate = {
        "operation": "activate",
        "mode_kind": "professional_lens",
        "subject_user_id": "user_a",
        "allowed_uses": ["plan", "review"],
        "activation_source": "explicit_user_request",
        "activation_evidence_ref": "turn_semantic_1",
    }
    first = orchestrator.checkpoint(
        _declaration(
            request_id="semantic_plan_1",
            task_id=first_ticket["task_id"],
            task_generation=first_ticket["task_generation"],
            expected_revision=first_ticket["expected_task_revision"],
            directive_nonce=first_ticket["directive_nonce"],
            workspace_id="",
            mode_commands=(activate,),
        ).to_dict()
    )
    assert first["status"] == "ok"
    assert first["task_generation"] == 1
    assert first["completion_check_required"] is True

    generation_plan = _declaration(
        request_id="semantic_plan_2",
        task_id=first["task_id"],
        task_generation=first["task_generation"],
        expected_revision=first["task_revision"],
        directive_nonce=first["assist_ticket"]["directive_nonce"],
        goal="Implement a different semantic task",
        workspace_id="",
    ).to_dict()
    second = orchestrator.checkpoint(generation_plan)
    assert second["status"] == "ok"
    assert second["task_generation"] == 2
    assert second["task_revision"] == 2
    assert orchestrator.checkpoint(generation_plan) == second

    old = store.load(first["task_id"], 1)
    new = store.load(first["task_id"], 2)
    assert old is not None and old.status == "closed"
    assert {item.state for item in old.mode_instances} == {"closed"}
    assert {item.state for item in old.context_lease.bindings} == {"closed"}
    assert new is not None
    assert new.mode_instances == ()
    assert new.context_lease.bindings == ()

    replanned = orchestrator.checkpoint(
        _declaration(
            request_id="semantic_replan_2",
            checkpoint_type="replan",
            task_id=second["task_id"],
            task_generation=second["task_generation"],
            expected_revision=second["task_revision"],
            directive_nonce=second["assist_ticket"]["directive_nonce"],
            goal="Refine the same semantic task",
            workspace_id="",
        ).to_dict()
    )
    assert replanned["status"] == "ok"
    assert replanned["task_generation"] == 2

    stale_old = orchestrator.checkpoint(
        _declaration(
            request_id="semantic_old_ticket",
            checkpoint_type="replan",
            task_id=first["task_id"],
            task_generation=1,
            expected_revision=first["task_revision"],
            directive_nonce=first["assist_ticket"]["directive_nonce"],
            workspace_id="",
        ).to_dict()
    )
    assert stale_old["status"] == "stale"
    assert stale_old["assist_ticket"]["task_generation"] == 2
    assert stale_old["assist_ticket"]["expected_task_revision"] == replanned[
        "task_revision"
    ]


def test_hook_ticket_is_bound_to_normalized_workspace_and_project(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    kernel = CountingKernel(ConsumptionKernel(_ports()))
    orchestrator = AssistOrchestrator(store, kernel, clock=Clock())  # type: ignore[arg-type]
    hook = _assist_hook_payload(
        native_hook_event="beforeSubmitPrompt",
        native_payload={"session_id": "bound-s", "thread_id": "bound-w"},
        observed_order=1,
    )
    hook["workspace_id"] = "workspace_formal"
    started = orchestrator.hook_turn_start(hook)
    ticket = started["assist_ticket"]
    accepted = orchestrator.checkpoint(
        _declaration(
            request_id="bound_ok",
            task_id=ticket["task_id"],
            task_generation=ticket["task_generation"],
            expected_revision=ticket["expected_task_revision"],
            directive_nonce=ticket["directive_nonce"],
            workspace_id="workspace_formal",
            workspace_path="D:/project/.",
        ).to_dict()
    )
    assert accepted["status"] == "ok"
    calls = kernel.calls

    for request_id, workspace_id, project_id, workspace_path, nonce in (
        (
            "bound_bad_path",
            "workspace_formal",
            "project_1",
            "D:/different-project",
            accepted["assist_ticket"]["directive_nonce"],
        ),
        (
            "bound_bad_workspace",
            "workspace_other",
            "project_1",
            "D:/project",
            accepted["assist_ticket"]["directive_nonce"],
        ),
        (
            "bound_bad_project",
            "workspace_formal",
            "project_2",
            "D:/project",
            accepted["assist_ticket"]["directive_nonce"],
        ),
    ):
        rejected = orchestrator.checkpoint(
            _declaration(
                request_id=request_id,
                checkpoint_type="replan",
                task_id=accepted["task_id"],
                task_generation=accepted["task_generation"],
                expected_revision=accepted["task_revision"],
                directive_nonce=nonce,
                workspace_id=workspace_id,
                project_id=project_id,
                workspace_path=workspace_path,
            ).to_dict()
        )
        assert rejected["status"] == "invalid_request"
    missing_nonce = _declaration(
        request_id="bound_missing_nonce",
        checkpoint_type="replan",
        task_id=accepted["task_id"],
        task_generation=accepted["task_generation"],
        expected_revision=accepted["task_revision"],
        directive_nonce=accepted["assist_ticket"]["directive_nonce"],
        workspace_id="workspace_formal",
        project_id="project_1",
        workspace_path="D:/project",
    ).to_dict()
    missing_nonce["directive_nonce"] = ""
    rejected = orchestrator.checkpoint(missing_nonce)
    assert rejected["status"] == "invalid_request"
    assert rejected["reason"] == "assist_existing_task_identity_required"
    assert kernel.calls == calls


def test_unreliable_anonymous_hook_fails_closed_to_explicit_checkpoint(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    kernel = CountingKernel(ConsumptionKernel(_ports()))
    orchestrator = AssistOrchestrator(store, kernel, clock=Clock())  # type: ignore[arg-type]
    payload = _hook_payload("anonymous_turn")
    payload["conversation_identity_reliable"] = False
    payload["session_ref"] = stable_id("session", "codex:unknown")
    payload["window_ref"] = stable_id("window", "codex:default")
    payload["host_task_ref"] = ""
    result = orchestrator.hook_turn_start(payload)
    assert result["status"] == "explicit_checkpoint_required"
    assert result["reason"] == "assist_conversation_identity_unreliable"
    assert store.load_latest(orchestrator._hook_task_id(payload)) is None
    assert kernel.calls == 0


def test_ignored_stop_replays_after_same_window_becomes_active(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: NOW,
    )
    stop = _assist_hook_payload(
        native_hook_event="Stop",
        native_payload={
            "session_id": "late-stop-session",
            "thread_id": "late-stop-window",
            "status": "completed",
        },
        observed_order=1,
        agent_name="codex",
    )

    ignored = orchestrator.hook_stop(stop)
    assert ignored == {"status": "ignored", "reason": "assist_task_not_found"}
    receipt = store.get_idempotency_receipt(stop["request_id"])
    assert receipt is not None and receipt.aggregate_snapshot is None

    started = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload={
                "session_id": "late-stop-session",
                "thread_id": "late-stop-window",
                "turn_id": "late-stop-turn",
            },
            observed_order=2,
            agent_name="codex",
        )
    )
    ticket = started["assist_ticket"]

    assert orchestrator.hook_stop(stop) == ignored
    aggregate = store.load(ticket["task_id"], ticket["task_generation"])
    assert aggregate is not None
    assert aggregate.status == "active"
    assert aggregate.task_revision == ticket["expected_task_revision"]


def test_concurrent_noop_hook_decisions_have_one_receipt_and_no_authority_reads(
    tmp_path: Path,
) -> None:
    recall = RecallStub()
    exact = ExactReadStub()
    handbook = HandbookStub()
    progress = ProgressStub()
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(
            _ports(
                recall=recall,
                exact=exact,
                handbook=handbook,
                progress=progress,
            )
        ),
        clock=lambda: NOW,
    )
    stop = _assist_hook_payload(
        native_hook_event="Stop",
        native_payload={
            "session_id": "noop-race-session",
            "thread_id": "noop-race-window",
            "status": "completed",
        },
        observed_order=500,
        agent_name="codex",
    )

    started_at = time.monotonic()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(orchestrator.hook_stop, [stop] * 32))
    elapsed = time.monotonic() - started_at

    assert results == [results[0]] * len(results)
    assert results[0] == {
        "status": "ignored",
        "reason": "assist_task_not_found",
    }
    assert elapsed < 5.0
    assert recall.calls == 0
    assert exact.calls == 0
    assert handbook.calls == 0
    assert progress.query_requests == []
    assert progress.read_calls == 0
    with sqlite3.connect(store.db_path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM request_receipts WHERE request_id=?",
            (stop["request_id"],),
        ).fetchone()[0] == 1


def test_stop_keeps_task_open_when_only_professional_lens_is_revalidated(
    tmp_path: Path,
) -> None:
    handbook = HandbookStub(advance_revision=False)
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports(handbook=handbook)),
        clock=Clock(),
    )
    start_hook = _assist_hook_payload(
        native_hook_event="UserPromptSubmit",
        native_payload={"session_id": "verify-s", "thread_id": "verify-w"},
        observed_order=1,
        agent_name="codex",
    )
    started = orchestrator.hook_turn_start(start_hook)
    ticket = started["assist_ticket"]
    planned = orchestrator.checkpoint(
        _declaration(
            request_id="verify_plan",
            task_id=ticket["task_id"],
            task_generation=ticket["task_generation"],
            expected_revision=ticket["expected_task_revision"],
            directive_nonce=ticket["directive_nonce"],
            workspace_id="",
            project_id="",
            mode_commands=(
                {
                    "operation": "activate",
                    "mode_kind": "professional_lens",
                    "subject_user_id": "user_a",
                    "allowed_uses": ["plan", "review"],
                    "activation_source": "explicit_user_request",
                    "activation_evidence_ref": "verify_turn",
                },
            ),
        ).to_dict()
    )
    assert planned["assist_ticket"]["checkpoint_required"] is True

    first_stop = _assist_hook_payload(
        native_hook_event="Stop",
        native_payload={"session_id": "verify-s", "status": "completed"},
        observed_order=2,
        agent_name="codex",
    )
    blocked = orchestrator.hook_stop(first_stop)
    assert blocked["status"] == "verification_required"
    assert blocked["checkpoint_directive"]["checkpoint_type"] == "verify"
    before_verify = store.load(ticket["task_id"], 1)
    assert before_verify is not None
    assert before_verify.pending_checkpoint == "verify"

    verified = orchestrator.checkpoint(
        _declaration(
            request_id="verify_complete",
            checkpoint_type="verify",
            task_id=blocked["assist_ticket"]["task_id"],
            task_generation=blocked["assist_ticket"]["task_generation"],
            expected_revision=blocked["assist_ticket"]["expected_task_revision"],
            directive_nonce=blocked["assist_ticket"]["directive_nonce"],
            workspace_id="",
            project_id="",
            completion_claims=("Implementation and checks completed.",),
        ).to_dict()
    )
    assert verified["status"] == "ok"
    assert verified["verification_outcome"]["status"] == "incomplete"
    assert verified["assist_ticket"]["checkpoint_required"] is True
    assert verified["notification_decision"]["delivery"] == "deliver"
    assert verified["notification_decision"]["required"] is True
    assert {
        item["notice_kind"]
        for item in verified["notification_decision"]["notice_items"]
    } == {"completion_gate"}
    resume = store.list_task_receipts(
        ticket["task_id"], 1, receipt_kind="resume"
    )[-1]
    assert resume.completed_items == ()
    assert any(
        "Implementation and checks completed." in item
        for item in resume.remaining_items
    )

    repeated = orchestrator.checkpoint(
        _declaration(
            request_id="verify_complete_again",
            checkpoint_type="verify",
            task_id=verified["assist_ticket"]["task_id"],
            task_generation=verified["assist_ticket"]["task_generation"],
            expected_revision=verified["assist_ticket"][
                "expected_task_revision"
            ],
            directive_nonce=verified["assist_ticket"]["directive_nonce"],
            workspace_id="",
            project_id="",
            completion_claims=("Implementation and checks completed.",),
        ).to_dict()
    )
    assert repeated["verification_outcome"]["status"] == "incomplete"
    assert repeated["notification_decision"]["delivery"] == "suppressed"
    assert repeated["notification_decision"]["required"] is True
    persisted = store.load(ticket["task_id"], 1)
    assert persisted is not None
    assert any(
        item.notice_kind == "completion_gate"
        for item in persisted.attention_policy.notice_records
    )

    final_stop = _assist_hook_payload(
        native_hook_event="Stop",
        native_payload={"session_id": "verify-s", "status": "completed"},
        observed_order=3,
        agent_name="codex",
    )
    still_pending = orchestrator.hook_stop(final_stop)
    assert still_pending["status"] == "verification_required"
    aggregate = store.load(ticket["task_id"], 1)
    assert aggregate is not None and aggregate.status == "active"


def test_authoritative_work_gate_passes_claim_and_allows_semantic_close(
    tmp_path: Path,
) -> None:
    progress = ProgressStub()
    progress.responses.extend(
        (
            ProgressDeltaResponse(
                status="changed",
                work_view_token=_token(1),
                context={
                    "project": {"project_id": "project_1", "role": "member"},
                    "allowed_next_actions": ["implement", "verify"],
                },
                relevant_items=(
                    {
                        "object_kind": "work_package",
                        "work_package_id": "wp_1",
                        "status": "in_progress",
                        "compact": {
                            "title": "Retry implementation",
                            "summary": "Implement the retry boundary.",
                            "verification_state": "missing",
                        },
                        "exact_selector": {
                            "project_id": "project_1",
                            "work_package_id": "wp_1",
                            "catalog_revision": 1,
                        },
                    },
                ),
            ),
            ProgressDeltaResponse(
                status="changed",
                work_view_token=_token(2),
                context={
                    "project": {"project_id": "project_1", "role": "member"},
                    "allowed_next_actions": [],
                },
                relevant_items=(
                    {
                        "object_kind": "work_package",
                        "work_package_id": "wp_1",
                        "status": "done",
                        "compact": {
                            "title": "Retry implementation",
                            "summary": "Verified retry boundary.",
                            "verification_state": "passed",
                            "review_state": "current",
                            "conflict_fields": [],
                        },
                        "exact_selector": {
                            "project_id": "project_1",
                            "work_package_id": "wp_1",
                            "catalog_revision": 2,
                        },
                    },
                ),
            ),
            _unchanged_work_view(2),
        )
    )
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports(progress=progress)),
        clock=Clock(),
    )
    start = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload={
                "session_id": "work-verify-s",
                "thread_id": "work-verify-w",
            },
            observed_order=1,
            agent_name="codex",
        )
    )
    ticket = start["assist_ticket"]
    focus = ({"object_kind": "work_package", "object_id": "wp_1"},)
    planned = orchestrator.checkpoint(
        _declaration(
            request_id="work_verify_plan",
            task_id=ticket["task_id"],
            task_generation=ticket["task_generation"],
            expected_revision=ticket["expected_task_revision"],
            directive_nonce=ticket["directive_nonce"],
            context_needs=("work_progress", "completion_gate"),
            work_focus=focus,
        ).to_dict()
    )
    verified = orchestrator.checkpoint(
        _declaration(
            request_id="work_verify_complete",
            checkpoint_type="verify",
            task_id=ticket["task_id"],
            task_generation=ticket["task_generation"],
            expected_revision=planned["task_revision"],
            directive_nonce=planned["assist_ticket"]["directive_nonce"],
            context_needs=("work_progress", "completion_gate"),
            work_focus=focus,
            completion_claims=("Retry implementation is complete.",),
        ).to_dict()
    )

    assert verified["verification_outcome"]["status"] == "passed"
    assert verified["assist_ticket"]["checkpoint_required"] is False
    resume = store.list_task_receipts(
        ticket["task_id"], ticket["task_generation"], receipt_kind="resume"
    )[-1]
    assert resume.completed_items == ("Retry implementation is complete.",)
    assert resume.remaining_items == ()

    closed = orchestrator.hook_stop(
        _assist_hook_payload(
            native_hook_event="Stop",
            native_payload={"session_id": "work-verify-s", "status": "completed"},
            observed_order=2,
            agent_name="codex",
        )
    )
    assert closed["status"] == "closed"


def test_stop_without_host_continuation_persists_resumable_receipts(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports(handbook=HandbookStub())),
        clock=Clock(),
    )
    started = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="beforeSubmitPrompt",
            native_payload={
                "session_id": "cursor-resume-s",
                "thread_id": "cursor-resume-w",
            },
            observed_order=1,
        )
    )
    ticket = started["assist_ticket"]
    planned = orchestrator.checkpoint(
        _declaration(
            request_id="cursor_resume_plan",
            task_id=ticket["task_id"],
            task_generation=ticket["task_generation"],
            expected_revision=ticket["expected_task_revision"],
            directive_nonce=ticket["directive_nonce"],
            workspace_id="",
            project_id="",
            mode_commands=(
                {
                    "operation": "activate",
                    "mode_kind": "professional_lens",
                    "subject_user_id": "user_a",
                    "allowed_uses": ["plan", "review"],
                    "activation_source": "explicit_user_request",
                    "activation_evidence_ref": "cursor_resume_turn",
                },
            ),
        ).to_dict()
    )
    assert planned["assist_ticket"]["checkpoint_required"] is True

    stopped = orchestrator.hook_stop(
        _assist_hook_payload(
            native_hook_event="Stop",
            native_payload={
                "session_id": "cursor-resume-s",
                "status": "completed",
            },
            observed_order=2,
        )
    )

    assert stopped["status"] == "resumable"
    aggregate = store.load(ticket["task_id"], ticket["task_generation"])
    assert aggregate is not None and aggregate.status == "resumable"
    resumes = store.list_task_receipts(
        ticket["task_id"], ticket["task_generation"], receipt_kind="resume"
    )
    usages = store.list_task_receipts(
        ticket["task_id"], ticket["task_generation"], receipt_kind="usage"
    )
    assert stopped["resume_receipt_id"] in {
        item.receipt_id for item in resumes
    }
    assert stopped["usage_receipt_id"] in {
        item.receipt_id for item in usages
    }
    assert usages[-1].verification_outcome.status == "incomplete"
    handoff = stopped["handoff_context"]
    assert handoff["context_kind"] == "handoff"
    assert handoff["contains_chat_or_content"] is False
    assert handoff["requires_revalidation"] is True
    assert handoff["modes"][0]["state"] == "paused"

    restarted = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="beforeSubmitPrompt",
            native_payload={
                "session_id": "cursor-resume-s",
                "thread_id": "cursor-resume-w",
            },
            observed_order=3,
        )
    )
    resumed = orchestrator.checkpoint(
        _declaration(
            request_id="cursor_resume_replan",
            checkpoint_type="replan",
            task_id=restarted["assist_ticket"]["task_id"],
            task_generation=restarted["assist_ticket"]["task_generation"],
            expected_revision=restarted["assist_ticket"][
                "expected_task_revision"
            ],
            directive_nonce=restarted["assist_ticket"]["directive_nonce"],
            workspace_id="",
            project_id="",
        ).to_dict()
    )
    assert resumed["resume_context"]["context_kind"] == "resume"
    assert resumed["resume_context"]["source_receipt_id"] == stopped[
        "resume_receipt_id"
    ]
    assert resumed["resume_context"]["contains_chat_or_content"] is False
    assert resumed["resume_context"]["modes"][0]["state"] == "paused"
    assert resumed["active_modes"][0]["state"] == "active"


def _project_context_candidate() -> dict[str, Any]:
    return {
        "resource_id": "rule_retry_1",
        "resource_kind": "project_rule",
        "route_scope": "project_context_assets",
        "title": "Retry boundary",
        "covered_context_types": ["module_constraints"],
        "exact_selector": {
            "resource_id": "rule_retry_1",
            "revision": 1,
            "grant_id": "grant_retry_1",
        },
    }


def _apply_kernel_decision(
    aggregate: AssistTaskAggregate, decision: Any, *, updated_at: str = NOW
) -> AssistTaskAggregate:
    return aggregate.evolve(
        updated_at=updated_at,
        context_lease=decision.lease,
        mode_instances=decision.modes,
        application_cursors=decision.cursors,
    )


def test_non_verify_outcome_is_not_applicable_and_empty_recall_adds_no_coverage() -> None:
    decision = ConsumptionKernel(_ports(recall=RecallStub())).evaluate(
        _declaration(
            request_id="req_empty_coverage",
            modules=("auth.login",),
            context_needs=("module_constraints",),
        ),
        _empty_aggregate(),
    )
    assert decision.verification_outcome.status == "not_applicable"
    assert decision.lease.bindings == ()
    assert decision.lease.covered_context_types == ()


def test_completion_claims_without_authority_cannot_produce_passed() -> None:
    decision = ConsumptionKernel(_ports()).evaluate(
        _declaration(
            request_id="req_claim_only_verify",
            checkpoint_type="verify",
            project_id="",
            completion_claims=("I implemented and tested everything.",),
        ),
        _empty_aggregate(),
    )
    assert decision.verification_outcome.status == "incomplete"
    assert "checkpoint.verification_evidence_missing" in (
        decision.verification_outcome.reasons
    )
    assert "checkpoint.completion_gate_missing" not in (
        decision.verification_outcome.reasons
    )


def test_readable_project_rule_does_not_require_unrelated_public_work_gate() -> None:
    kernel = ConsumptionKernel(
        _ports(recall=RecallStub((_project_context_candidate(),)))
    )
    aggregate = _empty_aggregate("task_rule_only_verify")
    planned = kernel.evaluate(
        _declaration(
            request_id="req_rule_only_plan",
            task_id=aggregate.task_id,
            modules=("auth.retry",),
            context_needs=("module_constraints",),
        ),
        aggregate,
    )
    active = _apply_kernel_decision(aggregate, planned)
    verified = kernel.evaluate(
        _declaration(
            request_id="req_rule_only_verify",
            task_id=aggregate.task_id,
            checkpoint_type="verify",
            modules=("auth.retry",),
            context_needs=("module_constraints",),
            completion_claims=("Retry implementation is complete.",),
        ),
        active,
    )

    assert verified.verification_outcome.status == "passed", (
        verified.verification_outcome.reasons
    )
    assert "checkpoint.completion_gate_missing" not in (
        verified.verification_outcome.reasons
    )


@pytest.mark.parametrize(
    ("failure", "binding_state", "mode_state"),
    (
            (
                {"status": "unavailable", "reason": "central_timeout"},
                "invalid",
                "dirty",
        ),
        (
            {"status": "forbidden", "reason": "permission_denied"},
            "invalid",
            "closed",
        ),
    ),
)
def test_paused_project_guard_revalidation_failure_converges(
    failure: dict[str, Any], binding_state: str, mode_state: str
) -> None:
    exact = ExactReadSequence(
        [
            {"status": "ok", "summary": "Use an idempotency key."},
            failure,
        ]
    )
    kernel = ConsumptionKernel(
        _ports(
            recall=RecallStub((_project_context_candidate(),)),
            exact=exact,
        )
    )
    aggregate = _empty_aggregate("task_project_guard")
    planned = kernel.evaluate(
        _declaration(
            request_id="req_guard_plan",
            task_id=aggregate.task_id,
            modules=("auth.login",),
            context_needs=("module_constraints",),
        ),
        aggregate,
    )
    resumable = _apply_kernel_decision(aggregate, planned).make_resumable(
        updated_at="2026-07-29T10:01:00+08:00"
    )
    assert resumable.mode_instances[0].state == "paused"

    resumed = kernel.evaluate(
        _declaration(
            request_id=f"req_guard_{mode_state}",
            task_id=aggregate.task_id,
            checkpoint_type="replan",
            goal="Continue current task",
        ),
        resumable,
    )
    assert resumed.lease.bindings[-1].state == binding_state
    assert resumed.modes[-1].state == mode_state
    assert resumed.modes[-1].state != "paused"
    assert exact.calls == 2


def test_paused_project_guard_revalidates_same_selector_and_restores_active() -> None:
    exact = ExactReadStub()
    kernel = ConsumptionKernel(
        _ports(
            recall=RecallStub((_project_context_candidate(),)),
            exact=exact,
        )
    )
    aggregate = _empty_aggregate("task_project_guard_success")
    planned = kernel.evaluate(
        _declaration(
            request_id="req_guard_success_plan",
            task_id=aggregate.task_id,
            modules=("auth.login",),
            context_needs=("module_constraints",),
        ),
        aggregate,
    )
    binding_id = planned.new_bindings[0].binding_id
    mode_id = planned.modes[0].mode_instance_id
    resumable = _apply_kernel_decision(aggregate, planned).make_resumable(
        updated_at="2026-07-29T10:01:00+08:00"
    )
    resumed = kernel.evaluate(
        _declaration(
            request_id="req_guard_success_resume",
            task_id=aggregate.task_id,
            checkpoint_type="replan",
            goal="Continue current task",
        ),
        resumable,
    )
    replacement = next(
        item for item in resumed.new_bindings if item.state == "valid"
    )
    assert replacement.binding_id != binding_id
    assert resumed.lease.binding(binding_id).state == "invalid"  # type: ignore[union-attr]
    assert resumed.modes[-1].mode_instance_id == mode_id
    assert resumed.modes[-1].state == "active"
    assert exact.calls == 2


def test_project_guard_dirties_only_on_provable_new_module_and_expands_coverage() -> None:
    exact = ExactReadStub()
    kernel = ConsumptionKernel(
        _ports(
            recall=RecallStub((_project_context_candidate(),)),
            exact=exact,
        )
    )
    aggregate = _empty_aggregate("task_project_module_boundary")
    planned = kernel.evaluate(
        _declaration(
            request_id="req_module_boundary_plan",
            task_id=aggregate.task_id,
            modules=("src/auth",),
            context_needs=("module_constraints",),
        ),
        aggregate,
    )
    active = _apply_kernel_decision(aggregate, planned)

    assert AssistOrchestrator._project_module_scope_changed(
        {
            "file_mutation_observed": True,
            "file_paths": ["D:/project/src/auth/service.py"],
        },
        active,
    ) is False
    assert AssistOrchestrator._project_module_scope_changed(
        {
            "file_mutation_observed": True,
            "file_paths": ["D:/project/src/orders/service.py"],
        },
        active,
    ) is True

    dirty = active.mark_dirty(
        ("module_changed",),
        updated_at="2026-07-29T10:01:00+08:00",
    )
    replanned = kernel.evaluate(
        _declaration(
            request_id="req_module_boundary_replan",
            task_id=aggregate.task_id,
            checkpoint_type="replan",
            modules=("src/orders",),
            context_needs=("module_constraints",),
        ),
        dirty,
    )

    assert replanned.modes[-1].targets.modules == (
        "src/auth",
        "src/orders",
    )
    assert replanned.modes[-1].state == "active"


def test_project_guard_stays_quiet_when_module_label_is_not_path_addressable() -> None:
    kernel = ConsumptionKernel(
        _ports(recall=RecallStub((_project_context_candidate(),)))
    )
    aggregate = _empty_aggregate("task_ambiguous_module_boundary")
    planned = kernel.evaluate(
        _declaration(
            request_id="req_ambiguous_module_plan",
            task_id=aggregate.task_id,
            modules=("认证模块",),
            context_needs=("module_constraints",),
        ),
        aggregate,
    )
    active = _apply_kernel_decision(aggregate, planned)

    assert AssistOrchestrator._project_module_scope_changed(
        {
            "file_mutation_observed": True,
            "file_paths": ["D:/project/src/orders/service.py"],
        },
        active,
    ) is False


def test_project_guard_matches_dotted_module_target_to_python_file_path() -> None:
    kernel = ConsumptionKernel(
        _ports(recall=RecallStub((_project_context_candidate(),)))
    )
    aggregate = _empty_aggregate("task_dotted_module_boundary")
    planned = kernel.evaluate(
        _declaration(
            request_id="req_dotted_module_plan",
            task_id=aggregate.task_id,
            modules=("auth.login",),
            context_needs=("module_constraints",),
        ),
        aggregate,
    )
    active = _apply_kernel_decision(aggregate, planned)

    assert AssistOrchestrator._project_module_scope_changed(
        {
            "file_mutation_observed": True,
            "file_paths": ["D:/project/src/auth/login.py"],
        },
        active,
    ) is False
    assert AssistOrchestrator._project_module_scope_changed(
        {
            "file_mutation_observed": True,
            "file_paths": ["D:/project/src/auth/logout.py"],
        },
        active,
    ) is True


def test_paused_professional_lens_revalidates_without_repeating_activate() -> None:
    handbook = HandbookStub(advance_revision=False)
    kernel = ConsumptionKernel(_ports(handbook=handbook))
    aggregate = _empty_aggregate("task_lens_resume")
    activate = {
        "operation": "activate",
        "mode_kind": "professional_lens",
        "subject_user_id": "user_a",
        "allowed_uses": ["plan", "review"],
        "activation_source": "explicit_user_request",
        "activation_evidence_ref": "turn_lens_resume",
    }
    planned = kernel.evaluate(
        _declaration(
            request_id="req_lens_resume_plan",
            task_id=aggregate.task_id,
            mode_commands=(activate,),
        ),
        aggregate,
    )
    mode_id = planned.modes[0].mode_instance_id
    binding_id = planned.new_bindings[0].binding_id
    resumable = _apply_kernel_decision(aggregate, planned).make_resumable(
        updated_at="2026-07-29T10:01:00+08:00"
    )
    resumed = kernel.evaluate(
        _declaration(
            request_id="req_lens_resume_replan",
            task_id=aggregate.task_id,
            checkpoint_type="replan",
            goal="Continue current task",
            mode_commands=(),
        ),
        resumable,
    )
    assert handbook.calls == 2
    assert resumed.modes[-1].mode_instance_id == mode_id
    assert resumed.modes[-1].state == "active"
    replacement = next(
        item for item in resumed.new_bindings if item.state == "valid"
    )
    assert replacement.binding_id != binding_id
    assert resumed.lease.binding(binding_id).state == "invalid"  # type: ignore[union-attr]


def _public_work_aggregate(*, cursor_state: str) -> AssistTaskAggregate:
    binding = _binding("binding_public_resume", "wp_1:work_package:wp_1")
    cursor = ApplicationCursor(
        cursor_id="cursor_public_resume",
        cursor_kind="public_work_pulse",
        state=cursor_state,
        payload=PublicWorkPulseCursorPayload(
            project_id="project_1",
            role_view="member",
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=("wp_1",),
            known_work_view_token=_token(1),
            last_delivered_fingerprint=sha256_text("public-resume-view"),
            work_item_binding_ids=(binding.binding_id,),
        ),
    )
    return AssistTaskAggregate.new(
        task_id="task_public_resume",
        agent_name="codex",
        session_ref="session_public_resume",
        window_ref="window_public_resume",
        workspace_id="workspace_1",
        workspace_path_fingerprint=_workspace_fingerprint("D:/project"),
        project_id="project_1",
        task_phase="implement",
        context_lease=ContextLease(
            lease_id="lease_public_resume",
            state="valid",
            covered_context_types=("work_progress",),
            bindings=(binding,),
        ),
        now=NOW,
    ).evolve(updated_at=NOW, application_cursors=(cursor,))


def test_paused_public_work_cursor_uses_conditional_fence_and_restores_active() -> None:
    progress = ProgressStub()
    progress.responses.append(
        ProgressDeltaResponse(
            status="not_modified",
            work_view_token=_token(1),
            context={"status": "not_modified"},
            relevant_items=(),
        )
    )
    resumed = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_public_resume",
            task_id="task_public_resume",
            checkpoint_type="replan",
            goal="Continue current task",
        ),
        _public_work_aggregate(cursor_state="paused"),
    )
    assert resumed.cursors[-1].cursor_id == "cursor_public_resume"
    assert resumed.cursors[-1].state == "active"
    assert progress.query_requests[0].known_work_view_token is None
    assert progress.read_calls == 0


@pytest.mark.parametrize(
    ("work_status", "verification_state", "expected"),
    (
        ("done", "passed", "passed"),
        ("verification_failed", "failed", "blocked"),
        ("ready_for_verification", "missing", "incomplete"),
    ),
)
def test_public_work_verify_uses_authoritative_completion_gate(
    work_status: str, verification_state: str, expected: str
) -> None:
    progress = ProgressStub()
    progress.exact_responses.append(
        {
            "status": "ok",
            "content": "Exact Completion Gate.",
            "work_package_status": work_status,
            "verification_status": verification_state,
            "review_state": "current",
            "conflict_fields": [],
        }
    )
    progress.responses.extend(
        (
            ProgressDeltaResponse(
                status="changed",
                work_view_token=_token(2),
                context={
                    "project": {
                        "project_id": "project_1",
                        "role": "member",
                    },
                    "allowed_next_actions": ["verify"],
                },
                relevant_items=(
                    {
                        "object_kind": "work_package",
                        "work_package_id": "wp_1",
                        "status": work_status,
                        "freshness": "fresh",
                        "compact": {
                            "title": "Retry implementation",
                            "summary": "Authoritative completion gate.",
                            "verification_state": verification_state,
                            "review_state": "current",
                            "conflict_fields": [],
                        },
                        "exact_selector": {
                            "project_id": "project_1",
                            "work_package_id": "wp_1",
                            "catalog_revision": 2,
                        },
                    },
                ),
            ),
            _unchanged_work_view(2),
        )
    )
    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id=f"req_public_verify_{expected}",
            task_id="task_public_resume",
            checkpoint_type="verify",
            completion_claims=("Implementation is complete.",),
        ),
        _public_work_aggregate(cursor_state="active"),
    )
    assert decision.verification_outcome.status == expected
    gate_bindings = tuple(
        item
        for item in decision.new_bindings
        if item.covered_context_types == ("completion_gate",)
    )
    assert len(gate_bindings) == (1 if expected == "passed" else 0)
    valid_coverage = {
        context_type
        for item in decision.lease.bindings
        if item.state == "valid"
        for context_type in item.covered_context_types
    }
    if expected == "passed":
        assert "completion_gate" in valid_coverage
    else:
        assert "completion_gate" not in valid_coverage
    assert progress.read_calls == 1


def test_public_work_partial_exact_read_never_passes_and_cursor_becomes_dirty() -> None:
    progress = ProgressStub()
    progress.exact_responses.append(
        {"status": "partial", "content": "Incomplete exact response."}
    )
    progress.responses.append(
        ProgressDeltaResponse(
            status="changed",
            work_view_token=_token(2),
            context={"project": {"project_id": "project_1", "role": "member"}},
            relevant_items=(
                {
                    "object_kind": "work_package",
                    "work_package_id": "wp_1",
                    "status": "done",
                    "compact": {"verification_state": "passed"},
                    "exact_selector": {
                        "project_id": "project_1",
                        "work_package_id": "wp_1",
                        "catalog_revision": 2,
                    },
                },
            ),
        )
    )
    decision = ConsumptionKernel(_ports(progress=progress)).evaluate(
        _declaration(
            request_id="req_public_verify_partial",
            task_id="task_public_resume",
            checkpoint_type="verify",
            completion_claims=("Implementation is complete.",),
        ),
        _public_work_aggregate(cursor_state="active"),
    )
    assert decision.verification_outcome.status == "unavailable"
    assert decision.cursors[-1].state == "dirty"
    assert decision.cursors[-1].payload.known_work_view_token is None


def test_session_end_persists_active_task_as_resumable_with_incomplete_receipts(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: NOW,
    )
    started = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload={
                "session_id": "session-end-s",
                "thread_id": "session-end-task",
            },
            observed_order=1,
            agent_name="codex",
        )
    )
    ticket = started["assist_ticket"]
    session_end = _assist_hook_payload(
        native_hook_event="SessionEnd",
        native_payload={
            "session_id": "session-end-s",
            "thread_id": "session-end-task",
            "reason": "host_closed",
        },
        observed_order=2,
        agent_name="codex",
    )

    ended = orchestrator.hook_observable_event(session_end)

    assert ended["status"] == "resumable"
    assert ended["reason"] == "host_session_ended"
    assert orchestrator.hook_observable_event(session_end) == ended
    aggregate = store.load(ticket["task_id"], ticket["task_generation"])
    assert aggregate is not None and aggregate.status == "resumable"
    assert aggregate.pending_checkpoint == "plan"
    usage = store.list_task_receipts(
        ticket["task_id"], ticket["task_generation"], receipt_kind="usage"
    )[-1]
    resume = store.list_task_receipts(
        ticket["task_id"], ticket["task_generation"], receipt_kind="resume"
    )[-1]
    assert usage.aggregate_revision == aggregate.task_revision
    assert resume.aggregate_revision == aggregate.task_revision
    assert usage.verification_outcome.status == "incomplete"
    assert usage.verification_outcome.reasons == (
        "task.session_ended_before_clean_verification",
    )


def test_hook_requires_enabled_workspace_and_never_hashes_path_into_authority(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: NOW,
    )
    hook = _assist_hook_payload(
        native_hook_event="UserPromptSubmit",
        native_payload={"session_id": "disabled-s", "thread_id": "disabled-task"},
        observed_order=1,
        agent_name="codex",
    )
    hook["workspace_id"] = ""
    task_id = orchestrator._hook_task_id(hook)

    ignored = orchestrator.hook_turn_start(hook)

    assert ignored == {
        "status": "ignored",
        "reason": "assist_workspace_not_enabled",
    }
    assert store.load_latest(task_id) is None
    enabled_retry = dict(hook)
    enabled_retry["workspace_id"] = "workspace_enabled_after_first_delivery"
    enabled_retry["observed_order"] = 999
    assert orchestrator.hook_turn_start(enabled_retry) == ignored
    assert store.load_latest(task_id) is None
    explicit = _declaration(
        request_id="explicit_without_workspace",
        task_id="",
        task_generation=0,
        expected_revision=0,
        directive_nonce="",
        workspace_id="",
    ).to_dict()
    rejected = orchestrator.checkpoint(explicit)
    assert rejected["status"] == "invalid_request"
    assert rejected["reason"] == "assist_workspace_id_required"


def test_host_task_alias_survives_progressive_identity_fields_and_rejects_rebind(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: NOW,
    )

    task_only = _assist_hook_payload(
        native_hook_event="UserPromptSubmit",
        native_payload={"thread_id": "progressive-a"},
        observed_order=1,
        agent_name="codex",
    )
    first = orchestrator.hook_turn_start(task_only)
    session_and_task = _assist_hook_payload(
        native_hook_event="UserPromptSubmit",
        native_payload={
            "session_id": "progressive-session-a",
            "thread_id": "progressive-a",
        },
        observed_order=2,
        agent_name="codex",
    )
    refined = orchestrator.hook_turn_start(session_and_task)
    task_only_again = _assist_hook_payload(
        native_hook_event="UserPromptSubmit",
        native_payload={"thread_id": "progressive-a"},
        observed_order=3,
        agent_name="codex",
    )
    narrowed = orchestrator.hook_turn_start(task_only_again)
    assert {
        first["assist_ticket"]["task_id"],
        refined["assist_ticket"]["task_id"],
        narrowed["assist_ticket"]["task_id"],
    } == {first["assist_ticket"]["task_id"]}

    session_first = _assist_hook_payload(
        native_hook_event="UserPromptSubmit",
        native_payload={
            "session_id": "progressive-session-b",
            "thread_id": "progressive-b",
        },
        observed_order=4,
        agent_name="codex",
    )
    second = orchestrator.hook_turn_start(session_first)
    task_after_session = _assist_hook_payload(
        native_hook_event="UserPromptSubmit",
        native_payload={"thread_id": "progressive-b"},
        observed_order=5,
        agent_name="codex",
    )
    narrowed_second = orchestrator.hook_turn_start(task_after_session)
    assert narrowed_second["assist_ticket"]["task_id"] == second["assist_ticket"][
        "task_id"
    ]

    rebind = dict(session_and_task)
    rebind["request_id"] = "hookreq_workspace_rebind"
    rebind["workspace_path"] = "D:/different-project"
    rebind["workspace_id"] = "workspace_other"
    rejected = orchestrator.hook_turn_start(rebind)
    assert rejected == {
        "status": "ignored",
        "reason": "assist_host_task_workspace_rebind_forbidden",
    }


def test_bounded_maintenance_cas_transitions_stale_active_before_pruning(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    initial = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: "2026-07-01T10:00:00+08:00",
    )
    started = initial.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload={
                "session_id": "maintenance-s",
                "thread_id": "maintenance-task",
            },
            observed_order=1,
            agent_name="codex",
        )
    )
    ticket = started["assist_ticket"]
    future_epoch = int(
        datetime.fromisoformat("2026-07-10T10:00:00+08:00").timestamp()
    )
    assert store.prune_terminal(
        now_epoch=future_epoch,
        recovery_window_seconds=1,
        limit=1,
    ) == 0

    recovery = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: "2026-07-10T10:00:00+08:00",
    )
    maintained = recovery.maintain(
        stale_after_seconds=60,
        recovery_window_seconds=1,
        limit=1,
    )
    assert maintained["stale_active_seen"] == 1
    assert maintained["transitioned_resumable"] == 1
    assert maintained["pruned_terminal"] == 0
    aggregate = store.load(ticket["task_id"], ticket["task_generation"])
    assert aggregate is not None and aggregate.status == "resumable"
    usage = store.list_task_receipts(
        ticket["task_id"], ticket["task_generation"], receipt_kind="usage"
    )[-1]
    assert usage.aggregate_revision == aggregate.task_revision
    assert usage.verification_outcome.status == "incomplete"
    assert usage.verification_outcome.reasons == (
        "task.recovered_after_lifecycle_interruption",
    )

    expiry = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: "2026-07-20T10:00:00+08:00",
    )
    pruned = expiry.maintain(
        stale_after_seconds=60,
        recovery_window_seconds=1,
        limit=1,
    )
    assert pruned["transitioned_resumable"] == 0
    assert pruned["pruned_terminal"] == 1
    assert store.load(ticket["task_id"], ticket["task_generation"]) is None


def test_pruned_hook_task_keeps_generation_fence_against_delayed_ticket(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=Clock(),
    )
    identity = {
        "session_id": "generation-fence-session",
        "thread_id": "generation-fence-thread",
    }
    first = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload=identity,
            observed_order=1,
            agent_name="codex",
        )
    )
    old_ticket = first["assist_ticket"]
    stopped = orchestrator.hook_stop(
        _assist_hook_payload(
            native_hook_event="Stop",
            native_payload={**identity, "status": "completed"},
            observed_order=2,
            agent_name="codex",
        )
    )
    assert stopped["status"] == "resumable"
    assert store.prune_terminal(
        now_epoch=2_000_000_000,
        recovery_window_seconds=1,
    ) == 1
    assert store.next_task_generation(old_ticket["task_id"]) == 2

    restarted = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload=identity,
            observed_order=3,
            agent_name="codex",
        )
    )
    new_ticket = restarted["assist_ticket"]

    assert new_ticket["task_id"] == old_ticket["task_id"]
    assert new_ticket["task_generation"] == old_ticket["task_generation"] + 1
    assert new_ticket["directive_nonce"] != old_ticket["directive_nonce"]

    delayed = orchestrator.checkpoint(
        _declaration(
            request_id="delayed_generation_one_checkpoint",
            task_id=old_ticket["task_id"],
            task_generation=old_ticket["task_generation"],
            expected_revision=old_ticket["expected_task_revision"],
            directive_nonce=old_ticket["directive_nonce"],
            workspace_id="",
            project_id="",
        ).to_dict()
    )
    current = store.load(new_ticket["task_id"], new_ticket["task_generation"])

    assert delayed["status"] == "not_found"
    assert current is not None and current.task_revision == 1


@pytest.mark.parametrize(
    ("native_hook_event", "method_name"),
    (("SessionEnd", "hook_session_end"), ("Stop", "hook_stop")),
)
def test_delayed_terminal_hook_is_stale_across_replay_and_restart(
    tmp_path: Path,
    native_hook_event: str,
    method_name: str,
) -> None:
    home = tmp_path / "home"
    store = SQLiteAssistTaskStore(home)
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=Clock(),
    )
    identity = {
        "session_id": "lifecycle-fence-session",
        "thread_id": "lifecycle-fence-thread",
    }
    started = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload=identity,
            observed_order=10,
            agent_name="codex",
        )
    )
    ticket = started["assist_ticket"]
    orchestrator.checkpoint(
        _declaration(
            request_id=f"lifecycle_fence_plan_{method_name}",
            task_id=ticket["task_id"],
            task_generation=ticket["task_generation"],
            expected_revision=ticket["expected_task_revision"],
            directive_nonce=ticket["directive_nonce"],
            workspace_id="",
            project_id="",
        ).to_dict()
    )
    newer = orchestrator.hook_turn_start(
        _assist_hook_payload(
            native_hook_event="UserPromptSubmit",
            native_payload=identity,
            observed_order=30,
            agent_name="codex",
        )
    )
    assert newer["status"] == "ok"
    before = store.load_latest(ticket["task_id"])
    assert before is not None and before.status == "active"

    delayed_payload = _assist_hook_payload(
        native_hook_event=native_hook_event,
        native_payload={**identity, "status": "completed"},
        observed_order=20,
        agent_name="codex",
    )
    delayed = getattr(orchestrator, method_name)(delayed_payload)
    replay = getattr(orchestrator, method_name)(delayed_payload)
    after = store.load_latest(ticket["task_id"])

    assert delayed == {
        "status": "no_op",
        "reason": "assist_hook_observed_order_stale",
    }
    assert replay == delayed
    assert after == before

    reopened = SQLiteAssistTaskStore(home)
    restarted = AssistOrchestrator(
        reopened,
        ConsumptionKernel(_ports()),
        clock=Clock(),
    )
    assert getattr(restarted, method_name)(delayed_payload) == delayed
    assert reopened.load_latest(ticket["task_id"]) == before


def _sweep_binding(
    declaration: CheckpointDeclaration,
    route_scope: str,
    index: int,
    *,
    selector_revision: int = 1,
) -> EvidenceBinding:
    if route_scope == PROJECT_CONTEXT_PROFILE.route_scope:
        resource_kind = "project_rule"
        resource_id = f"rule_sweep_{index}"
        context_types = ("module_constraints",)
        selector = {
            "resource_id": resource_id,
            "revision": selector_revision,
            "grant_id": f"grant_{resource_id}",
        }
        fragment = "exact:summary"
        usage_role = "must_follow"
        invalidation = PROJECT_CONTEXT_PROFILE.invalidation
    elif route_scope == DESIGN_DECISION_PROFILE.route_scope:
        resource_kind = "design_artifact"
        resource_id = f"design_sweep_{index}"
        context_types = ("current_design",)
        selector = {
            "resource_id": resource_id,
            "canonical_revision": selector_revision,
            "acl_version": 1,
            "lifecycle_epoch": 1,
        }
        fragment = "design:exact_summary"
        usage_role = "must_follow"
        invalidation = DESIGN_DECISION_PROFILE.invalidation
    elif route_scope == PROFESSIONAL_LENS_PROFILE.route_scope:
        resource_kind = "user_method_playbook"
        resource_id = f"card_user_sweep_{index}"
        context_types = ()
        selector = {
            "canonical_resource_id": resource_id,
            "canonical_revision": selector_revision,
            "grant_id": f"grant_{resource_id}",
            "grant_revision": 1,
            "scope_lifecycle_epoch": 1,
        }
        fragment = f"handbook_projection:sweep_{index}"
        usage_role = "reference"
        invalidation = PROFESSIONAL_LENS_PROFILE.invalidation
    else:  # pragma: no cover - helper contract
        raise AssertionError(route_scope)
    return make_binding(
        declaration=declaration,
        route_scope=route_scope,
        resource_kind=resource_kind,
        resource_id=resource_id,
        covered_context_types=context_types,
        source_applicability=BindingSourceApplicability(),
        exact_selector=selector,
        fragment_locator=fragment,
        usage_role=usage_role,
        invalidation_keys=invalidation,
    )


def _sweep_aggregate(
    declaration: CheckpointDeclaration,
    bindings: tuple[EvidenceBinding, ...],
    *,
    modes: tuple[ModeInstance, ...] = (),
    pending_checkpoint: str = "verify",
) -> AssistTaskAggregate:
    lease = ContextLease.empty(
        f"lease_{declaration.task_id}_sweep"
    ).replace_bindings(bindings)
    aggregate = AssistTaskAggregate.new(
        task_id=declaration.task_id,
        agent_name="codex",
        session_ref=f"session_{declaration.task_id}",
        window_ref="window_1",
        workspace_id=declaration.workspace_ref.workspace_id,
        workspace_path_fingerprint=_workspace_fingerprint(
            declaration.workspace_ref.workspace_path
        ),
        project_id=declaration.workspace_ref.project_id,
        task_phase="verify",
        context_lease=lease,
        pending_checkpoint=pending_checkpoint,
        now=NOW,
    )
    return replace(aggregate, mode_instances=modes)


def _sweep_cursor_from(value: Any) -> ApplicationCursor:
    cursor = next(
        item
        for item in value.cursors
        if item.cursor_kind == "verification_sweep"
    )
    assert isinstance(cursor.payload, VerificationSweepCursorPayload)
    return cursor


class SweepExactRead:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail_resources: set[str] = set()
        self.semantics: dict[str, tuple[str, str]] = {}
        self.response_overrides: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def read(self, **kwargs: Any) -> dict[str, Any]:
        resource_id = str(kwargs["resource_id"])
        with self._lock:
            self.calls.append(resource_id)
        if resource_id in self.fail_resources:
            return {
                "status": "unavailable",
                "reason": "central_timeout",
            }
        response: dict[str, Any] = {
            "status": "ok",
            "summary": f"Exact policy for {resource_id}.",
        }
        if resource_id.startswith("design_sweep_"):
            response.update(
                {
                    "lifecycle_state": "current",
                    "document_role": "current_spec",
                }
            )
        if resource_id in self.semantics:
            response["comparison_key"], response["semantic_value"] = (
                self.semantics[resource_id]
            )
        response.update(self.response_overrides.get(resource_id, {}))
        return response


class BlockingSweepExactRead(SweepExactRead):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def read(self, **kwargs: Any) -> dict[str, Any]:
        self.entered.set()
        if not self.release.wait(timeout=10):
            raise RuntimeError("blocking_sweep_read_release_timeout")
        return super().read(**kwargs)


class ProcessBlockingSweepExactRead:
    def __init__(self, entered: Any, release: Any) -> None:
        self.entered = entered
        self.release = release

    def read(self, **kwargs: Any) -> dict[str, Any]:
        resource_id = str(kwargs["resource_id"])
        self.entered.put((os.getpid(), resource_id))
        if not self.release.wait(timeout=30):
            raise RuntimeError("process_exact_read_release_timeout")
        return {
            "status": "ok",
            "summary": f"Exact policy for {resource_id}.",
        }


def _run_checkpoint_in_process(
    home: str,
    payload: dict[str, Any],
    ready: Any,
    start: Any,
    exact_entered: Any,
    exact_release: Any,
    results: Any,
) -> None:
    ready.put(os.getpid())
    if not start.wait(timeout=30):
        results.put(("error", "checkpoint_process_start_timeout"))
        return
    try:
        store = SQLiteAssistTaskStore(Path(home))
        exact = ProcessBlockingSweepExactRead(
            exact_entered,
            exact_release,
        )
        orchestrator = AssistOrchestrator(
            store,
            ConsumptionKernel(
                _ports(exact=exact)  # type: ignore[arg-type]
            ),
            clock=lambda: NOW,
        )
        results.put(("result", orchestrator.checkpoint(payload)))
    except BaseException:
        results.put(("error", traceback.format_exc()))


def _crash_checkpoint_guard_owner(
    home: str,
    task_id: str,
    acquired: Any,
) -> None:
    store = SQLiteAssistTaskStore(Path(home))
    with store.checkpoint_guard(task_id, timeout_seconds=5.0):
        acquired.set()
        os._exit(0)


def _seed_single_target_sweep(
    home: Path,
    task_id: str,
) -> tuple[SQLiteAssistTaskStore, CheckpointDeclaration]:
    declaration = _declaration(
        request_id=f"{task_id}_seed_declaration",
        task_id=task_id,
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    binding = _sweep_binding(
        declaration,
        PROJECT_CONTEXT_PROFILE.route_scope,
        0,
    )
    aggregate = _sweep_aggregate(declaration, (binding,))
    store = SQLiteAssistTaskStore(home)
    store.create(
        aggregate,
        aggregate,
        MutationRequest(
            request_id=f"{task_id}_seed_store",
            operation="turn_start",
            task_id=task_id,
            task_generation=1,
            expected_task_revision=0,
            idempotency_payload={"event": "single_target_sweep_seed"},
        ),
        ledger_entries=(),
        task_receipts=(),
        summary=MutationSummary(
            outcome="created",
            binding_ids=(binding.binding_id,),
        ),
    )
    return store, declaration


def _single_target_verify_payload(
    declaration: CheckpointDeclaration,
    request_id: str,
) -> dict[str, Any]:
    return _declaration(
        request_id=request_id,
        task_id=declaration.task_id,
        checkpoint_type="verify",
        expected_revision=1,
        directive_nonce=AssistOrchestrator._directive_nonce(
            declaration.task_id,
            1,
            1,
        ),
        completion_claims=declaration.completion_claims,
        max_context_tokens=8000,
    ).to_dict()


class SweepHandbook:
    def __init__(self) -> None:
        self.consume_calls: list[str] = []
        self.exact_selectors: list[dict[str, Any]] = []

    @staticmethod
    def _selector(subject_user_id: str) -> dict[str, Any]:
        resource_id = subject_user_id.replace("user_", "card_user_")
        return {
            "canonical_resource_id": resource_id,
            "canonical_revision": 1,
            "grant_id": f"grant_{resource_id}",
            "grant_revision": 1,
            "scope_lifecycle_epoch": 1,
        }

    def consume(self, **kwargs: Any) -> dict[str, Any]:
        subject_user_id = str(kwargs["subject_user_id"])
        self.consume_calls.append(subject_user_id)
        selector = self._selector(subject_user_id)
        return {
            "status": "ok",
            "selected_card": {
                "resource_id": selector["canonical_resource_id"],
                "resource_type": "user_method_playbook",
                "handbook_read_selector": selector,
            },
            "answer": {
                "steps": [
                    f"Apply the shared method for {subject_user_id}."
                ]
            },
        }

    def read_exact(self, **kwargs: Any) -> dict[str, Any]:
        selector = dict(kwargs["selector"])
        self.exact_selectors.append(selector)
        return {
            "status": "ok",
            "handbook_read_selector": selector,
            "summary": "Use only the explicitly shared method boundary.",
        }


def _sweep_lens_mode(
    binding: EvidenceBinding, index: int
) -> ModeInstance:
    subject_user_id = f"user_sweep_{index}"
    allowed_uses = ("plan", "review")
    return ModeInstance(
        mode_instance_id=f"mode_lens_sweep_{index}",
        mode_kind="professional_lens",
        profile_id=PROFESSIONAL_LENS_PROFILE.profile_id,
        targets=ModeTargets(member_ids=(subject_user_id,)),
        evidence_binding_ids=(binding.binding_id,),
        activation_source="explicit_user_request",
        allowed_outputs=allowed_uses,
        expires_on=(
            "task_changed",
            "user_disabled",
            "permission_changed",
            "selector_stale",
        ),
        state="active",
        payload=ProfessionalLensModePayload(
            subject_user_id=subject_user_id,
            allowed_uses=allowed_uses,
        ),
    )


@pytest.mark.parametrize(
    "route_scope",
    (
        PROJECT_CONTEXT_PROFILE.route_scope,
        DESIGN_DECISION_PROFILE.route_scope,
    ),
)
def test_verification_sweep_enforces_two_exact_reads_and_resumes_next_batch(
    route_scope: str,
) -> None:
    declaration = _declaration(
        request_id=f"sweep_quota_{route_scope}",
        task_id=f"task_sweep_quota_{route_scope}",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    bindings = tuple(
        _sweep_binding(declaration, route_scope, index)
        for index in range(3)
    )
    aggregate = _sweep_aggregate(declaration, bindings)
    exact = SweepExactRead()
    kernel = ConsumptionKernel(_ports(exact=exact))  # type: ignore[arg-type]

    first = kernel.evaluate(declaration, aggregate)
    first_cursor = _sweep_cursor_from(first)
    assert len(first_cursor.payload.verified_target_keys) == 2
    assert len(first_cursor.payload.pending_target_keys) == 1
    assert len(exact.calls) == 2
    assert first.verification_outcome.status == "incomplete"

    second = kernel.evaluate(
        declaration,
        _apply_kernel_decision(aggregate, first),
    )
    second_cursor = _sweep_cursor_from(second)
    assert second_cursor.payload.complete is True
    assert len(exact.calls) == 3
    assert second.verification_outcome.status == "passed"


def test_verification_sweep_rotates_past_a_persistently_failing_first_target(
) -> None:
    declaration = _declaration(
        request_id="sweep_rotation_failure",
        task_id="task_sweep_rotation_failure",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    bindings = tuple(
        _sweep_binding(
            declaration,
            PROJECT_CONTEXT_PROFILE.route_scope,
            index,
        )
        for index in range(3)
    )
    aggregate = _sweep_aggregate(declaration, bindings)
    cursor, targets, _pending = prepare_verification_sweep(
        declaration, aggregate
    )
    assert cursor is not None
    resources = {
        item.binding_id: next(
            binding.resource_id
            for binding in bindings
            if binding.binding_id == item.binding_id
        )
        for item in targets
    }
    exact = SweepExactRead()
    exact.fail_resources.add(resources[targets[0].binding_id])
    kernel = ConsumptionKernel(_ports(exact=exact))  # type: ignore[arg-type]

    first = kernel.evaluate(declaration, aggregate)
    assert _sweep_cursor_from(first).payload.verified_target_keys == ()

    second = kernel.evaluate(
        declaration,
        _apply_kernel_decision(aggregate, first),
    )
    assert _sweep_cursor_from(second).payload.verified_target_keys == ()

    third = kernel.evaluate(
        declaration,
        _apply_kernel_decision(
            _apply_kernel_decision(aggregate, first), second
        ),
    )
    third_cursor = _sweep_cursor_from(third)
    assert set(third_cursor.payload.verified_target_keys) == {
        targets[1].target_key,
        targets[2].target_key,
    }
    assert third_cursor.payload.pending_target_keys == (
        targets[0].target_key,
    )
    assert exact.calls.count(resources[targets[0].binding_id]) == 2
    assert resources[targets[2].binding_id] in exact.calls


def test_professional_lens_sweep_uses_four_dispatched_selectors_per_batch(
) -> None:
    declaration = _declaration(
        request_id="sweep_lens_quota",
        task_id="task_sweep_lens_quota",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    bindings = tuple(
        _sweep_binding(
            declaration,
            PROFESSIONAL_LENS_PROFILE.route_scope,
            index,
        )
        for index in range(5)
    )
    modes = tuple(
        _sweep_lens_mode(binding, index)
        for index, binding in enumerate(bindings)
    )
    aggregate = _sweep_aggregate(
        declaration,
        bindings,
        modes=modes,
    )
    handbook = SweepHandbook()
    kernel = ConsumptionKernel(
        _ports(handbook=handbook)  # type: ignore[arg-type]
    )

    first = kernel.evaluate(declaration, aggregate)
    first_cursor = _sweep_cursor_from(first)
    assert len(first_cursor.payload.verified_target_keys) == 4
    assert len(first_cursor.payload.pending_target_keys) == 1
    assert len(handbook.consume_calls) == 4
    assert len(handbook.exact_selectors) == 4
    assert len(
        {
            selector["canonical_resource_id"]
            for selector in handbook.exact_selectors
        }
    ) == 4

    second = kernel.evaluate(
        declaration,
        _apply_kernel_decision(aggregate, first),
    )
    assert _sweep_cursor_from(second).payload.complete is True
    assert len(handbook.consume_calls) == 5
    assert len(handbook.exact_selectors) == 5


def _sweep_test_envelope(
    binding: EvidenceBinding,
    *,
    claims_count: int = 1,
) -> ConsumptionEnvelope:
    claims = tuple(
        EvidenceClaim.from_evidence(
            exact_selector=binding.exact_selector,
            fragment_locator=binding.fragment_locator,
            claim=f"Exact verification claim {index}.",
            role=binding.usage_role,
            must_not_claim=("Do not infer unverified completion.",),
        )
        for index in range(claims_count)
    )
    return ConsumptionEnvelope(
        envelope_id=stable_id(
            "envelope",
            f"sweep-test:{binding.binding_id}:{claims_count}",
        ),
        profile_id=PROJECT_CONTEXT_PROFILE.profile_id,
        payload_type=PROJECT_CONTEXT_PROFILE.payload_type,
        evidence_binding_ids=(binding.binding_id,),
        capability="verify_against",
        output_target="implementation_plan",
        authority_domain=PROJECT_CONTEXT_PROFILE.authority_domain,
        freshness="current",
        confidence="high",
        applies_to=("task:sweep-test",),
        action_delta="Apply the exact verification claim.",
        must_not_claim=("Do not infer unverified completion.",),
        conflict_keys=(),
        invalidation_keys=PROJECT_CONTEXT_PROFILE.invalidation,
        payload=EvidenceClaimsPayload(claims),
    )


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    (
        ("missing", "verification_advancement_missing"),
        ("duplicate", "verification_advancement_duplicate"),
        ("extra", "verification_advancement_not_dispatched"),
        ("digest", "verification_advancement_binding_mismatch"),
        ("unbounded", "verification_policy_proof_unbounded"),
    ),
)
def test_verification_sweep_rejects_entire_malformed_advancement_batch(
    case: str,
    expected_reason: str,
) -> None:
    declaration = _declaration(
        request_id=f"sweep_malformed_{case}",
        task_id=f"task_sweep_malformed_{case}",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    binding = _sweep_binding(
        declaration,
        PROJECT_CONTEXT_PROFILE.route_scope,
        0,
    )
    aggregate = _sweep_aggregate(declaration, (binding,))
    cursor, targets, _pending = prepare_verification_sweep(
        declaration, aggregate
    )
    assert cursor is not None and len(targets) == 1
    target = targets[0]
    used_binding = binding
    if case == "digest":
        used_binding = _sweep_binding(
            declaration,
            PROJECT_CONTEXT_PROFILE.route_scope,
            0,
            selector_revision=2,
        )
    envelope = _sweep_test_envelope(
        used_binding,
        claims_count=(17 if case == "unbounded" else 1),
    )
    valid_advance = VerificationSweepAdvance(
        target_key=target.target_key,
        binding_id=used_binding.binding_id,
        envelope_id=envelope.envelope_id,
    )
    if case == "missing":
        advancements: tuple[VerificationSweepAdvance, ...] = ()
    elif case == "duplicate":
        advancements = (valid_advance, valid_advance)
    elif case == "extra":
        advancements = (
            replace(
                valid_advance,
                target_key=sha256_text("extra-sweep-target"),
            ),
        )
    else:
        advancements = (valid_advance,)
    result = AdapterResult(
        bindings=(used_binding,),
        envelopes=(envelope,),
        verification_advancements=advancements,
    )

    advanced, skipped, _conflicts, outcomes, batch_accepted = (
        ConsumptionKernel._advance_sweep_after_delivery(
            cursor,
            declaration,
            ((SimpleNamespace(profile=PROJECT_CONTEXT_PROFILE), result),),
            (envelope,),
            frozenset(),
            {
                PROJECT_CONTEXT_PROFILE.route_scope: (
                    target.target_key,
                )
            },
            targets,
            (used_binding,),
        )
    )

    assert batch_accepted is False
    assert advanced.payload.verified_target_keys == ()  # type: ignore[union-attr]
    assert advanced.payload.pending_target_keys == (  # type: ignore[union-attr]
        target.target_key,
    )
    assert expected_reason in {
        str(item.get("reason", "")) for item in skipped
    }
    assert any(item.status == "incomplete" for item in outcomes)


@pytest.mark.parametrize("mismatch", ("selector", "fragment"))
def test_verification_sweep_rejects_claim_not_bound_to_target_binding(
    mismatch: str,
) -> None:
    declaration = _declaration(
        request_id=f"sweep_claim_binding_{mismatch}",
        task_id=f"task_sweep_claim_binding_{mismatch}",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    binding = _sweep_binding(
        declaration,
        PROJECT_CONTEXT_PROFILE.route_scope,
        0,
    )
    aggregate = _sweep_aggregate(declaration, (binding,))
    cursor, targets, _pending = prepare_verification_sweep(
        declaration, aggregate
    )
    assert cursor is not None and len(targets) == 1
    target = targets[0]
    envelope = _sweep_test_envelope(binding)
    original_claim = envelope.payload.claims[0]
    claim_selector = dict(binding.exact_selector)
    claim_fragment = binding.fragment_locator
    if mismatch == "selector":
        claim_selector["revision"] = 999
    else:
        claim_fragment = "exact:different_fragment"
    mismatched_claim = EvidenceClaim.from_evidence(
        exact_selector=claim_selector,
        fragment_locator=claim_fragment,
        claim=original_claim.claim,
        role=original_claim.role,
        boundaries=original_claim.boundaries,
        must_not_claim=original_claim.must_not_claim,
        comparison_key=original_claim.comparison_key,
        semantic_value=original_claim.semantic_value,
    )
    envelope = replace(
        envelope,
        payload=EvidenceClaimsPayload((mismatched_claim,)),
    )
    result = AdapterResult(
        bindings=(binding,),
        envelopes=(envelope,),
        verification_advancements=(
            VerificationSweepAdvance(
                target_key=target.target_key,
                binding_id=binding.binding_id,
                envelope_id=envelope.envelope_id,
            ),
        ),
    )

    advanced, skipped, _conflicts, outcomes, batch_accepted = (
        ConsumptionKernel._advance_sweep_after_delivery(
            cursor,
            declaration,
            ((SimpleNamespace(profile=PROJECT_CONTEXT_PROFILE), result),),
            (envelope,),
            frozenset(),
            {
                PROJECT_CONTEXT_PROFILE.route_scope: (
                    target.target_key,
                )
            },
            targets,
            (binding,),
        )
    )

    assert batch_accepted is False
    assert advanced.payload.verified_target_keys == ()  # type: ignore[union-attr]
    assert advanced.payload.pending_target_keys == (  # type: ignore[union-attr]
        target.target_key,
    )
    assert "verification_policy_claim_binding_mismatch" in {
        str(item.get("reason", "")) for item in skipped
    }
    assert any(
        "checkpoint.verification_advancement_invalid" in item.reasons
        for item in outcomes
    )


def test_verification_sweep_cursor_rejects_closed_contract_corruption(
) -> None:
    declaration = _declaration(
        request_id="sweep_cursor_corruption",
        task_id="task_sweep_cursor_corruption",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
    )
    binding = _sweep_binding(
        declaration,
        PROJECT_CONTEXT_PROFILE.route_scope,
        0,
    )
    aggregate = _sweep_aggregate(declaration, (binding,))
    cursor, _targets, _pending = prepare_verification_sweep(
        declaration, aggregate
    )
    assert cursor is not None

    missing = cursor.to_dict()
    missing["payload"].pop("targets")
    with pytest.raises(AssistDomainError, match="fields_invalid"):
        ApplicationCursor.from_dict(missing)

    extra = cursor.to_dict()
    extra["payload"]["legacy_verified_ids"] = []
    with pytest.raises(AssistDomainError, match="fields_invalid"):
        ApplicationCursor.from_dict(extra)

    duplicate = cursor.to_dict()
    duplicate["payload"]["targets"].append(
        dict(duplicate["payload"]["targets"][0])
    )
    with pytest.raises(
        AssistDomainError,
        match="verification_sweep_target_duplicate",
    ):
        ApplicationCursor.from_dict(duplicate)

    unknown_proof = cursor.to_dict()
    proof = verification_policy_proof(
        sha256_text("unknown-proof-target"),
        _sweep_test_envelope(binding),
        binding,
    )
    unknown_proof["payload"]["verified_policy_proofs"] = [
        proof.to_dict()
    ]
    with pytest.raises(
        AssistDomainError,
        match="verification_sweep_verified_target_unknown",
    ):
        ApplicationCursor.from_dict(unknown_proof)

    wrong_digest = cursor.to_dict()
    wrong_digest["payload"]["snapshot_digest"] = sha256_text(
        "wrong-target-snapshot"
    )
    with pytest.raises(
        AssistDomainError,
        match="verification_sweep_snapshot_digest_mismatch",
    ):
        ApplicationCursor.from_dict(wrong_digest)


def test_verification_sweep_advance_is_closed_and_never_truncates_proof(
) -> None:
    declaration = _declaration(
        request_id="sweep_advance_closed",
        task_id="task_sweep_advance_closed",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
    )
    binding = _sweep_binding(
        declaration,
        PROJECT_CONTEXT_PROFILE.route_scope,
        0,
    )
    cursor, targets, _pending = prepare_verification_sweep(
        declaration,
        _sweep_aggregate(declaration, (binding,)),
    )
    assert cursor is not None
    envelope = _sweep_test_envelope(binding)
    proof = verification_policy_proof(
        targets[0].target_key,
        envelope,
        binding,
    )

    assert advance_verification_sweep(cursor, ()).payload == cursor.payload
    with pytest.raises(
        ValueError,
        match="verification_sweep_advancement_duplicate",
    ):
        advance_verification_sweep(cursor, (proof, proof))
    with pytest.raises(
        ValueError,
        match="verification_sweep_advancement_not_pending",
    ):
        advance_verification_sweep(
            cursor,
            (replace(proof, target_key=sha256_text("extra-proof")),),
        )

    with pytest.raises(
        ValueError,
        match="verification_policy_proof_claims_too_many",
    ):
        verification_policy_proof(
            targets[0].target_key,
            _sweep_test_envelope(binding, claims_count=17),
            binding,
        )


def test_verification_sweep_requirement_dirty_and_target_changes_reset_proofs(
) -> None:
    declaration = _declaration(
        request_id="sweep_reset_base",
        task_id="task_sweep_reset",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    bindings = tuple(
        _sweep_binding(
            declaration,
            PROJECT_CONTEXT_PROFILE.route_scope,
            index,
        )
        for index in range(3)
    )
    aggregate = _sweep_aggregate(declaration, bindings)
    first = ConsumptionKernel(
        _ports(exact=SweepExactRead())  # type: ignore[arg-type]
    ).evaluate(declaration, aggregate)
    partial = _apply_kernel_decision(aggregate, first)
    first_cursor = _sweep_cursor_from(first)
    assert len(first_cursor.payload.verified_target_keys) == 2

    requirement_changed = _declaration(
        request_id="sweep_reset_requirement",
        task_id=declaration.task_id,
        checkpoint_type="verify",
        context_needs=("module_constraints",),
        completion_claims=declaration.completion_claims,
        max_context_tokens=8000,
    )
    requirement_cursor, _targets, _pending = prepare_verification_sweep(
        requirement_changed,
        partial,
    )
    assert requirement_cursor is not None
    assert requirement_cursor.payload.verified_target_keys == ()
    assert requirement_cursor.payload.scope_digest != (
        first_cursor.payload.scope_digest
    )

    dirty_cursor, _targets, _pending = prepare_verification_sweep(
        declaration,
        replace(
            partial,
            application_cursors=tuple(
                item.transition("dirty")
                if item.cursor_kind == "verification_sweep"
                else item
                for item in partial.application_cursors
            ),
        ),
    )
    assert dirty_cursor is not None
    assert dirty_cursor.payload.verified_target_keys == ()

    original_cursor, original_targets, _pending = (
        prepare_verification_sweep(declaration, partial)
    )
    assert original_cursor is not None
    verified_key = original_cursor.payload.verified_target_keys[0]
    verified_target = next(
        item for item in original_targets if item.target_key == verified_key
    )
    old_binding = next(
        item
        for item in partial.context_lease.bindings
        if item.binding_id == verified_target.binding_id
    )
    index = int(old_binding.resource_id.rsplit("_", 1)[-1])
    replacement_binding = _sweep_binding(
        declaration,
        PROJECT_CONTEXT_PROFILE.route_scope,
        index,
        selector_revision=2,
    )
    replaced_bindings = tuple(
        item.transition("invalid")
        if item.binding_id == old_binding.binding_id
        else item
        for item in partial.context_lease.bindings
    ) + (replacement_binding,)
    target_changed = replace(
        partial,
        context_lease=partial.context_lease.replace_bindings(
            replaced_bindings
        ),
    )
    target_cursor, changed_targets, _pending = (
        prepare_verification_sweep(declaration, target_changed)
    )
    assert target_cursor is not None
    assert target_cursor.payload.verified_target_keys == ()
    assert verified_key not in {
        item.target_key for item in changed_targets
    }


def test_verification_sweep_drops_only_the_proof_whose_binding_became_dirty(
) -> None:
    declaration = _declaration(
        request_id="sweep_binding_dirty",
        task_id="task_sweep_binding_dirty",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    bindings = tuple(
        _sweep_binding(
            declaration,
            PROJECT_CONTEXT_PROFILE.route_scope,
            index,
        )
        for index in range(3)
    )
    aggregate = _sweep_aggregate(declaration, bindings)
    first = ConsumptionKernel(
        _ports(exact=SweepExactRead())  # type: ignore[arg-type]
    ).evaluate(declaration, aggregate)
    partial = _apply_kernel_decision(aggregate, first)
    cursor, targets, _pending = prepare_verification_sweep(
        declaration, partial
    )
    assert cursor is not None
    dirty_key = cursor.payload.verified_target_keys[0]
    dirty_target = next(
        item for item in targets if item.target_key == dirty_key
    )
    dirtied = replace(
        partial,
        context_lease=partial.context_lease.replace_bindings(
            tuple(
                item.transition("dirty")
                if item.binding_id == dirty_target.binding_id
                else item
                for item in partial.context_lease.bindings
            )
        ),
    )

    reset, _targets, _pending = prepare_verification_sweep(
        declaration, dirtied
    )
    assert reset is not None
    assert dirty_key not in reset.payload.verified_target_keys
    assert len(reset.payload.verified_target_keys) == 1


def test_verification_sweep_drops_only_the_proof_whose_lens_mode_became_dirty(
) -> None:
    declaration = _declaration(
        request_id="sweep_lens_dirty",
        task_id="task_sweep_lens_dirty",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    bindings = tuple(
        _sweep_binding(
            declaration,
            PROFESSIONAL_LENS_PROFILE.route_scope,
            index,
        )
        for index in range(5)
    )
    modes = tuple(
        _sweep_lens_mode(binding, index)
        for index, binding in enumerate(bindings)
    )
    aggregate = _sweep_aggregate(
        declaration,
        bindings,
        modes=modes,
    )
    first = ConsumptionKernel(
        _ports(handbook=SweepHandbook())  # type: ignore[arg-type]
    ).evaluate(declaration, aggregate)
    partial = _apply_kernel_decision(aggregate, first)
    cursor, targets, _pending = prepare_verification_sweep(
        declaration, partial
    )
    assert cursor is not None
    dirty_key = cursor.payload.verified_target_keys[0]
    dirty_target = next(
        item for item in targets if item.target_key == dirty_key
    )
    dirty_mode_id = next(
        mode.mode_instance_id
        for mode in partial.mode_instances
        if dirty_target.binding_id in mode.evidence_binding_ids
    )
    dirtied = replace(
        partial,
        mode_instances=tuple(
            mode.transition("dirty")
            if mode.mode_instance_id == dirty_mode_id
            else mode
            for mode in partial.mode_instances
        ),
    )

    reset, _targets, _pending = prepare_verification_sweep(
        declaration, dirtied
    )
    assert reset is not None
    assert dirty_key not in reset.payload.verified_target_keys
    assert len(reset.payload.verified_target_keys) == 3


def test_verification_context_budget_rejection_is_batch_atomic(
) -> None:
    declaration = _declaration(
        request_id="sweep_context_budget",
        task_id="task_sweep_context_budget",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    bindings = tuple(
        _sweep_binding(
            declaration,
            PROJECT_CONTEXT_PROFILE.route_scope,
            index,
        )
        for index in range(2)
    )
    aggregate = _sweep_aggregate(declaration, bindings)
    probe = ConsumptionKernel(
        _ports(exact=SweepExactRead())  # type: ignore[arg-type]
    ).evaluate(declaration, aggregate)
    assert len(probe.envelopes) == 2
    one_envelope_budget = 24 + ConsumptionKernel._estimated_tokens(
        probe.envelopes[0]
    )
    assert one_envelope_budget < 8000
    limited = replace(
        declaration,
        limits=replace(
            declaration.limits,
            max_context_tokens=one_envelope_budget,
        ),
    )
    decision = ConsumptionKernel(
        _ports(exact=SweepExactRead())  # type: ignore[arg-type]
    ).evaluate(limited, aggregate)
    cursor = _sweep_cursor_from(decision)

    assert len(decision.envelopes) == 1
    assert cursor.payload.verified_target_keys == ()
    assert len(cursor.payload.pending_target_keys) == 2
    assert "checkpoint.verification_context_budget_exceeded" in (
        decision.verification_outcome.reasons
    )
    assert "checkpoint.verification_continuation_pending" in (
        decision.verification_outcome.reasons
    )
    assert all(
        item.binding_id in {binding.binding_id for binding in bindings}
        for item in decision.lease.bindings
        if item.state == "valid"
    )


def test_verification_sweep_detects_cross_batch_official_policy_conflict(
) -> None:
    declaration = _declaration(
        request_id="sweep_cross_batch_conflict",
        task_id="task_sweep_cross_batch_conflict",
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    bindings = tuple(
        _sweep_binding(
            declaration,
            PROJECT_CONTEXT_PROFILE.route_scope,
            index,
        )
        for index in range(3)
    )
    aggregate = _sweep_aggregate(declaration, bindings)
    _cursor, targets, _pending = prepare_verification_sweep(
        declaration, aggregate
    )
    resources = {
        target.target_key: next(
            binding.resource_id
            for binding in bindings
            if binding.binding_id == target.binding_id
        )
        for target in targets
    }
    exact = SweepExactRead()
    exact.semantics[resources[targets[0].target_key]] = (
        "retry.policy",
        "safe",
    )
    exact.semantics[resources[targets[2].target_key]] = (
        "retry.policy",
        "fast",
    )
    kernel = ConsumptionKernel(_ports(exact=exact))  # type: ignore[arg-type]

    first = kernel.evaluate(declaration, aggregate)
    assert len(_sweep_cursor_from(first).payload.verified_target_keys) == 2

    second = kernel.evaluate(
        declaration,
        _apply_kernel_decision(aggregate, first),
    )
    second_cursor = _sweep_cursor_from(second)
    assert second.verification_outcome.status == "blocked"
    assert set(second_cursor.payload.verified_target_keys) == {
        targets[1].target_key
    }
    assert {
        targets[0].target_key,
        targets[2].target_key,
    }.issubset(second_cursor.payload.pending_target_keys)
    assert any(
        item.get("conflict_type") == "cross_batch_authority_conflict"
        for item in second.conflicts
    )


def test_verification_sweep_survives_restart_replays_and_concurrent_cas(
    tmp_path: Path,
) -> None:
    task_id = "task_sweep_restart_cas"
    seed_declaration = _declaration(
        request_id="sweep_restart_seed",
        task_id=task_id,
        checkpoint_type="verify",
        completion_claims=("The bounded work is ready for review.",),
        max_context_tokens=8000,
    )
    bindings = tuple(
        _sweep_binding(
            seed_declaration,
            PROJECT_CONTEXT_PROFILE.route_scope,
            index,
        )
        for index in range(3)
    )
    aggregate = _sweep_aggregate(seed_declaration, bindings)
    home = tmp_path / "home"
    store = SQLiteAssistTaskStore(home)
    store.create(
        aggregate,
        aggregate,
        MutationRequest(
            request_id="sweep_restart_create",
            operation="turn_start",
            task_id=task_id,
            task_generation=1,
            expected_task_revision=0,
            idempotency_payload={"event": "sweep_restart_seed"},
        ),
        ledger_entries=(),
        task_receipts=(),
        summary=MutationSummary(
            outcome="created",
            binding_ids=tuple(item.binding_id for item in bindings),
        ),
    )
    first_exact = SweepExactRead()
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(
            _ports(exact=first_exact)  # type: ignore[arg-type]
        ),
        clock=Clock(),
    )
    first_payload = _declaration(
        request_id="sweep_restart_first_verify",
        task_id=task_id,
        checkpoint_type="verify",
        expected_revision=1,
        directive_nonce=AssistOrchestrator._directive_nonce(
            task_id, 1, 1
        ),
        completion_claims=seed_declaration.completion_claims,
        max_context_tokens=8000,
    ).to_dict()

    first = orchestrator.checkpoint(first_payload)
    assert first["status"] == "ok"
    assert first["verification_outcome"]["status"] == "incomplete"
    assert first["verification_outcome"]["reasons"].count(
        "checkpoint.verification_continuation_pending"
    ) == 1
    assert first["assist_ticket"]["checkpoint_required"] is True
    assert first["next_checkpoint_directive"]["checkpoint_type"] == (
        "verify"
    )
    continuation_instruction = first["next_checkpoint_directive"][
        "agent_instruction"
    ]
    assert "立即" in continuation_instruction
    assert "Ticket/nonce" in continuation_instruction
    assert "checkpoint_type=verify" in continuation_instruction
    assert len(first_exact.calls) == 2

    assert orchestrator.checkpoint(first_payload) == first
    assert len(first_exact.calls) == 2

    restarted_exact = SweepExactRead()
    restarted_store = SQLiteAssistTaskStore(home)
    restarted = AssistOrchestrator(
        restarted_store,
        ConsumptionKernel(
            _ports(exact=restarted_exact)  # type: ignore[arg-type]
        ),
        clock=Clock(),
    )
    restored = restarted_store.load(task_id, 1)
    assert restored is not None
    restored_cursor = next(
        item
        for item in restored.application_cursors
        if item.cursor_kind == "verification_sweep"
    )
    assert isinstance(
        restored_cursor.payload, VerificationSweepCursorPayload
    )
    assert len(restored_cursor.payload.verified_target_keys) == 2

    stale_nonce_payload = _declaration(
        request_id="sweep_restart_stale_nonce",
        task_id=task_id,
        checkpoint_type="verify",
        expected_revision=first["task_revision"],
        directive_nonce=first_payload["directive_nonce"],
        completion_claims=seed_declaration.completion_claims,
        max_context_tokens=8000,
    ).to_dict()
    stale_nonce = restarted.checkpoint(stale_nonce_payload)
    assert stale_nonce["status"] == "invalid_request"
    assert stale_nonce["reason"] == "assist_directive_nonce_mismatch"
    assert restarted_exact.calls == []

    current_ticket = first["assist_ticket"]
    concurrent_payloads = tuple(
        _declaration(
            request_id=f"sweep_restart_concurrent_{index}",
            task_id=task_id,
            checkpoint_type="verify",
            expected_revision=current_ticket["expected_task_revision"],
            directive_nonce=current_ticket["directive_nonce"],
            completion_claims=seed_declaration.completion_claims,
            max_context_tokens=8000,
        ).to_dict()
        for index in range(2)
    )
    reads_before_concurrent = len(restarted_exact.calls)
    with ThreadPoolExecutor(max_workers=2) as pool:
        concurrent_results = tuple(
            pool.map(restarted.checkpoint, concurrent_payloads)
        )
    assert sorted(item["status"] for item in concurrent_results) == [
        "ok",
        "stale",
    ]
    assert len(restarted_exact.calls) - reads_before_concurrent == 1
    winner_index = next(
        index
        for index, item in enumerate(concurrent_results)
        if item["status"] == "ok"
    )
    winner = concurrent_results[winner_index]
    assert winner["verification_outcome"]["status"] == "passed"
    assert winner["assist_ticket"]["checkpoint_required"] is False
    assert winner["next_checkpoint_directive"] == {}

    final = restarted_store.load(task_id, 1)
    assert final is not None
    assert final.task_revision == first["task_revision"] + 1
    assert final.pending_checkpoint == ""
    final_cursor = next(
        item
        for item in final.application_cursors
        if item.cursor_kind == "verification_sweep"
    )
    assert isinstance(final_cursor.payload, VerificationSweepCursorPayload)
    assert final_cursor.payload.complete is True

    reads_before_replay = len(restarted_exact.calls)
    assert restarted.checkpoint(
        concurrent_payloads[winner_index]
    ) == winner
    assert len(restarted_exact.calls) == reads_before_replay


def test_concurrent_first_plan_same_request_replays_after_one_exact_read(
    tmp_path: Path,
) -> None:
    candidate = {
        "resource_id": "rule_concurrent_first_plan",
        "resource_kind": "project_rule",
        "route_scope": "project_context_assets",
        "title": "Concurrent first-plan rule",
        "exact_selector": {
            "resource_id": "rule_concurrent_first_plan",
            "revision": 1,
            "grant_id": "grant_concurrent_first_plan",
        },
    }
    recall = RecallStub((candidate,))
    exact = BlockingExactReadStub()
    orchestrator = AssistOrchestrator(
        SQLiteAssistTaskStore(tmp_path / "home"),
        ConsumptionKernel(_ports(recall=recall, exact=exact)),
        clock=lambda: NOW,
    )
    payload = _declaration(
        request_id="concurrent_first_plan_same_request",
        task_id="",
        task_generation=0,
        expected_revision=0,
        directive_nonce="",
        context_needs=("module_constraints",),
    ).to_dict()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(orchestrator.checkpoint, payload)
        assert exact.entered.wait(timeout=5)
        second = pool.submit(orchestrator.checkpoint, payload)
        exact.release.set()
        first_result = first.result(timeout=10)
        second_result = second.result(timeout=10)

    assert first_result["status"] == "ok"
    assert second_result == first_result
    assert recall.calls == 1
    assert exact.calls == 1


def test_concurrent_verify_same_request_replays_after_one_exact_read(
    tmp_path: Path,
) -> None:
    store, declaration = _seed_single_target_sweep(
        tmp_path / "home",
        "task_guard_same_verify_request",
    )
    exact = BlockingSweepExactRead()
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports(exact=exact)),  # type: ignore[arg-type]
        clock=lambda: NOW,
    )
    payload = _single_target_verify_payload(
        declaration,
        "guard_same_verify_request",
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(orchestrator.checkpoint, payload)
        assert exact.entered.wait(timeout=5)
        second = pool.submit(orchestrator.checkpoint, payload)
        exact.release.set()
        first_result = first.result(timeout=10)
        second_result = second.result(timeout=10)

    assert first_result["status"] == "ok"
    assert second_result == first_result
    assert len(exact.calls) == 1


def test_live_checkpoint_owner_timeout_returns_busy_without_exact_read(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    store, declaration = _seed_single_target_sweep(
        home,
        "task_guard_live_timeout",
    )
    owner_exact = BlockingSweepExactRead()
    owner = AssistOrchestrator(
        store,
        ConsumptionKernel(
            _ports(exact=owner_exact)  # type: ignore[arg-type]
        ),
        clock=lambda: NOW,
    )
    contender_exact = SweepExactRead()
    contender = AssistOrchestrator(
        SQLiteAssistTaskStore(home),
        ConsumptionKernel(
            _ports(exact=contender_exact)  # type: ignore[arg-type]
        ),
        clock=lambda: NOW,
        checkpoint_guard_timeout_seconds=0.05,
    )
    owner_payload = _single_target_verify_payload(
        declaration,
        "guard_live_timeout_owner",
    )
    contender_payload = _single_target_verify_payload(
        declaration,
        "guard_live_timeout_contender",
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        owner_future = pool.submit(owner.checkpoint, owner_payload)
        assert owner_exact.entered.wait(timeout=5)
        started = time.monotonic()
        busy = contender.checkpoint(contender_payload)
        elapsed = time.monotonic() - started
        assert elapsed < 0.75
        assert busy["status"] == "conflict"
        assert busy["reason"] == "assist_checkpoint_evaluation_busy"
        assert busy["task_revision"] == 1
        assert busy["assist_ticket"] == {
            "assist_ticket_schema": "assist_ticket.v1",
            "task_id": declaration.task_id,
            "task_generation": 1,
            "expected_task_revision": 1,
            "directive_nonce": AssistOrchestrator._directive_nonce(
                declaration.task_id,
                1,
                1,
            ),
            "checkpoint_required": True,
        }
        assert contender_exact.calls == []
        owner_exact.release.set()
        winner = owner_future.result(timeout=10)

    assert winner["status"] == "ok"
    retry = contender.checkpoint(contender_payload)
    assert retry["status"] == "stale"
    assert contender_exact.calls == []


def test_first_plan_guard_timeout_never_returns_provisional_ticket(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    store = SQLiteAssistTaskStore(home)
    orchestrator = AssistOrchestrator(
        store,
        ConsumptionKernel(_ports()),
        clock=lambda: NOW,
        checkpoint_guard_timeout_seconds=0.05,
    )
    payload = _declaration(
        request_id="first_plan_guard_timeout",
        task_id="",
        task_generation=0,
        expected_revision=0,
        directive_nonce="",
    ).to_dict()
    declaration = CheckpointDeclaration.from_dict(payload)
    task_id = orchestrator._explicit_task_id(declaration)
    target_path = store._checkpoint_guard_path(task_id)
    blocking_task = next(
        candidate
        for candidate in (
            f"task_unrelated_same_stripe_{index}"
            for index in range(4096)
        )
        if store._checkpoint_guard_path(candidate) == target_path
        and candidate != task_id
    )
    entered = threading.Event()
    release = threading.Event()

    def hold_unrelated_task_stripe() -> None:
        with SQLiteAssistTaskStore(home).checkpoint_guard(
            blocking_task,
            timeout_seconds=0.5,
        ):
            entered.set()
            assert release.wait(timeout=5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold_unrelated_task_stripe)
        assert entered.wait(timeout=5)
        busy = orchestrator.checkpoint(payload)
        assert busy == {
            "schema": "assist_checkpoint_result.v3",
            "status": "conflict",
            "reason": "assist_checkpoint_evaluation_busy",
            "retry_same_request": True,
        }
        assert store.load_latest(task_id) is None
        release.set()
        holder.result(timeout=5)

    created = orchestrator.checkpoint(payload)
    assert created["status"] == "ok"
    assert orchestrator.checkpoint(payload) == created


def test_checkpoint_guard_releases_when_evaluate_raises_and_restarts(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    store, declaration = _seed_single_target_sweep(
        home,
        "task_guard_evaluate_failure",
    )
    payload = _single_target_verify_payload(
        declaration,
        "guard_evaluate_failure_request",
    )

    class FailingKernel:
        @staticmethod
        def evaluate(_declaration: Any, _aggregate: Any) -> Any:
            raise RuntimeError("checkpoint_evaluate_failed")

    failing = AssistOrchestrator(
        store,
        FailingKernel(),  # type: ignore[arg-type]
        clock=lambda: NOW,
    )
    with pytest.raises(RuntimeError, match="checkpoint_evaluate_failed"):
        failing.checkpoint(payload)

    exact = SweepExactRead()
    restarted = AssistOrchestrator(
        SQLiteAssistTaskStore(home),
        ConsumptionKernel(_ports(exact=exact)),  # type: ignore[arg-type]
        clock=lambda: NOW,
        checkpoint_guard_timeout_seconds=0.25,
    )
    recovered = restarted.checkpoint(payload)
    assert recovered["status"] == "ok"
    assert len(exact.calls) == 1
    assert list(restarted.store.checkpoint_guard_root.glob("*.lock")) == [
        restarted.store._checkpoint_guard_path(declaration.task_id)
    ]


@pytest.mark.parametrize(
    "same_request",
    (False, True),
    ids=("stale_loser", "exact_replay"),
)
def test_checkpoint_guard_serializes_exact_read_across_processes(
    tmp_path: Path,
    same_request: bool,
) -> None:
    home = tmp_path / "home"
    store, declaration = _seed_single_target_sweep(
        home,
        "task_guard_cross_process",
    )
    del store
    payloads = tuple(
        _single_target_verify_payload(
            declaration,
            (
                "guard_cross_process_same_request"
                if same_request
                else f"guard_cross_process_{index}"
            ),
        )
        for index in range(2)
    )
    context = multiprocessing.get_context("spawn")
    crashed_owner_acquired = context.Event()
    crashed_owner = context.Process(
        target=_crash_checkpoint_guard_owner,
        args=(str(home), declaration.task_id, crashed_owner_acquired),
    )
    crashed_owner.start()
    try:
        assert crashed_owner_acquired.wait(timeout=15)
        crashed_owner.join(timeout=15)
        assert crashed_owner.exitcode == 0
    finally:
        if crashed_owner.is_alive():
            crashed_owner.terminate()
        crashed_owner.join(timeout=5)
    ready = context.Queue()
    start = context.Event()
    exact_entered = context.Queue()
    exact_release = context.Event()
    results = context.Queue()
    processes = [
        context.Process(
            target=_run_checkpoint_in_process,
            args=(
                str(home),
                payload,
                ready,
                start,
                exact_entered,
                exact_release,
                results,
            ),
        )
        for payload in payloads
    ]
    process_results: list[tuple[str, Any]] = []
    exact_reads: list[tuple[int, str]] = []
    try:
        for process in processes:
            process.start()
        for _ in processes:
            ready.get(timeout=30)
        start.set()
        exact_reads.append(exact_entered.get(timeout=30))
        time.sleep(0.2)
        exact_release.set()
        process_results = [
            results.get(timeout=30) for _ in processes
        ]
        for process in processes:
            process.join(timeout=15)
        assert all(process.exitcode == 0 for process in processes)
        while True:
            try:
                exact_reads.append(exact_entered.get_nowait())
            except queue.Empty:
                break
    finally:
        start.set()
        exact_release.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(timeout=5)
        for channel in (ready, exact_entered, results):
            channel.close()
            channel.join_thread()

    assert [status for status, _value in process_results] == [
        "result",
        "result",
    ]
    checkpoint_results = [value for _status, value in process_results]
    if same_request:
        assert [item["status"] for item in checkpoint_results] == [
            "ok",
            "ok",
        ]
        assert checkpoint_results[0] == checkpoint_results[1]
    else:
        assert sorted(item["status"] for item in checkpoint_results) == [
            "ok",
            "stale",
        ]
    assert len(exact_reads) == 1
    final = SQLiteAssistTaskStore(home).load(declaration.task_id, 1)
    assert final is not None and final.task_revision == 2
