from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from helpers import call_mcp_tool, start_broker, stop_server, write_runtime_config
from shared_context import hook_adapter
from shared_context.contracts.work_intent import (
    COLLABORATION_INBOUND_PREFIX,
    COLLABORATION_REPLY_PREFIX,
)
from shared_context.mcp import server as mcp_server
from shared_context.plugin import agent_launcher
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.sidecar import LocalSidecar


def _start_live_sidecar(
    home: Path,
    broker_url: str,
    *,
    user_id: str,
    display_name: str,
    team_id: str = "team-collab",
) -> tuple[object, LocalSidecar, str]:
    token = f"tok-{user_id}"
    server = make_sidecar_server("127.0.0.1", 0, home=home, token=token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    sidecar_url = f"http://127.0.0.1:{server.server_port}"
    write_runtime_config(home, broker_url, owner_url=sidecar_url, owner_token=token)
    sidecar = LocalSidecar(home)
    sidecar.state.register_identity(user_id, team_id=team_id, display_name=display_name)
    sidecar.refresh_identity_binding()
    identity = sidecar.state.require_identity()
    assert sidecar._register_owner_endpoint(identity)["status"] == "ok"
    sidecar.setup_identity(user_id, display_name=display_name)
    return server, sidecar, sidecar_url


def _wait_until(predicate, *, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_end_to_end_generic_collaboration_push_permission_reply_and_hook_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_MCP_SURFACE", "consumer")
    monkeypatch.setenv("SHARED_CONTEXT_DESKTOP_POPUP", "0")
    monkeypatch.setenv("SHARED_CONTEXT_COLLABORATION_POLL_SECONDS", "0")

    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(agent_launcher, "codex_executable", lambda _env=None: str(fake_codex))
    monkeypatch.setattr(agent_launcher, "copy_text_to_clipboard", lambda _text: True)

    broker = start_broker(tmp_path / "team")
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    srv_a = srv_b = None

    try:
        home_a = tmp_path / "home-a"
        home_b = tmp_path / "home-b"
        home_c = tmp_path / "home-c"
        srv_a, sidecar_a, _ = _start_live_sidecar(home_a, broker_url, user_id="gz10001", display_name="张三")
        srv_b, sidecar_b, _ = _start_live_sidecar(home_b, broker_url, user_id="gz10002", display_name="李四")

        write_runtime_config(home_c, broker_url)
        sidecar_c = LocalSidecar(home_c)
        sidecar_c.state.register_identity("gz10003", team_id="team-collab", display_name="王五")
        sidecar_c.refresh_identity_binding()
        assert sidecar_c._register_owner_endpoint(sidecar_c.state.require_identity())["status"] == "ok"

        ws_a = tmp_path / "ws-a"
        ws_b = tmp_path / "ws-b"
        ws_a.mkdir()
        ws_b.mkdir()
        sidecar_a.state.enable_workspace(ws_a, workspace_id="proj-collab")
        sidecar_b.state.enable_workspace(ws_b, workspace_id="proj-collab")
        assert sidecar_a.team.ensure_workspace_project(
            workspace_id="proj-collab",
            display_name="Collab Project",
            aliases=[],
            repo_fingerprints=[],
        )["status"] == "ok"

        # 1. A-side Antigravity Turn 1 hook runs -> captures active session anchor and claims one-time admission.
        conv_a = "ag-conv-origin-001"
        turn1 = hook_adapter.dispatch_hook(
            agent_name="antigravity",
            native_hook_event="PreInvocation",
            native_payload={
                "invocationNum": 0,
                "conversationId": conv_a,
                "cwd": str(ws_a),
                "lastUserInput": "帮我让李四查下他本地的服务状态",
            },
            workspace_path=str(ws_a),
            home=str(home_a),
        )
        assert "injectSteps" in turn1["host_output"]

        # 2. A-side uses MCP v2 handoff_work_intent with general_intent + collaboration_mode='collaborate'
        #    (no problem required; confirmed_facts uses 'text' key cleanly).
        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar_a)
        v2_server = mcp_server.build_mcp_server()
        sent = call_mcp_tool(
            "handoff_work_intent",
            {
                "action": "handoff",
                "workspace_path": str(ws_a),
                "intent_type": "general_intent",
                "collaboration_mode": "collaborate",
                "title": "请查一下你本机服务是否正常",
                "message": "帮我看下你本机 Sidecar 端口和最近的错误日志，查清后把结论发回给我。",
                "confirmed_facts": ["A端连接中央服正常"],
                "recipients": ["李四"],
                "confirmed_by_user": True,
            },
            server=v2_server,
        )
        assert sent["status"] == "ok", sent
        handoff_id = sent["handoff_id"]

        # 3. Broker asynchronously pushes /owner/notify to B's live Sidecar!
        assert _wait_until(
            lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 1
        ), "B did not receive push notification"
        pending_b = sidecar_b.pending_collaboration_notifications()
        assert pending_b["remote_agent_interaction_enabled"] is False
        card_b = pending_b["items"][0]
        assert card_b["notification"]["handoff_id"] == handoff_id
        assert card_b["notification"]["matched_workspace_path"] == str(ws_b.resolve())

        # Polling converges cleanly without creating duplicate cards.
        poll_res = sidecar_b.poll_collaboration_notifications(spawn_ui=False)
        assert poll_res["status"] == "ok"
        assert poll_res["new_notifications"] == 0
        assert len(sidecar_b.pending_collaboration_notifications()["items"]) == 1

        # 4. Permission gate: B has remote_agent_interaction_enabled=False by default!
        #    Launch must be blocked and audited, while Copy still works with explicit attribution prefix.
        denied_launch = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "launch",
                "event_key": card_b["event_key"],
                "handoff_id": handoff_id,
                "agent": "codex",
                "mode": "interactive",
                "workspace_path": str(ws_b),
                "auto_reply": True,
            },
            dry_run=True,
        )
        assert denied_launch["status"] == "forbidden"
        assert denied_launch["reason"] == "remote_agent_interaction_disabled"

        copied = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "copy",
                "event_key": card_b["event_key"],
                "handoff_id": handoff_id,
                "workspace_path": str(ws_b),
                "auto_reply": True,
            },
            dry_run=True,
        )
        assert copied["status"] == "ok"
        assert copied["prompt"].startswith(COLLABORATION_INBOUND_PREFIX)
        assert "张三 (gz10001)" in copied["prompt"]

        # 5. B explicitly enables remote_agent_interaction_enabled via MCP v2 shared_context_setup!
        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar_b)
        perm_res = call_mcp_tool(
            "shared_context_setup",
            {
                "action": "set_permissions",
                "workspace_path": str(ws_b),
                "options": {"remote_agent_interaction_enabled": True},
                "confirmed_by_user": True,
            },
            server=v2_server,
        )
        assert perm_res["status"] == "ok", perm_res
        assert sidecar_b.state.get_policies().remote_agent_interaction_enabled is True

        launched = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "launch",
                "event_key": card_b["event_key"],
                "handoff_id": handoff_id,
                "agent": "codex",
                "mode": "interactive",
                "workspace_path": str(ws_b),
                "auto_reply": True,
            },
            dry_run=True,
        )
        assert launched["status"] == "ok", launched
        assert launched["history_persisted"] is True
        assert launched["visible_terminal"] is True
        assert "--ephemeral" not in " ".join(launched["cli_argv_preview"]).casefold()

        # Unauthorized member C cannot reply or view thread.
        denied_c = sidecar_c.reply_work_handoff(handoff_id=handoff_id, summary="越权回复")
        assert denied_c["status"] == "forbidden"
        assert sidecar_c.read_work_handoff_thread(handoff_id)["status"] == "not_found"

        # 6. B's AI replies via MCP v2 inbox_work_intents(action='reply')!
        replied = call_mcp_tool(
            "inbox_work_intents",
            {
                "action": "reply",
                "handoff_id": handoff_id,
                "summary": "已排查：本机 18765 端口被旧进程占用，重启后恢复正常。",
                "details": "清理旧 PID 后 /health 返回 ok。",
                "status_hint": "replied",
            },
            server=v2_server,
        )
        assert replied["status"] == "ok", replied

        thread_view = call_mcp_tool(
            "inbox_work_intents",
            {"action": "thread", "handoff_id": handoff_id},
            server=v2_server,
        )
        assert thread_view["status"] == "ok"
        assert thread_view["handoff_count"] == 1
        assert thread_view["reply_count"] == 1

        # 7. Broker pushes work_intent_reply back to A's live Sidecar -> A gets popup card AND Hook injection!
        assert _wait_until(
            lambda: len(sidecar_a.pending_collaboration_notifications()["items"]) == 1
        ), "A did not receive reply push notification"
        pending_a = sidecar_a.pending_collaboration_notifications()
        reply_card_a = pending_a["items"][0]
        assert reply_card_a["notification"]["event_type"] == "work_intent_reply"
        assert reply_card_a["notification"]["origin_session"]["session_id"] == conv_a

        # 8. A switches back to original Antigravity conversation (Turn 2) -> Hook injects reply automatically!
        turn2 = hook_adapter.dispatch_hook(
            agent_name="antigravity",
            native_hook_event="PreInvocation",
            native_payload={
                "invocationNum": 0,
                "conversationId": conv_a,
                "cwd": str(ws_a),
                "lastUserInput": "继续",
            },
            workspace_path=str(ws_a),
            home=str(home_a),
        )
        injected_steps = turn2["host_output"].get("injectSteps", [])
        assert len(injected_steps) == 1
        injected_msg = injected_steps[0]["systemMessage"]["systemMessage"]
        assert injected_msg.startswith(COLLABORATION_REPLY_PREFIX)
        assert "18765 端口被旧进程占用" in injected_msg

        # Turn 3 must NOT duplicate the already-consumed reply!
        turn3 = hook_adapter.dispatch_hook(
            agent_name="antigravity",
            native_hook_event="PreInvocation",
            native_payload={
                "invocationNum": 0,
                "conversationId": conv_a,
                "cwd": str(ws_a),
                "lastUserInput": "还有别的吗",
            },
            workspace_path=str(ws_a),
            home=str(home_a),
        )
        assert "injectSteps" not in turn3["host_output"]

        # 9. Verify A can also list replies via MCP v2 inbox_work_intents(direction='replies').
        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar_a)
        a_replies = call_mcp_tool(
            "inbox_work_intents",
            {"action": "list", "direction": "replies"},
            server=v2_server,
        )
        assert a_replies["status"] == "ok"
        assert a_replies["count"] == 1
        assert "18765" in a_replies["items"][0]["summary"]
    finally:
        if srv_a is not None:
            stop_server(srv_a)
        if srv_b is not None:
            stop_server(srv_b)
        stop_server(broker)


def test_codex_origin_active_resume_and_launch_finished_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_MCP_SURFACE", "consumer")
    monkeypatch.setenv("SHARED_CONTEXT_DESKTOP_POPUP", "0")
    monkeypatch.setenv("SHARED_CONTEXT_COLLABORATION_POLL_SECONDS", "0")

    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(agent_launcher, "codex_executable", lambda _env=None: str(fake_codex))

    broker = start_broker(tmp_path / "team")
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    srv_a = srv_b = None
    try:
        home_a = tmp_path / "home-a"
        home_b = tmp_path / "home-b"
        srv_a, sidecar_a, _ = _start_live_sidecar(home_a, broker_url, user_id="gz10001", display_name="张三")
        srv_b, sidecar_b, _ = _start_live_sidecar(home_b, broker_url, user_id="gz10002", display_name="李四")
        ws_a = tmp_path / "ws-a"
        ws_b = tmp_path / "ws-b"
        ws_a.mkdir()
        ws_b.mkdir()
        sidecar_a.state.enable_workspace(ws_a, workspace_id="proj-codex")
        sidecar_b.state.enable_workspace(ws_b, workspace_id="proj-codex")
        sidecar_a.team.ensure_workspace_project(
            workspace_id="proj-codex", display_name="Proj Codex", aliases=[], repo_fingerprints=[]
        )

        # Record Codex session anchor on A via UserPromptSubmit hook.
        codex_sid = "11111111-2222-3333-4444-555555555555"
        hook_adapter.dispatch_hook(
            agent_name="codex",
            native_hook_event="UserPromptSubmit",
            native_payload={"session_id": codex_sid, "cwd": str(ws_a), "prompt": "帮我让李四查下版本号"},
            workspace_path=str(ws_a),
            home=str(home_a),
        )

        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar_a)
        v2_server = mcp_server.build_mcp_server()
        sent = call_mcp_tool(
            "handoff_work_intent",
            {
                "action": "handoff",
                "workspace_path": str(ws_a),
                "intent_type": "general_intent",
                "collaboration_mode": "quick_query",
                "title": "查询本机版本号",
                "message": "返回本机构建版本号",
                "recipients": ["gz10002"],
                "confirmed_by_user": True,
            },
            server=v2_server,
        )
        assert sent["status"] == "ok"
        handoff_id = sent["handoff_id"]

        # Simulate B-side quick_query visible terminal finishing with captured reply_text -> auto replies!
        fin_quick = sidecar_b.handle_collaboration_launch_finished(
            {
                "launch_id": "launch-q1",
                "handoff_id": handoff_id,
                "thread_id": handoff_id,
                "agent": "codex",
                "mode": "quick_query",
                "workspace_path": str(ws_b),
                "exit_code": 0,
                "auto_reply_on_exit": True,
                "reply_text": "当前构建版本为 v2.4.1",
            },
            spawn_ui=False,
        )
        assert fin_quick["reply_status"] == "auto_replied"

        assert _wait_until(
            lambda: len(sidecar_a.pending_collaboration_notifications()["items"]) == 1
        )
        reply_card = sidecar_a.pending_collaboration_notifications()["items"][0]

        # A clicks "续上原对话" -> resumes exact Codex session UUID with attribution prefix & NO --ephemeral!
        cont = sidecar_a.handle_collaboration_popup_action(
            {
                "action": "continue_reply",
                "event_key": reply_card["event_key"],
                "handoff_id": handoff_id,
                "reply_id": reply_card["notification"]["reply_id"],
                "agent": "codex",
                "workspace_path": str(ws_a),
            },
            dry_run=True,
        )
        assert cont["status"] == "ok", cont
        assert cont["resume_session_id"] == codex_sid
        assert cont["cli_argv_preview"][1] == "resume"
        assert codex_sid in cont["cli_argv_preview"]
        assert cont["history_persisted"] is True
        # Since A actively resumed, the pending hook injection was consumed (no duplicate later).
        assert sidecar_a.collaboration.store.peek_session_injections(session_id=codex_sid) == []

        # Also test interactive launch finish enqueues a preview card instead of sending blindly.
        fin_inter = sidecar_b.handle_collaboration_launch_finished(
            {
                "launch_id": "launch-i1",
                "handoff_id": handoff_id,
                "thread_id": handoff_id,
                "agent": "codex",
                "mode": "interactive",
                "workspace_path": str(ws_b),
                "exit_code": 0,
                "auto_reply_on_exit": True,
                "reply_text": "补充说明：依赖均已对齐。",
            },
            spawn_ui=False,
        )
        assert fin_inter["reply_status"] == "preview_enqueued"
        preview_cards = [
            item
            for item in sidecar_b.pending_collaboration_notifications()["items"]
            if item["notification"].get("event_type") == "reply_preview"
        ]
        assert len(preview_cards) == 1
    finally:
        if srv_a is not None:
            stop_server(srv_a)
        if srv_b is not None:
            stop_server(srv_b)
        stop_server(broker)


def test_notify_human_message_reading_card_quick_reply_and_optional_ai_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shared_context.contracts.work_intent import COLLABORATION_INBOUND_PREFIX
    from shared_context.plugin.desktop_notifier import _card_tag, _is_reading_card

    monkeypatch.setenv("SHARED_CONTEXT_MCP_SURFACE", "consumer")
    monkeypatch.setenv("SHARED_CONTEXT_DESKTOP_POPUP", "0")
    monkeypatch.setenv("SHARED_CONTEXT_COLLABORATION_POLL_SECONDS", "0")

    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(agent_launcher, "codex_executable", lambda _env=None: str(fake_codex))

    broker = start_broker(tmp_path / "team")
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    srv_a = srv_b = None
    try:
        home_a = tmp_path / "home-a"
        home_b = tmp_path / "home-b"
        srv_a, sidecar_a, _ = _start_live_sidecar(home_a, broker_url, user_id="gz10001", display_name="张三")
        srv_b, sidecar_b, _ = _start_live_sidecar(home_b, broker_url, user_id="gz10002", display_name="李四")
        ws_a = tmp_path / "ws-a"
        ws_b = tmp_path / "ws-b"
        ws_a.mkdir()
        ws_b.mkdir()
        sidecar_a.state.enable_workspace(ws_a, workspace_id="proj-notify")
        sidecar_b.state.enable_workspace(ws_b, workspace_id="proj-notify")
        sidecar_a.team.ensure_workspace_project(
            workspace_id="proj-notify", display_name="Proj Notify", aliases=[], repo_fingerprints=[]
        )

        # Record an active Antigravity session on A so we can verify human replies do NOT arm A's AI hook!
        conv_a = "antigravity-conv-notify-001"
        hook_adapter.dispatch_hook(
            agent_name="antigravity",
            native_hook_event="PreInvocation",
            native_payload={
                "invocationNum": 0,
                "conversationId": conv_a,
                "cwd": str(ws_a),
                "lastUserInput": "帮我把改完的结论发给李四看下",
            },
            workspace_path=str(ws_a),
            home=str(home_a),
        )

        long_conclusion = (
            "已完成本次发布包与中央服联调修复，结论整理如下：\n\n"
            "1. 修复了 Windows 长路径解压失败问题，改用短目录名暂存。\n"
            "2. 中央服在 member 模式下现在可直接沿用本机 Codex CLI。\n"
            "3. 已补充 186 条自动化用例并全部通过。\n\n"
            + ("补充详情段落：各模块边界校验、日志审计与重启热切换均已实测通过。\n" * 16)
        )
        assert len(long_conclusion) > 600

        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar_a)
        v2_server = mcp_server.build_mcp_server()
        sent = call_mcp_tool(
            "handoff_work_intent",
            {
                "action": "handoff",
                "workspace_path": str(ws_a),
                "intent_type": "general_intent",
                "collaboration_mode": "notify",
                "title": "发布与中央服改动结论同步",
                "message": long_conclusion,
                "confirmed_facts": ["自动化测试 186/186 通过", "真机 /doctor/llm 联调通过"],
                "recipients": ["李四"],
                "confirmed_by_user": True,
            },
            server=v2_server,
        )
        assert sent["status"] == "ok", sent
        handoff_id = sent["handoff_id"]

        # 1. B receives full multi-line reading card without 400-char truncation!
        assert _wait_until(
            lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 1
        )
        card_b = sidecar_b.pending_collaboration_notifications()["items"][0]
        notif_b = card_b["notification"]
        assert notif_b["collaboration_mode"] == "notify"
        assert _is_reading_card(notif_b) is True
        assert _card_tag(card_b)[0] == "消息"
        assert "\n" in notif_b["body_text"]
        assert len(notif_b["body_text"]) > 600
        assert "自动化测试 186/186 通过" in notif_b["body_text"]

        # 2. Clicking "复制" on a notify card copies clean human-readable text (NO AI instruction wrapper!).
        copied = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "copy",
                "event_key": card_b["event_key"],
                "handoff_id": handoff_id,
            },
            dry_run=True,
        )
        assert copied["status"] == "ok"
        assert copied["human_readable"] is True
        assert "发布与中央服改动结论同步" in copied["text"]
        assert "1. 修复了 Windows 长路径解压失败问题" in copied["text"]
        assert COLLABORATION_INBOUND_PREFIX not in copied["text"]

        # 3. B sends an inline human quick_reply (no remote_agent_interaction_enabled needed!).
        qr = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "quick_reply",
                "event_key": card_b["event_key"],
                "handoff_id": handoff_id,
                "text": "收到！我这边测了下也很顺畅，稍后合入主干。",
            },
            dry_run=True,
        )
        assert qr["status"] == "ok", qr
        assert sidecar_b.pending_collaboration_notifications()["items"] == []

        # 4. A receives B's reply as a large reading card and A's AI Hook is NOT auto-triggered!
        assert _wait_until(
            lambda: len(sidecar_a.pending_collaboration_notifications()["items"]) == 1
        )
        card_a = sidecar_a.pending_collaboration_notifications()["items"][0]
        notif_a = card_a["notification"]
        assert notif_a["event_type"] == "work_intent_reply"
        assert notif_a["execution_mode"] == "human_message"
        assert notif_a["handoff_title"] == "发布与中央服改动结论同步"
        assert _is_reading_card(notif_a) is True
        assert _card_tag(card_a)[0] == "回复"
        assert sidecar_a.collaboration.store.peek_session_injections(session_id=conv_a) == []
        # Verify Hook dispatch on A does NOT inject anything!
        hook_turn = hook_adapter.dispatch_hook(
            agent_name="antigravity",
            native_hook_event="PreInvocation",
            native_payload={
                "invocationNum": 0,
                "conversationId": conv_a,
                "cwd": str(ws_a),
                "lastUserInput": "继续看别的问题",
            },
            workspace_path=str(ws_a),
            home=str(home_a),
        )
        assert "injectSteps" not in hook_turn["host_output"]

        # 5. A can reply right back in the same thread -> B gets another human reading card (multi-turn chat!).
        qr_back = sidecar_a.handle_collaboration_popup_action(
            {
                "action": "quick_reply",
                "event_key": card_a["event_key"],
                "handoff_id": handoff_id,
                "text": "好嘞，合入后说一声就行。",
            },
            dry_run=True,
        )
        assert qr_back["status"] == "ok", qr_back
        assert _wait_until(
            lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 1
        )
        card_b2 = sidecar_b.pending_collaboration_notifications()["items"][0]
        assert _is_reading_card(card_b2["notification"]) is True
        assert "合入后说一声就行" in card_b2["notification"]["summary"]

        # 6. B clicks "知道了" (acknowledge) -> card dismissed cleanly.
        ack = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "acknowledge",
                "event_key": card_b2["event_key"],
                "event_type": "work_intent_reply",
                "handoff_id": handoff_id,
            },
            dry_run=True,
        )
        assert ack["status"] == "ok"
        assert sidecar_b.pending_collaboration_notifications()["items"] == []

        # 7. Optional "转给 AI" escalation on a notify card launches visible CLI with full audit prefix!
        esc = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "launch",
                "event_key": card_b["event_key"],
                "handoff_id": handoff_id,
                "agent": "codex",
                "mode": "interactive",
                "workspace_path": str(ws_b),
                "auto_reply": False,
            },
            dry_run=True,
        )
        assert esc["status"] == "ok", esc
        assert esc["history_persisted"] is True
        archived_prompt = Path(esc["prompt_archive_path"]).read_text(encoding="utf-8")
        assert archived_prompt.startswith(COLLABORATION_INBOUND_PREFIX)
        assert "发布与中央服改动结论同步" in archived_prompt
    finally:
        if srv_a is not None:
            stop_server(srv_a)
        if srv_b is not None:
            stop_server(srv_b)
        stop_server(broker)


def test_popup_dismiss_batch_copy_mcp_and_hook_prevent_resurfacing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_MCP_SURFACE", "consumer")
    monkeypatch.setenv("SHARED_CONTEXT_DESKTOP_POPUP", "0")
    monkeypatch.setenv("SHARED_CONTEXT_COLLABORATION_POLL_SECONDS", "0")

    broker = start_broker(tmp_path / "team")
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    srv_a = srv_b = None
    try:
        home_a = tmp_path / "home-a"
        home_b = tmp_path / "home-b"
        srv_a, sidecar_a, _ = _start_live_sidecar(home_a, broker_url, user_id="gz10001", display_name="张三")
        srv_b, sidecar_b, _ = _start_live_sidecar(home_b, broker_url, user_id="gz10002", display_name="李四")
        ws_a = tmp_path / "ws-a"
        ws_b = tmp_path / "ws-b"
        ws_a.mkdir()
        ws_b.mkdir()
        sidecar_a.state.enable_workspace(ws_a, workspace_id="proj-dismiss")
        sidecar_b.state.enable_workspace(ws_b, workspace_id="proj-dismiss")
        sidecar_a.team.ensure_workspace_project(
            workspace_id="proj-dismiss", display_name="Proj Dismiss", aliases=[], repo_fingerprints=[]
        )

        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar_a)
        v2_server = mcp_server.build_mcp_server()

        def _send(title: str, mode: str = "notify") -> str:
            res = call_mcp_tool(
                "handoff_work_intent",
                {
                    "action": "handoff",
                    "workspace_path": str(ws_a),
                    "intent_type": "general_intent",
                    "collaboration_mode": mode,
                    "title": title,
                    "message": f"内容：{title}",
                    "recipients": ["李四"],
                    "confirmed_by_user": True,
                },
                server=v2_server,
            )
            assert res["status"] == "ok", res
            return str(res["handoff_id"])

        # 1. Single dismiss closes card locally AND marks Broker recipient_status='acknowledged',
        #    so a later new notification does NOT resurrect the previously closed card.
        hid1 = _send("第一条通知")
        assert _wait_until(lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 1)
        card1 = sidecar_b.pending_collaboration_notifications()["items"][0]

        dismiss_res = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "dismiss",
                "event_key": card1["event_key"],
                "event_type": "work_intent_handoff",
                "handoff_id": hid1,
            },
            dry_run=True,
        )
        assert dismiss_res["status"] == "ok"
        assert dismiss_res["dismissed_count"] == 1
        assert sidecar_b.pending_collaboration_notifications()["items"] == []
        assert sidecar_b.read_work_intent(handoff_id=hid1)["recipient_status"] == "acknowledged"
        # Polling Broker again must NOT bring hid1 back.
        assert sidecar_b.poll_collaboration_notifications(spawn_ui=False)["new_notifications"] == 0
        assert sidecar_b.pending_collaboration_notifications()["items"] == []

        # 2. Send two more notifications: newest appears first (1/2), and batch dismiss clears both!
        hid2 = _send("第二条通知")
        assert _wait_until(lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 1)
        hid3 = _send("第三条通知")
        assert _wait_until(lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 2)
        pending_pair = sidecar_b.pending_collaboration_notifications()["items"]
        assert pending_pair[0]["notification"]["handoff_id"] == hid3
        assert pending_pair[1]["notification"]["handoff_id"] == hid2

        batch_dismiss = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "dismiss",
                "event_keys": [item["event_key"] for item in pending_pair],
            },
            dry_run=True,
        )
        assert batch_dismiss["status"] == "ok"
        assert batch_dismiss["dismissed_count"] == 2
        assert sidecar_b.pending_collaboration_notifications()["items"] == []
        assert sidecar_b.read_work_intent(handoff_id=hid2)["recipient_status"] == "acknowledged"
        assert sidecar_b.read_work_intent(handoff_id=hid3)["recipient_status"] == "acknowledged"

        # 3. Clicking "复制" marks notification handled so it never resurfaces later.
        hid4 = _send("第四条复制通知")
        assert _wait_until(lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 1)
        card4 = sidecar_b.pending_collaboration_notifications()["items"][0]
        copy_res = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "copy",
                "event_key": card4["event_key"],
                "handoff_id": hid4,
            },
            dry_run=True,
        )
        assert copy_res["status"] == "ok"
        assert sidecar_b.pending_collaboration_notifications()["items"] == []
        assert sidecar_b.read_work_intent(handoff_id=hid4)["recipient_status"] == "acknowledged"

        # 4. Handling via MCP update_status also clears local pending popup queue.
        hid5 = _send("第五条MCP处理通知", mode="handoff")
        assert _wait_until(lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 1)
        ack_mcp = sidecar_b.update_work_handoff_status(hid5, "acknowledged", note="已通过 MCP 接手")
        assert ack_mcp["status"] == "ok"
        assert sidecar_b.pending_collaboration_notifications()["items"] == []

        # 5. Claiming a hook injection on A automatically marks the matching reply card handled!
        conv_a = "antigravity-conv-dismiss-001"
        hook_adapter.dispatch_hook(
            agent_name="antigravity",
            native_hook_event="PreInvocation",
            native_payload={
                "invocationNum": 0,
                "conversationId": conv_a,
                "cwd": str(ws_a),
                "lastUserInput": "发一个协作并等回传",
            },
            workspace_path=str(ws_a),
            home=str(home_a),
        )
        hid6 = _send("第六条协作等回传", mode="collaborate")
        assert _wait_until(lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 1)
        rep = sidecar_b.reply_work_handoff(handoff_id=hid6, summary="已查完，一切正常")
        assert rep["status"] == "ok"
        # Replying on B also cleared hid6 from B's local pending queue!
        assert sidecar_b.pending_collaboration_notifications()["items"] == []
        # A receives reply card + armed hook injection.
        assert _wait_until(lambda: len(sidecar_a.pending_collaboration_notifications()["items"]) == 1)
        # When A's original conversation claims the hook injection, the reply card is auto-cleared!
        turn2 = hook_adapter.dispatch_hook(
            agent_name="antigravity",
            native_hook_event="PreInvocation",
            native_payload={
                "invocationNum": 0,
                "conversationId": conv_a,
                "cwd": str(ws_a),
                "lastUserInput": "继续",
            },
            workspace_path=str(ws_a),
            home=str(home_a),
        )
        assert len(turn2["host_output"].get("injectSteps", [])) == 1
        assert sidecar_a.pending_collaboration_notifications()["items"] == []
    finally:
        if srv_a is not None:
            stop_server(srv_a)
        if srv_b is not None:
            stop_server(srv_b)
        stop_server(broker)


def test_broadcast_and_list_recipients_respect_acl_exclusions_and_reply_scoping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_MCP_SURFACE", "consumer")
    monkeypatch.setenv("SHARED_CONTEXT_DESKTOP_POPUP", "0")
    monkeypatch.setenv("SHARED_CONTEXT_COLLABORATION_POLL_SECONDS", "0")

    broker = start_broker(tmp_path / "team")
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    srv_a = srv_b = srv_c = srv_other = None
    try:
        home_a = tmp_path / "home-a"
        home_b = tmp_path / "home-b"
        home_c = tmp_path / "home-c"
        home_other = tmp_path / "home-other"
        srv_a, sidecar_a, _ = _start_live_sidecar(
            home_a, broker_url, user_id="gz10001", display_name="张三", team_id="team-bc"
        )
        srv_b, sidecar_b, _ = _start_live_sidecar(
            home_b, broker_url, user_id="gz10002", display_name="李四", team_id="team-bc"
        )
        srv_c, sidecar_c, _ = _start_live_sidecar(
            home_c, broker_url, user_id="gz10003", display_name="王五", team_id="team-bc"
        )
        srv_other, sidecar_other, _ = _start_live_sidecar(
            home_other, broker_url, user_id="gz10009", display_name="外组同事", team_id="team-other"
        )

        # Register a stale user whose endpoint is later revoked -> must NOT receive broadcasts.
        home_revoked = tmp_path / "home-revoked"
        write_runtime_config(home_revoked, broker_url)
        sidecar_revoked = LocalSidecar(home_revoked)
        revoked_id = sidecar_revoked.state.register_identity(
            "gz10008", team_id="team-bc", display_name="已离职"
        )
        sidecar_revoked.refresh_identity_binding()
        assert sidecar_revoked._register_owner_endpoint(revoked_id)["status"] == "ok"
        from shared_context.central.broker import TeamBroker
        from shared_context.contracts.governance import EndpointCredentialRegistry

        tb = TeamBroker(tmp_path / "team")
        EndpointCredentialRegistry(tb.paths).revoke_endpoint(
            revoked_id.local_device_id, reason="stale_device"
        )
        tb.revoke_owner_endpoint(revoked_id.local_device_id)

        ws_a = tmp_path / "ws-a"
        ws_b = tmp_path / "ws-b"
        ws_c = tmp_path / "ws-c"
        for ws in (ws_a, ws_b, ws_c):
            ws.mkdir()
        sidecar_a.state.enable_workspace(ws_a, workspace_id="proj-bc")
        sidecar_b.state.enable_workspace(ws_b, workspace_id="proj-bc")
        sidecar_c.state.enable_workspace(ws_c, workspace_id="proj-bc")
        assert sidecar_a.team.ensure_workspace_project(
            workspace_id="proj-bc", display_name="Proj BC", aliases=[], repo_fingerprints=[]
        )["status"] == "ok"

        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar_a)
        v2_server = mcp_server.build_mcp_server()

        # 1. list_recipients returns all active authorized other members (B & C),
        #    excluding sender A, revoked user gz10008, and foreign-team user gz10009.
        listed = call_mcp_tool(
            "handoff_work_intent",
            {"action": "list_recipients", "workspace_path": str(ws_a)},
            server=v2_server,
        )
        assert listed["status"] == "ok", listed
        assert [m["user_id"] for m in listed["members"]] == ["gz10002", "gz10003"]
        assert {m["display_name"] for m in listed["members"]} == {"李四", "王五"}
        assert all(m["online"] is True for m in listed["members"])

        # 2. Preview without confirmed_by_user returns target_recipients without sending!
        preview = call_mcp_tool(
            "handoff_work_intent",
            {
                "action": "broadcast",
                "workspace_path": str(ws_a),
                "collaboration_mode": "notify",
                "title": "插件已发布，请拉取更新并重启",
                "message": "提交号 bf6742df7，包含弹窗关闭与群发更新。",
                "confirmed_by_user": False,
            },
            server=v2_server,
        )
        assert preview["status"] == "confirmation_required", preview
        assert preview["broadcast"] is True
        assert preview["recipient_count"] == 2
        assert [m["user_id"] for m in preview["target_recipients"]] == ["gz10002", "gz10003"]
        assert sidecar_b.list_work_intents(direction="incoming")["items"] == []
        assert sidecar_c.list_work_intents(direction="incoming")["items"] == []

        # 3. One-call action='broadcast' with confirmed_by_user=True delivers to BOTH B & C!
        sent = call_mcp_tool(
            "handoff_work_intent",
            {
                "action": "broadcast",
                "workspace_path": str(ws_a),
                "collaboration_mode": "notify",
                "title": "插件已发布，请拉取更新并重启",
                "message": "提交号 bf6742df7，包含弹窗关闭与群发更新。",
                "confirmed_by_user": True,
            },
            server=v2_server,
        )
        assert sent["status"] == "ok", sent
        assert sent["broadcast"] is True
        assert sent["recipient_count"] == 2
        assert [r["user_id"] for r in sent["recipients"]] == ["gz10002", "gz10003"]
        hid_all = sent["handoff_id"]

        assert _wait_until(lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 1)
        assert _wait_until(lambda: len(sidecar_c.pending_collaboration_notifications()["items"]) == 1)
        assert sidecar_a.pending_collaboration_notifications()["items"] == []
        assert sidecar_other.pending_collaboration_notifications()["items"] == []

        # 4. Recipient B replies -> sender A gets notified, other recipient C is NOT spammed!
        card_b = sidecar_b.pending_collaboration_notifications()["items"][0]
        reply_b = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "quick_reply",
                "event_key": card_b["event_key"],
                "handoff_id": hid_all,
                "text": "李四已更新并重启成功",
            },
            dry_run=True,
        )
        assert reply_b["status"] == "ok", reply_b
        assert _wait_until(lambda: len(sidecar_a.pending_collaboration_notifications()["items"]) == 1)
        # Clear C's original card, then poll replies -> C should NOT receive B's reply popup!
        card_c = sidecar_c.pending_collaboration_notifications()["items"][0]
        sidecar_c.handle_collaboration_popup_action(
            {"action": "acknowledge", "event_key": card_c["event_key"], "handoff_id": hid_all},
            dry_run=True,
        )
        assert sidecar_c.poll_collaboration_notifications(spawn_ui=False)["new_notifications"] == 0
        assert sidecar_c.pending_collaboration_notifications()["items"] == []

        # 5. recipients=['all'] alias + exclude_recipients=['王五'] -> only B gets it!
        sent_excl = call_mcp_tool(
            "handoff_work_intent",
            {
                "action": "handoff",
                "workspace_path": str(ws_a),
                "collaboration_mode": "notify",
                "title": "仅通知除王五外的成员",
                "message": "王五已经单独同步过了。",
                "recipients": ["all"],
                "exclude_recipients": ["王五"],
                "confirmed_by_user": True,
            },
            server=v2_server,
        )
        assert sent_excl["status"] == "ok", sent_excl
        assert sent_excl["broadcast"] is True
        assert [r["user_id"] for r in sent_excl["recipients"]] == ["gz10002"]
        assert _wait_until(lambda: len(sidecar_b.pending_collaboration_notifications()["items"]) == 1)
        assert sidecar_c.poll_collaboration_notifications(spawn_ui=False)["new_notifications"] == 0
        assert sidecar_c.pending_collaboration_notifications()["items"] == []

        # 6. Restricted project ACL strictly limits list_recipients & broadcast!
        sender_id = sidecar_a.state.require_identity()
        acl_res = sidecar_a.team.set_project_access(
            "proj-bc",
            access_mode="restricted",
            allowed_user_ids=["gz10001", "gz10002"],
            actor=sender_id,
        )
        assert acl_res["status"] == "ok", acl_res
        listed_restricted = call_mcp_tool(
            "handoff_work_intent",
            {"action": "list_recipients", "workspace_path": str(ws_a)},
            server=v2_server,
        )
        assert listed_restricted["status"] == "ok"
        assert [m["user_id"] for m in listed_restricted["members"]] == ["gz10002"]

        # Excluding the only remaining member returns clean no_eligible_recipients!
        empty_bc = call_mcp_tool(
            "handoff_work_intent",
            {
                "action": "broadcast",
                "workspace_path": str(ws_a),
                "collaboration_mode": "notify",
                "title": "无人可发",
                "message": "测试空收件人",
                "exclude_recipients": ["gz10002"],
                "confirmed_by_user": True,
            },
            server=v2_server,
        )
        assert empty_bc["status"] == "no_eligible_recipients", empty_bc
    finally:
        for srv in (srv_a, srv_b, srv_c, srv_other):
            if srv is not None:
                stop_server(srv)
        stop_server(broker)
