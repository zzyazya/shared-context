from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from helpers import make_project, start_broker, stop_server, write_runtime_config
from shared_context.central.feedback_store import CentralFeedbackStore
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.playbooks import infer_playbook_lifecycle_stage, render_markdown_document
from shared_context.contracts.work_intent import QUICK_LAUNCH_PROMPT_PREFIX
from shared_context.mcp.prompts import MCP_PROMPT_NAMES
from shared_context.mcp.server import build_mcp_server
from shared_context.mcp.session_state import AssistSessionStore
from shared_context.mcp.tools_v2 import build_v2_tools
from shared_context.plugin.desktop_api import DesktopControlApi
from shared_context.plugin.help_service import (
    build_help_diagnose,
    build_help_overview,
    clear_local_caches,
    switch_or_reset_local_account,
)
from shared_context.plugin.next_step_advisor import (
    build_attribution_items,
    build_suggested_next_actions,
)
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.value_ledger import LocalValueLedger


def test_mcp_prompts_registered_and_renderable() -> None:
    server = build_mcp_server("consumer")
    prompts = asyncio.run(server.list_prompts())
    names = [p.name for p in prompts]
    assert set(MCP_PROMPT_NAMES) <= set(names)
    assert len(MCP_PROMPT_NAMES) == 6

    res = asyncio.run(server.get_prompt("roleplay", {"colleague": "张三", "topic": "技能冷却方案"}))
    rendered = " ".join(str(getattr(m.content, "text", "")) for m in res.messages)
    assert "张三" in rendered
    assert "技能冷却方案" in rendered

    help_res = asyncio.run(server.get_prompt("help", {"topic": "all"}))
    help_text = " ".join(str(getattr(m.content, "text", "")) for m in help_res.messages)
    assert "shared_context_help" in help_text


def test_help_overview_diagnose_redaction_and_clear_cache(tmp_path: Path) -> None:
    home = tmp_path / "home"
    team_home = tmp_path / "team"
    project = make_project(tmp_path, "proj")
    sc = LocalSidecar(home, team_home)

    # Pre-create sensitive and cache files
    (home / "member.env").write_text("SHARED_CONTEXT_PLUGIN_LLM_API_KEY=sk-secretkey1234567890\n", encoding="utf-8")
    (home / "logs" / "services").mkdir(parents=True, exist_ok=True)
    (home / "logs" / "services" / "sidecar.log").write_text(
        "INFO started\n"
        "WARN Authorization: Bearer supersecretTOKEN1234567890abcdef\n"
        "ERR api_key=sk-testsecret9876543210abcd\n",
        encoding="utf-8",
    )
    (home / "cache" / "central-search").mkdir(parents=True, exist_ok=True)
    (home / "cache" / "central-search" / "entry.json").write_text('{"k":"v"}', encoding="utf-8")
    (home / "runtime" / "hook-gate").mkdir(parents=True, exist_ok=True)
    (home / "runtime" / "hook-gate" / "win1.json").write_text('{"state":"paused"}', encoding="utf-8")
    team_home.mkdir(parents=True, exist_ok=True)
    (team_home / "sentinel.txt").write_text("keep-central-safe", encoding="utf-8")

    # Register identity & enable workspace
    sc.setup_identity("gz10001", display_name="张一", job_title="程序")
    sc.setup_workspace(str(project), confirmed_by_user=True)

    # 1. Overview
    ov = build_help_overview(sc, workspace_path=str(project))
    assert ov["status"] == "ok"
    assert ov["current_status"]["identity"]["user_id"] == "gz10001"
    assert ov["current_status"]["workspace"]["enabled"] is True
    assert len(ov["capabilities"]) >= 6
    assert len(ov["slash_shortcuts"]) == 6

    # 2. Diagnose: verifies path labels & secret redaction
    diag = build_help_diagnose(sc, workspace_path=str(project), log_lines=20)
    assert diag["status"] == "ok"
    assert diag["local_paths"]["env_secrets"]["permission"] == "forbidden"
    assert diag["local_paths"]["team_broker_dir"]["permission"] == "forbidden_central"
    assert diag["local_paths"]["cache_dir"]["permission"] == "safe_clear"
    assert diag["local_paths"]["identity_file"]["permission"] == "managed_reset"
    log_blob = "\n".join(diag["runtime_health"]["recent_sidecar_log_tail"])
    assert "supersecretTOKEN1234567890abcdef" not in log_blob
    assert "sk-testsecret9876543210abcd" not in log_blob
    assert "sk-secretkey1234567890" not in json.dumps(diag, ensure_ascii=False)

    # 3. Clear cache: removes cache & hook-gate, preserves identity/workspaces/keys/central
    session_store = AssistSessionStore()
    session_store.mark_cited(str(project), "default", ["项目规则:test"])
    cleared = clear_local_caches(sc, session_store=session_store)
    assert cleared["status"] == "ok"
    assert not (home / "cache" / "central-search" / "entry.json").exists()
    assert not (home / "runtime" / "hook-gate" / "win1.json").exists()
    assert session_store.get_cited_keys(str(project), "default") == set()
    # Preserved!
    assert (home / "identity.json").is_file()
    assert (home / "workspaces.json").is_file()
    assert (home / "member.env").read_text(encoding="utf-8") == "SHARED_CONTEXT_PLUGIN_LLM_API_KEY=sk-secretkey1234567890\n"
    assert (team_home / "sentinel.txt").read_text(encoding="utf-8") == "keep-central-safe"


def test_switch_account_two_step_preserves_keys_policies_and_central(tmp_path: Path) -> None:
    home = tmp_path / "home"
    team_home = tmp_path / "team"
    project = make_project(tmp_path, "proj")
    (project / "README_KEEP.md").write_text("business-code", encoding="utf-8")
    team_home.mkdir(parents=True, exist_ok=True)
    (team_home / "broker_keep.txt").write_text("central-intact", encoding="utf-8")

    sc = LocalSidecar(home, team_home)
    (home / "member.env").write_text("KEY=keep_me\n", encoding="utf-8")
    sc.setup_identity("gz10001", display_name="错填账号", job_title="程序")
    sc.setup_workspace(str(project), confirmed_by_user=True)
    sc.set_personal_permissions(preset="default", confirmed_by_user=True)
    policies_before = (home / "policies.local.json").read_text(encoding="utf-8")

    # Direct setup_identity with different user_id now guides AI to shared_context_help!
    conflict = sc.setup_identity("gz20002", display_name="正确账号")
    assert conflict["status"] == "conflict"
    assert conflict["reason"] == "local_identity_owner_is_immutable"
    assert "shared_context_help:switch_account" in conflict["allowed_next_actions"]
    assert "shared_context_help" in conflict["ai_message"]

    # Invalid format fails cleanly before touching anything
    bad = switch_or_reset_local_account(
        sc,
        mode="switch_account",
        workspace_path=str(project),
        new_user_id="invalid_id",
        restart_sidecar=False,
    )
    assert bad["status"] == "invalid_request"
    assert (home / "identity.json").is_file()

    # Step 1: Preview requires explicit confirmation
    preview = switch_or_reset_local_account(
        sc,
        mode="switch_account",
        workspace_path=str(project),
        new_user_id="gz20002",
        new_display_name="正确账号",
        new_job_title="战斗策划",
        restart_sidecar=False,
    )
    assert preview["status"] == "confirmation_required"
    digest = preview["plan_digest"]
    assert digest
    assert sc.state.get_identity().user_id == "gz10001"  # untouched!

    # Step 2: Execute with confirmed_by_user=True + matching plan_digest
    reset_called = []
    reloaded_holder: list[LocalSidecar] = []

    def _reload() -> LocalSidecar:
        fresh = LocalSidecar(home, team_home)
        reloaded_holder.append(fresh)
        return fresh

    done = switch_or_reset_local_account(
        sc,
        mode="switch_account",
        workspace_path=str(project),
        new_user_id="gz20002",
        new_display_name="正确账号",
        new_job_title="战斗策划",
        reenable_workspace=True,
        restart_sidecar=False,
        confirmed_by_user=True,
        plan_digest=digest,
        on_reset_complete=lambda: reset_called.append(True),
        sidecar_reloader=_reload,
    )
    assert done["status"] == "ok"
    assert reset_called == [True]
    assert done["setup_result"]["status"] == "ready"
    assert done["setup_result"]["identity"]["user_id"] == "gz20002"
    assert done["workspace_result"]["status"] in {"ok", "ready", "partial"}

    # Fresh sidecar sees new identity and re-enabled workspace
    fresh = LocalSidecar(home, team_home)
    assert fresh.state.get_identity().user_id == "gz20002"
    assert fresh.state.get_identity().display_name == "正确账号"
    assert fresh.state.find_workspace(workspace_path=project, exact=True).enabled is True

    # Strictly preserved: API key, local policies, business code, and central broker!
    assert (home / "member.env").read_text(encoding="utf-8") == "KEY=keep_me\n"
    assert (home / "policies.local.json").read_text(encoding="utf-8") == policies_before
    assert (project / "README_KEEP.md").read_text(encoding="utf-8") == "business-code"
    assert (team_home / "broker_keep.txt").read_text(encoding="utf-8") == "central-intact"


def test_attribution_deduplication_and_post_dev_next_steps(tmp_path: Path) -> None:
    home = tmp_path / "home"
    paths = ContextPaths(home, tmp_path / "team")
    ledger = LocalValueLedger(paths)

    # Create a mirrored personal post-dev Review playbook
    pb_dir = home / "playbooks" / "proj_x" / "gz10001"
    pb_dir.mkdir(parents=True, exist_ok=True)
    md = render_markdown_document(
        {
            "schema_version": 1,
            "id": "pb_review_combat_1",
            "project_id": "proj_x",
            "owner_user_id": "gz10001",
            "owner_name": "张三",
            "owner_role": "主程",
            "kind": "workflow",
            "status": "confirmed",
            "visibility": "project",
            "lifecycle_stage": "after_edit",
            "title": "战斗代码提交前 Review 清单",
            "summary": "检查技能配置与状态机并发锁",
            "triggers": ["代码 Review", "提交前自查"],
            "touched_patterns": ["Assets/Scripts/Combat/**"],
        },
        "## 步骤\n1. 检查状态机退出清理。\n2. 跑战斗单测。",
    )
    (pb_dir / "review__pb_review_combat_1.md").write_text(md, encoding="utf-8")

    fake_sc = SimpleNamespace(
        paths=paths,
        value_ledger=ledger,
        state=SimpleNamespace(get_identity=lambda: SimpleNamespace(user_id="gz10001")),
        search_playbooks=lambda **kwargs: {
            "status": "ok",
            "search_scope": "authorized_team",
            "results": [
                {
                    "id": "pb_demo_flow",
                    "kind": "workflow",
                    "status": "confirmed",
                    "owner_user_id": "gz10002",
                    "owner_name": "李四",
                    "owner_role": "战斗策划",
                    "title": "技能 Demo 导表验证流程",
                    "summary": "改 Excel 后跑 ExportCombatConfig.py",
                    "skills_used": ["skills/combat-demo/SKILL.md"],
                    "tools_used": ["unityMCP:manage_scene"],
                    "touched_patterns": ["Assets/Config/Combat/**"],
                    "lifecycle_stage": "any",
                }
            ],
        },
    )

    store = AssistSessionStore()
    registry, _, _, _ = build_v2_tools(lambda: fake_sc, session_store=store)
    consult = registry["consult_context"]

    # First call: returns attribution + post-dev Review suggestion (capped <= 2)
    r1 = consult(
        goal="实现新战斗技能数值改动",
        workspace_path=str(tmp_path),
        domains=["team_methods"],
        output_use="implementation",
        files=["Assets/Config/Combat/Skill.xlsx"],
        session_key="s1",
    )
    assert r1["status"] == "ok"
    assert len(r1["attribution"]) == 1
    assert r1["attribution"][0]["title"] == "技能 Demo 导表验证流程"
    assert "李四（战斗策划）" in r1["attribution"][0]["author"]
    # Zero internal IDs in attribution!
    assert "pb_demo_flow" not in json.dumps(r1["attribution"], ensure_ascii=False)
    assert 1 <= len(r1["suggested_next_actions"]) <= 2
    assert any("战斗代码提交前 Review 清单" in s["label"] for s in r1["suggested_next_actions"])

    # Second call in same session: same playbook is deduplicated from attribution!
    r2 = consult(
        goal="继续调整技能数值",
        workspace_path=str(tmp_path),
        domains=["team_methods"],
        output_use="implementation",
        session_key="s1",
    )
    assert "attribution" not in r2

    # Value ledger recorded the recall + daily_series & category_breakdown for charts!
    summary = ledger.summary(days=7)
    assert summary["totals"]["context_recalls"] == 1
    assert len(summary["daily_series"]) == 7
    assert summary["daily_series"][-1]["context_recalls"] == 1
    assert summary["category_breakdown"] == [{"category": "同事工作流", "count": 1}]
    assert len(summary["recent_events"]) == 1
    assert summary["recent_events"][0]["title"] == "技能 Demo 导表验证流程"

    # Empty/error results must NEVER emit attribution
    empty_attr, empty_keys = build_attribution_items("consult_context", {"status": "empty"})
    assert empty_attr == [] and empty_keys == []

    # Lifecycle stage inference works on legacy playbooks without explicit field
    assert infer_playbook_lifecycle_stage(title="上线前代码自查与 Review 流程") == "before_commit"
    assert infer_playbook_lifecycle_stage(title="新人上手战斗模块指南") == "onboarding"
    assert infer_playbook_lifecycle_stage(title="Unity 崩溃日志排障") == "debug"

    # Next-step suggestions on non-enabled workspace
    unenabled_next = build_suggested_next_actions(
        fake_sc,
        tool_name="consult_context",
        result={"workspace_enabled": False},
    )
    assert len(unenabled_next) == 1
    assert unenabled_next[0]["id"] == "enable_workspace"


def test_central_cross_member_reuse_impact_and_desktop_quick_launch(tmp_path: Path) -> None:
    # 1. CentralFeedbackStore unit test: self-reads skipped, cross-member debounced & de-identified
    fb = CentralFeedbackStore(tmp_path / "feedback.sqlite3")
    assert not fb.record_cross_member_reuse(
        team_id="team-a",
        resource_id="pb_1",
        owner_user_id="gz10001",
        consumer_user_id="gz10001",
        title="导表流程",
    )
    assert fb.record_cross_member_reuse(
        team_id="team-a",
        resource_id="pb_1",
        owner_user_id="gz10001",
        consumer_user_id="gz10002",
        title="导表流程",
        debounce_seconds=600,
    )
    # Debounced within 10 min for same consumer
    assert not fb.record_cross_member_reuse(
        team_id="team-a",
        resource_id="pb_1",
        owner_user_id="gz10001",
        consumer_user_id="gz10002",
        title="导表流程",
        debounce_seconds=600,
    )
    # Different teammate counts
    assert fb.record_cross_member_reuse(
        team_id="team-a",
        resource_id="pb_1",
        owner_user_id="gz10001",
        consumer_user_id="gz10003",
        title="导表流程",
        debounce_seconds=600,
    )
    impact = fb.owner_impact_summary(team_id="team-a", owner_user_id="gz10001", days=7)
    assert impact["unique_teammates_helped"] == 2
    assert impact["total_reuses"] == 2
    assert impact["top_resources"][0]["title"] == "导表流程"
    # De-identified: never exposes individual consumer IDs!
    assert "gz10002" not in json.dumps(impact, ensure_ascii=False)
    assert "gz10003" not in json.dumps(impact, ensure_ascii=False)

    # 2. End-to-end Broker + Desktop API: /web/impact-summary, /desktop/value-summary, /desktop/quick-launch
    team_home = tmp_path / "team-broker"
    server = start_broker(team_home, token="token-1")
    port = server.server_address[1]
    try:
        alice_home = tmp_path / "alice-home"
        bob_home = tmp_path / "bob-home"
        for h in (alice_home, bob_home):
            h.mkdir(parents=True, exist_ok=True)
            (h / "config.json").write_text(
                json.dumps(
                    {"central": {"enabled": True, "url": f"http://127.0.0.1:{port}", "token": "token-1"}}
                ),
                encoding="utf-8",
            )

        proj_a = make_project(tmp_path, "proj-a")
        proj_b = make_project(tmp_path, "proj-b")

        alice = LocalSidecar(alice_home, team_home)
        alice.setup_identity("gz10001", "Alice", "team_qz", job_title="策划")
        alice.setup_workspace(str(proj_a), workspace_id="proj_shared", confirmed_by_user=True)
        alice.create_public_project_view(
            str(proj_a),
            project_id="proj_shared",
            display_name="Shared Game",
            confirmed_by_user=True,
        )
        alice.set_personal_permissions(distill_enabled=True, confirmed_by_user=True)

        bob = LocalSidecar(bob_home, team_home)
        bob.setup_identity("gz10002", "Bob", "team_qz", job_title="程序")
        bob.setup_workspace(str(proj_b), workspace_id="proj_shared", confirmed_by_user=True)

        created = alice.manage_playbook(
            "create",
            workspace_path=str(proj_a),
            title="策划技能 Demo 验证流程",
            summary="改 Excel 后执行导表脚本并验收",
            body="## 步骤\n1. 修改 Excel。\n2. 跑导表脚本。",
            visibility="team",
        )
        assert created["status"] == "ok", created
        pb_id = created["playbook"]["id"]

        # Bob reads Alice's playbook -> triggers central reuse impact counter
        read_res = bob.read_playbook(pb_id, workspace_path=str(proj_b))
        assert read_res["status"] == "ok", read_res

        # Alice checks /desktop/value-summary -> sees team impact!
        dapi = DesktopControlApi(alice)
        val = dapi.handle_get("/desktop/value-summary?days=7")
        assert val["status"] == "ok", val
        assert val["team_impact"]["reachable"] is True
        assert val["team_impact"]["unique_teammates_helped"] == 1
        assert val["team_impact"]["total_reuses"] == 1
        assert val["team_impact"]["top_resources"][0]["title"] == "策划技能 Demo 验证流程"

        # Quick launch (clipboard + dry_run) builds attributed prompt & increments ledger
        ql = dapi.handle_post(
            "/desktop/quick-launch",
            {
                "scenario": "roleplay",
                "agent": "clipboard",
                "target_name": "Bob",
                "topic": "战斗重构方案",
                "dry_run": True,
            },
        )
        assert ql["status"] == "clipboard_copied"
        assert ql["prompt_text"].startswith(QUICK_LAUNCH_PROMPT_PREFIX)
        assert "Bob" in ql["prompt_text"]
        assert "战斗重构方案" in ql["prompt_text"]

        val2 = dapi.handle_get("/desktop/value-summary?days=7")
        assert val2["local"]["totals"]["quick_launches"] == 1

        # Workspace resolution uses WorkspaceRecord.root_path (matches project_id & workspace_id!)
        resolved_ws = dapi._resolve_quick_launch_workspace(project_id="proj_shared")
        assert resolved_ws == proj_a.resolve()
        ql_cli = dapi.handle_post(
            "/desktop/quick-launch",
            {
                "scenario": "custom",
                "agent": "codex",
                "project_id": "proj_shared",
                "prompt": "帮我检查当前项目配置",
                "dry_run": True,
            },
        )
        # Either launches Codex CLI (status=ok) or falls back only if codex binary isn't installed on CI — NEVER no_enabled_workspace_found!
        assert ql_cli.get("reason") != "no_enabled_workspace_found"
        assert ql_cli.get("workspace_path") == str(proj_a.resolve())
        assert ql_cli["prompt_text"].startswith(QUICK_LAUNCH_PROMPT_PREFIX)
    finally:
        stop_server(server)
