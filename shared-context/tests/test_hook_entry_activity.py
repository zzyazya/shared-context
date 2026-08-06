from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import io
import json
import threading
import time
from pathlib import Path

import pytest

import shared_context.hook_adapter as hook_entry
import shared_context.plugin.hook_ingress as hook_ingress_module
from shared_context.plugin.hook_ingress import (
    DEFAULT_RECEIPT_RETENTION_SECONDS,
    DurableHookGovernanceIngress,
    GovernanceHookJob,
)
from shared_context.plugin.hook_runtime import (
    ASSIST_TICKET_SCHEMA,
    CHECKPOINT_DIRECTIVE_SCHEMA,
    HOOK_EVENT_SCHEMA,
    HOST_CAPABILITY_SCHEMA,
    PersistentHookIngress,
    build_hook_request,
    host_adapter,
    validate_hook_request,
    validate_native_hook_wire,
)
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.window_activity import (
    HOOK_ACTIVITY_RECEIPT_RETENTION_SECONDS,
)


def _ticket_result(checkpoint_type: str = "plan") -> dict:
    return {
        "status": "ok",
        "assist_ticket": {
            "assist_ticket_schema": ASSIST_TICKET_SCHEMA,
            "task_id": "task_test",
            "task_generation": 1,
            "expected_task_revision": 0,
            "directive_nonce": "nonce_test",
            "checkpoint_required": True,
        },
        "checkpoint_directive": {
            "schema": CHECKPOINT_DIRECTIVE_SCHEMA,
            "checkpoint_type": checkpoint_type,
            "directive_nonce": "nonce_test",
            "checkpoint_required": True,
            "reason": "turn_started",
            "agent_instruction": "Declare only bounded task semantics.",
        },
    }


class FakePersistentSidecar:
    def __init__(self) -> None:
        self.assist_payloads: list[tuple[str, dict]] = []
        self.activity_commits: list[dict] = []
        self.governance_events: list[dict] = []
        self.assist_maintenance_calls: list[int] = []
        self.activity_receipts: dict[str, dict] = {}
        self.state = self

    @staticmethod
    def find_enabled_hook_workspace(_workspace_path: str) -> dict:
        return {"workspace_id": "workspace_test"}

    def assist_hook_turn_start(self, payload: dict) -> dict:
        self.assist_payloads.append(("turn_start", payload))
        return _ticket_result()

    def assist_hook_observable_event(self, payload: dict) -> dict:
        self.assist_payloads.append(("observable_event", payload))
        return {"status": "ok"}

    def assist_hook_stop(self, payload: dict) -> dict:
        self.assist_payloads.append(("stop", payload))
        return {"status": "ok"}

    def assist_hook_status(self, payload: dict) -> dict:
        return {"status": "ok", "request": payload}

    def assist_runtime_maintenance(self, *, limit: int) -> dict:
        self.assist_maintenance_calls.append(limit)
        return {"schema": "assist_runtime_maintenance.v1", "status": "ok"}

    def record_agent_hook_activity(self, **kwargs) -> dict:
        observation_id = str(kwargs.get("observation_id", ""))
        if observation_id and observation_id in self.activity_receipts:
            return {
                **self.activity_receipts[observation_id],
                "observation_replayed": True,
            }
        self.activity_commits.append(kwargs)
        result = {
            "status": "recorded",
            "reason": "window_activity_committed",
            "activity_recorded": True,
            "activity_generation": len(self.activity_commits),
            "raw_text_returned": False,
        }
        if observation_id:
            self.activity_receipts[observation_id] = result
        return {**result, "observation_replayed": False}

    def emit_agent_hook_events(self, **kwargs) -> dict:
        self.governance_events.append(kwargs)
        return {"status": "ok"}


def test_sidecar_assist_runtime_maintenance_covers_all_durable_stores(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home-maintenance", tmp_path / "team")

    result = sidecar.assist_runtime_maintenance(limit=4)

    assert result["schema"] == "assist_runtime_maintenance.v1"
    assert result["status"] == "ok"
    assert set(result) == {
        "schema",
        "status",
        "task_aggregates",
        "source_authority",
        "artifact_seals",
        "composition_store",
        "hook_activity_receipts",
    }
    assert result["task_aggregates"]["status"] == "ok"
    assert result["task_aggregates"]["limit"] == 4
    assert result["source_authority"] == {
        "collection_receipts_deleted": 0,
        "source_receipts_deleted": 0,
        "sealed_sources_deleted": 0,
        "external_seals_deleted": 0,
    }
    assert result["artifact_seals"] == {"artifact_seals_deleted": 0}
    assert result["composition_store"] == {
        "request_receipts_deleted": 0,
        "sessions_deleted": 0,
    }
    assert result["hook_activity_receipts"] == {
        "hook_activity_receipts_deleted": 0,
    }


def test_hook_entry_is_a_local_fail_open_host_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    observed: dict = {}

    def fake_dispatch(**kwargs):
        observed.update(kwargs)
        return {
            "schema": "assist_hook_client_result.v1",
            "status": "ok",
            "host_output": {"continue": True, "agent_message": "checkpoint"},
        }

    monkeypatch.setattr(hook_entry, "dispatch_hook", fake_dispatch)
    monkeypatch.setattr(
        hook_entry.sys,
        "stdin",
        io.StringIO(json.dumps({"prompt": "work", "session_id": "session-a"})),
    )

    assert hook_entry.main(
        [
            "--agent",
            "cursor",
            "--event",
            "beforeSubmitPrompt",
            "--workspace-path",
            str(tmp_path),
            "--home",
            str(tmp_path / "home"),
        ]
    ) == 0

    assert json.loads(capsys.readouterr().out) == {
        "continue": True,
        "agent_message": "checkpoint",
    }
    assert observed["native_payload"]["prompt"] == "work"
    assert observed["home"] == str(tmp_path / "home")
    assert "LocalSidecar" not in hook_entry.__dict__


def test_hook_entry_never_blocks_agent_when_client_dispatch_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        hook_entry,
        "dispatch_hook",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("ipc_failed")),
    )
    monkeypatch.setattr(hook_entry.sys, "stdin", io.StringIO("{}"))

    assert hook_entry.main(
        ["--agent", "codex", "--event", "UserPromptSubmit"]
    ) == 0

    assert json.loads(capsys.readouterr().out) == {"continue": True}


def test_unknown_native_hook_event_is_rejected_by_closed_wire_contract() -> None:
    wire = {
        "schema": "assist_native_hook_wire.v1",
        "agent_name": "codex",
        "native_hook_event": "FutureUnregisteredEvent",
        "workspace_path": "D:/project",
        "observed_order": 1,
        "native_payload": {},
    }

    with pytest.raises(ValueError, match="native_hook_event_unsupported"):
        validate_native_hook_wire(wire, "observable_event")


def test_unknown_cli_hook_event_fails_open_without_contacting_sidecar(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(hook_entry.sys, "stdin", io.StringIO("{}"))

    assert hook_entry.main(
        ["--agent", "codex", "--event", "FutureUnregisteredEvent"]
    ) == 0

    assert json.loads(capsys.readouterr().out) == {}


def test_persistent_ingress_keeps_assist_bounded_and_delivers_governance_once(
    tmp_path: Path,
) -> None:
    sidecar = FakePersistentSidecar()
    ingress = PersistentHookIngress(sidecar, root=tmp_path)
    request = {
        "schema": "assist_native_hook_wire.v1",
        "agent_name": "cursor",
        "native_hook_event": "beforeSubmitPrompt",
        "native_payload": {
            "prompt": "SECRET_LOCAL_GOVERNANCE_TEXT",
            "session_id": "session-a",
            "turn_id": "turn-1",
        },
        "workspace_path": "D:/project",
        "observed_order": 100,
    }
    try:
        first = ingress.handle_native("turn_start", request)
        repeated = ingress.handle_native("turn_start", request)
        assert ingress.wait_until_idle()
    finally:
        ingress.close()

    assert first["status"] == "ok"
    assert first["schema"] == "assist_native_hook_wire_result.v1"
    assert first["host_delivery"] == "no_directive"
    assert first["host_output"] == {"continue": True}
    assert first["capability_report"] == {
        **host_adapter("cursor").capability_report(),
    }
    assert first["capability_report"]["contract_status"] == (
        "candidate_unverified"
    )
    assert first["capability_report"]["probe_verified"] is False
    assert first["capability_report"]["capability_level"] == "E"
    assert first["capability_report"]["same_turn_injection"] is False
    assert repeated["governance"]["status"] in {"duplicate", "accepted"}
    assert len(sidecar.governance_events) == 1
    delivered = sidecar.governance_events[0]
    assert delivered["raw_input"]["prompt"] == "SECRET_LOCAL_GOVERNANCE_TEXT"
    assert delivered["observed_order"] == 100
    assert first["assist_status"] == "ignored"
    assert sidecar.assist_payloads == []
    assert "SECRET_LOCAL_GOVERNANCE_TEXT" not in json.dumps(first, ensure_ascii=False)
    durable = ingress.governance_store.get(first["request_id"])
    assert durable is not None
    assert durable["delivery_status"] == "completed"
    assert durable["native_payload"] == {}


def test_session_start_lifecycle_is_host_specific_and_closed(
    tmp_path: Path,
) -> None:
    sidecar = FakePersistentSidecar()
    ingress = PersistentHookIngress(sidecar, root=tmp_path)
    codex_wire = {
        "schema": "assist_native_hook_wire.v1",
        "agent_name": "codex",
        "native_hook_event": "SessionStart",
        "workspace_path": "D:/project",
        "observed_order": 201,
        "native_payload": {
            "session_id": "session-codex",
            "thread_id": "thread-codex",
        },
    }
    claude_wire = {
        "schema": "assist_native_hook_wire.v1",
        "agent_name": "claude-code",
        "native_hook_event": "SessionStart",
        "workspace_path": "D:/project",
        "observed_order": 202,
        "native_payload": {
            "session_id": "session-claude",
            "thread_id": "thread-claude",
        },
    }
    try:
        codex = ingress.handle_native("turn_start", codex_wire)
        claude = ingress.handle_native("observable_event", claude_wire)
        assert ingress.wait_until_idle()
    finally:
        ingress.close()

    assert codex["lifecycle"] == "turn_start"
    assert codex["host_delivery"] == "turn_start_transport_unsupported"
    assert codex["host_output"] == {"continue": True}
    assert claude["lifecycle"] == "observable_event"
    assert claude["host_delivery"] == "observed_no_injection"
    assert claude["host_output"] == {}
    with pytest.raises(ValueError, match="native_hook_wire_lifecycle_mismatch"):
        validate_native_hook_wire(claude_wire, "turn_start")


def test_unenabled_workspace_is_linearized_by_assist_and_keeps_governance(
    tmp_path: Path,
) -> None:
    class DisabledWorkspaceSidecar(FakePersistentSidecar):
        @staticmethod
        def find_enabled_hook_workspace(_workspace_path: str):
            return None

        def assist_hook_turn_start(self, payload: dict) -> dict:
            self.assist_payloads.append(("turn_start", payload))
            return {
                "status": "ignored",
                "reason": "assist_workspace_not_enabled",
            }

    sidecar = DisabledWorkspaceSidecar()
    ingress = PersistentHookIngress(sidecar, root=tmp_path)
    wire = {
        "schema": "assist_native_hook_wire.v1",
        "agent_name": "codex",
        "native_hook_event": "SessionStart",
        "workspace_path": "D:/not-enabled",
        "observed_order": 205,
        "native_payload": {
            "session_id": "disabled-session",
            "thread_id": "disabled-task",
        },
    }
    try:
        result = ingress.handle_native("turn_start", wire)
        assert ingress.wait_until_idle()
    finally:
        ingress.close()

    assert result["status"] == "ok"
    assert result["assist_status"] == "ignored"
    assert result["host_delivery"] == "turn_start_transport_unsupported"
    assert result["host_output"] == {"continue": True}
    assert len(sidecar.assist_payloads) == 1
    assert sidecar.assist_payloads[0][1]["workspace_id"] == ""
    assert len(sidecar.governance_events) == 1
    durable = ingress.governance_store.get(result["request_id"])
    assert durable is not None and durable["delivery_status"] == "completed"


def test_disabled_session_start_replay_after_enable_stays_ignored(
    tmp_path: Path,
) -> None:
    project = tmp_path / "disabled-then-enabled"
    project.mkdir()
    sidecar = LocalSidecar(tmp_path / "home-disabled-replay", tmp_path / "team-disabled-replay")
    sidecar.state.register_identity("gz1270")
    ingress = PersistentHookIngress(sidecar)
    native_payload = {
        "session_id": "disabled-replay-session",
        "thread_id": "disabled-replay-task",
    }
    first_wire = {
        "schema": "assist_native_hook_wire.v1",
        "agent_name": "codex",
        "native_hook_event": "SessionStart",
        "workspace_path": str(project),
        "observed_order": 301,
        "native_payload": native_payload,
    }
    replay_wire = {**first_wire, "observed_order": 9999}
    first_request = build_hook_request(
        agent_name="codex",
        native_hook_event="SessionStart",
        native_payload=native_payload,
        workspace_path=str(project),
        observed_order=301,
    )
    assist_payload = {
        key: value
        for key, value in first_request.items()
        if key != "governance_input"
    }
    assist_payload["schema"] = HOOK_EVENT_SCHEMA
    assist_payload["workspace_id"] = ""
    task_id = sidecar.assist_orchestrator._hook_task_id(assist_payload)

    try:
        first = ingress.handle_native("turn_start", first_wire)
        assert ingress.wait_until_idle()
        sidecar.state.enable_workspace(
            project,
            workspace_id="workspace_enabled_after_ignored_session",
        )
        replay = ingress.handle_native("turn_start", replay_wire)
        assert ingress.wait_until_idle()
    finally:
        ingress.close()

    assert first["request_id"] == replay["request_id"]
    assert first["assist_status"] == replay["assist_status"] == "ignored"
    assert first["governance"]["status"] == "accepted"
    assert replay["governance"]["status"] == "duplicate"
    assert replay["governance"]["delivery_status"] == "completed"
    assert sidecar.assist_task_store.load_latest(task_id) is None
    assert sidecar.window_activity.get_window(first_request["window_ref"]) is None
    durable = ingress.governance_store.get(first["request_id"])
    assert durable is not None
    assert durable["activity_status"] == "committed"
    assert durable["activity_result"]["reason"] == "workspace_not_enabled"


def test_native_session_end_is_resumable_and_never_injects_or_claims_verified(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project-session-end"
    project.mkdir()
    sidecar = LocalSidecar(tmp_path / "home-session-end", tmp_path / "team-session-end")
    sidecar.state.register_identity("gz1270")
    sidecar.state.enable_workspace(project, workspace_id="workspace_session_end")
    ingress = PersistentHookIngress(sidecar, root=tmp_path / "hook-session-end")
    native_identity = {
        "session_id": "native-session-end",
        "thread_id": "native-session-end-task",
    }
    start_request = build_hook_request(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={
            **native_identity,
            "prompt": "@shared-context inspect project work dependencies",
        },
        workspace_path=str(project),
        observed_order=206,
    )
    assist_start = {
        key: value
        for key, value in start_request.items()
        if key != "governance_input"
    }
    assist_start["schema"] = HOOK_EVENT_SCHEMA
    assist_start["workspace_id"] = "workspace_session_end"
    # Public Codex prompt hooks no longer contact Sidecar. Seed only the
    # internal durable state needed to exercise the later observable event.
    seeded = sidecar.assist_hook_turn_start(assist_start)
    ended_wire = {
        "schema": "assist_native_hook_wire.v1",
        "agent_name": "codex",
        "native_hook_event": "SessionEnd",
        "workspace_path": str(project),
        "observed_order": 207,
        "native_payload": {**native_identity, "reason": "window_closed"},
    }
    try:
        ended = ingress.handle_native("observable_event", ended_wire)
        assert ingress.wait_until_idle()
    finally:
        ingress.close()

    ticket = seeded["assist_ticket"]
    assert ticket["checkpoint_required"] is True
    assert seeded["checkpoint_directive"]["checkpoint_type"] == "plan"
    assert ended["assist_status"] == "resumable"
    assert ended["host_delivery"] == "observed_no_injection"
    assert ended["host_output"] == {}
    aggregate = sidecar.assist_task_store.load(
        ticket["task_id"], ticket["task_generation"]
    )
    assert aggregate is not None and aggregate.status == "resumable"
    usage = sidecar.assist_task_store.list_task_receipts(
        ticket["task_id"], aggregate.task_generation, receipt_kind="usage"
    )[-1]
    assert usage.verification_outcome.status == "incomplete"


def test_codex_pre_tool_use_never_reissues_pending_directive(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270")
    sidecar.state.enable_workspace(
        project,
        workspace_id="共享上下文能力推荐插件_工作区",
    )
    ingress = PersistentHookIngress(sidecar, root=tmp_path / "hook-ingress")
    native_identity = {
        "session_id": "session-pending",
        "thread_id": "thread-pending",
        "turn_id": "turn-pending",
    }
    start_request = build_hook_request(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={
            **native_identity,
            "prompt": "@shared-context inspect project work dependencies",
        },
        workspace_path=str(project),
        observed_order=211,
    )
    assist_start = {
        key: value
        for key, value in start_request.items()
        if key != "governance_input"
    }
    assist_start["schema"] = HOOK_EVENT_SCHEMA
    assist_start["workspace_id"] = "共享上下文能力推荐插件_工作区"
    seeded = sidecar.assist_hook_turn_start(assist_start)
    pre_tool = {
        "schema": "assist_native_hook_wire.v1",
        "agent_name": "codex",
        "native_hook_event": "PreToolUse",
        "workspace_path": str(project),
        "observed_order": 212,
        "native_payload": {
            **native_identity,
            "tool_use_id": "tool-read",
            "tool_name": "Read",
        },
    }
    try:
        carried = ingress.handle_native("observable_event", pre_tool)
        assert ingress.wait_until_idle()
    finally:
        ingress.close()

    ticket = seeded["assist_ticket"]
    assert ticket["checkpoint_required"] is True
    assert seeded["checkpoint_directive"]["checkpoint_type"] == "plan"
    assert carried["assist_status"] == "ok"
    assert carried["host_delivery"] == "observed_no_injection"
    assert carried["host_output"] == {}
    aggregate = sidecar.assist_task_store.load(
        ticket["task_id"], ticket["task_generation"]
    )
    assert aggregate is not None and aggregate.pending_checkpoint == "plan"


def test_turn_and_generation_ids_never_split_the_durable_assist_task() -> None:
    first = build_hook_request(
        agent_name="cursor",
        native_hook_event="beforeSubmitPrompt",
        native_payload={
            "session_id": "session-stable",
            "turn_id": "turn-1",
            "generation_id": "generation-1",
        },
        workspace_path="D:/project",
        observed_order=101,
    )
    second = build_hook_request(
        agent_name="cursor",
        native_hook_event="beforeSubmitPrompt",
        native_payload={
            "session_id": "session-stable",
            "turn_id": "turn-2",
            "generation_id": "generation-2",
        },
        workspace_path="D:/project",
        observed_order=102,
    )

    assert first["request_id"] != second["request_id"]
    assert first["host_task_ref"] == second["host_task_ref"] == ""
    assert first["session_ref"] == second["session_ref"]
    assert first["window_ref"] == second["window_ref"]

    stable_host_task = build_hook_request(
        agent_name="cursor",
        native_hook_event="beforeSubmitPrompt",
        native_payload={
            "session_id": "session-stable",
            "thread_id": "thread-stable",
            "turn_id": "turn-3",
        },
        workspace_path="D:/project",
        observed_order=103,
    )
    assert stable_host_task["host_task_ref"].startswith("hosttask_")


def test_host_capability_adapters_fail_closed_until_probe_verified() -> None:
    sidecar_result = {
        "assist_ticket": _ticket_result()["assist_ticket"],
        "checkpoint_directive": _ticket_result()["checkpoint_directive"],
    }

    cursor_output, cursor_status = host_adapter("cursor").turn_start(
        "beforeSubmitPrompt",
        sidecar_result,
    )
    claude_output, claude_status = host_adapter("claude-code").turn_start(
        "UserPromptSubmit",
        sidecar_result,
    )
    codex_output, codex_status = host_adapter("codex").turn_start(
        "UserPromptSubmit",
        sidecar_result,
    )

    assert cursor_status == "pending_explicit_degradation"
    assert cursor_output == {"continue": True}
    assert claude_status == "pending_explicit_degradation"
    assert claude_output == {"continue": True}
    assert codex_status == "injected_same_turn"
    assert (
        "assist_checkpoint_tool"
        in codex_output["hookSpecificOutput"]["additionalContext"]
    )
    capability = host_adapter("codex").capability_report()
    assert capability["schema"] == HOST_CAPABILITY_SCHEMA
    assert capability["contract_status"] == "verified"
    assert capability["probe_verified"] is True
    assert capability["capability_level"] == "A"
    assert capability["injects_at_pre_tool_use"] is False
    assert capability["observes_pre_tool_use"] is False
    assert capability["completion_check_before_answer"] is False
    for agent_name in ("cursor", "claude-code"):
        unverified = host_adapter(agent_name).capability_report()
        assert unverified["schema"] == HOST_CAPABILITY_SCHEMA
        assert unverified["contract_status"] == "candidate_unverified"
        assert unverified["probe_verified"] is False
        assert unverified["capability_level"] == "E"
        assert unverified["directive_transport"] == "explicit_mcp_only"
        assert unverified["same_turn_injection"] is False
        assert unverified["completion_check_before_answer"] is False

    with pytest.raises(
        ValueError,
        match="unverified_host_capability_must_degrade",
    ):
        replace(
            host_adapter("cursor").capability,
            same_turn_injection=True,
        )


def test_hook_request_rejects_old_or_overclaimed_host_capability() -> None:
    request = build_hook_request(
        agent_name="cursor",
        native_hook_event="beforeSubmitPrompt",
        native_payload={"session_id": "session-capability"},
        workspace_path="D:/project",
        observed_order=1,
    )

    old_schema = dict(request)
    old_schema["capability_report"] = {
        **request["capability_report"],
        "schema": "assist_host_capability.v1",
    }
    with pytest.raises(
        ValueError,
        match="hook_request_capability_report_invalid",
    ):
        validate_hook_request(old_schema, "turn_start")

    overclaimed = dict(request)
    overclaimed["capability_report"] = {
        **request["capability_report"],
        "capability_level": "B",
        "same_turn_injection": True,
    }
    with pytest.raises(
        ValueError,
        match="hook_request_capability_report_mismatch",
    ):
        validate_hook_request(overclaimed, "turn_start")


@pytest.mark.parametrize(
    ("agent_name", "native_hook_event"),
    [
        ("cursor", "beforeSubmitPrompt"),
        ("claude-code", "UserPromptSubmit"),
        ("codex", "UserPromptSubmit"),
    ],
)
def test_unreliable_conversation_identity_injects_bounded_explicit_checkpoint(
    tmp_path: Path,
    agent_name: str,
    native_hook_event: str,
) -> None:
    sidecar = FakePersistentSidecar()

    def explicit_checkpoint(payload: dict) -> dict:
        assert payload["conversation_identity_reliable"] is False
        return {
            "status": "explicit_checkpoint_required",
            "agent_instruction": (
                "Call assist_checkpoint_tool explicitly. " + ("bounded " * 1000)
            ),
        }

    sidecar.assist_hook_turn_start = explicit_checkpoint  # type: ignore[method-assign]
    ingress = PersistentHookIngress(sidecar, root=tmp_path)
    wire = {
        "schema": "assist_native_hook_wire.v1",
        "agent_name": agent_name,
        "native_hook_event": native_hook_event,
        "workspace_path": "D:/project",
        "observed_order": 250,
        "native_payload": {"turn_id": "turn-without-session-or-window"},
    }
    try:
        result = ingress.handle_native("turn_start", wire)
        assert ingress.wait_until_idle()
    finally:
        ingress.close()

    rendered = json.dumps(result["host_output"], ensure_ascii=False)
    if agent_name == "codex":
        assert result["assist_status"] == "explicit_checkpoint_required"
        assert result["host_delivery"] == "injected_same_turn"
        assert "assist_checkpoint_tool" in rendered
        assert "reported_conflicts=[]" in rendered
        assert "exact current Design claim" in rendered
        assert "copy authoritative_claim exactly" in rendered
        assert "raw code, diffs" in rendered
        assert "hidden reasoning" in rendered
        assert "interaction_guidance" in rendered
        assert "never forward the raw payload" in rendered
        assert "[shared-context explicit checkpoint required]" in rendered
        assert len(rendered) < 3_000
    else:
        assert result["assist_status"] == "ignored"
        assert result["host_delivery"] == "no_directive"
        assert result["host_output"] == {"continue": True}
        assert "assist_checkpoint_tool" not in rendered
        assert result["capability_report"]["probe_verified"] is False
        assert sidecar.assist_payloads == []


def test_unknown_host_keeps_explicit_mcp_degradation() -> None:
    adapter = host_adapter("future-agent")
    output, status = adapter.turn_start(
        "UserPromptSubmit",
        {
            "assist_status": "explicit_checkpoint_required",
            "agent_instruction": "Call assist_checkpoint_tool explicitly.",
        },
    )

    assert output == {}
    assert status == "pending_explicit_degradation"
    assert adapter.capability.directive_transport == "explicit_mcp_only"


def test_codex_retained_renderer_only_injects_turn_start() -> None:
    adapter = host_adapter("codex")
    replan = _ticket_result("replan")
    verify = _ticket_result("verify")

    turn_output, turn_status = adapter.turn_start("UserPromptSubmit", replan)
    pre_output, pre_status = adapter.observable_event("PreToolUse", replan)
    post_output, post_status = adapter.observable_event("PostToolUse", replan)
    verify_tool_output, verify_tool_status = adapter.observable_event(
        "PreToolUse", verify
    )
    stop_output, stop_status = adapter.stop("Stop", verify)

    assert turn_status == "injected_same_turn"
    assert "assist_checkpoint_tool" in turn_output["hookSpecificOutput"][
        "additionalContext"
    ]
    assert pre_status == post_status == "observed_no_injection"
    assert pre_output == post_output == {}
    assert verify_tool_output == {}
    assert verify_tool_status == "observed_no_injection"
    assert stop_status == "post_answer_stop_no_injection"
    assert stop_output == {}
    assert adapter.stop("Stop", _ticket_result("plan"))[0] == {}


def test_closed_event_hints_do_not_turn_every_tool_step_into_replan() -> None:
    pre_write = build_hook_request(
        agent_name="codex",
        native_hook_event="PreToolUse",
        native_payload={
            "session_id": "session-a",
            "turn_id": "turn-a",
            "tool_use_id": "tool-pre",
            "tool_name": "apply_patch",
        },
        workspace_path="D:/project",
        observed_order=1001,
    )
    post_read = build_hook_request(
        agent_name="codex",
        native_hook_event="PostToolUse",
        native_payload={
            "session_id": "session-a",
            "turn_id": "turn-a",
            "tool_use_id": "tool-read",
            "tool_name": "Read",
        },
        workspace_path="D:/project",
        observed_order=1002,
    )
    post_write = build_hook_request(
        agent_name="codex",
        native_hook_event="PostToolUse",
        native_payload={
            "session_id": "session-a",
            "turn_id": "turn-a",
            "tool_use_id": "tool-write",
            "tool_name": "apply_patch",
        },
        workspace_path="D:/project",
        observed_order=1003,
    )
    permission = build_hook_request(
        agent_name="codex",
        native_hook_event="PermissionRequest",
        native_payload={
            "session_id": "session-a",
            "turn_id": "turn-a",
            "tool_use_id": "tool-permission",
            "tool_name": "Bash",
        },
        workspace_path="D:/project",
        observed_order=1004,
    )

    assert pre_write["event"]["file_mutation_observed"] is True
    assert post_read["event"]["file_mutation_observed"] is False
    assert post_read["event"]["error_observed"] is False
    assert post_write["event"]["file_mutation_observed"] is True
    assert permission["event"]["permission_state_observed"] is True
    assert all(
        isinstance(permission["event"][name], bool)
        for name in (
            "file_mutation_observed",
            "error_observed",
            "work_state_observed",
            "permission_state_observed",
            "stop_hook_active",
        )
    )


def test_stop_continuation_has_a_distinct_stable_request_identity() -> None:
    base = {
        "session_id": "session-a",
        "turn_id": "turn-stop",
        "stop_hook_active": False,
    }
    first = build_hook_request(
        agent_name="codex",
        native_hook_event="Stop",
        native_payload=base,
        workspace_path="D:/project",
        observed_order=1101,
    )
    replay = build_hook_request(
        agent_name="codex",
        native_hook_event="Stop",
        native_payload=base,
        workspace_path="D:/project",
        observed_order=9999,
    )
    continued = build_hook_request(
        agent_name="codex",
        native_hook_event="Stop",
        native_payload={**base, "stop_hook_active": True},
        workspace_path="D:/project",
        observed_order=1102,
    )

    assert first["request_id"] == replay["request_id"]
    assert first["request_id"] != continued["request_id"]
    assert first["event"]["stop_hook_active"] is False
    assert continued["event"]["stop_hook_active"] is True
    assert first["conversation_identity_reliable"] is True
    anonymous = build_hook_request(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={"turn_id": "turn-only"},
        workspace_path="D:/project",
        observed_order=1103,
    )
    assert anonymous["conversation_identity_reliable"] is False


def test_single_occurrence_lifecycle_replay_is_stable_without_merging_turns(
    tmp_path: Path,
) -> None:
    lifecycle_payload = {
        "session_id": "session-one",
        "thread_id": "thread-one",
    }
    first = build_hook_request(
        agent_name="codex",
        native_hook_event="SessionStart",
        native_payload=lifecycle_payload,
        workspace_path="D:/disabled-then-enabled",
        observed_order=1201,
    )
    replay = build_hook_request(
        agent_name="codex",
        native_hook_event="SessionStart",
        native_payload=lifecycle_payload,
        workspace_path="D:/disabled-then-enabled",
        observed_order=9999,
    )
    next_session = build_hook_request(
        agent_name="codex",
        native_hook_event="SessionStart",
        native_payload={
            **lifecycle_payload,
            "session_id": "session-two",
        },
        workspace_path="D:/disabled-then-enabled",
        observed_order=10000,
    )
    another_workspace = build_hook_request(
        agent_name="codex",
        native_hook_event="SessionStart",
        native_payload=lifecycle_payload,
        workspace_path="D:/another-workspace",
        observed_order=10001,
    )
    repeated_turn_a = build_hook_request(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload=lifecycle_payload,
        workspace_path="D:/disabled-then-enabled",
        observed_order=1202,
    )
    repeated_turn_b = build_hook_request(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload=lifecycle_payload,
        workspace_path="D:/disabled-then-enabled",
        observed_order=1203,
    )

    assert first["request_id"] == replay["request_id"]
    assert first["request_id"] != next_session["request_id"]
    assert first["request_id"] != another_workspace["request_id"]
    assert repeated_turn_a["request_id"] != repeated_turn_b["request_id"]
    governance = DurableHookGovernanceIngress(tmp_path)
    first_publish = governance.publish(
        GovernanceHookJob(
            request_id=first["request_id"],
            agent_name=first["agent_name"],
            native_hook_event=first["native_hook_event"],
            workspace_path=first["workspace_path"],
            observed_order=first["observed_order"],
            native_payload=lifecycle_payload,
        )
    )
    replay_publish = governance.publish(
        GovernanceHookJob(
            request_id=replay["request_id"],
            agent_name=replay["agent_name"],
            native_hook_event=replay["native_hook_event"],
            workspace_path=replay["workspace_path"],
            observed_order=replay["observed_order"],
            native_payload=lifecycle_payload,
        )
    )
    assert first_publish["status"] == "accepted"
    assert replay_publish["status"] == "duplicate"


def test_ingress_resolves_enabled_workspace_id_before_assist(
    tmp_path: Path,
) -> None:
    class Workspace:
        workspace_id = "workspace_formal"

    class State:
        def find_enabled_hook_workspace(self, path: str):
            assert path == "D:/project"
            return Workspace()

    sidecar = FakePersistentSidecar()
    sidecar.state = State()  # type: ignore[attr-defined]
    ingress = PersistentHookIngress(sidecar, root=tmp_path)
    request = build_hook_request(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={"session_id": "session-a", "turn_id": "turn-a"},
        workspace_path="D:/project",
        observed_order=1150,
    )
    try:
        ingress.turn_start(request)
        assert ingress.wait_until_idle()
    finally:
        ingress.close()

    assert sidecar.assist_payloads[0][1]["workspace_id"] == "workspace_formal"


def test_durable_governance_claim_recovers_and_retries_after_restart(
    tmp_path: Path,
) -> None:
    job = GovernanceHookJob(
        request_id="hookreq_restart",
        agent_name="codex",
        native_hook_event="PostToolUse",
        workspace_path="D:/project",
        observed_order=1201,
        native_payload={"prompt": "LOCAL_ONLY", "session_id": "session-a"},
    )
    current_epoch = int(time.time())
    first_store = DurableHookGovernanceIngress(tmp_path)
    assert first_store.publish(job)["status"] == "accepted"
    abandoned = first_store.claim_due(
        now_epoch=current_epoch,
        lease_seconds=30,
    )
    assert len(abandoned) == 1

    restarted = DurableHookGovernanceIngress(tmp_path)
    live = restarted.get(job.request_id)
    assert live is not None
    assert live["delivery_status"] == "running"
    assert live["lease_token"] == abandoned[0]["lease_token"]
    assert restarted.recover_abandoned(now_epoch=current_epoch + 29) == 0
    assert restarted.claim_due(now_epoch=current_epoch + 29) == []

    assert restarted.recover_abandoned(now_epoch=current_epoch + 30) == 1
    recovered = restarted.claim_due(now_epoch=current_epoch + 30)
    assert len(recovered) == 1
    assert recovered[0]["request_id"] == job.request_id
    assert not restarted.complete(
        request_id=job.request_id,
        lease_token=abandoned[0]["lease_token"],
    )
    assert restarted.fail(
        request_id=job.request_id,
        lease_token=abandoned[0]["lease_token"],
        error_type="StaleWorkerError",
        now_epoch=current_epoch + 30,
        retry_delay_seconds=0,
    )["status"] == "lease_lost"
    failed = restarted.fail(
        request_id=job.request_id,
        lease_token=recovered[0]["lease_token"],
        error_type="TransientError",
        now_epoch=current_epoch + 30,
        retry_delay_seconds=0,
    )
    assert failed["status"] == "retryable"
    retried = restarted.claim_due(now_epoch=current_epoch + 30)
    assert len(retried) == 1
    assert restarted.mark_activity_committed(
        request_id=job.request_id,
        activity_result={"status": "recorded"},
    )
    assert restarted.complete(
        request_id=job.request_id,
        lease_token=retried[0]["lease_token"],
    )
    receipt = restarted.get(job.request_id)
    assert receipt is not None
    assert receipt["delivery_status"] == "completed"
    assert receipt["native_payload"] == {}
    for path in tmp_path.joinpath("runtime").glob(
        "hook_governance_ingress.db*"
    ):
        assert b"LOCAL_ONLY" not in path.read_bytes()


def test_redaction_pending_retries_after_checkpoint_busy_and_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = DurableHookGovernanceIngress(tmp_path)
    secret = "RESTART_REDACTION_PRIVATE_PROMPT"
    job = GovernanceHookJob(
        request_id="hookreq_redaction_restart",
        agent_name="codex",
        native_hook_event="SessionStart",
        workspace_path="D:/project",
        observed_order=8101,
        native_payload={"prompt": secret, "session_id": "session-redaction"},
    )
    assert store.publish(job)["status"] == "accepted"
    claimed = store.claim_due()
    assert len(claimed) == 1

    real_checkpoint = hook_ingress_module.secure_checkpoint_runtime_sqlite
    calls = 0

    def busy_once(path: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("sqlite_secure_checkpoint_busy")
        real_checkpoint(path)

    monkeypatch.setattr(
        hook_ingress_module,
        "secure_checkpoint_runtime_sqlite",
        busy_once,
    )
    assert store.mark_activity_committed(
        request_id=job.request_id,
        activity_result={"status": "recorded"},
    )
    with pytest.raises(RuntimeError, match="sqlite_secure_checkpoint_busy"):
        store.complete(
            request_id=job.request_id,
            lease_token=claimed[0]["lease_token"],
        )
    pending = store.get(job.request_id)
    assert pending is not None
    assert pending["delivery_status"] == "completed"
    assert pending["native_payload"] == {}
    assert pending["redaction_pending"] is True

    restarted = DurableHookGovernanceIngress(tmp_path)
    receipt = restarted.get(job.request_id)
    assert receipt is not None
    assert receipt["redaction_pending"] is False
    assert restarted.pending_redaction_count() == 0
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(restarted.db_path) + suffix)
        if path.exists():
            assert secret.encode("utf-8") not in path.read_bytes()


def test_shutdown_fence_blocks_when_physical_redaction_is_not_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ingress = PersistentHookIngress(FakePersistentSidecar(), root=tmp_path)
    monkeypatch.setattr(
        ingress.governance_store,
        "retry_pending_redactions",
        lambda: (_ for _ in ()).throw(
            RuntimeError("sqlite_secure_checkpoint_busy")
        ),
    )

    result = ingress.prepare_shutdown(timeout_seconds=1.0)

    assert result["status"] == "blocked"
    assert result["worker_stopped"] is True
    assert result["reason"] == "hook_governance_shutdown_fence_incomplete"


def test_durable_governance_prunes_only_old_completed_receipts(
    tmp_path: Path,
) -> None:
    store = DurableHookGovernanceIngress(tmp_path)
    job = GovernanceHookJob(
        request_id="hookreq_prune_completed",
        agent_name="codex",
        native_hook_event="PostToolUse",
        workspace_path="D:/project",
        observed_order=1202,
        native_payload={"session_id": "session-prune"},
    )
    store.publish(job)
    claim = store.claim_due()[0]
    assert store.mark_activity_committed(
        request_id=job.request_id,
        activity_result={"status": "recorded"},
    )
    assert store.complete(
        request_id=job.request_id,
        lease_token=claim["lease_token"],
    )

    assert store.prune_receipts(
        limit=8,
        now_epoch=int(time.time()),
    ) == {
        "completed_receipts_deleted": 0,
        "terminal_failed_receipts_deleted": 0,
        "jobs_terminalized": 0,
    }
    assert store.prune_receipts(
        limit=8,
        now_epoch=(
            int(time.time())
            + DEFAULT_RECEIPT_RETENTION_SECONDS
            + 2
        ),
    ) == {
        "completed_receipts_deleted": 1,
        "terminal_failed_receipts_deleted": 0,
        "jobs_terminalized": 0,
    }
    assert store.get(job.request_id) is None


def test_permanent_governance_failure_becomes_redacted_terminal_receipt(
    tmp_path: Path,
) -> None:
    secret = "SECRET_PROMPT_COMMAND_AND_RESULT_MUST_NOT_SURVIVE"

    class PermanentlyFailingSidecar(FakePersistentSidecar):
        def emit_agent_hook_events(self, **_kwargs) -> dict:
            raise RuntimeError("permanent_governance_failure")

    sidecar = PermanentlyFailingSidecar()
    ingress = PersistentHookIngress(
        sidecar,
        root=tmp_path,
        poll_interval_seconds=0.01,
        governance_max_delivery_attempts=2,
    )
    request = build_hook_request(
        agent_name="codex",
        native_hook_event="PostToolUse",
        native_payload={
            "session_id": "session-terminal",
            "prompt": secret,
            "command": secret,
            "tool_result": secret,
        },
        workspace_path="D:/secret-project",
        observed_order=1203,
    )
    try:
        result = ingress.observable_event(request)
        assert ingress.wait_until_idle(timeout_seconds=4.0)
        receipt = ingress.governance_store.get(result["request_id"])
    finally:
        ingress.close()

    assert receipt is not None
    assert receipt["delivery_status"] == "terminal_failed"
    assert receipt["terminal_reason"] == "attempt_limit_exhausted"
    assert receipt["attempt_count"] == 2
    assert receipt["native_payload"] == {}
    assert receipt["agent_name"] == ""
    assert receipt["native_hook_event"] == ""
    assert receipt["workspace_path"] == ""
    assert ingress.governance_store.claim_due() == []
    for path in tmp_path.joinpath("runtime").glob(
        "hook_governance_ingress.db*"
    ):
        assert secret.encode("utf-8") not in path.read_bytes()


def test_pending_governance_payload_expires_before_first_delivery(
    tmp_path: Path,
) -> None:
    store = DurableHookGovernanceIngress(
        tmp_path,
        raw_payload_retention_seconds=1,
    )
    job = GovernanceHookJob(
        request_id="hookreq_raw_expiry",
        agent_name="cursor",
        native_hook_event="beforeSubmitPrompt",
        workspace_path="D:/private",
        observed_order=1204,
        native_payload={"prompt": "EXPIRED_PRIVATE_PROMPT"},
    )
    store.publish(job)
    published = store.get(job.request_id)
    assert published is not None

    assert store.claim_due(
        now_epoch=published["raw_payload_expires_at_epoch"]
    ) == []
    terminal = store.get(job.request_id)
    assert terminal is not None
    assert terminal["delivery_status"] == "terminal_failed"
    assert terminal["terminal_reason"] == "raw_payload_retention_expired"
    assert terminal["native_payload"] == {}


def test_hook_stdin_accepts_only_the_native_json_wire(tmp_path: Path) -> None:
    legacy_file = tmp_path / "hook-input.json"
    legacy_file.write_text('{"session_id":"legacy"}', encoding="utf-8")

    parsed = hook_entry.parse_stdin_json("@" + str(legacy_file))

    assert parsed["stdin_parse_error"] == "invalid_json"
    assert "stdin_file_path_used" not in parsed


def test_assist_failure_does_not_drop_existing_governance_event(
    tmp_path: Path,
) -> None:
    sidecar = FakePersistentSidecar()

    def fail_assist(_payload: dict) -> dict:
        raise RuntimeError("assist_store_unavailable")

    sidecar.assist_hook_observable_event = fail_assist  # type: ignore[method-assign]
    ingress = PersistentHookIngress(sidecar, root=tmp_path)
    request = build_hook_request(
        agent_name="codex",
        native_hook_event="PostToolUse",
        native_payload={"session_id": "session-a", "tool_name": "Read"},
        workspace_path="D:/project",
        observed_order=200,
    )
    try:
        result = ingress.observable_event(request)
        assert ingress.wait_until_idle()
    finally:
        ingress.close()

    assert result["status"] == "partial"
    assert result["assist_error_type"] == "RuntimeError"
    assert len(sidecar.governance_events) == 1


def test_dispatch_keeps_explicit_request_off_sidecar_and_out_of_result(
    tmp_path: Path,
) -> None:
    result = hook_entry.dispatch_hook(
        agent_name="cursor",
        native_hook_event="beforeSubmitPrompt",
        native_payload={"prompt": "@shared-context SECRET_PROMPT", "session_id": "session-a"},
        workspace_path="D:/project",
        home=str(tmp_path),
    )

    assert result["status"] == "local_no_op"
    assert result["endpoint_source"] == "not_contacted"
    assert result["admission_reason"] == "agent_semantic_admission"
    assert "SECRET_PROMPT" not in json.dumps(result, ensure_ascii=False)


def test_local_gate_keeps_ordinary_tool_loop_off_sidecar(
    tmp_path: Path,
) -> None:
    common = {
        "session_id": "ordinary-session",
        "thread_id": "ordinary-thread",
    }
    prompt = hook_entry.dispatch_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={**common, "prompt": "请实现这个本地函数并运行测试"},
        workspace_path="D:/project",
        home=str(tmp_path),
    )
    implicit_semantic = hook_entry.dispatch_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={
            "session_id": "semantic-session",
            "thread_id": "semantic-thread",
            "prompt": "这个接口为什么这样设计？实现前确认团队以前的取舍",
        },
        workspace_path="D:/project",
        home=str(tmp_path),
    )
    tool = hook_entry.dispatch_hook(
        agent_name="codex",
        native_hook_event="PostToolUse",
        native_payload={**common, "tool_name": "shell_command"},
        workspace_path="D:/project",
        home=str(tmp_path),
    )
    stop = hook_entry.dispatch_hook(
        agent_name="codex",
        native_hook_event="Stop",
        native_payload=common,
        workspace_path="D:/project",
        home=str(tmp_path),
    )

    assert [
        prompt["status"],
        implicit_semantic["status"],
        tool["status"],
        stop["status"],
    ] == [
        "local_contract_injected",
        "local_contract_injected",
        "local_no_op",
        "local_no_op",
    ]
    assert all(
        "assist_checkpoint_tool"
        in value["host_output"]["hookSpecificOutput"]["additionalContext"]
        for value in (prompt, implicit_semantic)
    )
    assert all(
        value["endpoint_source"] == "not_contacted"
        for value in (prompt, implicit_semantic, tool, stop)
    )


def test_local_work_state_contract_covers_read_and_completion_checkpoint_shapes(
    tmp_path: Path,
) -> None:
    read_only = hook_entry.dispatch_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={
            "session_id": "work-read-session",
            "thread_id": "work-read-thread",
            "prompt": "Current Head 当前做到哪里、还缺什么，不要修改状态。",
        },
        workspace_path="D:/project",
        home=str(tmp_path),
    )
    completion = hook_entry.dispatch_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={
            "session_id": "work-complete-session",
            "thread_id": "work-complete-thread",
            "prompt": "Current Head 已实现并测试完成，请正式检查能否宣称完成。",
        },
        workspace_path="D:/project",
        home=str(tmp_path),
    )

    assert read_only["semantic_hint"] == "work_state"
    assert completion["semantic_hint"] == "work_state"
    for result in (read_only, completion):
        contract = result["host_output"]["hookSpecificOutput"]["additionalContext"]
        assert "READ-ONLY STATUS" in contract
        assert "REAL COMPLETION CLAIM" in contract
        assert "Never put claims on plan/replan" in contract
        assert result["endpoint_source"] == "not_contacted"


def test_local_policy_fence_defers_explicit_request_and_honors_pause(
    tmp_path: Path,
) -> None:
    identity = {
        "session_id": "admitted-session",
        "thread_id": "admitted-thread",
    }
    admitted = hook_entry.dispatch_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={
            **identity,
            "prompt": "请使用共享上下文告诉我当前应该先推进什么",
        },
        workspace_path="D:/project",
        home=str(tmp_path),
    )
    paused = hook_entry.dispatch_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={**identity, "prompt": "@shared-context off"},
        workspace_path="D:/project",
        home=str(tmp_path),
    )
    resumed = hook_entry.dispatch_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={
            **identity,
            "prompt": "@shared-context 查询当前项目的正式依据",
        },
        workspace_path="D:/project",
        home=str(tmp_path),
    )
    stopped = hook_entry.dispatch_hook(
        agent_name="codex",
        native_hook_event="Stop",
        native_payload=identity,
        workspace_path="D:/project",
        home=str(tmp_path),
    )

    assert admitted["status"] == "local_contract_injected"
    assert admitted["admission_reason"] == "agent_semantic_admission"
    assert paused["admission_state"] == "paused"
    assert paused["host_output"] == {"continue": True}
    assert resumed["status"] == "local_contract_injected"
    assert resumed["admission_reason"] == "explicit_resume"
    assert stopped["status"] == "local_no_op"


def test_governance_ingress_persists_backlog_without_dropping_on_pressure(
    tmp_path: Path,
) -> None:
    class BlockingSidecar(FakePersistentSidecar):
        def __init__(self) -> None:
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def emit_agent_hook_events(self, **kwargs) -> dict:
            self.started.set()
            assert self.release.wait(5)
            return super().emit_agent_hook_events(**kwargs)

    sidecar = BlockingSidecar()
    ingress = PersistentHookIngress(sidecar, root=tmp_path)
    results: list[dict] = []
    try:
        first = build_hook_request(
            agent_name="cursor",
            native_hook_event="beforeSubmitPrompt",
            native_payload={"session_id": "session-a", "turn_id": "turn-0"},
            workspace_path="D:/project",
            observed_order=400,
        )
        results.append(ingress.turn_start(first))
        assert sidecar.started.wait(2)
        for index in range(1, 26):
            request = build_hook_request(
                agent_name="cursor",
                native_hook_event="beforeSubmitPrompt",
                native_payload={
                    "session_id": "session-a",
                    "turn_id": f"turn-{index}",
                },
                workspace_path="D:/project",
                observed_order=400 + index,
            )
            results.append(ingress.turn_start(request))
        # The single governance worker is still blocked on the first row, but
        # every later native Hook is already visible to the activity tracker.
        assert len(sidecar.activity_commits) == len(results)
        assert sidecar.governance_events == []
        sidecar.release.set()
        assert ingress.wait_until_idle()
    finally:
        sidecar.release.set()
        ingress.close()

    assert all(
        item["governance"]["status"] in {"accepted", "duplicate"}
        for item in results
    )
    assert len(sidecar.governance_events) == len(results)
    assert len(sidecar.activity_commits) == len(results)
    assert all(
        event["window_activity_pre_recorded"] is True
        for event in sidecar.governance_events
    )
    metrics = ingress.metrics()
    assert metrics["schema"] == "hook_governance_ingress.v5"
    assert metrics["durable"]["counts"]["completed"] == len(results)


def test_window_activity_transient_failure_is_retried_before_governance(
    tmp_path: Path,
) -> None:
    sidecar = FakePersistentSidecar()
    attempts = 0
    original_activity = sidecar.record_agent_hook_activity

    def transient_activity(**kwargs) -> dict:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("activity_store_unavailable")
        return original_activity(**kwargs)

    sidecar.record_agent_hook_activity = transient_activity  # type: ignore[method-assign]
    ingress = PersistentHookIngress(sidecar, root=tmp_path)
    request = build_hook_request(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={"session_id": "session-a", "turn_id": "turn-a"},
        workspace_path="D:/project",
        observed_order=450,
    )
    try:
        result = ingress.turn_start(request)
        assert ingress.wait_until_idle()
    finally:
        ingress.close()

    assert result["governance"]["status"] == "accepted"
    assert attempts == 2
    assert len(sidecar.activity_commits) == 1
    assert len(sidecar.governance_events) == 1
    assert sidecar.governance_events[0]["window_activity_pre_recorded"] is True
    durable = ingress.governance_store.get(result["request_id"])
    assert durable is not None
    assert durable["activity_status"] == "committed"
    assert durable["delivery_status"] == "completed"


def test_stable_lifecycle_activity_replays_but_distinct_observations_advance(
    tmp_path: Path,
) -> None:
    project = tmp_path / "activity-idempotency-project"
    project.mkdir()
    sidecar = LocalSidecar(
        tmp_path / "activity-idempotency-home",
        tmp_path / "activity-idempotency-team",
    )
    sidecar.state.register_identity("gz1270")
    sidecar.state.enable_workspace(
        project,
        workspace_id="workspace_activity_idempotency",
    )
    ingress = PersistentHookIngress(
        sidecar,
        root=tmp_path / "activity-idempotency-ingress",
    )
    base_payload = {
        "window_id": "stable-window-id",
        "session_id": "stable-session-a",
        "thread_id": "stable-task",
    }

    def wire(event: str, order: int, payload: dict) -> dict:
        return {
            "schema": "assist_native_hook_wire.v1",
            "agent_name": "codex",
            "native_hook_event": event,
            "workspace_path": str(project),
            "observed_order": order,
            "native_payload": payload,
        }

    first_wire = wire("SessionStart", 5101, base_payload)
    replay_wire = wire("SessionStart", 5199, base_payload)
    different_session_wire = wire(
        "SessionStart",
        5200,
        {**base_payload, "session_id": "stable-session-b"},
    )
    tool_wire_one = wire("PostToolUse", 5201, base_payload)
    tool_wire_two = wire("PostToolUse", 5202, base_payload)
    first_request = build_hook_request(
        agent_name="codex",
        native_hook_event="SessionStart",
        native_payload=base_payload,
        workspace_path=str(project),
        observed_order=5101,
    )
    try:
        first = ingress.handle_native("turn_start", first_wire)
        assert ingress.wait_until_idle()
        initial = sidecar.window_activity.get_window(first_request["window_ref"])
        assert initial is not None

        replay = ingress.handle_native("turn_start", replay_wire)
        assert ingress.wait_until_idle()
        after_replay = sidecar.window_activity.get_window(
            first_request["window_ref"]
        )
        assert after_replay is not None
        assert first["request_id"] == replay["request_id"]
        assert after_replay["activity_generation"] == initial["activity_generation"]
        assert after_replay["last_observed_order"] == initial["last_observed_order"]

        distinct = ingress.handle_native("turn_start", different_session_wire)
        assert ingress.wait_until_idle()
        after_session = sidecar.window_activity.get_window(
            first_request["window_ref"]
        )
        assert after_session is not None
        assert distinct["request_id"] != first["request_id"]
        assert after_session["activity_generation"] == initial["activity_generation"] + 1
        assert after_session["last_observed_order"] == 5200

        tool_one = ingress.handle_native("observable_event", tool_wire_one)
        tool_two = ingress.handle_native("observable_event", tool_wire_two)
        assert ingress.wait_until_idle()
        after_tools = sidecar.window_activity.get_window(
            first_request["window_ref"]
        )
        assert after_tools is not None
        assert tool_one["request_id"] != tool_two["request_id"]
        assert after_tools["activity_generation"] == initial["activity_generation"] + 3
        assert after_tools["last_observed_order"] == 5202
    finally:
        ingress.close()


def test_activity_receipt_closes_crash_gap_before_ingress_ack(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "activity-crash-project"
    project.mkdir()
    sidecar = LocalSidecar(
        tmp_path / "activity-crash-home",
        tmp_path / "activity-crash-team",
    )
    sidecar.state.register_identity("gz1270")
    sidecar.state.enable_workspace(
        project,
        workspace_id="workspace_activity_crash",
    )
    native_payload = {
        "window_id": "crash-window-id",
        "session_id": "crash-session-id",
        "thread_id": "crash-task-id",
    }
    request = build_hook_request(
        agent_name="codex",
        native_hook_event="SessionStart",
        native_payload=native_payload,
        workspace_path=str(project),
        observed_order=5301,
    )
    job = GovernanceHookJob(
        request_id=str(request["request_id"]),
        agent_name="codex",
        native_hook_event="SessionStart",
        workspace_path=str(project),
        observed_order=5301,
        native_payload=native_payload,
    )
    ingress_root = tmp_path / "activity-crash-ingress"
    store = DurableHookGovernanceIngress(ingress_root)
    assert store.publish(job)["status"] == "accepted"
    pending = store.get(job.request_id)
    assert pending is not None
    first_activity = sidecar.record_agent_hook_activity(
        agent_name=job.agent_name,
        native_hook_event=job.native_hook_event,
        raw_input=job.native_payload,
        workspace_path=job.workspace_path,
        observed_order=job.observed_order,
        observation_id=job.request_id,
        observation_digest=str(pending["payload_digest"]),
    )
    assert first_activity["activity_recorded"] is True
    before_restart = sidecar.window_activity.get_window(request["window_ref"])
    assert before_restart is not None
    assert pending["activity_status"] == "pending"

    emitted: list[dict] = []

    def complete_governance(**kwargs) -> dict:
        emitted.append(kwargs)
        return {"status": "ok"}

    monkeypatch.setattr(sidecar, "emit_agent_hook_events", complete_governance)
    restarted = PersistentHookIngress(sidecar, root=ingress_root)
    try:
        assert restarted.wait_until_idle()
    finally:
        restarted.close()

    after_restart = sidecar.window_activity.get_window(request["window_ref"])
    assert after_restart is not None
    assert after_restart["activity_generation"] == before_restart["activity_generation"]
    assert after_restart["last_observed_order"] == before_restart["last_observed_order"]
    receipt = restarted.governance_store.get(job.request_id)
    assert receipt is not None
    assert receipt["activity_status"] == "committed"
    assert receipt["delivery_status"] == "completed"
    assert len(emitted) == 1
    assert emitted[0]["window_activity_pre_recorded"] is True


def test_window_activity_receipt_serializes_concurrent_same_observation(
    tmp_path: Path,
) -> None:
    project = tmp_path / "activity-concurrent-project"
    project.mkdir()
    sidecar = LocalSidecar(
        tmp_path / "activity-concurrent-home",
        tmp_path / "activity-concurrent-team",
    )
    sidecar.state.register_identity("gz1270")
    sidecar.state.enable_workspace(
        project,
        workspace_id="workspace_activity_concurrent",
    )
    native_payload = {
        "window_id": "concurrent-window-id",
        "session_id": "concurrent-session-id",
        "thread_id": "concurrent-task-id",
    }
    request = build_hook_request(
        agent_name="codex",
        native_hook_event="SessionStart",
        native_payload=native_payload,
        workspace_path=str(project),
        observed_order=5351,
    )
    digest = "sha256:" + "b" * 64

    def commit(_index: int) -> dict:
        return sidecar.record_agent_hook_activity(
            agent_name="codex",
            native_hook_event="SessionStart",
            raw_input=native_payload,
            workspace_path=str(project),
            observed_order=5351,
            observation_id=str(request["request_id"]),
            observation_digest=digest,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(commit, range(2)))

    assert sorted(result["observation_replayed"] for result in results) == [
        False,
        True,
    ]
    window = sidecar.window_activity.get_window(request["window_ref"])
    assert window is not None
    assert window["activity_generation"] == 1
    assert window["last_observed_order"] == 5351


def test_hook_activity_receipt_prune_is_bounded_and_protects_pending(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "receipt-home", tmp_path / "receipt-team")
    tracker = sidecar.window_activity
    digest = "sha256:" + "a" * 64
    for observation_id in ("completed-old-a", "completed-old-b", "pending-old"):
        tracker.record_hook_noop(
            observation_id=observation_id,
            payload_digest=digest,
            result={"status": "skipped", "reason": observation_id},
        )
    tracker.record_hook_noop(
        observation_id="completed-recent",
        payload_digest=digest,
        result={"status": "skipped", "reason": "recent"},
    )
    with tracker._transaction() as db:
        db.execute(
            """UPDATE hook_activity_receipts SET created_at_epoch=1
               WHERE observation_id IN (
                    'completed-old-a', 'completed-old-b', 'pending-old'
               )"""
        )

    now_epoch = HOOK_ACTIVITY_RECEIPT_RETENTION_SECONDS + 10
    first = tracker.prune_hook_activity_receipts(
        limit=1,
        now_epoch=now_epoch,
        protected_observation_ids=("pending-old",),
    )
    second = tracker.prune_hook_activity_receipts(
        limit=8,
        now_epoch=now_epoch,
        protected_observation_ids=("pending-old",),
    )

    assert first == {"hook_activity_receipts_deleted": 1}
    assert second == {"hook_activity_receipts_deleted": 1}
    protected = tracker.record_hook_noop(
        observation_id="pending-old",
        payload_digest=digest,
        result={"status": "must-not-replace"},
    )
    recent = tracker.record_hook_noop(
        observation_id="completed-recent",
        payload_digest=digest,
        result={"status": "must-not-replace"},
    )
    assert protected["observation_replayed"] is True
    assert protected["reason"] == "pending-old"
    assert recent["observation_replayed"] is True
    assert recent["reason"] == "recent"


def test_terminal_hook_receipt_clears_activity_identifiers_and_physical_bytes(
    tmp_path: Path,
) -> None:
    secret_workspace = "workspace-private-terminal-identifier"
    secret_session = "session-private-terminal-identifier"
    store = DurableHookGovernanceIngress(
        tmp_path,
        max_delivery_attempts=1,
    )
    job = GovernanceHookJob(
        request_id="hookreq_terminal_activity_redaction",
        agent_name="codex",
        native_hook_event="SessionStart",
        workspace_path="D:/private-terminal-project",
        observed_order=5401,
        native_payload={"session_id": secret_session},
    )
    store.publish(job)
    claim = store.claim_due()[0]
    assert store.mark_activity_committed(
        request_id=job.request_id,
        activity_result={
            "status": "recorded",
            "workspace_id": secret_workspace,
            "session_ref": secret_session,
            "activity_generation": 1,
        },
    )
    failed = store.fail(
        request_id=job.request_id,
        lease_token=claim["lease_token"],
        error_type="PermanentHookError",
    )
    assert failed["status"] == "terminal_failed"
    receipt = store.get(job.request_id)
    assert receipt is not None
    assert receipt["agent_name"] == ""
    assert receipt["native_hook_event"] == ""
    assert receipt["workspace_path"] == ""
    assert receipt["native_payload"] == {}
    assert receipt["activity_result"] == {}
    assert receipt["activity_committed_at"] == ""
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(store.db_path) + suffix)
        if path.exists():
            content = path.read_bytes()
            assert secret_workspace.encode("utf-8") not in content
            assert secret_session.encode("utf-8") not in content


def test_persistent_hook_activity_generation_is_committed_only_synchronously(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "activity-project"
    project.mkdir()
    sidecar = LocalSidecar(tmp_path / "activity-home", tmp_path / "activity-team")
    sidecar.state.register_identity("gz1270")
    sidecar.state.enable_workspace(project, workspace_id="workspace_activity")

    activity_calls: list[int] = []
    original_record = sidecar.window_activity.record

    def count_activity(workspace, payload):
        activity_calls.append(int(payload["observed_order"]))
        return original_record(workspace, payload)

    monkeypatch.setattr(sidecar.window_activity, "record", count_activity)
    monkeypatch.setattr(
        sidecar,
        "_dispatch_context_event",
        lambda *_args, **_kwargs: {"status": "ok"},
    )
    governance_entered = threading.Event()
    release_governance = threading.Event()
    original_emit = sidecar.emit_agent_hook_events

    def blocking_emit(**kwargs):
        assert kwargs["window_activity_pre_recorded"] is True
        governance_entered.set()
        assert release_governance.wait(timeout=5)
        return original_emit(**kwargs)

    monkeypatch.setattr(sidecar, "emit_agent_hook_events", blocking_emit)
    ingress = PersistentHookIngress(
        sidecar,
        root=tmp_path / "activity-hook-ingress",
    )
    native_identity = {
        "session_id": "session-activity",
        "thread_id": "thread-activity",
    }
    first_wire = {
        "schema": "assist_native_hook_wire.v1",
        "agent_name": "codex",
        "native_hook_event": "SessionStart",
        "workspace_path": str(project),
        "observed_order": 451,
        "native_payload": native_identity,
    }
    second_wire = {
        "schema": "assist_native_hook_wire.v1",
        "agent_name": "codex",
        "native_hook_event": "UserPromptSubmit",
        "workspace_path": str(project),
        "observed_order": 452,
        "native_payload": {**native_identity, "turn_id": "turn-activity"},
    }
    try:
        ingress.handle_native("turn_start", first_wire)
        assert governance_entered.wait(timeout=2)
        ingress.handle_native("turn_start", second_wire)
        second_request = build_hook_request(
            agent_name="codex",
            native_hook_event="UserPromptSubmit",
            native_payload=second_wire["native_payload"],
            workspace_path=str(project),
            observed_order=452,
        )
        visible = sidecar.window_activity.get_window(second_request["window_ref"])
        assert visible is not None
        assert visible["activity_generation"] == 2
        assert activity_calls == [451, 452]

        release_governance.set()
        assert ingress.wait_until_idle()
    finally:
        release_governance.set()
        ingress.close()

    persisted = sidecar.window_activity.get_window(second_request["window_ref"])
    assert persisted is not None
    assert persisted["activity_generation"] == 2
    assert activity_calls == [451, 452]
