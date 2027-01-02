from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from helpers import make_project, start_broker, stop_server, write_runtime_config
from shared_context.plugin.agent_sessions import (
    extract_session_context_excerpt,
    list_recent_agent_sessions,
)
from shared_context.plugin.desktop_api import DesktopControlApi
from shared_context.plugin.sidecar import LocalSidecar


def _write_fake_codex_session(
    codex_home: Path,
    *,
    session_id: str,
    cwd: Path,
    thread_name: str,
    user_text: str,
    assistant_text: str,
) -> Path:
    sessions_dir = codex_home / "sessions" / "2027" / "01" / "02"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    rollout = sessions_dir / f"rollout-2027-01-02T11-10-00-{session_id}.jsonl"
    events = [
        {"type": "session_meta", "payload": {"id": session_id, "cwd": str(cwd)}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": user_text}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": assistant_text}},
    ]
    rollout.write_text(
        "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events) + "\n",
        encoding="utf-8",
    )
    index_path = codex_home / "session_index.jsonl"
    with index_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "id": session_id,
                    "thread_name": thread_name,
                    "updated_at": "2027-01-02T03:15:00Z",
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    return rollout


def _write_fake_antigravity_session(
    ag_root: Path,
    *,
    session_id: str,
    ws_path: Path,
    user_text: str,
    assistant_text: str,
) -> Path:
    logs_dir = ag_root / "brain" / session_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    tpath = logs_dir / "transcript.jsonl"
    events = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": f"<USER_REQUEST>\n{user_text}\n</USER_REQUEST>\nWorkspace: {ws_path}",
            "created_at": "2027-01-02T03:10:00Z",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "content": assistant_text,
            "created_at": "2027-01-02T03:11:00Z",
        },
    ]
    tpath.write_text(
        "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events) + "\n",
        encoding="utf-8",
    )
    return tpath


def test_agent_sessions_lists_and_extracts_codex_claude_codemaker_antigravity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_lua = tmp_path / "qz_luaworkspace"
    ws_unity = tmp_path / "qz_unity_chengxu"
    ws_lua.mkdir()
    ws_unity.mkdir()

    codex_home = tmp_path / "codex_home"
    codex_sid = "01a2d465-c959-7cf1-bec0-d85628f2d0d3"
    _write_fake_codex_session(
        codex_home,
        session_id=codex_sid,
        cwd=ws_lua,
        thread_name="地下停车场特殊房底座联调",
        user_text="帮我排查地下停车场站灯模式怪物波次不刷新的原因",
        assistant_text="已定位到 SpawnMonsterWaves 缺少房间初始化触发，已修复并验证。",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    claude_root = tmp_path / "claude_projects"
    claude_dir = claude_root / "ws-unity"
    claude_dir.mkdir(parents=True)
    claude_sid = "claude-sess-1234"
    (claude_dir / f"{claude_sid}.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": claude_sid,
                "cwd": str(ws_unity),
                "message": {"content": "重构 Unity 客户端材质合批逻辑"},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SHARED_CONTEXT_CLAUDE_PROJECTS_ROOT", str(claude_root))

    cm_root = tmp_path / "codemaker_home"
    cm_cache = cm_root / "agent-client" / "data" / "cache"
    cm_cache.mkdir(parents=True)
    (cm_cache / "session_map.json").write_text(
        json.dumps(
            {
                "chat_cm_001": {
                    "session_id": "chat_cm_001",
                    "agent_impl": "CODEMAKER",
                    "title": "导表工具重构",
                    "workdir": str(ws_lua),
                    "updated_at": "2027-01-02T03:12:00Z",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SHARED_CONTEXT_CODEMAKER_ROOT", str(cm_root))

    ag_root = tmp_path / "antigravity_home"
    ag_sid = "5c35e662-3c93-422a-843c-6290ef32750b"
    _write_fake_antigravity_session(
        ag_root,
        session_id=ag_sid,
        ws_path=ws_unity,
        user_text="排查材质球 Shader 变体丢失问题",
        assistant_text="已确认 ShaderVariantCollection 漏收录关键字，需重新烘焙。",
    )
    monkeypatch.setenv("SHARED_CONTEXT_ANTIGRAVITY_DATA_ROOT", str(ag_root))

    ws_list = [
        {"workspace_id": "qz_luaworkspace", "display_name": "qz_luaworkspace", "root_path": str(ws_lua)},
        {"workspace_id": "qz_unity_chengxu", "display_name": "qz_unity_chengxu", "root_path": str(ws_unity)},
    ]

    codex_items = list_recent_agent_sessions("codex", workspaces=ws_list)
    assert len(codex_items) == 1
    assert codex_items[0]["session_id"] == codex_sid
    assert codex_items[0]["title"] == "地下停车场特殊房底座联调"
    assert codex_items[0]["workspace_id"] == "qz_luaworkspace"
    assert codex_items[0]["supports_native_resume"] is True

    claude_items = list_recent_agent_sessions("claude-code", workspaces=ws_list)
    assert len(claude_items) == 1
    assert claude_items[0]["session_id"] == claude_sid
    assert claude_items[0]["workspace_id"] == "qz_unity_chengxu"

    cm_items = list_recent_agent_sessions("codemaker", workspaces=ws_list)
    assert len(cm_items) == 1
    assert cm_items[0]["session_id"] == "chat_cm_001"
    assert cm_items[0]["workspace_id"] == "qz_luaworkspace"

    ag_items = list_recent_agent_sessions("antigravity", workspaces=ws_list)
    assert len(ag_items) == 1
    assert ag_items[0]["session_id"] == ag_sid
    assert ag_items[0]["workspace_id"] == "qz_unity_chengxu"
    assert ag_items[0]["supports_native_resume"] is False

    # Excerpt extraction works for both Codex and Antigravity
    ex_codex = extract_session_context_excerpt("codex", codex_sid, workspaces=ws_list)
    assert ex_codex["found"] is True
    assert "SpawnMonsterWaves" in ex_codex["excerpt"]

    ex_ag = extract_session_context_excerpt("antigravity", ag_sid, workspaces=ws_list)
    assert ex_ag["found"] is True
    assert "ShaderVariantCollection" in ex_ag["excerpt"]


def test_quick_launch_v2_options_scenarios_workspace_and_session_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    team_home = tmp_path / "team-broker"
    server = start_broker(team_home, token="ql-secret")
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        ws_lua = make_project(tmp_path, "qz_luaworkspace")
        ws_unity = make_project(tmp_path, "qz_unity_chengxu")

        alice_home = tmp_path / "home_alice"
        bob_home = tmp_path / "home_bob"
        write_runtime_config(alice_home, base_url, "ql-secret")
        write_runtime_config(bob_home, base_url, "ql-secret")

        alice = LocalSidecar(alice_home, team_home)
        assert alice.setup_identity("gz0001", display_name="张永安", job_title="客户端主程", team_id="team-1")["status"] in {"ready", "ok"}
        alice.refresh_identity_binding()
        assert alice._register_owner_endpoint(alice.state.require_identity())["status"] == "ok"
        alice.state.enable_workspace(ws_lua, workspace_id="qz_luaworkspace", display_name="qz_luaworkspace")
        alice.state.enable_workspace(ws_unity, workspace_id="qz_unity_chengxu", display_name="qz_unity_chengxu")

        bob = LocalSidecar(bob_home, team_home)
        assert bob.setup_identity("gz0003", display_name="叶长辉", job_title="Unity程序", team_id="team-1")["status"] in {"ready", "ok"}
        bob.refresh_identity_binding()
        assert bob._register_owner_endpoint(bob.state.require_identity())["status"] == "ok"
        bob.state.enable_workspace(ws_unity, workspace_id="qz_unity_chengxu", display_name="qz_unity_chengxu")

        assert alice.team.ensure_workspace_project(
            workspace_id="qz_luaworkspace",
            display_name="qz_luaworkspace",
            aliases=[],
            repo_fingerprints=["repo_lua"],
        )["status"] == "ok"
        assert bob.team.ensure_workspace_project(
            workspace_id="qz_unity_chengxu",
            display_name="qz_unity_chengxu",
            aliases=[],
            repo_fingerprints=["repo_unity"],
        )["status"] == "ok"

        codex_home = tmp_path / "codex_home"
        codex_sid = "01a2d465-c959-7cf1-bec0-d85628f2d0d3"
        _write_fake_codex_session(
            codex_home,
            session_id=codex_sid,
            cwd=ws_unity,
            thread_name="客户端合批优化排查",
            user_text="排查 Unity 角色材质合批打断问题",
            assistant_text="已改用 MaterialPropertyBlock 修复合批。",
        )
        monkeypatch.setenv("CODEX_HOME", str(codex_home))

        api = DesktopControlApi(alice)
        opts = api.handle_get("/desktop/quick-launch/options?agent=codex&project=qz_luaworkspace")
        assert opts["status"] == "ok"
        ws_ids = {w["workspace_id"] for w in opts["workspaces"]}
        assert {"qz_luaworkspace", "qz_unity_chengxu"} <= ws_ids
        assert any(w["workspace_id"] == "qz_luaworkspace" and w["is_active_project"] for w in opts["workspaces"])
        members_by_id = {m["user_id"]: m for m in opts["members"]}
        assert "gz0003" in members_by_id
        assert members_by_id["gz0003"]["display_name"] == "叶长辉"
        assert any(s["session_id"] == codex_sid and s["workspace_id"] == "qz_unity_chengxu" for s in opts["sessions"])

        # 1. Native Codex session resume infers session's workspace (ws_unity) even when workspace_path omitted
        launched: dict[str, Any] = {}

        def fake_launch(self, **kwargs: Any) -> dict[str, Any]:
            launched.update(kwargs)
            return {
                "status": "ok",
                "agent": kwargs["agent"],
                "workspace_path": str(kwargs["workspace_path"]),
                "resume_session_id": kwargs.get("resume_session_id", ""),
            }

        monkeypatch.setattr("shared_context.plugin.desktop_api.VisibleAgentLauncher.launch", fake_launch)

        res_submit = api.quick_launch(
            {
                "scenario": "submit_review",
                "agent": "codex",
                "project_id": "qz_luaworkspace",
                "target_id": "gz0003",
                "target_name": "叶长辉",
                "topic": "材质合批改造已完成自测",
                "session_id": codex_sid,
                "session_agent": "codex",
                "dry_run": True,
            }
        )
        assert res_submit["status"] == "ok"
        assert res_submit["resumed_session_id"] == codex_sid
        assert res_submit["session_context_attached"] is False
        assert Path(launched["workspace_path"]).resolve() == ws_unity.resolve()
        assert launched["resume_session_id"] == codex_sid
        assert "叶长辉（gz0003）" in res_submit["prompt_text"]
        assert "提审" in res_submit["prompt_text"]

        # 2. Clipboard mode with selected Codex session injects bounded session excerpt into prompt
        res_clip = api.quick_launch(
            {
                "scenario": "handoff",
                "agent": "clipboard",
                "workspace_path": str(ws_unity),
                "target_id": "gz0003",
                "target_name": "叶长辉",
                "session_id": codex_sid,
                "session_agent": "codex",
                "dry_run": True,
            }
        )
        assert res_clip["status"] == "clipboard_copied"
        assert res_clip["session_context_attached"] is True
        assert "MaterialPropertyBlock" in res_clip["prompt_text"]
        assert "【目标工作区：qz_unity_chengxu】" in res_clip["prompt_text"]

        # 3. Bug / Optimize / Feature delegation prompt
        res_bug = api.quick_launch(
            {
                "scenario": "delegate_task",
                "task_kind": "bug",
                "agent": "clipboard",
                "workspace_path": str(ws_lua),
                "target_id": "gz0003",
                "target_name": "叶长辉",
                "topic": "怪物波次偶发不刷新",
                "dry_run": True,
            }
        )
        assert "Bug 修复" in res_bug["prompt_text"]
        assert "怪物波次偶发不刷新" in res_bug["prompt_text"]
        assert "叶长辉（gz0003）" in res_bug["prompt_text"]

        # 4. Workflow with user vs without user (AI decides automatically)
        res_wf_auto = api.quick_launch(
            {
                "scenario": "workflow",
                "agent": "clipboard",
                "workspace_path": str(ws_lua),
                "topic": "新增技能导表",
                "dry_run": True,
            }
        )
        assert "自主判断" in res_wf_auto["prompt_text"]

        res_wf_user = api.quick_launch(
            {
                "scenario": "workflow",
                "agent": "clipboard",
                "workspace_path": str(ws_lua),
                "target_id": "gz0003",
                "target_name": "叶长辉",
                "topic": "新增技能导表",
                "dry_run": True,
            }
        )
        assert "优先检索同事 叶长辉（gz0003）" in res_wf_user["prompt_text"]
    finally:
        stop_server(server)


def test_inbound_collaboration_cli_prompt_includes_handoff_replies(
    tmp_path: Path,
) -> None:
    """Follow-up replies added to a handoff must be included when launching recipient CLI."""
    from shared_context.contracts.work_intent import build_inbound_collaboration_prompt

    prompt = build_inbound_collaboration_prompt(
        handoff_id="work-handoff_3b0ad9cc08b7e1e92bd6",
        sender_user_id="gz0004",
        sender_display_name="伊意",
        recipient_user_id="gz0001",
        workspace_label=r"F:\project\qz_luaworkspace",
        intent={
            "title": "请审核 Entity1057 双人拍照座椅（6 个文件）",
            "goal": "帮忙审核这 6 个待提交文件",
            "next_action": "请回复审核结论",
            "confirmed_facts": [{"text": "节点 5、6、9、10 通过左右区域判断"}],
        },
        replies=[
            {
                "author_user_id": "gz0004",
                "author_display_name": "伊意",
                "created_at": "2027-01-02T11:13:20+08:00",
                "summary": "补充本窗口需求沿革、测试范围和提交边界，供评审时参考。",
                "details": "最初是两个坐点间距过大、朝向偏到侧面。现已调整落点，两席间距 1.24 米。",
            }
        ],
    )
    assert "协作补充与回传记录（共 1 条" in prompt
    assert "伊意 (gz0004)" in prompt
    assert "补充本窗口需求沿革、测试范围和提交边界" in prompt
    assert "两席间距 1.24 米" in prompt

    # Verify CollaborationRuntime._build_handoff_prompt_and_media forwards detail['replies']
    home = tmp_path / "home"
    team = tmp_path / "team"
    sc = LocalSidecar(home, team)
    rt = sc.collaboration
    fake_detail = {
        "status": "ok",
        "handoff_id": "work-handoff_3b0ad9cc08b7e1e92bd6",
        "thread_id": "work-handoff_3b0ad9cc08b7e1e92bd6",
        "sender_user_id": "gz0004",
        "sender_display_name": "伊意",
        "collaboration_mode": "handoff",
        "intent": {
            "title": "请审核 Entity1057",
            "goal": "帮忙审核这 6 个文件",
        },
        "replies": [
            {
                "author_user_id": "gz0004",
                "author_display_name": "伊意",
                "created_at": "2027-01-02T11:13:20+08:00",
                "summary": "补充提交边界",
                "details": "附件范围为三个仓库的 6 个运行及编辑文件。",
            }
        ],
    }
    sc.read_work_intent = lambda **_kw: fake_detail  # type: ignore[method-assign]
    built_prompt, _detail, _imgs, _dirs = rt._build_handoff_prompt_and_media(
        handoff_id="work-handoff_3b0ad9cc08b7e1e92bd6",
        workspace_label=r"F:\project\qz_luaworkspace",
        expect_reply=False,
        fallback_notif={},
        download_images=False,
    )
    assert "补充提交边界" in built_prompt
    assert "附件范围为三个仓库的 6 个运行及编辑文件" in built_prompt

