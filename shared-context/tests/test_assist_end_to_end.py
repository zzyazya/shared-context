from __future__ import annotations

import json
import threading
from pathlib import Path

from helpers import call_fastmcp_tool, make_project
import shared_context.hook_adapter as native_hook_client
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.sidecar import LocalSidecar


def _ticket_from_host_output(result: dict) -> dict:
    output = result["host_output"]
    context = output["hookSpecificOutput"]["additionalContext"]
    line = next(
        item
        for item in context.splitlines()
        if item.startswith("assist_ticket=")
    )
    return json.loads(line.removeprefix("assist_ticket="))


def _post_hook(
    *,
    port: int,
    lifecycle: str,
    event: str,
    workspace: Path,
    observed_order: int,
    native_payload: dict,
) -> dict:
    return native_hook_client.post_wire_request(
        host="127.0.0.1",
        port=port,
        token="hook-token",
        lifecycle=lifecycle,
        payload={
            "schema": "assist_native_hook_wire.v1",
            "agent_name": "codex",
            "native_hook_event": event,
            "workspace_path": str(workspace.resolve()),
            "observed_order": observed_order,
            "native_payload": native_payload,
        },
        timeout_seconds=2.0,
    )


def test_real_hook_http_mcp_checkpoint_replay_clean_turn_and_stop(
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

    server = make_sidecar_server(
        "127.0.0.1",
        0,
        home,
        team,
        token="hook-token",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        started = _post_hook(
            port=server.server_port,
            lifecycle="turn_start",
            event="UserPromptSubmit",
            workspace=project,
            observed_order=1,
            native_payload={
                "session_id": "real-session",
                "thread_id": "real-thread",
                "turn_id": "real-turn-1",
                "prompt": "LOCAL_PROMPT_MUST_NOT_RETURN",
            },
        )
        assert started["status"] == "ok"
        assert started["host_delivery"] == "injected_same_turn"
        assert "LOCAL_PROMPT_MUST_NOT_RETURN" not in json.dumps(
            started, ensure_ascii=False
        )
        ticket = _ticket_from_host_output(started)

        arguments = {
            "schema": "assist_checkpoint.v2",
            "request_id": "real_checkpoint_plan_1",
            "checkpoint_type": "plan",
            "task_id": ticket["task_id"],
            "task_generation": ticket["task_generation"],
            "expected_task_revision": ticket["expected_task_revision"],
            "directive_nonce": ticket["directive_nonce"],
            "workspace_ref": {
                "workspace_id": "workspace_formal",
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
            "consumption_request": {
                "capabilities": ["apply", "verify_against"],
                "output_target": "implementation_plan",
                "mode_commands": [],
                "work_focus_selectors": [],
            },
            "conversation_coverage": {
                "window_ref": "",
                "compaction_generation": 0,
                "memory_status": "active",
            },
            "limits": {"max_candidates": 8, "max_context_tokens": 2500},
            "completion_claims": [],
        }
        first = call_fastmcp_tool("assist_checkpoint_tool", arguments)
        replay = call_fastmcp_tool("assist_checkpoint_tool", arguments)
        assert first["status"] == "ok"
        assert {
            key: value
            for key, value in replay.items()
            if key not in {"call_id", "duration_ms"}
        } == {
            key: value
            for key, value in first.items()
            if key not in {"call_id", "duration_ms"}
        }

        clean = _post_hook(
            port=server.server_port,
            lifecycle="turn_start",
            event="UserPromptSubmit",
            workspace=project,
            observed_order=2,
            native_payload={
                "session_id": "real-session",
                "thread_id": "real-thread",
                "turn_id": "real-turn-2",
            },
        )
        assert clean["status"] == "ok"
        assert clean["host_delivery"] == "no_directive"

        stopped = _post_hook(
            port=server.server_port,
            lifecycle="stop",
            event="Stop",
            workspace=project,
            observed_order=3,
            native_payload={
                "session_id": "real-session",
                "thread_id": "real-thread",
                "stop_hook_active": False,
            },
        )
        assert stopped["status"] == "ok"
        assert stopped["assist_status"] == "resumable"
        assert stopped["host_delivery"] == "stop_no_verification_required"
        assert server.hook_ingress is not None
        assert server.hook_ingress.wait_until_idle()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    reopened = LocalSidecar(home, team)
    aggregate = reopened.assist_task_store.load(ticket["task_id"], 1)
    assert aggregate is not None
    assert aggregate.status == "resumable"
    assert aggregate.workspace_id == "workspace_formal"
    assert reopened.assist_task_store.list_task_receipts(
        ticket["task_id"], 1, receipt_kind="resume"
    )
    assert reopened.assist_task_store.list_task_receipts(
        ticket["task_id"], 1, receipt_kind="usage"
    )
