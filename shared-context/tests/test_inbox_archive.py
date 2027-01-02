from __future__ import annotations

from pathlib import Path

import pytest

from helpers import make_project, start_broker, stop_server, write_runtime_config
from shared_context.mcp.tools_v2 import build_v2_tools
from shared_context.plugin.desktop_api import DesktopControlApi
from shared_context.plugin.sidecar import LocalSidecar


def test_inbox_archive_per_user_isolation_batch_resolved_and_auto_unarchive_on_reply(
    tmp_path: Path,
) -> None:
    team_home = tmp_path / "team-broker"
    server = start_broker(team_home, token="arch-secret")
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        ws = make_project(tmp_path, "proj_arch")

        def _make_user(tag: str, uid: str, name: str) -> tuple[LocalSidecar, DesktopControlApi]:
            home = tmp_path / f"home_{tag}"
            write_runtime_config(home, base_url, "arch-secret")
            sc = LocalSidecar(home, team_home)
            assert sc.setup_identity(uid, display_name=name, job_title="程序", team_id="team-1")["status"] in {"ready", "ok"}
            sc.refresh_identity_binding()
            assert sc._register_owner_endpoint(sc.state.require_identity())["status"] == "ok"
            sc.state.enable_workspace(ws, workspace_id="proj_arch", display_name="proj_arch")
            return sc, DesktopControlApi(sc)

        alice, alice_api = _make_user("alice", "gz1001", "张永安")
        bob, bob_api = _make_user("bob", "gz1002", "叶长辉")
        carol, carol_api = _make_user("carol", "gz1003", "旁观者")

        assert alice.team.ensure_workspace_project(
            workspace_id="proj_arch",
            display_name="proj_arch",
            aliases=[],
            repo_fingerprints=["repo_arch"],
        )["status"] == "ok"

        alice_tools, *_ = build_v2_tools(lambda: alice)

        # Alice sends 2 handoffs to Bob
        def _send(title: str) -> str:
            res = alice_tools["handoff_work_intent"](
                action="handoff",
                workspace_path=str(ws),
                intent_type="general_intent",
                collaboration_mode="handoff",
                title=title,
                goal=f"目标：{title}",
                next_action=f"动作：{title}",
                recipients=["gz1002"],
                confirmed_by_user=True,
            )
            assert res["status"] == "ok", res
            return str(res["handoff_id"])

        hid1 = _send("待处理交接一")
        hid2 = _send("即将解决交接二")

        # Bob marks hid2 resolved
        assert bob_api.team_inbox_status({"handoff_id": hid2, "status": "resolved"})["status"] == "ok"

        # 1. Alice (sender) archives hid1 -> disappears from Alice active, appears in Alice archived
        arch1 = alice_api.team_inbox_archive({"handoff_id": hid1, "archived": True})
        assert arch1["status"] == "ok", arch1
        assert arch1["updated_count"] == 1

        alice_active = alice_api.handle_get("/desktop/team/inbox?direction=all&archived=active")
        assert alice_active["status"] == "ok"
        assert [i["handoff_id"] for i in alice_active["items"]] == [hid2]
        assert alice_active["archived_count"] == 1
        assert alice_active["direction_counts"]["sent"] == 1

        alice_archived = alice_api.handle_get("/desktop/team/inbox?direction=all&archived=archived")
        assert [i["handoff_id"] for i in alice_archived["items"]] == [hid1]
        assert alice_archived["items"][0]["archived"] is True

        # Detail endpoint also reflects archived=True for Alice and archived=False for Bob
        assert alice_api.team_handoff_detail(handoff_id=hid1)["archived"] is True
        assert bob_api.team_handoff_detail(handoff_id=hid1)["archived"] is False

        # 2. Per-user isolation: Bob still sees BOTH hid1 and hid2 in active inbox!
        bob_active = bob_api.handle_get("/desktop/team/inbox?direction=received&archived=active")
        assert {i["handoff_id"] for i in bob_active["items"]} == {hid1, hid2}
        assert bob_active["archived_count"] == 0
        assert bob_active["received_pending_count"] == 1

        # 3. Unauthorized third party (Carol) cannot archive Alice/Bob's handoff
        carol_res = carol_api.team_inbox_archive({"handoff_id": hid1, "archived": True})
        assert carol_res["status"] != "ok"

        # 4. Bob batch-archives all resolved items -> archives hid2 only, keeps pending hid1 active
        batch_res = bob_api.team_inbox_archive({"archive_resolved": True, "direction": "received"})
        assert batch_res["status"] == "ok", batch_res
        assert batch_res["handoff_ids"] == [hid2]
        bob_after_batch = bob_api.handle_get("/desktop/team/inbox?direction=received&archived=active")
        assert [i["handoff_id"] for i in bob_after_batch["items"]] == [hid1]
        assert bob_after_batch["archived_count"] == 1
        assert bob_after_batch["resolved_count"] == 0

        # 5. Bob replies to hid1 (which Alice had archived) -> auto-unarchives hid1 for Alice!
        rep_res = bob_api.team_inbox_reply(
            {"handoff_id": hid1, "summary": "我处理完了，补充说明如下"}
        )
        assert rep_res["status"] == "ok", rep_res
        alice_after_reply = alice_api.handle_get("/desktop/team/inbox?direction=all&archived=active")
        assert {i["handoff_id"] for i in alice_after_reply["items"]} == {hid1, hid2}
        assert alice_after_reply["archived_count"] == 0

        # 6. Manual unarchive restores Bob's hid2 back to active
        unarch_res = bob_api.team_inbox_archive({"handoff_id": hid2, "archived": False})
        assert unarch_res["status"] == "ok", unarch_res
        bob_final = bob_api.handle_get("/desktop/team/inbox?direction=received&archived=active")
        assert {i["handoff_id"] for i in bob_final["items"]} == {hid1, hid2}
        assert bob_final["archived_count"] == 0
    finally:
        stop_server(server)
