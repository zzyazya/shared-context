from __future__ import annotations

import json
from pathlib import Path

from helpers import make_project, start_broker, stop_server, write_runtime_config
from shared_context.mcp.tools_v2 import build_v2_tools
from shared_context.plugin.design_thinking.artifacts import is_draft_or_temp_design_document
from shared_context.plugin.sidecar import LocalSidecar


def test_draft_and_wip_design_document_noise_filter() -> None:
    assert is_draft_or_temp_design_document("docs/temp/new_skill.md", "# 技能") == "document_in_temp_or_draft_directory"
    assert is_draft_or_temp_design_document("docs/临时/战斗想法.md", "# 想法") == "document_in_temp_or_draft_directory"
    assert is_draft_or_temp_design_document("docs/[临时]技能方案.md", "# 技能") == "document_filename_marked_draft_or_wip"
    assert is_draft_or_temp_design_document("docs/combat_wip.md", "# 战斗") == "document_filename_marked_draft_or_wip"
    assert (
        is_draft_or_temp_design_document(
            "docs/combat/skill.md",
            "---\ntitle: 技能\nstatus: draft\n---\n# 技能方案",
        )
        == "document_frontmatter_status_draft"
    )
    assert (
        is_draft_or_temp_design_document("docs/combat/skill.md", "# [WIP] 技能冷却")
        == "document_heading_marked_draft_or_wip"
    )
    assert (
        is_draft_or_temp_design_document(
            "docs/combat/skill.md",
            "<!-- shared-context: ignore -->\n# 内部草稿",
        )
        == "document_explicitly_ignored_by_marker"
    )
    # Normal finalized design document must NOT be skipped
    assert (
        is_draft_or_temp_design_document(
            "docs/combat/skill_system.md",
            "---\ntitle: 技能系统设计\nstatus: active\n---\n# 技能系统设计\n正文内容。",
        )
        == ""
    )


def test_chat_curation_playbooks_owner_only_and_designs_collaborative_with_snapshots(tmp_path: Path) -> None:
    team_home = tmp_path / "team-broker"
    server = start_broker(team_home, token="secret-token")
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        governance = server.governance_control_plane  # type: ignore[attr-defined]
        broker = governance.broker
        assert broker is not None
        broker.store.write_json(broker.paths.team_admins, {"team_admin_user_ids": ["gz0001"]})

        ws_dir = make_project(tmp_path, "qz_game")

        def _make_member(name: str, user_id: str, display_name: str) -> tuple[LocalSidecar, dict]:
            home = tmp_path / f"home_{name}"
            write_runtime_config(home, base_url, "secret-token")
            sc = LocalSidecar(home, team_home)
            assert sc.setup_identity(user_id, display_name=display_name, team_id="team-1")["status"] in {"ready", "ok"}
            sc.refresh_identity_binding()
            assert sc._register_owner_endpoint(sc.state.require_identity())["status"] == "ok"
            sc.state.enable_workspace(ws_dir, workspace_id="qz_game", display_name="qz_game")
            registry, _descs, _schemas, _ann = build_v2_tools(lambda s=sc: s)
            return sc, registry

        alice_sc, alice_tools = _make_member("alice", "alice01", "Alice")
        bob_sc, bob_tools = _make_member("bob", "bob0002", "Bob")
        admin_sc, admin_tools = _make_member("admin", "gz0001", "Admin")

        # Ensure shared team project exists and everyone has synced scopes
        assert alice_sc.team.ensure_workspace_project(
            workspace_id="qz_game",
            display_name="qz_game",
            aliases=[],
            repo_fingerprints=["repo_qz_game"],
        )["status"] == "ok"
        for sc in (alice_sc, bob_sc, admin_sc):
            sc.governance_sync.sync_scopes(sc.state.require_identity())

        # ==============================================================
        # Part A: Playbooks — strict owner-only + append + confirmed delete
        # ==============================================================
        pb_created = alice_tools["manage_my_methods"](
            action="create",
            target="playbook",
            workspace_path=str(ws_dir),
            title="热更打包流程",
            summary="常规打包步骤",
            text="## 步骤\n1. 执行构建脚本",
            tools_used=["build_cli"],
            triggers=["热更打包"],
        )
        assert pb_created["status"] == "ok"
        pb_id = pb_created["playbook"]["id"]

        # Alice appends new steps non-destructively!
        pb_appended = alice_tools["manage_my_methods"](
            action="append",
            target="playbook",
            workspace_path=str(ws_dir),
            playbook_id=pb_id,
            text="2. 校验 SHA-256 并通知测试群",
            tools_used=["verify_sha"],
            triggers=["发包校验"],
            expected_revision=1,
        )
        assert pb_appended["status"] == "ok"
        assert "1. 执行构建脚本" in pb_appended["playbook"]["body"]
        assert "2. 校验 SHA-256 并通知测试群" in pb_appended["playbook"]["body"]
        assert set(pb_appended["playbook"]["tools_used"]) == {"build_cli", "verify_sha"}
        assert pb_appended["playbook"]["revision"] == 2

        # Bob CANNOT append, edit, or delete Alice's personal playbook!
        bob_pb_res = bob_tools["manage_my_methods"](
            action="append",
            target="playbook",
            workspace_path=str(ws_dir),
            playbook_id=pb_id,
            text="Bob 强行篡改",
        )
        assert bob_pb_res["status"] == "forbidden"
        assert "playbook_owner_required" in str(bob_pb_res.get("reason") or "")

        # Delete requires explicit confirmed_by_user=True
        unconfirmed_pb_del = alice_tools["manage_my_methods"](
            action="delete",
            target="playbook",
            playbook_id=pb_id,
            confirmed_by_user=False,
        )
        assert unconfirmed_pb_del["status"] == "confirmation_required"
        assert governance.playbooks.vault.get(pb_id) is not None

        confirmed_pb_del = alice_tools["manage_my_methods"](
            action="delete",
            target="playbook",
            playbook_id=pb_id,
            confirmed_by_user=True,
        )
        assert confirmed_pb_del["status"] == "ok"
        assert governance.playbooks.vault.get(pb_id) is None

        # ==============================================================
        # Part B: Designs — collaborative edit/append/archive + snapshots + layered delete
        # ==============================================================
        ds_created = alice_tools["manage_my_methods"](
            action="create",
            target="design",
            workspace_path=str(ws_dir),
            title="衣柜躲藏玩法设计",
            summary="玩家进入衣柜躲避怪物追击",
            text="### 一期方案\n- 交互｜无 → 点击衣柜进入隐蔽状态｜满足潜行体验",
            kind="product",
            triggers=["衣柜", "潜行"],
        )
        assert ds_created["status"] == "ok"
        ds_id = ds_created["design"]["id"]
        assert ds_created["design"]["owner_user_id"] == "alice01"
        assert ds_created["design"]["contributors"] == ["alice01"]

        # Teammate Bob collaboratively APPENDS phase-2 iteration to Alice's design!
        ds_bob_append = bob_tools["manage_my_methods"](
            action="append",
            target="design",
            workspace_path=str(ws_dir),
            playbook_id=ds_id,
            text="### 二期补充\n- 视野｜全黑 → 留门缝视角｜避免玩家找不到退出时机",
            summary="衣柜躲藏含门缝视角（二期迭代）",
            expected_revision=1,
        )
        assert ds_bob_append["status"] == "ok"
        assert "一期方案" in ds_bob_append["design"]["body"]
        assert "二期补充" in ds_bob_append["design"]["body"]
        assert ds_bob_append["design"]["owner_user_id"] == "alice01"  # original creator preserved
        assert ds_bob_append["design"]["last_edited_by"] == "bob0002"
        assert ds_bob_append["design"]["contributors"] == ["alice01", "bob0002"]
        assert ds_bob_append["design"]["revision"] == 2
        assert ds_bob_append["design"]["summary"] == "衣柜躲藏含门缝视角（二期迭代）"
        assert ds_bob_append["design"]["description"] == "衣柜躲藏含门缝视角（二期迭代）"

        # Snapshot of rev_0001 saved on disk, NOT polluting list_designs!
        assert "rev_0001.md" in governance.designs.list_revision_snapshots(ds_id)
        listed_designs = bob_tools["manage_my_methods"](
            action="list",
            target="design",
            workspace_path=str(ws_dir),
        )
        assert listed_designs["status"] == "ok"
        assert listed_designs["count"] == 1

        # Teammate Bob can archive (reversible!) & restore when a feature is temporarily cut
        bob_archived = bob_tools["manage_my_methods"](
            action="archive",
            target="design",
            workspace_path=str(ws_dir),
            playbook_id=ds_id,
        )
        assert bob_archived["status"] == "ok"
        assert bob_archived["design"]["lifecycle_status"] == "archived"

        bob_restored = bob_tools["manage_my_methods"](
            action="restore",
            target="design",
            workspace_path=str(ws_dir),
            playbook_id=ds_id,
        )
        assert bob_restored["status"] == "ok"
        assert bob_restored["design"]["lifecycle_status"] == "active"

        # Teammate Bob CANNOT physically delete Alice's design (even with confirmed_by_user=True)!
        bob_del = bob_tools["manage_my_methods"](
            action="delete",
            target="design",
            workspace_path=str(ws_dir),
            playbook_id=ds_id,
            confirmed_by_user=True,
        )
        assert bob_del["status"] == "forbidden"
        assert "design_delete_owner_or_maintainer_required" in str(bob_del.get("reason") or "")
        assert governance.designs.vault.get(ds_id) is not None

        # Host admin gz0001 CAN delete after confirmation, and pre-delete snapshot + audit are recorded!
        unconfirmed_admin_del = admin_tools["manage_my_methods"](
            action="delete",
            target="design",
            workspace_path=str(ws_dir),
            playbook_id=ds_id,
            confirmed_by_user=False,
        )
        assert unconfirmed_admin_del["status"] == "confirmation_required"

        confirmed_admin_del = admin_tools["manage_my_methods"](
            action="delete",
            target="design",
            workspace_path=str(ws_dir),
            playbook_id=ds_id,
            confirmed_by_user=True,
        )
        assert confirmed_admin_del["status"] == "ok"
        assert governance.designs.vault.get(ds_id) is None
        assert len(governance.designs.list_revision_snapshots(ds_id)) >= 2

        # Verify central audit log recorded playbook & design governance events
        audit_text = broker.paths.team_audit.read_text(encoding="utf-8")
        assert '"playbook_action"' in audit_text
        assert '"design_action"' in audit_text
        assert '"design_upsert"' in audit_text
    finally:
        stop_server(server)
