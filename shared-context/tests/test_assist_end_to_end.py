from __future__ import annotations

import json
from pathlib import Path

from helpers import call_fastmcp_tool, make_project
import shared_context.hook_adapter as local_hook_adapter
from shared_context.plugin.sidecar import LocalSidecar


def _local_hook(
    *,
    home: Path,
    event: str,
    workspace: Path,
    native_payload: dict,
) -> dict:
    return local_hook_adapter.dispatch_hook(
        agent_name="codex",
        native_hook_event=event,
        workspace_path=str(workspace.resolve()),
        native_payload=native_payload,
        home=str(home),
    )


def test_local_hook_contract_mcp_empty_ticket_plan_and_replay(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    project = make_project(tmp_path)
    bootstrap = LocalSidecar(home, team)
    bootstrap.state.register_identity("gz1270")
    bootstrap.state.enable_workspace(
        project,
        workspace_id="workspace_formal",
    )
    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(home))
    monkeypatch.setenv("SHARED_CONTEXT_TEAM_HOME", str(team))

    started = _local_hook(
        home=home,
        event="UserPromptSubmit",
        workspace=project,
        native_payload={
            "session_id": "real-session",
            "thread_id": "real-thread",
            "prompt": "LOCAL_PROMPT_MUST_NOT_RETURN",
        },
    )
    assert started["status"] == "local_contract_injected"
    assert started["host_delivery"] == "injected_local_contract"
    assert started["endpoint_source"] == "not_contacted"
    context = started["host_output"]["hookSpecificOutput"]["additionalContext"]
    assert "assist_checkpoint_tool" in context
    assert "LOCAL_PROMPT_MUST_NOT_RETURN" not in json.dumps(
        started, ensure_ascii=False
    )

    arguments = {
        "schema": "assist_checkpoint.v6",
        "request_id": "real_checkpoint_plan_1",
        "checkpoint_type": "plan",
        "task_id": "",
        "task_generation": 0,
        "expected_task_revision": 0,
        "directive_nonce": "",
        "workspace_ref": {
            "workspace_id": "",
            "project_id": "",
            "workspace_path": str(project.resolve()),
        },
        "task_understanding": {
            "goal": "Implement the current bounded task",
            "task_phase": "plan",
            "files": [],
            "modules": [],
            "features": [],
            "users": [],
        },
        "planned_actions": ["implement", "verify"],
        "uncertainties": [],
        "known_evidence": [],
        "reported_conflicts": [],
        "context_needs": [],
        "semantic_admission": {
            "trigger_source": "agent_window",
            "context_dependencies": ["shared_resources"],
            "explicit_context_vetoes": [],
        },
        "consumption_request": {
            "capabilities": ["apply"],
            "output_target": "implementation_plan",
            "output_use": "implementation",
            "result_extent": "bounded",
            "mode_commands": [],
            "work_focus_selectors": [],
            "team_method_focus": {
                "schema": "assist_team_method_focus.v3",
                "focus_mode": "none",
                "identity_value": "",
                "retrieval_query": "",
            },
            "subject_mode": "none",
            "required_subjects": [],
        },
        "conversation_coverage": {
            "window_ref": "",
            "compaction_generation": 0,
            "memory_status": "active",
        },
        "completion_claims": [],
    }
    first = call_fastmcp_tool("assist_checkpoint_tool", arguments)
    replay = call_fastmcp_tool("assist_checkpoint_tool", arguments)

    assert first["status"] == "ok"
    assert first["schema"] == "assist_checkpoint_result.v5"
    assert first["assist_ticket"]["assist_ticket_schema"] == "assist_ticket.v1"
    assert list(first).count("interaction_guidance") == 1
    assert "agent_instruction" not in first
    assert first["interaction_guidance"]["schema"] == (
        "assist_interaction_guidance.v1"
    )
    assert {
        key: value
        for key, value in replay.items()
        if key not in {"call_id", "duration_ms"}
    } == {
        key: value
        for key, value in first.items()
        if key not in {"call_id", "duration_ms"}
    }
    assert replay["interaction_guidance"] == first["interaction_guidance"]
    assert "agent_instruction" not in replay

    follow_up = _local_hook(
        home=home,
        event="UserPromptSubmit",
        workspace=project,
        native_payload={
            "session_id": "real-session",
            "thread_id": "real-thread",
            "prompt": "继续同一项工作",
        },
    )
    assert (
        follow_up["host_output"]["hookSpecificOutput"]["additionalContext"]
        == context
    )
    assert follow_up["endpoint_source"] == "not_contacted"

    stopped = _local_hook(
        home=home,
        event="Stop",
        workspace=project,
        native_payload={
            "session_id": "real-session",
            "thread_id": "real-thread",
        },
    )
    assert stopped["status"] == "local_no_op"
    assert stopped["host_output"] == {}
    assert stopped["endpoint_source"] == "not_contacted"

    ticket = first["assist_ticket"]
    reopened = LocalSidecar(home, team)
    aggregate = reopened.assist_task_store.load(
        ticket["task_id"], ticket["task_generation"]
    )
    assert aggregate is not None
    assert aggregate.workspace_id == "workspace_formal"
