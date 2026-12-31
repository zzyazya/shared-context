from __future__ import annotations

import http.client
import json
from pathlib import Path
import subprocess
import threading
import time
from typing import Any
from urllib.parse import quote
import zipfile

from helpers import write_runtime_config
from shared_context.central.http_server import make_broker_server
from shared_context.contracts.config import DEFAULT_CONFIG
from shared_context.contracts.http_client import get_json, post_json
from shared_context.contracts.paths import ContextPaths
from shared_context.plugin.desktop_projections import parse_excel_diff_markdown
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.sidecar import LocalSidecar


def _write_minimal_xlsx(path: Path, rows: list[list[str]]) -> None:
    def _col(idx: int) -> str:
        return chr(ord("A") + idx)

    row_xml: list[str] = []
    for r_i, row in enumerate(rows, start=1):
        cells = []
        for c_i, val in enumerate(row):
            ref = f"{_col(c_i)}{r_i}"
            escaped = (
                str(val)
                .replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escaped}</t></is></c>')
        row_xml.append(f'<row r="{r_i}">{"".join(cells)}</row>')
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(row_xml)}</sheetData>'
        "</worksheet>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Skills" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)


def _start_server_thread(server: Any) -> threading.Thread:
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return t


def test_parse_excel_diff_markdown_structured() -> None:
    md = """# Excel Diff: Config/Skills.xlsx

## Sheet `Skills` (+1 / ~1 / -1，按首列主键对齐)
- 表头变更：新增列: Cooldown
- `[+ID=103 行4]` ID=`103` | Name=`Fireball` | Cooldown=`5`
- `[~ID=101 行2]` Cooldown: `3` → `4.5` | Name: `Slash` → `HeavySlash`
- `[-ID=102 原行3]` ID=`102` | Name=`OldSkill`
"""
    sheets = parse_excel_diff_markdown(md)
    assert len(sheets) == 1
    sheet = sheets[0]
    assert sheet["name"] == "Skills"
    assert "+1 / ~1 / -1" in sheet["summary"]
    assert sheet["notes"] == ["表头变更：新增列: Cooldown"]
    assert len(sheet["rows"]) == 3
    assert sheet["rows"][0]["kind"] == "added"
    assert sheet["rows"][1]["kind"] == "modified"
    assert sheet["rows"][1]["cells"][0] == {"column": "Cooldown", "old_value": "3", "new_value": "4.5"}
    assert sheet["rows"][2]["kind"] == "deleted"
    assert sheet["rows"][2]["cells"][1] == {"column": "Name", "old_value": "OldSkill", "new_value": ""}


def test_desktop_api_local_onboarding_agents_policies_llm_and_host_isolation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    agent_home = tmp_path / "agent-home"
    agent_home.mkdir()
    mcp_home = tmp_path / "mcp-home"
    mcp_home.mkdir()
    monkeypatch.setenv("SHARED_CONTEXT_AGENT_HOME", str(agent_home))
    monkeypatch.setenv("QZ_MCP_HOME", str(mcp_home))

    sidecar_home = tmp_path / "sidecar-home"
    team_home = tmp_path / "team-home"
    token = "desktop-test-token-123"
    server = make_sidecar_server("127.0.0.1", 0, home=sidecar_home, team_home=team_home, token=token)
    port = server.server_port
    base = f"http://127.0.0.1:{port}"
    _start_server_thread(server)
    try:
        # 1. Bootstrap before onboarding: no identity, not broker host
        boot = get_json(f"{base}/desktop/bootstrap", token=token)
        assert boot["status"] == "ok"
        assert boot["identity"]["exists"] is False
        assert boot["is_broker_host"] is False
        assert boot["broker_host"]["is_host"] is False

        # Host action must be forbidden when broker-host.json does not exist
        host_denied = post_json(f"{base}/desktop/host/action", {"action": "status"}, token=token)
        assert host_denied["status"] == "forbidden"

        # 2. Zero-password onboarding + install Codex & CodeMaker
        ws_dir = tmp_path / "game-proj"
        ws_dir.mkdir()
        onboard = post_json(
            f"{base}/desktop/onboarding",
            {
                "user_id": "gz1001",
                "display_name": "测试同学",
                "job_title": "客户端程序",
                "agents": ["codex", "codemaker"],
                "workspace_path": str(ws_dir),
            },
            token=token,
        )
        assert onboard["status"] == "ok"
        assert onboard["bootstrap"]["identity"]["exists"] is True
        assert onboard["bootstrap"]["identity"]["user_id"] == "gz1001"
        assert onboard["bootstrap"]["identity"]["display_name"] == "测试同学"

        agents = {a["id"]: a for a in onboard["bootstrap"]["agents"]}
        assert agents["codex"]["mcp_installed"] is True
        assert agents["codex"]["hooks_installed"] is True
        assert agents["codemaker"]["mcp_installed"] is True
        assert agents["codemaker"]["hooks_installed"] is True

        # Uninstall codemaker via /desktop/agents
        uninstalled = post_json(
            f"{base}/desktop/agents",
            {"target": "codemaker", "action": "uninstall"},
            token=token,
        )
        assert uninstalled["status"] == "ok"
        agents_after = {a["id"]: a for a in uninstalled["agents"]}
        assert agents_after["codemaker"]["mcp_installed"] is False
        assert agents_after["codemaker"]["hooks_installed"] is False

        # 3. Policies update (including full_access & remote_agent_interaction_enabled)
        pol = post_json(
            f"{base}/desktop/policies",
            {
                "remote_agent_interaction_enabled": True,
                "collaboration_cli_permission_mode": "default",
            },
            token=token,
        )
        assert pol["status"] == "ok"
        assert pol["policies"]["remote_agent_interaction_enabled"] is True
        assert pol["policies"]["collaboration_cli_permission_mode"] == "default"

        # 4. LLM settings save & redact API key
        llm_saved = post_json(
            f"{base}/desktop/llm-settings",
            {
                "action": "set",
                "settings": {
                    "api_protocol": "chat_completions",
                    "endpoint": "https://api.example.com/v1",
                    "model": "gpt-4.1-mini",
                    "api_key": "sk-secret-do-not-expose",
                },
            },
            token=token,
        )
        assert llm_saved["status"] == "ok"
        assert llm_saved["api_key_present"] is True
        assert "sk-secret-do-not-expose" not in json.dumps(llm_saved)

        llm_shown = get_json(f"{base}/desktop/llm-settings", token=token)
        assert llm_shown["settings"]["api_key_present"] is True
        assert "sk-secret-do-not-expose" not in json.dumps(llm_shown)

        # 5. Workspace disable & cleanup preview
        ws_list = get_json(f"{base}/desktop/workspaces", token=token)
        assert any(w["enabled"] for w in ws_list["workspaces"])
        ws_id = ws_list["workspaces"][0]["workspace_id"]
        disabled = post_json(
            f"{base}/desktop/workspaces",
            {"action": "disable", "workspace_id": ws_id},
            token=token,
        )
        assert disabled["status"] == "ok"
        assert disabled["workspace"]["enabled"] is False

        plan = post_json(f"{base}/desktop/cleanup", {"action": "preview"}, token=token)
        assert plan["status"] == "ok"
        assert plan["plan_digest"]
    finally:
        server.shutdown()
        server.server_close()


def test_desktop_api_team_bundle_preview_cli_launch_and_sse(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("QZ_MCP_HOME", str(tmp_path / "mcp-home"))
    monkeypatch.setenv("SHARED_CONTEXT_AGENT_HOME", str(tmp_path / "agent-home"))

    broker_team = tmp_path / "bt"
    broker_token = "broker-token-desktop-test"
    broker_server = make_broker_server("127.0.0.1", 0, team_home=broker_team, token=broker_token)
    broker_port = broker_server.server_port
    broker_url = f"http://127.0.0.1:{broker_port}"
    _start_server_thread(broker_server)

    # Set up Alice (sender) & Bob (recipient running Desktop Workbench)
    alice_home = tmp_path / "alice-home"
    bob_home = tmp_path / "bob-home"

    ws_alice = tmp_path / "ws-alice"
    _init_git_repo(ws_alice)
    (ws_alice / "Combat.lua").write_text("local cd = 3\nreturn cd\n", encoding="utf-8")
    _write_minimal_xlsx(ws_alice / "Skills.xlsx", [["ID", "Name", "CD"], ["101", "Slash", "3"]])
    subprocess.run(["git", "add", "."], cwd=ws_alice, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=ws_alice, check=True, capture_output=True)

    # Alice modifies Lua + Excel
    (ws_alice / "Combat.lua").write_text("local cd = 5\nreturn cd\n", encoding="utf-8")
    _write_minimal_xlsx(ws_alice / "Skills.xlsx", [["ID", "Name", "CD"], ["101", "Slash", "5"], ["102", "Dash", "2"]])

    ws_bob = tmp_path / "ws-bob"
    ws_bob.mkdir()

    alice_server = make_sidecar_server(
        "127.0.0.1", 0, home=alice_home, team_home=tmp_path / "alice-team", token="alice-own-tok"
    )
    _start_server_thread(alice_server)
    write_runtime_config(
        alice_home,
        broker_url,
        broker_token=broker_token,
        owner_url=f"http://127.0.0.1:{alice_server.server_port}",
        owner_token="alice-own-tok",
    )

    alice = LocalSidecar(alice_home, tmp_path / "alice-team")
    alice.state.register_identity("gz2001", team_id="default-team", display_name="策划甲", job_title="策划")
    alice.refresh_identity_binding()
    reg_a = alice._register_owner_endpoint(alice.state.require_identity())
    assert reg_a["status"] == "ok", reg_a
    alice.setup_identity("gz2001", display_name="策划甲", job_title="策划")
    alice.state.enable_workspace(ws_alice, workspace_id="game_proj")
    ens_a = alice.team.ensure_workspace_project(
        workspace_id="game_proj", display_name="游戏主程", aliases=[], repo_fingerprints=[]
    )
    assert ens_a["status"] == "ok", ens_a

    write_runtime_config(
        bob_home,
        broker_url,
        broker_token=broker_token,
        owner_url="",
        owner_token="bob-own-tok",
    )
    bob_server = make_sidecar_server(
        "127.0.0.1", 0, home=bob_home, team_home=tmp_path / "bob-team", token="bob-own-tok"
    )
    bob_port = bob_server.server_port
    bob_base = f"http://127.0.0.1:{bob_port}"
    _start_server_thread(bob_server)
    write_runtime_config(
        bob_home,
        broker_url,
        broker_token=broker_token,
        owner_url=bob_base,
        owner_token="bob-own-tok",
    )

    try:
        # Bob onboards through Desktop API (zero password!)
        ob = post_json(
            f"{bob_base}/desktop/onboarding",
            {"user_id": "gz2002", "display_name": "程序乙", "job_title": "程序"},
            token="bob-own-tok",
        )
        assert ob["status"] == "ok"
        en = post_json(
            f"{bob_base}/desktop/workspaces",
            {"action": "enable", "workspace_path": str(ws_bob), "display_name": "游戏主程"},
            token="bob-own-tok",
        )
        assert en["status"] in {"ready", "ok", "partial"}
        # Share the same workspace_id on Alice's project by adding Bob as member
        bob_ws_id = en["workspace"]["workspace_id"]
        # Also enable a workspace matching Alice's workspace_id so inbox maps cleanly
        ws_bob_game = tmp_path / "game_proj"
        ws_bob_game.mkdir()
        en2 = post_json(
            f"{bob_base}/desktop/workspaces",
            {"action": "enable", "workspace_path": str(ws_bob_game), "display_name": "游戏主程"},
            token="bob-own-tok",
        )
        assert en2["workspace"]["workspace_id"] == "game_proj"

        # Enable remote CLI permission for Bob via Desktop API
        post_json(
            f"{bob_base}/desktop/policies",
            {"remote_agent_interaction_enabled": True, "collaboration_cli_permission_mode": "full_access"},
            token="bob-own-tok",
        )

        # Subscribe to SSE /desktop/events in background thread
        sse_events: list[str] = []
        sse_connected = threading.Event()
        sse_stop = threading.Event()

        def _read_sse() -> None:
            conn = http.client.HTTPConnection("127.0.0.1", bob_port, timeout=5)
            try:
                conn.request("GET", "/desktop/events", headers={"Authorization": "Bearer bob-own-tok"})
                resp = conn.getresponse()
                assert resp.status == 200
                while not sse_stop.is_set():
                    line = resp.fp.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", errors="replace").strip()
                    if text:
                        sse_events.append(text)
                        if text == "event: connected":
                            sse_connected.set()
                        if text == "event: notification":
                            break
            finally:
                conn.close()

        sse_thread = threading.Thread(target=_read_sse, daemon=True)
        sse_thread.start()
        assert sse_connected.wait(timeout=3.0)

        # Alice creates & hands off local changes (Lua patch + Excel diff) to Bob
        draft = alice.create_work_intent(
            command_id="cmd-draft-1",
            workspace_path=str(ws_alice),
            intent={
                "intent_type": "general_intent",
                "collaboration_mode": "handoff",
                "title": "技能 CD 调整请审核",
                "problem": "旧 CD 过短",
                "goal": "调整 Slash CD 到 5 并新增 Dash",
                "next_action": "审核 Lua 和 Excel 改动",
            },
            include_local_changes="auto",
        )
        assert draft["status"] == "ok", draft
        handoff = alice.handoff_work_intent(
            command_id="cmd-handoff-1",
            intent_id=draft["intent_id"],
            recipients=[{"kind": "user", "ref": "gz2002"}],
            expected_revision=int(draft["revision"]),
            confirmed_by_user=True,
        )
        assert handoff["status"] == "ok", handoff
        handoff_id = handoff["handoff_id"]

        # Trigger notification on Bob's sidecar -> verify SSE receives it and Tkinter popup is NOT spawned
        notif_res = post_json(
            f"{bob_base}/owner/notify",
            {
                "notification": {
                    "event_type": "work_intent_handoff",
                    "handoff_id": handoff_id,
                    "workspace_id": "game_proj",
                    "sender_user_id": "gz2001",
                    "title": "技能 CD 调整请审核",
                    "goal": "调整 Slash CD 到 5",
                }
            },
            token="bob-own-tok",
        )
        assert notif_res["status"] == "ok"
        assert notif_res["popup_spawned"] is False

        sse_thread.join(timeout=3.0)
        sse_stop.set()
        assert "event: notification" in sse_events

        # Bob lists projects, workspace, inbox, handoff detail, and bundle preview!
        projs = get_json(f"{bob_base}/desktop/team/projects", token="bob-own-tok")
        assert projs["status"] == "ok"
        assert len(projs["projects"]) >= 1

        ws_view = get_json(f"{bob_base}/desktop/team/workspace", token="bob-own-tok")
        assert ws_view["status"] == "ok"
        assert ws_view["current"] is not None

        inbox = get_json(f"{bob_base}/desktop/team/inbox", token="bob-own-tok")
        assert inbox["status"] == "ok"
        assert any(i["handoff_id"] == handoff_id for i in inbox["items"])

        detail = get_json(f"{bob_base}/desktop/team/handoff/detail?handoff_id={handoff_id}", token="bob-own-tok")
        assert detail["status"] == "ok"
        assert detail["change_bundle"] is not None

        preview = get_json(
            f"{bob_base}/desktop/team/handoff/bundle-preview?handoff_id={handoff_id}",
            token="bob-own-tok",
        )
        assert preview["status"] == "ok"
        assert len(preview["patches"]) == 1
        assert "local cd = 5" in preview["patches"][0]["content"]
        assert len(preview["excel_diffs"]) == 1
        assert preview["excel_diffs"][0]["sheets"][0]["name"] == "Skills"

        # Bob launches Codex CLI (dry_run) directly from Desktop API
        launched = post_json(
            f"{bob_base}/desktop/team/inbox/launch-cli",
            {"handoff_id": handoff_id, "agent": "codex", "permission_mode": "full_access", "dry_run": True},
            token="bob-own-tok",
        )
        assert launched["status"] in {"ok", "fallback_clipboard"}

        # Bob updates status & replies
        st = post_json(
            f"{bob_base}/desktop/team/inbox/status",
            {"handoff_id": handoff_id, "status": "acknowledged", "note": "正在看 Diff"},
            token="bob-own-tok",
        )
        assert st["status"] == "ok"

        rep = post_json(
            f"{bob_base}/desktop/team/inbox/reply",
            {"handoff_id": handoff_id, "summary": "改动没问题，可以提交"},
            token="bob-own-tok",
        )
        assert rep["status"] == "ok"

        # Brief & diagnostics
        brief = get_json(f"{bob_base}/desktop/team/brief?module={quote('技能')}", token="bob-own-tok")
        assert brief["status"] == "ok"
        assert "# 模块接手简报" in brief["brief_markdown"]

        diag = get_json(f"{bob_base}/desktop/team/diagnostics", token="bob-own-tok")
        assert diag["status"] == "ok"
        assert "local_llm_usage" in diag
    finally:
        alice_server.shutdown()
        alice_server.server_close()
        bob_server.shutdown()
        bob_server.server_close()
        broker_server.shutdown()
        broker_server.server_close()


def test_parse_design_outline_tolerant_of_trailing_sections_and_extra_pipes() -> None:
    from shared_context.plugin.desktop_projections import parse_design_outline

    md = (
        "# 战斗技能设计\n\n"
        "## 当前方案\n统一由配置表驱动。\n\n"
        "## 演进过程\n\n"
        "### 冷却与消耗\n"
        "- 冷却计算｜客户端本地写死 → 统一读 Skill.xlsx｜避免双端不一致｜联调时更容易排查\n"
        "这是一段补充说明，不应导致整份脉络丢失。\n"
        "- 能量回复｜每秒固定 +10 → 按职业系数计算｜兼顾近战与远程手感\n\n"
        "## 参考文档\n"
        "- Assets/Docs/Combat.md\n"
    )
    outline = parse_design_outline(md)
    assert len(outline) == 1
    assert outline[0]["title"] == "冷却与消耗"
    assert len(outline[0]["changes"]) == 2
    assert outline[0]["changes"][0]["title"] == "冷却计算"
    assert "避免双端不一致｜联调时更容易排查" == outline[0]["changes"][0]["reason"]
    assert outline[0]["changes"][1]["title"] == "能量回复"


def test_build_module_brief_multi_token_and_playbook_anchors() -> None:
    from shared_context.plugin.desktop_projections import build_module_brief

    workspace_data = {
        "name": "qz_unity",
        "items": [
            {
                "id": "d1",
                "kind": "docs",
                "title": "动画状态机规范",
                "text": "所有角色动画必须走状态机导出脚本",
                "feedback": {"archived": False},
            },
            {
                "id": "d2",
                "kind": "docs",
                "title": "动画与音频同步约定",
                "text": "关键帧事件触发音频播放",
                "feedback": {"archived": False},
            },
            {
                "id": "d3",
                "kind": "docs",
                "title": "已归档音频老规范",
                "text": "废弃",
                "feedback": {"archived": True},
            },
            {
                "id": "ds1",
                "kind": "designs",
                "title": "音频总线混音架构",
                "text": "从单轨切到 Wwise 分组混音",
                "feedback": {"archived": False},
            },
            {
                "id": "pb1",
                "kind": "methods",
                "playbook_id": "pb_app_1",
                "title": "移动端逆向分析流程",
                "owner_name": "张三",
                "text": "快速梳理第三方包结构",
                "triggers": ["拆解 App", "安装包结构"],
                "tools_used": ["Tools/ExportAudioBank.py", "unityMCP:manage_scene"],
                "skills_used": ["skills/app-unpack/SKILL.md"],
                "error_signatures": ["cmd:ExportAudioBank.py|UnicodeDecodeError|gbk"],
            },
        ],
    }

    # Multi-word quick topic ("动画 音频"): dual-match ranks first, single-token matches still included
    brief = build_module_brief(workspace_data, topic="动画 音频")
    assert brief["status"] == "ok"
    assert [r["id"] for r in brief["rules"]] == ["d2", "d1"]
    assert [d["id"] for d in brief["designs"]] == ["ds1"]
    assert brief["counts"] == {"rules": 2, "designs": 1, "methods": 0}

    # Playbook anchor matching via triggers / tools_used / skills_used
    pb_brief = build_module_brief(workspace_data, topic="拆解 App")
    assert [m["id"] for m in pb_brief["methods"]] == ["pb1"]
    tool_brief = build_module_brief(workspace_data, topic="ExportAudioBank")
    assert [m["id"] for m in tool_brief["methods"]] == ["pb1"]


def test_project_workspace_queries_web_resources_once_across_multi_workspace_project() -> None:
    from shared_context.plugin.desktop_projections import project_workspace_data

    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call(route: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((route, dict(payload)))
        if route == "/web/resources":
            return {
                "status": "ok",
                "resources": [
                    {
                        "resource_id": "res_1",
                        "resource_type": "rule",
                        "title": "战斗代码规范",
                        "owner_user_id": "gz1001",
                        "updated_at": "2026-12-30T10:00:00+08:00",
                        "summary": "所有战斗公式统一走配置表",
                        "exact_selector": {"plane": "artifact", "resource_id": "res_1"},
                        "source": {"metadata": {"project_context_role": "rule"}},
                    }
                ],
                "truncated": False,
            }
        if route == "/playbooks/list":
            return {"status": "ok", "playbooks": [], "total": 0}
        raise AssertionError(f"unexpected route {route}")

    record = {
        "project_id": "proj_multi_ws",
        "display_name": "多工作区项目",
        "governance_state": "public",
        "workspace_ids": [f"ws_{i}" for i in range(6)],
        "member_user_ids": ["gz1001", "gz1002"],
        "maintainers": [{"user_id": "gz1001"}],
    }
    data, _refs = project_workspace_data(fake_call, record, "gz1001")
    web_resource_calls = [c for c in calls if c[0] == "/web/resources"]
    pb_calls = [c for c in calls if c[0] == "/playbooks/list"]
    assert len(web_resource_calls) == 1
    assert len(pb_calls) == 1
    assert pb_calls[0][1].get("include_body") is False
    assert len(data["items"]) == 1

    # Verify fallback to ws_1 if ws_0 fails
    fallback_calls: list[str] = []

    def flaky_call(route: str, payload: dict[str, Any]) -> dict[str, Any]:
        if route == "/web/resources":
            ws_id = str((payload.get("workspace") or {}).get("workspace_id") or "")
            fallback_calls.append(ws_id)
            if ws_id == "ws_0":
                return {"status": "error", "reason": "workspace_not_found"}
            return {"status": "ok", "resources": [], "truncated": False}
        return {"status": "ok", "playbooks": [], "total": 0}

    project_workspace_data(flaky_call, record, "gz1001")
    assert fallback_calls == ["ws_0", "ws_1"]


def test_desktop_api_lazy_paginated_overview_tabs_and_lazy_playbook_body(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("QZ_MCP_HOME", str(tmp_path / "mcp-home"))
    monkeypatch.setenv("SHARED_CONTEXT_AGENT_HOME", str(tmp_path / "agent-home"))

    broker_team = tmp_path / "bt-paged"
    broker_token = "broker-token-paged-test"
    broker_server = make_broker_server("127.0.0.1", 0, team_home=broker_team, token=broker_token)
    broker_url = f"http://127.0.0.1:{broker_server.server_port}"
    _start_server_thread(broker_server)

    alice_home = tmp_path / "alice-paged-home"
    bob_home = tmp_path / "bob-paged-home"
    ws_alice = tmp_path / "paged_proj"
    ws_alice.mkdir()
    ws_bob = tmp_path / "bob_ws" / "paged_proj"
    ws_bob.mkdir(parents=True)

    alice_server = make_sidecar_server(
        "127.0.0.1", 0, home=alice_home, team_home=tmp_path / "alice-t", token="alice-paged-own-tok"
    )
    _start_server_thread(alice_server)
    write_runtime_config(
        alice_home,
        broker_url,
        broker_token=broker_token,
        owner_url=f"http://127.0.0.1:{alice_server.server_port}",
        owner_token="alice-paged-own-tok",
    )

    alice = LocalSidecar(alice_home, tmp_path / "alice-t")
    alice.state.register_identity("gz3001", team_id="default-team", display_name="策划甲", job_title="策划")
    alice.refresh_identity_binding()
    assert alice._register_owner_endpoint(alice.state.require_identity())["status"] == "ok"
    alice.setup_identity("gz3001", display_name="策划甲", job_title="策划")
    alice.state.enable_workspace(ws_alice, workspace_id="paged_proj")
    assert (
        alice.team.ensure_workspace_project(
            workspace_id="paged_proj", display_name="分页性能测试项目", aliases=[], repo_fingerprints=[]
        )["status"]
        == "ok"
    )

    write_runtime_config(
        bob_home,
        broker_url,
        broker_token=broker_token,
        owner_url="",
        owner_token="bob-paged-own-tok",
    )
    bob_server = make_sidecar_server(
        "127.0.0.1", 0, home=bob_home, team_home=tmp_path / "bob-t", token="bob-paged-own-tok"
    )
    bob_base = f"http://127.0.0.1:{bob_server.server_port}"
    _start_server_thread(bob_server)
    write_runtime_config(
        bob_home,
        broker_url,
        broker_token=broker_token,
        owner_url=bob_base,
        owner_token="bob-paged-own-tok",
    )

    try:
        assert (
            post_json(
                f"{bob_base}/desktop/onboarding",
                {"user_id": "gz3002", "display_name": "程序乙", "job_title": "程序"},
                token="bob-paged-own-tok",
            )["status"]
            == "ok"
        )
        en = post_json(
            f"{bob_base}/desktop/workspaces",
            {"action": "enable", "workspace_path": str(ws_bob), "display_name": "分页性能测试项目"},
            token="bob-paged-own-tok",
        )
        assert en["workspace"]["workspace_id"] == "paged_proj"

        # Seed 4 playbooks with real bodies via Bob's Desktop API
        projs = get_json(f"{bob_base}/desktop/team/projects", token="bob-paged-own-tok")
        assert projs["status"] == "ok", projs
        assert len(projs["projects"]) >= 1, projs
        proj_key = projs["projects"][0]["id"]
        real_pid = projs["projects"][0]["project_id"]

        for idx in range(4):
            kind = "guardrail" if idx == 0 else "workflow"
            res = post_json(
                f"{bob_base}/desktop/team/methods/action",
                {
                    "action": "create",
                    "playbook": {
                        "project_id": real_pid,
                        "kind": kind,
                        "status": "confirmed" if idx < 2 else "draft",
                        "visibility": "project",
                        "title": f"实战流程 #{idx + 1} {'导表避坑' if idx == 0 else '场景验证'}",
                        "summary": f"简要步骤 #{idx + 1}",
                        "tools_used": [f"Tools/RunStep{idx + 1}.py"],
                        "skills_used": [f"skills/step-{idx + 1}/SKILL.md"],
                        "body": f"## 详细步骤 {idx + 1}\n1. 运行 `Tools/RunStep{idx + 1}.py` 完成校验。\n",
                    },
                },
                token="bob-paged-own-tok",
            )
            assert res["status"] == "ok", res

        # Seed 2 handoffs to Bob so inbox pagination & summary_only are exercised
        for idx in range(2):
            draft = alice.create_work_intent(
                command_id=f"cmd-paged-draft-{idx}",
                workspace_path=str(ws_alice),
                intent={
                    "intent_type": "general_intent",
                    "collaboration_mode": "handoff",
                    "title": f"分页测试交接 #{idx + 1}",
                    "problem": "排查列表卡顿",
                    "goal": "确认分页生效",
                    "next_action": f"检查第 {idx + 1} 项",
                },
            )
            assert draft["status"] == "ok", draft
            ho = alice.handoff_work_intent(
                command_id=f"cmd-paged-ho-{idx}",
                intent_id=draft["intent_id"],
                recipients=[{"kind": "user", "ref": "gz3002"}],
                expected_revision=int(draft["revision"]),
                confirmed_by_user=True,
            )
            assert ho["status"] == "ok", ho

        # 1. Overview endpoint aggregates lightweight counts + previews without full bodies
        ov = get_json(f"{bob_base}/desktop/team/overview?project={proj_key}", token="bob-paged-own-tok")
        assert ov["status"] == "ok", ov
        cur = ov["current"]
        assert cur is not None
        assert cur["counts"]["methods"] == 4
        assert cur["counts"]["confirmed_methods"] == 2
        assert cur["counts"]["inbox_pending"] == 2
        assert cur["counts"]["inbox_total"] == 2
        assert len(cur["recent_inbox"]) == 2
        assert all("body" not in it for it in cur["recent_items"])

        # 2. Methods endpoint paginates, filters server-side, and omits body until /source read
        p1 = get_json(f"{bob_base}/desktop/team/methods?project={proj_key}&limit=2&offset=0", token="bob-paged-own-tok")
        assert p1["status"] == "ok"
        assert len(p1["items"]) == 2
        assert p1["total"] == 4
        assert p1["has_more"] is True
        assert p1["kind_counts"].get("guardrail") == 1
        assert p1["kind_counts"].get("workflow") == 3
        assert all("body" not in it for it in p1["items"])

        p2 = get_json(f"{bob_base}/desktop/team/methods?project={proj_key}&limit=2&offset=2", token="bob-paged-own-tok")
        assert p2["status"] == "ok"
        assert len(p2["items"]) == 2
        assert p2["has_more"] is False
        assert {it["id"] for it in p1["items"]}.isdisjoint({it["id"] for it in p2["items"]})

        filtered = get_json(
            f"{bob_base}/desktop/team/methods?project={proj_key}&q={quote('导表避坑')}&limit=10",
            token="bob-paged-own-tok",
        )
        assert filtered["status"] == "ok"
        assert filtered["total"] == 1
        target_item = filtered["items"][0]

        # Lazy read of selected playbook body via /desktop/team/source
        src = get_json(
            f"{bob_base}/desktop/team/source?project={proj_key}&id={target_item['id']}&playbook_id={target_item['playbook_id']}",
            token="bob-paged-own-tok",
        )
        assert src["status"] == "ok"
        assert "RunStep1.py" in src["content"]

        # 3. Docs, Designs, Members paginated endpoints respond cleanly with zero warnings
        docs_p = get_json(f"{bob_base}/desktop/team/docs?project={proj_key}&limit=10&offset=0", token="bob-paged-own-tok")
        assert docs_p["status"] == "ok", docs_p
        assert docs_p["limit"] == 10
        assert docs_p.get("warnings") == [], docs_p

        designs_p = get_json(f"{bob_base}/desktop/team/designs?project={proj_key}&limit=10&offset=0", token="bob-paged-own-tok")
        assert designs_p["status"] == "ok", designs_p
        assert designs_p["limit"] == 10
        assert designs_p.get("warnings") == [], designs_p

        members_p = get_json(
            f"{bob_base}/desktop/team/members?project={proj_key}&user=gz3002&kind=methods&limit=2&offset=0",
            token="bob-paged-own-tok",
        )
        assert members_p["status"] == "ok"
        assert len(members_p["items"]) == 2
        assert members_p["has_more"] is True

        # 4. Inbox pagination + summary_only
        in_p1 = get_json(f"{bob_base}/desktop/team/inbox?limit=1&offset=0", token="bob-paged-own-tok")
        assert in_p1["status"] == "ok"
        assert len(in_p1["items"]) == 1
        assert in_p1["total"] == 2
        assert in_p1["pending_count"] == 2
        assert in_p1["has_more"] is True

        in_sum = get_json(f"{bob_base}/desktop/team/inbox?summary_only=1&limit=0", token="bob-paged-own-tok")
        assert in_sum["status"] == "ok"
        assert in_sum["items"] == []
        assert in_sum["pending_count"] == 2

        # 5. Changes summary_only avoids sending file payload
        ch_sum = get_json(f"{bob_base}/desktop/team/changes?project={proj_key}&summary_only=1", token="bob-paged-own-tok")
        assert ch_sum["status"] == "ok"
        assert ch_sum.get("repos") == []
        assert ch_sum.get("users") == []
        assert "summary" in ch_sum
    finally:
        alice_server.shutdown()
        alice_server.server_close()
        bob_server.shutdown()
        bob_server.server_close()
        broker_server.shutdown()
        broker_server.server_close()


def test_markdown_vault_noop_sync_skips_write_transaction(tmp_path: Path, monkeypatch: Any) -> None:
    import shared_context.central.markdown_vault as mv

    vault = mv.MarkdownVault(tmp_path / "vault", vault_name="playbooks", sync_throttle_seconds=0.0)
    vault.put(
        doc_id="pb_sync_noop_1",
        rel_path="proj/gz1001/noop__pb_sync_noop_1.md",
        frontmatter={"title": "无变更同步测试", "project_id": "proj", "owner_user_id": "gz1001"},
        body="## 步骤\n1. 测试。\n",
    )

    tx_calls = 0
    orig_tx = mv.runtime_sqlite_transaction

    def _counting_tx(*args: Any, **kwargs: Any) -> Any:
        nonlocal tx_calls
        tx_calls += 1
        return orig_tx(*args, **kwargs)

    monkeypatch.setattr(mv, "runtime_sqlite_transaction", _counting_tx)
    delta = vault.sync_index(force=True)
    assert delta == {"added": 0, "updated": 0, "removed": 0}
    assert tx_calls == 0


def test_desktop_inbox_bidirectional_sent_and_chain_jumping(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("QZ_MCP_HOME", str(tmp_path / "mcp-home"))
    monkeypatch.setenv("SHARED_CONTEXT_AGENT_HOME", str(tmp_path / "agent-home"))

    broker_team = tmp_path / "bt-chain"
    broker_token = "broker-token-chain-test"
    broker_server = make_broker_server("127.0.0.1", 0, team_home=broker_team, token=broker_token)
    broker_url = f"http://127.0.0.1:{broker_server.server_port}"
    _start_server_thread(broker_server)

    alice_home = tmp_path / "alice-chain-home"
    bob_home = tmp_path / "bob-chain-home"
    ws_alice = tmp_path / "chain_proj"
    ws_alice.mkdir()
    ws_bob = tmp_path / "bob_ws" / "chain_proj"
    ws_bob.mkdir(parents=True)

    write_runtime_config(
        alice_home, broker_url, broker_token=broker_token, owner_url="", owner_token="alice-chain-own-tok"
    )
    alice_server = make_sidecar_server(
        "127.0.0.1", 0, home=alice_home, team_home=tmp_path / "alice-t", token="alice-chain-own-tok"
    )
    alice_base = f"http://127.0.0.1:{alice_server.server_port}"
    _start_server_thread(alice_server)
    write_runtime_config(
        alice_home, broker_url, broker_token=broker_token, owner_url=alice_base, owner_token="alice-chain-own-tok"
    )

    write_runtime_config(
        bob_home, broker_url, broker_token=broker_token, owner_url="", owner_token="bob-chain-own-tok"
    )
    bob_server = make_sidecar_server(
        "127.0.0.1", 0, home=bob_home, team_home=tmp_path / "bob-t", token="bob-chain-own-tok"
    )
    bob_base = f"http://127.0.0.1:{bob_server.server_port}"
    _start_server_thread(bob_server)
    write_runtime_config(
        bob_home, broker_url, broker_token=broker_token, owner_url=bob_base, owner_token="bob-chain-own-tok"
    )

    try:
        assert (
            post_json(
                f"{alice_base}/desktop/onboarding",
                {"user_id": "gz4001", "display_name": "张永安", "job_title": "主程"},
                token="alice-chain-own-tok",
            )["status"]
            == "ok"
        )
        assert (
            post_json(
                f"{alice_base}/desktop/workspaces",
                {"action": "enable", "workspace_path": str(ws_alice), "display_name": "链式协作测试项目"},
                token="alice-chain-own-tok",
            )["workspace"]["workspace_id"]
            == "chain_proj"
        )

        assert (
            post_json(
                f"{bob_base}/desktop/onboarding",
                {"user_id": "gz4002", "display_name": "乐言", "job_title": "程序"},
                token="bob-chain-own-tok",
            )["status"]
            == "ok"
        )
        assert (
            post_json(
                f"{bob_base}/desktop/workspaces",
                {"action": "enable", "workspace_path": str(ws_bob), "display_name": "链式协作测试项目"},
                token="bob-chain-own-tok",
            )["workspace"]["workspace_id"]
            == "chain_proj"
        )

        alice_sidecar = LocalSidecar(alice_home, tmp_path / "alice-t")
        bob_sidecar = LocalSidecar(bob_home, tmp_path / "bob-t")

        # 1. Alice sends Handoff #1 to Bob
        d1 = alice_sidecar.create_work_intent(
            command_id="cmd-chain-d1",
            workspace_path=str(ws_alice),
            intent={
                "intent_type": "general_intent",
                "collaboration_mode": "handoff",
                "title": "第一环：联调战斗数值",
                "problem": "需要确认伤害公式",
                "goal": "同步给乐言核对",
                "next_action": "请检查技能倍率表",
            },
        )
        assert d1["status"] == "ok", d1
        h1 = alice_sidecar.handoff_work_intent(
            command_id="cmd-chain-h1",
            intent_id=d1["intent_id"],
            recipients=[{"kind": "user", "ref": "gz4002"}],
            expected_revision=int(d1["revision"]),
            confirmed_by_user=True,
        )
        assert h1["status"] == "ok", h1
        h1_id = str(h1["handoff_id"])

        # Alice sees Handoff #1 under direction=sent and direction=all, while received_pending_count stays 0!
        alice_sent = get_json(
            f"{alice_base}/desktop/team/inbox?direction=sent", token="alice-chain-own-tok"
        )
        assert alice_sent["status"] == "ok", alice_sent
        assert alice_sent["total"] == 1
        assert alice_sent["received_pending_count"] == 0
        assert alice_sent["direction_counts"] == {"all": 1, "received": 0, "sent": 1}
        sent_item = alice_sent["items"][0]
        assert sent_item["handoff_id"] == h1_id
        assert sent_item["direction"] == "sent"
        assert sent_item["is_sender"] is True
        assert sent_item["is_recipient"] is False
        assert sent_item["recipient_status"] == "pending"
        assert sent_item["recipient_summary"] == {"total": 1, "pending": 1, "acknowledged": 0, "resolved": 0}
        assert sent_item["recipients"][0]["user_id"] == "gz4002"
        assert sent_item["recipients"][0]["display_name"] == "乐言"
        assert sent_item["latest_reply"] is None

        # Alice's overview badge count must stay 0 (own outgoing handoffs never count as unread!)
        alice_ov = get_json(f"{alice_base}/desktop/team/overview", token="alice-chain-own-tok")
        assert alice_ov["status"] == "ok", alice_ov
        assert alice_ov["current"]["counts"]["inbox_pending"] == 0
        assert alice_ov["current"]["counts"]["inbox_sent_total"] == 1

        # 2. Bob replies to Handoff #1 via Desktop API
        rep1 = post_json(
            f"{bob_base}/desktop/team/inbox/reply",
            {"handoff_id": h1_id, "summary": "已核对倍率，发现 2 处异常", "status_hint": "replied"},
            token="bob-chain-own-tok",
        )
        assert rep1["status"] == "ok", rep1
        rep1_id = str(rep1["reply_id"])

        # 3. Bob sends follow-up Handoff #2 in the SAME thread back to Alice (chain!)
        d2 = bob_sidecar.create_work_intent(
            command_id="cmd-chain-d2",
            workspace_path=str(ws_bob),
            intent={
                "intent_type": "general_intent",
                "collaboration_mode": "collaborate",
                "thread_id": h1_id,
                "title": "第二环：附修复方案请确认",
                "problem": "已定位异常配置",
                "goal": "请主程拍板合入",
                "next_action": "确认后我提交修复",
            },
        )
        assert d2["status"] == "ok", d2
        h2 = bob_sidecar.handoff_work_intent(
            command_id="cmd-chain-h2",
            intent_id=d2["intent_id"],
            recipients=[{"kind": "user", "ref": "gz4001"}],
            expected_revision=int(d2["revision"]),
            confirmed_by_user=True,
        )
        assert h2["status"] == "ok", h2
        h2_id = str(h2["handoff_id"])

        # Alice queries direction=all + has_replies=1
        alice_all = get_json(
            f"{alice_base}/desktop/team/inbox?direction=all&has_replies=1",
            token="alice-chain-own-tok",
        )
        assert alice_all["status"] == "ok", alice_all
        assert alice_all["direction_counts"] == {"all": 2, "received": 1, "sent": 1}
        assert alice_all["received_pending_count"] == 1
        assert alice_all["replied_count"] == 2
        by_hid = {it["handoff_id"]: it for it in alice_all["items"]}
        assert set(by_hid) == {h1_id, h2_id}
        assert by_hid[h1_id]["recipient_status"] == "acknowledged"
        assert by_hid[h1_id]["thread_handoff_count"] == 2
        assert by_hid[h1_id]["thread_reply_count"] == 1
        assert by_hid[h1_id]["latest_reply"]["reply_id"] == rep1_id
        assert by_hid[h1_id]["latest_reply"]["handoff_id"] == h1_id
        assert by_hid[h1_id]["latest_reply"]["author_display_name"] == "乐言"

        # 4. Alice opens Handoff #1 detail -> receives full chain (thread_handoffs + thread_replies + recipients)
        detail1 = get_json(
            f"{alice_base}/desktop/team/handoff/detail?handoff_id={h1_id}",
            token="alice-chain-own-tok",
        )
        assert detail1["status"] == "ok", detail1
        assert detail1["is_sender"] is True
        assert detail1["is_recipient"] is False
        assert detail1["direction"] == "sent"
        assert detail1["recipient_status"] == "acknowledged"
        assert detail1["recipients"][0]["status"] == "acknowledged"
        assert [n["handoff_id"] for n in detail1["thread_handoffs"]] == [h1_id, h2_id]
        assert detail1["thread_handoffs"][0]["is_current"] is True
        assert detail1["thread_handoffs"][1]["is_current"] is False
        assert len(detail1["thread_replies"]) == 1
        assert detail1["thread_replies"][0]["reply_id"] == rep1_id
        assert detail1["thread_replies"][0]["handoff_id"] == h1_id

        # 5. Alice jumps to Handoff #2 detail and posts a follow-up reply resolving it
        rep2 = post_json(
            f"{alice_base}/desktop/team/inbox/reply",
            {"handoff_id": h2_id, "summary": "方案确认没问题，直接提交吧", "status_hint": "resolved"},
            token="alice-chain-own-tok",
        )
        assert rep2["status"] == "ok", rep2

        detail2 = get_json(
            f"{bob_base}/desktop/team/handoff/detail?handoff_id={h2_id}",
            token="bob-chain-own-tok",
        )
        assert detail2["status"] == "ok", detail2
        assert detail2["is_sender"] is True
        assert detail2["recipient_status"] == "resolved"
        assert [n["handoff_id"] for n in detail2["thread_handoffs"]] == [h1_id, h2_id]
        assert len(detail2["thread_replies"]) == 2
        assert [r["handoff_id"] for r in detail2["thread_replies"]] == [h1_id, h2_id]
    finally:
        alice_server.shutdown()
        alice_server.server_close()
        bob_server.shutdown()
        bob_server.server_close()
        broker_server.shutdown()
        broker_server.server_close()



