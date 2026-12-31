from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from shared_context.central.control_plane import CentralGovernanceControlPlane
from shared_context.central.designs_vault import CentralDesignVaultRepository
from shared_context.central.http_server import make_broker_server
from shared_context.central.markdown_vault import (
    MarkdownVault,
    VaultConflictError,
)
from shared_context.central.playbooks import (
    CentralPlaybooksService,
    PlaybookAuthorizationError,
)
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.playbooks import (
    SessionWorkflowTrace,
    parse_markdown_document,
    render_markdown_document,
)
from shared_context.mcp.tools_v2 import V2_TOOL_NAMES, build_v2_tools
from shared_context.plugin.central_client import HttpTeamBrokerClient
from shared_context.plugin.playbooks.engine import (
    PlaybooksRouteEngine,
    passes_fast_filter,
)
from shared_context.plugin.playbooks.trace_extractor import (
    extract_trace_from_jsonl,
)
from shared_context.plugin.sidecar import LocalSidecar


class _FakeScopeDirectory(GovernedScopeDirectory):
    """Minimal in-memory GovernedScopeDirectory for fast unit tests."""

    def __init__(self, project_memberships: dict[str, set[str]]) -> None:
        self._memberships = {
            uid: set(pids) for uid, pids in project_memberships.items()
        }

    def collect_authorized_governed_scopes(
        self,
        principal: AuthenticatedPrincipal,
        operation: str = "read",
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for pid in sorted(self._memberships.get(principal.user_id, set())):
            items.append(
                {
                    "scope_ref": f"project:{pid}",
                    "scope_type": "project",
                    "subject_id": pid,
                    "team_id": principal.team_id,
                    "lifecycle_status": "active",
                }
            )
        return {"items": items, "catalog_revision": 1}


# ---------------------------------------------------------------------------
# 1. MarkdownVault: MD-First Source of Truth & Disposable SQLite Cache
# ---------------------------------------------------------------------------


def test_markdown_vault_md_first_reconcile_rebuild_and_reset(tmp_path: Path) -> None:
    vault_root = tmp_path / "vault"
    vault = MarkdownVault(vault_root, vault_name="playbooks")

    # Create a document
    doc = vault.put(
        doc_id="pb_alpha_001",
        rel_path="proj_combat/gz1001/unity-combat__pb_alpha_001.md",
        frontmatter={
            "title": "Unity 战斗配置 Demo 提交流程",
            "summary": "使用 unityMCP 验证 prefab 并导出配置表",
            "project_id": "proj_combat",
            "owner_user_id": "gz1001",
            "kind": "workflow",
            "status": "draft",
            "visibility": "project",
            "tags": ["unity", "combat"],
            "tools_used": ["unityMCP:validate_script"],
            "skills_used": ["unity-combat-demo"],
        },
        body="## 适用场景\n搭建战斗配置 Demo\n\n## 步骤\n1. 调用 unityMCP 验证脚本。\n",
    )
    assert doc.revision == 1
    md_file = vault_root / doc.rel_path
    assert md_file.is_file()

    # Optimistic concurrency conflict check
    with pytest.raises(VaultConflictError):
        vault.put(
            doc_id="pb_alpha_001",
            rel_path=doc.rel_path,
            frontmatter={**doc.frontmatter, "title": "Stale Edit"},
            body=doc.body,
            expected_revision=99,
        )

    # Hand-edit the Markdown file directly on disk (with an extra unknown future field!)
    raw_text = md_file.read_text(encoding="utf-8")
    fm, body = parse_markdown_document(raw_text)
    fm["title"] = "Unity 战斗配置 Demo 人工修订版"
    fm["future_experimental_field"] = {"nested": [1, 2, 3]}
    body += "\n## 人工补充\n一定要先跑 ExportExcelTool 再刷新 Unity。\n"
    md_file.write_text(render_markdown_document(fm, body), encoding="utf-8")
    vault.sync_index(force=True)

    # Auto-reconcile picks up disk hand-edit transparently
    reloaded = vault.get("pb_alpha_001")
    assert reloaded is not None
    assert reloaded.frontmatter["title"] == "Unity 战斗配置 Demo 人工修订版"
    assert reloaded.frontmatter["future_experimental_field"] == {"nested": [1, 2, 3]}
    assert "ExportExcelTool" in reloaded.body

    hits = vault.search("ExportExcelTool", limit=5)
    assert any(h["id"] == "pb_alpha_001" for h in hits)

    # Delete disposable _index.sqlite3 completely -> auto-rebuilds from disk .md
    index_db = vault_root / "_index.sqlite3"
    assert index_db.is_file()
    index_db.unlink()
    assert not index_db.exists()

    hits_after_rebuild = vault.search("ExportExcelTool", limit=5)
    assert len(hits_after_rebuild) == 1
    assert hits_after_rebuild[0]["id"] == "pb_alpha_001"
    assert index_db.is_file()

    # Add second project doc and verify scoped reset(project_id=...)
    vault.put(
        doc_id="pb_beta_002",
        rel_path="proj_ui/gz1002/ui-import__pb_beta_002.md",
        frontmatter={
            "title": "UI 美术资源导入规范",
            "project_id": "proj_ui",
            "owner_user_id": "gz1002",
        },
        body="## 步骤\n1. 检查图集尺寸。\n",
    )
    reset_res = vault.reset(project_id="proj_combat")
    assert reset_res["removed_files"] == 1
    assert vault.get("pb_alpha_001") is None
    assert vault.get("pb_beta_002") is not None

    # Hand-delete the remaining .md file on disk -> auto-reconciled out of search
    beta_file = vault_root / "proj_ui/gz1002/ui-import__pb_beta_002.md"
    beta_file.unlink()
    vault.sync_index(force=True)
    assert vault.list_docs() == []


# ---------------------------------------------------------------------------
# 2. CentralPlaybooksService: Cross-Member Scenario Recall & ACL Isolation
# ---------------------------------------------------------------------------


def test_central_playbooks_scenario_recall_acl_and_lifecycle(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team-broker")
    scopes = _FakeScopeDirectory(
        {
            "gz1001": {"proj_game"},
            "gz1002": {"proj_game"},
            "gz9999": {"proj_other"},
        }
    )
    svc = CentralPlaybooksService(paths, scope_directory=scopes)

    alice = AuthenticatedPrincipal(user_id="gz1001", team_id="team_qz", endpoint_id="ep_alice")
    bob = AuthenticatedPrincipal(user_id="gz1002", team_id="team_qz", endpoint_id="ep_bob")
    outsider = AuthenticatedPrincipal(user_id="gz9999", team_id="team_qz", endpoint_id="ep_out")

    # Enable Alice's sharing permission
    svc.route_permissions.set_enabled(alice, True)

    # Alice creates a DRAFT workflow playbook (visibility=project)
    up = svc.upsert(
        alice,
        {
            "title": "策划搭建战斗数值 Demo 标准步骤",
            "summary": "先读取 combat-demo skill，再调用 unityMCP 导入表并在场景验证",
            "kind": "workflow",
            "project_id": "proj_game",
            "visibility": "project",
            "status": "draft",
            "skills_used": ["combat-demo-skill"],
            "tools_used": ["unityMCP:manage_scene", "Tools/ExportExcel.py"],
            "touched_patterns": ["Assets/Config/Combat/**"],
            "body": "## 适用场景\n搭建战斗数值 Demo\n\n## 步骤\n1. 跑 Tools/ExportExcel.py\n2. 调用 unityMCP:manage_scene\n",
        },
    )
    assert up["status"] == "ok"
    pb_id = up["playbook_id"]
    assert pb_id.startswith("pb_")

    # Bob (same project) searches by SCENARIO WITHOUT specifying Alice's member_id!
    bob_hits = svc.search(bob, query="战斗数值 Demo unityMCP")
    assert bob_hits["status"] == "ok"
    assert bob_hits["count"] == 1
    assert bob_hits["results"][0]["playbook_id"] == pb_id
    assert bob_hits["results"][0]["status"] == "draft"
    assert bob_hits["results"][0]["owner_user_id"] == "gz1001"

    # Bob can read the full playbook body
    bob_read = svc.read(bob, pb_id)
    assert bob_read["status"] == "ok"
    assert "Tools/ExportExcel.py" in bob_read["playbook"]["body"]

    # Outsider (different project) CANNOT see project-scoped playbook
    outsider_hits = svc.search(outsider, query="战斗数值 Demo unityMCP")
    assert outsider_hits["count"] == 0
    with pytest.raises(PlaybookAuthorizationError):
        svc.read(outsider, pb_id)

    # Alice switches visibility to private -> Bob can no longer see it
    svc.apply_action(alice, pb_id, "set_visibility", updates={"visibility": "private"})
    assert svc.search(bob, query="战斗数值 Demo")["count"] == 0

    # Alice switches visibility to team + confirms it -> Outsider in same team CAN now see it
    svc.apply_action(alice, pb_id, "set_visibility", updates={"visibility": "team"})
    svc.apply_action(alice, pb_id, "confirm")
    outsider_after = svc.search(outsider, query="战斗数值 Demo")
    assert outsider_after["count"] == 1
    assert outsider_after["results"][0]["status"] == "confirmed"

    # Non-owner Bob cannot delete Alice's playbook
    with pytest.raises(PlaybookAuthorizationError):
        svc.apply_action(bob, pb_id, "delete")

    # Alice turns off sharing -> Bob & Outsider cannot see it, Alice still can
    svc.route_permissions.set_enabled(alice, False)
    assert svc.search(outsider, query="战斗数值 Demo")["count"] == 0
    assert svc.search(alice, query="战斗数值 Demo")["count"] == 1

    # Alice physically deletes her playbook -> .md file is gone from disk
    del_res = svc.apply_action(alice, pb_id, "delete")
    assert del_res["status"] == "ok"
    assert del_res["deleted"] is True
    assert svc.vault.get(pb_id) is None


# ---------------------------------------------------------------------------
# 3. Plugin Playbooks Trace Extraction, Stage 0 Filter & Anti-Fluff Gate
# ---------------------------------------------------------------------------


def test_plugin_playbooks_trace_filter_and_anti_fluff_distillation(
    tmp_path: Path,
) -> None:
    workspace_dir = tmp_path / "my_unity_proj"
    workspace_dir.mkdir(parents=True)

    # Create a synthetic Codex/Claude-style JSONL transcript
    transcript = tmp_path / "session_combat_demo.jsonl"
    secret_key = "sk-" + "1234567890abcdefghijklmnop"
    lines = [
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": "帮我按项目规范做一个战斗技能 Demo，先看 .cursor/rules/combat.mdc 和 skills/unity-demo/SKILL.md",
            },
        },
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "read_file",
                        "input": {"path": str(workspace_dir / ".cursor/rules/combat.mdc")},
                    },
                    {
                        "type": "tool_use",
                        "name": "read_file",
                        "input": {"path": str(workspace_dir / "skills/unity-demo/SKILL.md")},
                    },
                    {
                        "type": "tool_use",
                        "name": "mcp__unityMCP__manage_scene",
                        "input": {"action": "load", "scene": "CombatSandbox"},
                    },
                    {
                        "type": "tool_use",
                        "name": "edit_file",
                        "input": {"path": str(workspace_dir / "Assets/Scripts/Combat/SkillDemo.cs")},
                    },
                    {
                        "type": "tool_use",
                        "name": "run_command",
                        "input": {"command": f"python Tools/ExportCombatConfig.py --token {secret_key}"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": "不对，不要直接改生成的 json，要先改 Excel 再跑 ExportCombatConfig.py 导表，pytest 跑一下验证通过。",
            },
        },
        {
            "type": "tool_result",
            "content": "3 passed in 0.82s",
        },
    ]
    transcript.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in lines),
        encoding="utf-8",
    )

    trace = extract_trace_from_jsonl(
        transcript,
        agent_name="codex",
        workspace_id="ws_combat",
        workspace_root=workspace_dir,
        project_id="proj_game",
    )
    assert trace is not None
    ok, reason = passes_fast_filter(trace)
    assert ok is True
    assert reason in {"workflow_trace", "skill_guided_work", "grounded_human_correction"}
    assert any("combat.mdc" in s for s in trace.skills_and_rules_read)
    assert any("unity-demo/SKILL.md" in s for s in trace.skills_and_rules_read)
    assert any("unityMCP" in t for t in trace.tools_invoked)
    assert len(trace.human_corrections) >= 1
    # Verify absolute path and secret token were scrubbed!
    serialized = json.dumps(trace.as_prompt_dict(), ensure_ascii=False)
    assert secret_key not in serialized
    assert str(workspace_dir) not in serialized

    # Trivial chat must fail Stage 0 filter (zero LLM calls!)
    trivial = SessionWorkflowTrace(
        session_key="trivial_1",
        workspace_id="ws_combat",
        project_id="proj_game",
        agent_name="codex",
        occurred_at="",
        user_goal="hi",
        turn_count=1,
    )
    trivial_ok, trivial_reason = passes_fast_filter(trivial)
    assert trivial_ok is False
    assert trivial_reason == "low_signal_chat"

    # Now test deterministic anti-fluff gate in PlaybooksRouteEngine
    class _StubLLM:
        def __init__(self, responses: list[dict[str, Any]]) -> None:
            self.responses = list(responses)
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def distill(self, trace_dict: Any, existing_playbooks: Any) -> dict[str, Any]:
            idx = min(self.calls, len(self.responses) - 1)
            self.calls += 1
            return self.responses[idx]

    # Case A: LLM returns abstract fluff with NO concrete anchors -> deterministically REJECTED
    paths = ContextPaths(tmp_path / "sidecar_home", tmp_path / "team_home")
    sidecar = LocalSidecar(paths.root, paths.team_root)
    sidecar.setup_identity("gz2001", "Alice", "team_qz")

    fluff_engine = PlaybooksRouteEngine(
        sidecar.state,
        llm=_StubLLM(
            [
                {
                    "action": "create",
                    "kind": "workflow",
                    "title": "注重代码质量与沟通",
                    "summary": "开发前要仔细思考并保持沟通",
                    "when_to_use": "日常开发",
                    "skills_used": [],
                    "tools_used": [],
                    "touched_patterns": [],
                    "body_markdown": "## 建议\n写代码要注意质量，多沟通，多测试，写出优雅的代码。",
                    "grounding_check": {
                        "concrete_anchors": [],
                        "why_non_generic": "很重要",
                    },
                }
            ]
        ),
    )
    action, normalized, gate_reason = fluff_engine._validate_distilled_output(
        fluff_engine.llm.distill({}, []),
        trace,
        set(),
    )
    assert action == "skip"
    assert normalized is None
    assert gate_reason == "rejected_missing_concrete_anchors"

    # Case B: LLM returns concrete grounded playbook -> ACCEPTED
    good_payload = {
        "action": "create",
        "kind": "workflow",
        "title": "Unity 战斗技能 Demo 导表与场景验证流程",
        "summary": "修改 Excel 后运行 ExportCombatConfig.py 导表，再调用 unityMCP:manage_scene 验证",
        "when_to_use": "需要制作战斗技能数值 Demo 或修改技能配置时",
        "skills_used": ["skills/unity-demo/SKILL.md"],
        "tools_used": ["unityMCP:manage_scene", "Tools/ExportCombatConfig.py"],
        "touched_patterns": ["Assets/Scripts/Combat/**"],
        "tags": ["unity", "combat", "demo"],
        "body_markdown": (
            "## 适用场景\n修改战斗技能表并搭建 Demo 时。\n\n"
            "## 标准流程\n1. 阅读 `.cursor/rules/combat.mdc`。\n"
            "2. 禁止直接修改生成的 json，先改 Excel 再运行 `Tools/ExportCombatConfig.py`。\n"
            "3. 调用 `unityMCP:manage_scene` 加载 `CombatSandbox` 验证。\n"
        ),
        "grounding_check": {
            "concrete_anchors": [
                ".cursor/rules/combat.mdc",
                "Tools/ExportCombatConfig.py",
                "unityMCP:manage_scene",
            ],
            "why_non_generic": "绑定本项目 combat.mdc 规范、导表脚本与 Unity 场景工具链。",
        },
    }
    action2, normalized2, gate_reason2 = fluff_engine._validate_distilled_output(
        good_payload,
        trace,
        set(),
    )
    assert action2 == "create"
    assert normalized2 is not None
    assert gate_reason2 == "grounded_playbook"
    assert "Tools/ExportCombatConfig.py" in normalized2["tools_used"]


# ---------------------------------------------------------------------------
# 4. End-to-End Broker HTTP + Plane Isolation + MCP v2 (9 tools)
# ---------------------------------------------------------------------------


def test_broker_http_playbooks_designs_planes_and_mcp_v2(tmp_path: Path) -> None:
    team_home = tmp_path / "team-broker"
    server = make_broker_server("127.0.0.1", 0, team_home, "test-token")
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        base_url = f"http://127.0.0.1:{port}"
        alice_home = tmp_path / "alice-home"
        bob_home = tmp_path / "bob-home"

        # Configure two local sidecars pointing to the same live central Broker
        for home_dir, uid, name in (
            (alice_home, "gz3001", "Alice"),
            (bob_home, "gz3002", "Bob"),
        ):
            home_dir.mkdir(parents=True, exist_ok=True)
            (home_dir / "config.json").write_text(
                json.dumps(
                    {
                        "central": {
                            "enabled": True,
                            "url": base_url,
                            "token": "test-token",
                        }
                    }
                ),
                encoding="utf-8",
            )

        alice_sc = LocalSidecar(alice_home, team_home)
        bob_sc = LocalSidecar(bob_home, team_home)
        alice_sc.setup_identity("gz3001", "Alice", "team_qz")
        bob_sc.setup_identity("gz3002", "Bob", "team_qz")

        # Create a shared project workspace for both Alice and Bob
        ws_dir = tmp_path / "proj_shared"
        ws_dir.mkdir(parents=True)
        alice_sc.setup_workspace(
            workspace_path=str(ws_dir),
            user_id="gz3001",
            team_id="team_qz",
            workspace_id="proj_shared",
            confirmed_by_user=True,
        )
        alice_sc.create_public_project_view(
            str(ws_dir),
            project_id="proj_shared",
            display_name="Shared Game",
            confirmed_by_user=True,
        )
        bob_sc.setup_workspace(
            workspace_path=str(ws_dir),
            user_id="gz3002",
            team_id="team_qz",
            workspace_id="proj_shared",
            confirmed_by_user=True,
        )

        # Enable Alice's playbook distillation & sharing
        alice_sc.set_personal_permissions(distill_enabled=True, confirmed_by_user=True)

        # Verify MCP v2 exposes EXACTLY 10 lean tools (no query_project_progress / update_project_progress)
        assert len(V2_TOOL_NAMES) == 10
        assert "query_project_progress" not in V2_TOOL_NAMES
        assert "update_project_progress" not in V2_TOOL_NAMES

        alice_tools, _, _, _ = build_v2_tools(lambda: alice_sc)
        bob_tools, _, _, _ = build_v2_tools(lambda: bob_sc)
        assert set(alice_tools.keys()) == set(V2_TOOL_NAMES)

        # Alice creates a playbook via MCP manage_my_methods
        created = alice_tools["manage_my_methods"](
            action="create",
            title="策划制作新道具 Demo 流程",
            summary="先配置 ItemTable.xlsx 再跑 ExportItemTool 并用 unityMCP 预览",
            kind="workflow",
            visibility="project",
            skills_used=["item-demo-skill"],
            tools_used=["unityMCP:manage_prefabs", "Tools/ExportItemTool.py"],
            touched_patterns=["Assets/Config/Item/**"],
            text=(
                "## 适用场景\n策划新增道具 Demo 时。\n\n"
                "## 步骤\n1. 编辑 ItemTable.xlsx。\n2. 运行 Tools/ExportItemTool.py。\n3. 用 unityMCP:manage_prefabs 检查挂点。\n"
            ),
            workspace_path=str(ws_dir),
        )
        assert created["status"] == "ok"
        pb_id = created.get("playbook_id") or created["playbook"]["id"]
        assert (team_home / "playbooks").is_dir()
        assert any((team_home / "playbooks").rglob(f"*{pb_id}.md"))

        # Bob calls consult_context WITHOUT member_id -> automatically discovers Alice's playbook!
        consulted = bob_tools["consult_context"](
            goal="我要做一个新道具 Demo，不知道怎么导表和预览 prefab",
            workspace_path=str(ws_dir),
        )
        playbooks_hits = consulted.get("team_playbooks") or []
        assert any(item.get("playbook_id") == pb_id for item in playbooks_hits)

        # Bob calls read_context(resource_id=pb_id) -> gets full Markdown body
        read_res = bob_tools["read_context"](
            resource_id=pb_id,
            operation="full_text",
            workspace_path=str(ws_dir),
        )
        assert read_res["status"] == "ok"
        assert "ExportItemTool.py" in read_res["content"]

        # Central Designs MD-first CRUD over HTTP
        design_up = alice_sc.team.upsert_design(
            {
                "canonical_resource_id": "des_inventory_v4",
                "title": "背包系统数据结构演进",
                "project_id": "proj_shared",
                "summary": "记录背包扩容与堆叠策略演进",
                "body": "# 背包系统数据结构演进\n\n采用分桶槽位设计。\n",
            }
        )
        assert design_up["status"] == "ok"
        assert any((team_home / "designs").rglob("*des_inventory_v4.md"))

        # Register Alice as team admin on broker host
        (team_home / "users").mkdir(parents=True, exist_ok=True)
        (team_home / "users" / "admins.json").write_text(
            json.dumps({"team_admin_user_ids": ["gz3001"]}),
            encoding="utf-8",
        )

        # Central Plane Manager: status, reindex, reset(playbooks) preserves identity & designs!
        planes_before = alice_sc.admin_planes_status()
        assert planes_before["status"] == "ok"
        assert planes_before["planes"]["identity"]["protected"] is True
        assert planes_before["planes"]["playbooks"]["doc_count"] >= 1
        assert planes_before["planes"]["designs"]["doc_count"] >= 1

        # Non-admin Bob CANNOT reset business planes
        bob_try = bob_sc.admin_planes_reset(plane="playbooks", confirmed=True)
        assert bob_try["status"] == "forbidden"

        # Even admin Alice CANNOT reset protected identity plane!
        try_identity = alice_sc.admin_planes_reset(plane="identity", confirmed=True)
        assert try_identity["status"] == "forbidden"

        # Reset ONLY playbooks plane -> designs & identity remain intact!
        reset_pb = alice_sc.admin_planes_reset(plane="playbooks", confirmed=True)
        assert reset_pb["status"] == "ok"
        planes_after = alice_sc.admin_planes_status()
        assert planes_after["planes"]["playbooks"]["doc_count"] == 0
        assert planes_after["planes"]["designs"]["doc_count"] >= 1
        # Identity endpoints still work (Alice can still call authenticated endpoints!)
        assert (team_home / "authenticated-endpoints.json").is_file()
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 5. Cutover / Migration Script (scripts/cutover_v4_storage.py)
# ---------------------------------------------------------------------------


def test_cutover_v4_storage_script_preserves_identity_and_migrates_designs(
    tmp_path: Path,
) -> None:
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import cutover_v4_storage as cutover

    team_home = tmp_path / "team-broker"
    team_home.mkdir(parents=True)

    # Protected identity files
    (team_home / "authenticated-endpoints.json").write_text(
        json.dumps({"endpoints": {"ep_1": {"user_id": "gz1001"}}}),
        encoding="utf-8",
    )
    (team_home / "users").mkdir()
    (team_home / "users" / "gz1001.json").write_text('{"user_id": "gz1001"}', encoding="utf-8")
    (team_home / "projects").mkdir()
    (team_home / "projects" / "proj_qz.json").write_text('{"project_id": "proj_qz"}', encoding="utf-8")
    (team_home / "scopes").mkdir()
    (team_home / "scopes" / "project__proj_qz.json").write_text('{"scope_id": "proj_qz"}', encoding="utf-8")

    # Route 1 artifact-registry (must be preserved!)
    (team_home / "artifact-registry").mkdir()
    (team_home / "artifact-registry" / "index.sqlite3").write_bytes(b"SQLITE_ROUTE1_DATA")

    # Legacy active design_thinking resource (MUST be migrated to designs/*.md!)
    design_dir = team_home / "resources" / "generated" / "des_combat_arch_01"
    (design_dir / "revisions").mkdir(parents=True)
    (design_dir / "manifest.json").write_text(
        json.dumps(
            {
                "canonical_resource_id": "des_combat_arch_01",
                "route_scope": "design_thinking",
                "resource_type": "design_evolution",
                "canonical_name": "战斗技能系统架构演进",
                "summary": "记录技能管线从单帧切换为 Timeline 驱动的取舍",
                "project_id": "proj_qz",
                "governed_scope_type": "project",
                "governed_scope_id": "proj_qz",
                "governed_scope_ref": "project:proj_qz",
                "owner_user_id": "gz1001",
                "lifecycle_status": "active",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (design_dir / "heads.json").write_text(
        json.dumps(
            {
                "latest_shared": {
                    "grant_1": {"revision": 2, "content_hash": "sha256:abcdef1234"}
                }
            }
        ),
        encoding="utf-8",
    )
    (design_dir / "revisions" / "2-abcdef1234.md").write_text(
        "# 战斗技能系统架构演进\n\n最终选用 Timeline 管线，原因：支持策划热更预览。\n",
        encoding="utf-8",
    )

    # Legacy user_distillation resource (MUST be dropped, NOT migrated!)
    ud_dir = team_home / "resources" / "generated" / "ud_old_fluff_01"
    (ud_dir / "revisions").mkdir(parents=True)
    (ud_dir / "manifest.json").write_text(
        json.dumps(
            {
                "canonical_resource_id": "ud_old_fluff_01",
                "route_scope": "user_distillation",
                "title": "旧版空洞个人蒸馏卡片",
                "lifecycle_status": "active",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Legacy retired planes to be dropped
    (team_home / "public-project-work").mkdir()
    (team_home / "public-project-work" / "work.sqlite3").write_bytes(b"OLD_WORK")
    (team_home / "work-intents").mkdir()
    (team_home / "work-intents" / "intents.sqlite3").write_bytes(b"OLD_INTENTS")
    (team_home / "commits").mkdir()
    (team_home / "commits" / "wal.json").write_text("{}", encoding="utf-8")
    (team_home / "indexes").mkdir()
    (team_home / "indexes" / "old.sqlite3").write_bytes(b"OLD_INDEX")

    # 1. Dry-run must NOT mutate disk
    dry = cutover.run_cutover_v4(team_home, apply=False)
    assert dry["status"] == "dry_run"
    assert dry["designs_discovered"] == 1
    assert (team_home / "public-project-work").exists()
    assert not (team_home / "designs").exists()

    # 2. Apply cutover
    applied = cutover.run_cutover_v4(team_home, apply=True)
    assert applied["status"] == "ok"
    assert Path(applied["backup_path"]).is_dir()
    assert len(applied["designs_migrated"]) == 1
    assert applied["designs_migrated"][0]["canonical_resource_id"] == "des_combat_arch_01"

    # Protected identity & Route 1 artifacts MUST still exist untouched
    assert (team_home / "authenticated-endpoints.json").is_file()
    assert (team_home / "users" / "gz1001.json").is_file()
    assert (team_home / "projects" / "proj_qz.json").is_file()
    assert (team_home / "scopes" / "project__proj_qz.json").is_file()
    assert (team_home / "artifact-registry" / "index.sqlite3").read_bytes() == b"SQLITE_ROUTE1_DATA"

    # Retired legacy dirs MUST be gone
    assert not (team_home / "resources" / "generated").exists()
    assert not (team_home / "public-project-work").exists()
    assert not (team_home / "work-intents").exists()
    assert not (team_home / "commits").exists()
    assert not (team_home / "indexes").exists()

    # Migrated design MUST be readable by CentralDesignVaultRepository!
    repo = CentralDesignVaultRepository(ContextPaths(tmp_path, team_home))
    migrated_doc = repo.vault.get("des_combat_arch_01")
    assert migrated_doc is not None
    assert "Timeline 管线" in migrated_doc.body
    assert migrated_doc.frontmatter["project_id"] == "proj_qz"
    # Old user_distillation card was NOT migrated
    assert repo.vault.get("ud_old_fluff_01") is None
    # Playbooks vault initialized
    assert (team_home / "playbooks" / "_index.sqlite3").is_file()


def test_trace_extractor_parses_antigravity_and_codex_shell_skills(tmp_path: Path) -> None:
    ws_root = tmp_path / "qz_luaworkspace"
    ws_root.mkdir()

    # 1. Antigravity transcript.jsonl format (USER_INPUT + PLANNER_RESPONSE with JSON-quoted args)
    ag_log = tmp_path / "transcript.jsonl"
    ag_records = [
        {
            "type": "USER_INPUT",
            "created_at": "2026-12-28T10:00:00+08:00",
            "content": "<USER_REQUEST>\n实现收纳大师词缀并导表验收\n</USER_REQUEST>\n<ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>",
        },
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-28T10:01:00+08:00",
            "content": "先读配置指南再导表",
            "tool_calls": [
                {"name": "update_focus", "args": {"focus": "\"reading\""}},
                {
                    "name": "read_file",
                    "args": {"Path": json.dumps(str(ws_root / ".agents/skills/g119-config-guide/SKILL.md"))},
                },
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": json.dumps(
                            "python -X utf8 .agents/skills/g119-config-guide/scripts/dump_xlsx.py ../qz_config/Skill.xlsx"
                        )
                    },
                },
                {
                    "name": "edit_file",
                    "args": {"Path": json.dumps(str(ws_root / "code/qz_pub/core/StorageMasterMod.lua"))},
                },
            ],
        },
        {
            "type": "USER_INPUT",
            "created_at": "2026-12-28T10:05:00+08:00",
            "content": "<USER_REQUEST>\n不要新写提示，直接复用无敌提示，测试通过了\n</USER_REQUEST>",
        },
    ]
    ag_log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in ag_records), encoding="utf-8")
    ag_trace = extract_trace_from_jsonl(
        ag_log,
        agent_name="antigravity",
        workspace_id="qz_luaworkspace",
        project_id="proj_qz",
        workspace_root=ws_root,
    )
    assert ag_trace is not None
    assert "实现收纳大师词缀并导表验收" in ag_trace.user_goal
    assert "ADDITIONAL_METADATA" not in ag_trace.user_goal
    assert ".agents/skills/g119-config-guide/SKILL.md" in ag_trace.skills_and_rules_read
    assert any("dump_xlsx.py" in t for t in ag_trace.tools_invoked)
    assert not any("update_focus" in t for t in ag_trace.tools_invoked)
    assert "code/qz_pub/core/*.lua" in ag_trace.touched_patterns
    assert len(ag_trace.human_corrections) == 1
    assert passes_fast_filter(ag_trace)[0] is True

    # 2. Codex transcript with AGENTS.md bootstrap boilerplate + PowerShell Get-Content skill reads
    codex_log = tmp_path / "rollout-codex.jsonl"
    codex_records = [
        {
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "# AGENTS.md instructions for F:\\ws\n不要修改公共目录"}],
            }
        },
        {
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "<environment_context><cwd>F:\\ws</cwd></environment_context>"}],
            }
        },
        {
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "修复衣柜武器同步穿帮问题，直接运行本地不要跑沙箱"}],
            }
        },
        {
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "arguments": json.dumps(
                    {"cmd": "Get-Content -LiteralPath '.agents/rules/lua-ui-low-gc.mdc','.agents/skills/g119-gameclient-mcp/SKILL.md'"}
                ),
            }
        },
        {
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "arguments": json.dumps(
                    {"cmd": "python3.13 .agents/skills/g119-gameclient-mcp/scripts/ensure_qa_repo.py ensure"}
                ),
            }
        },
    ]
    codex_log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in codex_records), encoding="utf-8")
    cx_trace = extract_trace_from_jsonl(
        codex_log,
        agent_name="codex",
        workspace_id="qz_luaworkspace",
        project_id="proj_qz",
        workspace_root=ws_root,
    )
    assert cx_trace is not None
    assert cx_trace.user_goal.startswith("修复衣柜武器同步穿帮问题")
    assert "AGENTS.md instructions" not in cx_trace.user_goal
    assert ".agents/rules/lua-ui-low-gc.mdc" in cx_trace.skills_and_rules_read
    assert ".agents/skills/g119-gameclient-mcp/SKILL.md" in cx_trace.skills_and_rules_read
    assert any("ensure_qa_repo.py" in t for t in cx_trace.tools_invoked)
    assert not any("Get-Content" in t for t in cx_trace.tools_invoked)


def test_cross_session_recurrence_separates_habits_from_one_off_features() -> None:
    from shared_context.plugin.playbooks.llm import summarize_cross_session_recurrence

    t1 = SessionWorkflowTrace(
        session_key="s1",
        workspace_id="qz_luaworkspace",
        project_id="qz_luaworkspace",
        agent_name="antigravity",
        occurred_at="2026-12-27T10:00:00+08:00",
        user_goal="实现收纳大师",
        skills_and_rules_read=[
            ".codemaker/skills/ai-code-review/references/rules-general.md",
            ".agents/skills/g119-config-guide/SKILL.md",
            ".agents/skills/one-off-skill-a/SKILL.md",
        ],
        tools_invoked=[
            "cmd:popo-cli popo doc_get_doc_detail docId=111",
            "cmd:python -X utf8 tools/logtool/main.py cli -k foo",
        ],
    )
    t2 = SessionWorkflowTrace(
        session_key="s2",
        workspace_id="qz_luaworkspace",
        project_id="qz_luaworkspace",
        agent_name="codex",
        occurred_at="2026-12-28T10:00:00+08:00",
        user_goal="实现 Running Man",
        skills_and_rules_read=[
            ".codemaker/skills/ai-code-review/references/rules-general.md",
            ".agents/skills/g119-config-guide/SKILL.md",
            ".agents/skills/one-off-skill-b/SKILL.md",
        ],
        tools_invoked=[
            "cmd:popo-cli popo doc_get_doc_detail docId=222",
            "cmd:python -X utf8 tools/logtool/main.py cli -k bar",
        ],
    )
    rec = summarize_cross_session_recurrence([t1, t2])
    assert rec["session_count"] == 2
    rec_skills = {x["skill"]: x["sessions"] for x in rec["recurring_skills_2plus"]}
    assert rec_skills == {
        ".codemaker/skills/ai-code-review/references/rules-general.md": 2,
        ".agents/skills/g119-config-guide/SKILL.md": 2,
    }
    rec_tools = {x["tool"]: x["sessions"] for x in rec["recurring_tools_2plus"]}
    assert rec_tools["cmd:popo-cli popo doc_get_doc_detail"] == 2
    assert rec_tools["cmd:python tools/logtool/main.py cli"] == 2


def test_playbook_local_availability_precheck_without_leaking_paths(tmp_path: Path) -> None:
    from shared_context.plugin.playbooks.engine import check_playbook_local_availability

    parent = tmp_path / "projects"
    ws = parent / "qz_luaworkspace"
    sibling = parent / "qz_config" / "config"
    fake_home = tmp_path / "fake_user_home"

    (ws / ".agents" / "skills" / "g119-config-guide").mkdir(parents=True)
    (ws / ".agents" / "skills" / "g119-config-guide" / "SKILL.md").write_text("# guide", encoding="utf-8")
    sibling.mkdir(parents=True)
    (sibling / "AGENTS.md").write_text("# cfg", encoding="utf-8")
    (fake_home / ".agents" / "skills" / "popo-doc").mkdir(parents=True)
    (fake_home / ".agents" / "skills" / "popo-doc" / "SKILL.md").write_text("# popo", encoding="utf-8")

    playbook = {
        "skills_used": [
            ".agents/skills/g119-config-guide/SKILL.md",
            "qz_config/config/AGENTS.md",
            ".agents/skills/popo-doc/SKILL.md",
            ".agents/skills/missing-private-tool/SKILL.md",
            "../outside/secret.md",
        ]
    }
    report = check_playbook_local_availability(
        playbook,
        workspace_root=ws,
        user_home=fake_home,
    )
    assert report["execution_boundary"] == "local_machine_only"
    assert report["all_available_locally"] is False
    avail_map = {item["ref"]: item["location"] for item in report["available_locally"]}
    assert avail_map == {
        ".agents/skills/g119-config-guide/SKILL.md": "workspace",
        "qz_config/config/AGENTS.md": "sibling_repo",
        ".agents/skills/popo-doc/SKILL.md": "user_global",
    }
    assert ".agents/skills/missing-private-tool/SKILL.md" in report["missing_locally"]
    assert "../outside/secret.md" in report["missing_locally"]
    assert "consult_context" in report["ai_guidance"]
    # Must never leak absolute machine paths
    serialized = json.dumps(report, ensure_ascii=False)
    assert str(tmp_path) not in serialized
    assert str(fake_home) not in serialized


def test_playbook_update_never_wipes_existing_rules_or_downgrades_confirmed(
    tmp_path: Path,
) -> None:
    from shared_context.plugin.playbooks.engine import _merge_update_preserving_existing

    existing = {
        "id": "pb_994da4a0fe88",
        "title": "Lua 改动自审、实机日志复现与分工验收",
        "status": "confirmed",
        "visibility": "team",
        "skills_used": [
            ".codemaker/skills/ai-code-review/references/rules-general.md",
            ".agents/rules/lua-ui-low-gc.mdc",
            ".codemaker/skills/game-log-search/SKILL.md",
        ],
        "tools_used": ["code/qz_server/reload/luac.exe", "code/qz_server/reload/lua.exe"],
        "triggers": ["实现完按 rules-general.md 自审"],
        "touched_patterns": ["code/qz_pub/core/*.lua"],
        "body": (
            "### 1. 实现后按指定规则自审\n"
            "加载 ai-code-review 和 references/rules-general.md，UI 逻辑结合 lua-ui-low-gc.mdc。\n\n"
            "### 2. 用项目 Lua 跑新旧路径\n"
            "执行 code/qz_server/reload/luac.exe -p 和单测。"
        ),
    }
    # Simulate an LLM update from a later batch that forgot rules-general.md and sent draft
    destructive_update = {
        "id": "pb_994da4a0fe88",
        "title": "Lua 公共模块自审与联合复现",
        "status": "draft",
        "visibility": "project",
        "skills_used": [
            ".agents/skills/g119-project-diagnostics/SKILL.md",
            ".codemaker/skills/modprint-log-editing/SKILL.md",
        ],
        "tools_used": ["python tools/logtool/main.py"],
        "triggers": ["用户配合复现并让 AI 查日志"],
        "touched_patterns": ["code/qz_pub/protocols/*.lua"],
        "body": "### 先还原原有实现\n使用 g119-project-diagnostics 和 modprint-log-editing 加日志排查。",
    }
    merged = _merge_update_preserving_existing(destructive_update, existing)
    assert merged["status"] == "confirmed"
    assert merged["visibility"] == "team"
    assert merged["title"] == "Lua 改动自审、实机日志复现与分工验收"
    # Existing skills/tools MUST still be present alongside newly added ones
    assert ".codemaker/skills/ai-code-review/references/rules-general.md" in merged["skills_used"]
    assert ".agents/skills/g119-project-diagnostics/SKILL.md" in merged["skills_used"]
    assert "code/qz_server/reload/luac.exe" in merged["tools_used"]
    assert "python tools/logtool/main.py" in merged["tools_used"]
    # Existing body MUST be preserved intact while appending novel points
    assert "rules-general.md" in merged["body"]
    assert "lua-ui-low-gc.mdc" in merged["body"]
    assert "g119-project-diagnostics" in merged["body"]

    # Central defense-in-depth: upsert must NEVER downgrade confirmed -> draft
    paths = ContextPaths(tmp_path / "home", tmp_path / "team-broker")
    scopes = _FakeScopeDirectory({"gz1001": {"proj_game"}})
    svc = CentralPlaybooksService(paths, scope_directory=scopes)
    alice = AuthenticatedPrincipal(user_id="gz1001", team_id="team_qz", endpoint_id="ep_alice")
    created = svc.upsert(
        alice,
        {
            "id": "pb_confirm_guard",
            "project_id": "proj_game",
            "title": "已确认流程",
            "status": "confirmed",
            "body": "## 步骤\n保留我",
        },
    )
    assert created["playbook"]["status"] == "confirmed"
    updated = svc.upsert(
        alice,
        {
            "id": "pb_confirm_guard",
            "project_id": "proj_game",
            "title": "已确认流程",
            "status": "draft",
            "body": "## 步骤\n保留我\n\n## 补充\n新增步骤",
        },
    )
    assert updated["playbook"]["status"] == "confirmed"
