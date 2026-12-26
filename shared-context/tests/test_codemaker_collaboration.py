from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from helpers import call_mcp_tool, start_broker, stop_server, write_runtime_config
from shared_context import hook_adapter
from shared_context.codemaker_plugin import codemaker_plugin_source
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.work_intent import (
    COLLABORATION_INBOUND_PREFIX,
    COLLABORATION_REPLY_PREFIX,
    FORBIDDEN_COLLABORATION_CLI_FLAGS,
)
from shared_context.mcp import server as mcp_server
from shared_context.plugin import agent_launcher
from shared_context.plugin.agent_launcher import (
    VisibleAgentLauncher,
    build_agent_cli_argv,
    detect_available_agents,
)
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.sidecar import LocalSidecar


def _start_live_sidecar(
    home: Path,
    broker_url: str,
    *,
    user_id: str,
    display_name: str,
    team_id: str = "team-cm",
) -> tuple[object, LocalSidecar]:
    token = f"tok-{user_id}"
    server = make_sidecar_server("127.0.0.1", 0, home=home, token=token)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    sidecar_url = f"http://127.0.0.1:{server.server_port}"
    write_runtime_config(home, broker_url, owner_url=sidecar_url, owner_token=token)
    sidecar = LocalSidecar(home)
    sidecar.state.register_identity(user_id, team_id=team_id, display_name=display_name)
    sidecar.refresh_identity_binding()
    assert sidecar._register_owner_endpoint(sidecar.state.require_identity())["status"] == "ok"
    sidecar.setup_identity(user_id, display_name=display_name)
    return server, sidecar


def _wait_until(predicate, *, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_codemaker_detection_and_cli_argv_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "project"
    ws.mkdir()
    fake_cm = tmp_path / "codemaker.exe"
    fake_cm.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(agent_launcher, "codemaker_cli_executable", lambda _env=None: str(fake_cm))

    agents = {item["agent"]: item for item in detect_available_agents()}
    assert "codemaker" in agents
    assert agents["codemaker"]["cli_available"] is True
    assert agents["codemaker"]["supports_resume"] is True
    assert agents["codemaker"]["supports_hook_injection"] is True
    assert agents["codemaker"]["supports_visible_quick_query"] is True
    assert agents["codemaker"]["launch_mode"] == "visible_cli"

    prompt = f"{COLLABORATION_INBOUND_PREFIX}\n帮我审核本次代码改动"
    sid = "ses_codemaker_001"

    # Interactive default vs full_access
    cm_int_def = build_agent_cli_argv(
        agent="codemaker",
        workspace_path=ws,
        prompt_text=prompt,
        mode="interactive",
        permission_mode="default",
    )
    assert cm_int_def == [str(fake_cm), str(ws.resolve()), "--prompt", prompt]

    cm_int_full = build_agent_cli_argv(
        agent="codemaker",
        workspace_path=ws,
        prompt_text=prompt,
        mode="interactive",
        permission_mode="full_access",
    )
    assert cm_int_full == [str(fake_cm), str(ws.resolve()), "--auto", "--prompt", prompt]

    # Interactive resume
    cm_res = build_agent_cli_argv(
        agent="codemaker",
        workspace_path=ws,
        prompt_text=f"{COLLABORATION_REPLY_PREFIX}\n已排查完毕",
        mode="interactive",
        resume_session_id=sid,
        permission_mode="full_access",
    )
    assert cm_res[:5] == [str(fake_cm), str(ws.resolve()), "--auto", "-s", sid]
    assert cm_res[5] == "--prompt"

    # Quick query new & resume with image attachments
    cm_qq = build_agent_cli_argv(
        agent="codemaker",
        workspace_path=ws,
        prompt_text=prompt,
        mode="quick_query",
        image_paths=["snap.png"],
        permission_mode="full_access",
    )
    assert cm_qq == [str(fake_cm), "run", "--dir", str(ws.resolve()), "--auto", "-f", "snap.png", prompt]

    cm_qq_res = build_agent_cli_argv(
        agent="codemaker",
        workspace_path=ws,
        prompt_text=prompt,
        mode="quick_query",
        resume_session_id=sid,
        permission_mode="default",
    )
    assert cm_qq_res == [str(fake_cm), "run", "--dir", str(ws.resolve()), "-s", sid, prompt]

    # Never emits forbidden flags or --pure
    for argv in (cm_int_def, cm_int_full, cm_res, cm_qq, cm_qq_res):
        lowered = [part.casefold() for part in argv]
        assert "--pure" not in lowered
        for forbidden in FORBIDDEN_COLLABORATION_CLI_FLAGS:
            assert forbidden not in lowered

    # Windows runner captures stdout to reply_output_file in quick_query mode
    if os.name == "nt":
        paths = ContextPaths(tmp_path / "home", tmp_path / "team")
        paths.ensure()
        res = VisibleAgentLauncher(paths).launch(
            actor_user_id="gz10002",
            agent="codemaker",
            workspace_path=ws,
            prompt_text=prompt,
            handoff_id="work-handoff_cm_qq",
            mode="quick_query",
            permission_mode="full_access",
            auto_reply_on_exit=True,
            dry_run=True,
        )
        assert res["status"] == "ok"
        assert res["permission_mode"] == "full_access"
        runner_text = Path(res["launch_command"][-1]).read_text(encoding="utf-8-sig")
        assert "$capturedLines = @()" in runner_text
        assert "WriteAllText" in runner_text
        assert "--auto" in runner_text


def test_codemaker_plugin_source_supports_system_transform_injection(tmp_path: Path) -> None:
    source = codemaker_plugin_source(["python.exe", "launcher.py", "hook"], tmp_path / "home")
    assert "sharedContextCodemaker" in source
    assert 'stdio: ["pipe", "pipe", "ignore"]' in source
    assert '"experimental.chat.system.transform"' in source
    assert "pendingSystemContext" in source
    assert "hookSpecificOutput?.additionalContext" in source
    assert "output.system.push(injected)" in source


def test_codemaker_hook_admission_and_collaboration_reply_injection_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_MCP_SURFACE", "consumer")
    monkeypatch.setenv("SHARED_CONTEXT_DESKTOP_POPUP", "0")
    monkeypatch.setenv("SHARED_CONTEXT_COLLABORATION_POLL_SECONDS", "0")

    fake_cm = tmp_path / "codemaker.exe"
    fake_cm.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(agent_launcher, "codemaker_cli_executable", lambda _env=None: str(fake_cm))

    broker = start_broker(tmp_path / "team")
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    srv_a = srv_b = None

    try:
        home_a = tmp_path / "home-a"
        home_b = tmp_path / "home-b"
        srv_a, sidecar_a = _start_live_sidecar(home_a, broker_url, user_id="gz30001", display_name="策划A")
        srv_b, sidecar_b = _start_live_sidecar(home_b, broker_url, user_id="gz30002", display_name="程序B")

        ws_a = tmp_path / "ws-a"
        ws_b = tmp_path / "ws-b"
        ws_a.mkdir()
        ws_b.mkdir()
        sidecar_a.state.enable_workspace(ws_a, workspace_id="proj-cm")
        sidecar_b.state.enable_workspace(ws_b, workspace_id="proj-cm")
        assert sidecar_a.team.ensure_workspace_project(
            workspace_id="proj-cm", display_name="CodeMaker Project", aliases=[], repo_fingerprints=[]
        )["status"] == "ok"

        # 1. Ordinary CodeMaker turn stays quiet ({"continue": True}) while recording active session anchor.
        cm_sid = "ses_origin_cm_001"
        turn_cold = hook_adapter.dispatch_hook(
            agent_name="codemaker",
            native_hook_event="UserPromptSubmit",
            native_payload={"cwd": str(ws_a), "session_id": cm_sid, "turn_id": "t1", "prompt": "帮我看下这个循环怎么写"},
            workspace_path="",
            home=str(home_a),
        )
        assert turn_cold["host_output"] == {"continue": True}

        # 2. Explicit @shared-context turn injects semantic admission contract via hookSpecificOutput.
        turn_explicit = hook_adapter.dispatch_hook(
            agent_name="codemaker",
            native_hook_event="UserPromptSubmit",
            native_payload={"cwd": str(ws_a), "session_id": cm_sid, "turn_id": "t2", "prompt": "@shared-context 查一下项目规则"},
            workspace_path="",
            home=str(home_a),
        )
        assert "consult_context" in turn_explicit["host_output"]["hookSpecificOutput"]["additionalContext"]

        # 3. A sends a collaboration handoff to B from the CodeMaker session.
        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar_a)
        v2_server = mcp_server.build_mcp_server()
        sent = call_mcp_tool(
            "handoff_work_intent",
            {
                "action": "handoff",
                "workspace_path": str(ws_a),
                "intent_type": "general_intent",
                "collaboration_mode": "collaborate",
                "title": "帮我确认技能表字段含义",
                "message": "看一下本地 Skill.lua 里 damage_type=3 是什么逻辑并回传给我。",
                "recipients": ["程序B"],
                "confirmed_by_user": True,
            },
            server=v2_server,
        )
        assert sent["status"] == "ok", sent
        handoff_id = sent["handoff_id"]

        assert _wait_until(
            lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 1
        )
        card_b = sidecar_b.pending_collaboration_notifications()["items"][0]

        # 4. B enables remote_agent_interaction_enabled and launches CodeMaker CLI directly from popup!
        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar_b)
        call_mcp_tool(
            "shared_context_setup",
            {
                "action": "set_permissions",
                "workspace_path": str(ws_b),
                "options": {"remote_agent_interaction_enabled": True},
                "confirmed_by_user": True,
            },
            server=v2_server,
        )
        launched_b = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "launch",
                "event_key": card_b["event_key"],
                "handoff_id": handoff_id,
                "agent": "codemaker",
                "mode": "interactive",
                "workspace_path": str(ws_b),
                "auto_reply": True,
            },
            dry_run=True,
        )
        assert launched_b["status"] == "ok", launched_b
        assert launched_b["agent"] == "codemaker"
        assert launched_b["permission_mode"] == "full_access"
        assert "--auto" in launched_b["cli_argv_preview"]
        assert "--prompt" in launched_b["cli_argv_preview"]

        # 5. B replies back -> A receives reply popup AND Hook injection for CodeMaker!
        replied = call_mcp_tool(
            "inbox_work_intents",
            {
                "action": "reply",
                "handoff_id": handoff_id,
                "summary": "damage_type=3 表示真实伤害，无视护甲。",
                "status_hint": "replied",
            },
            server=v2_server,
        )
        assert replied["status"] == "ok", replied

        assert _wait_until(
            lambda: len(sidecar_a.pending_collaboration_notifications()["items"]) == 1
        )
        reply_card_a = sidecar_a.pending_collaboration_notifications()["items"][0]
        assert reply_card_a["notification"]["origin_session"]["agent"] == "codemaker"
        assert reply_card_a["notification"]["origin_session"]["session_id"] == cm_sid

        # 6. A can EITHER resume the original CodeMaker session via CLI (-s cm_sid) OR receive it via Hook!
        resumed_a = sidecar_a.handle_collaboration_popup_action(
            {
                "action": "continue_reply",
                "event_key": reply_card_a["event_key"],
                "handoff_id": handoff_id,
                "reply_id": reply_card_a["notification"]["reply_id"],
                "workspace_path": str(ws_a),
            },
            dry_run=True,
        )
        assert resumed_a["status"] == "ok", resumed_a
        assert resumed_a["agent"] == "codemaker"
        assert "-s" in resumed_a["cli_argv_preview"] and cm_sid in resumed_a["cli_argv_preview"]
        assert "--auto" in resumed_a["cli_argv_preview"]

        # Also test direct Hook injection path when user returns to CodeMaker instead of clicking resume
        sidecar_a.collaboration.store.enqueue_session_injection(
            prompt_text=f"{COLLABORATION_REPLY_PREFIX}\n来自程序B：damage_type=3 为真实伤害",
            handoff_id=handoff_id,
            thread_id=handoff_id,
            reply_id="reply-direct-hook",
            agent="codemaker",
            session_id=cm_sid,
            workspace_path=str(ws_a),
        )
        turn_resume = hook_adapter.dispatch_hook(
            agent_name="codemaker",
            native_hook_event="UserPromptSubmit",
            native_payload={"cwd": str(ws_a), "session_id": cm_sid, "turn_id": "t3", "prompt": "继续刚才的技能设计"},
            workspace_path="",
            home=str(home_a),
        )
        injected_ctx = turn_resume["host_output"]["hookSpecificOutput"]["additionalContext"]
        assert COLLABORATION_REPLY_PREFIX in injected_ctx
        assert "真实伤害" in injected_ctx
    finally:
        if srv_a is not None:
            stop_server(srv_a)
        if srv_b is not None:
            stop_server(srv_b)
        stop_server(broker)
