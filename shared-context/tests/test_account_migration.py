from __future__ import annotations

from pathlib import Path
import pytest

from helpers import make_project, start_broker, stop_server, write_runtime_config
from shared_context.contracts.identity import IdentityError, validate_user_id
from shared_context.plugin.desktop_api import DesktopControlApi
from shared_context.plugin.sidecar import LocalSidecar, user_context_query_target


def test_broadened_user_id_validation_and_reserved_words() -> None:
    assert validate_user_id("gz0001") == "gz0001"
    assert validate_user_id("Alice") == "alice"
    assert validate_user_id("Dev1024") == "dev1024"
    assert validate_user_id("2027") == "2027"
    assert validate_user_id("mod01a") == "mod01a"

    for bad in ("", "abc", "123", "a" * 33, "alice_01", "dev-1024", "张三01", "all", "admin", "team", "system", "user", "none"):
        with pytest.raises(IdentityError):
            validate_user_id(bad)

    assert user_context_query_target("查一下用户 gz1270 有什么项目") == "gz1270"
    assert user_context_query_target("查一下同事 alice 有哪些项目") == "alice"
    assert user_context_query_target("看一下 user:dev1024 的项目上下文") == "dev1024"
    # Must NOT treat generic English words as a user_id
    assert user_context_query_target("查一下 user 有什么 project") == ""


def test_end_to_end_central_and_local_account_migration_and_auto_heal(tmp_path: Path) -> None:
    team_home = tmp_path / "team-broker"
    server = start_broker(team_home, token="secret-token")
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        governance = server.governance_control_plane  # type: ignore[attr-defined]
        broker = governance.broker
        assert broker is not None
        broker.store.write_json(broker.paths.team_admins, {"team_admin_user_ids": ["gz0001"]})

        home_admin = tmp_path / "home_admin"
        home_peer = tmp_path / "home_peer"
        write_runtime_config(home_admin, base_url, "secret-token")
        write_runtime_config(home_peer, base_url, "secret-token")

        admin_sc = LocalSidecar(home_admin, team_home)
        assert admin_sc.setup_identity("gz0001", display_name="张永安", job_title="主程", team_id="team-1")["status"] in {"ready", "ok"}
        admin_sc.refresh_identity_binding()
        assert admin_sc._register_owner_endpoint(admin_sc.state.require_identity())["status"] == "ok"

        peer_sc = LocalSidecar(home_peer, team_home)
        assert peer_sc.setup_identity("gz0009", display_name="叶长辉", job_title="Unity程序", team_id="team-1")["status"] in {"ready", "ok"}
        peer_sc.refresh_identity_binding()
        assert peer_sc._register_owner_endpoint(peer_sc.state.require_identity())["status"] == "ok"

        # Seed central project owned by gz0009 (owner_only access)
        ws_dir = make_project(tmp_path, "qz_unity")
        peer_sc.state.enable_workspace(ws_dir, workspace_id="qz_unity", display_name="qz_unity")
        ensured = peer_sc.team.ensure_workspace_project(
            workspace_id="qz_unity",
            display_name="qz_unity",
            aliases=["qz_unity"],
            repo_fingerprints=["repo_unity_01"],
            access_mode="owner_only",
        )
        assert ensured["status"] == "ok"

        # Seed playbook + design owned by gz0009
        governance.playbooks.vault.put(
            doc_id="pb_mig_001",
            rel_path="qz_unity/gz0009/build_flow__pb_mig_001.md",
            frontmatter={
                "id": "pb_mig_001",
                "project_id": "qz_unity",
                "owner_user_id": "gz0009",
                "kind": "workflow",
                "status": "confirmed",
                "visibility": "project",
                "title": "Unity 构建流水线",
                "summary": "迁移测试流程",
            },
            body="# Steps\n1. Build.",
        )
        governance.designs.vault.put(
            doc_id="ds_mig_001",
            rel_path="qz_unity/gz0009/combat__ds_mig_001.md",
            frontmatter={
                "id": "ds_mig_001",
                "project_id": "qz_unity",
                "owner_user_id": "gz0009",
                "kind": "design_evolution",
                "status": "active",
                "visibility": "project",
                "title": "战斗技能状态机设计",
                "summary": "迁移测试设计",
            },
            body="# Combat\nDetails.",
        )

        # Enable personal distillation route permission for gz0009 (both local policy & central)
        peer_sc.set_personal_permissions(distill_enabled=True, confirmed_by_user=True)
        peer_principal = governance.endpoint_credentials.principal_for_registered_endpoint(
            peer_sc.state.require_identity().local_device_id
        )
        governance.playbooks.route_permissions.set_enabled(peer_principal, True)

        peer_api = DesktopControlApi(peer_sc)
        admin_api = DesktopControlApi(admin_sc)

        # 1. Non-admin cannot rename someone else's account
        forbidden = peer_api.rename_account({"target_user_id": "gz0001", "new_user_id": "hacked01"})
        assert forbidden["status"] == "forbidden"

        # 2. Cannot collide with an already-occupied account ID
        collision = peer_api.rename_account({"new_user_id": "gz0001"})
        assert collision["status"] == "conflict"
        assert collision["reason"] == "target_user_id_already_exists"

        # 3. Dry-run preview reports exact counts without modifying state
        preview = peer_api.rename_account({"new_user_id": "unitydev09", "dry_run": True})
        assert preview["status"] == "ok"
        assert preview["dry_run"] is True
        assert preview["preview"]["projects"] == 1
        assert preview["preview"]["playbooks"] == 1
        assert preview["preview"]["designs"] == 1
        assert peer_sc.state.require_identity().user_id == "gz0009"

        # 4. Self-rename gz0009 -> unitydev09 migrates ALL central & local data!
        renamed = peer_api.rename_account({"new_user_id": "unitydev09", "dry_run": False})
        assert renamed["status"] == "ok"
        assert renamed["new_user_id"] == "unitydev09"
        assert peer_sc.state.require_identity().user_id == "unitydev09"
        assert peer_sc.state.get_device().owner_user_id == "unitydev09"  # type: ignore[union-attr]

        # Verify central project, vaults, route permissions, and authenticated access
        proj = broker.registry.find_project("qz_unity")
        assert proj is not None
        assert proj.created_by == "unitydev09"
        assert [m.user_id for m in proj.maintainers] == ["unitydev09"]
        assert proj.access_principals == ["user:unitydev09"]

        pb_doc = governance.playbooks.vault.get("pb_mig_001")
        assert pb_doc is not None
        assert pb_doc.frontmatter["owner_user_id"] == "unitydev09"
        assert "/unitydev09/" in pb_doc.rel_path

        ds_doc = governance.designs.vault.get("ds_mig_001")
        assert ds_doc is not None
        assert ds_doc.frontmatter["owner_user_id"] == "unitydev09"
        assert "/unitydev09/" in ds_doc.rel_path

        assert governance.playbooks.route_permissions.is_enabled("unitydev09", "team-1") is True
        assert governance.playbooks.route_permissions.is_enabled("gz0009", "team-1") is False

        # Peer can continue querying managed projects seamlessly with new account ID!
        peer_managed = peer_api.team_projects_manage()
        assert peer_managed["status"] == "ok"
        assert peer_managed["viewer"] == "unitydev09"
        assert [p["project_id"] for p in peer_managed["projects"]] == ["qz_unity"]

        # 5. Host admin renames self gz0001 -> boss01 AND preserves admin rights!
        admin_renamed = admin_api.rename_account({"new_user_id": "boss01"})
        assert admin_renamed["status"] == "ok"
        assert admin_sc.state.require_identity().user_id == "boss01"
        assert broker.team_admin_user_ids() == ["boss01"]

        users_res = admin_api.account_users()
        assert users_res["status"] == "ok"
        assert users_res["is_admin"] is True
        assert {"boss01", "unitydev09"} <= {u["user_id"] for u in users_res["users"]}

        # 6. Admin renames colleague unitydev09 -> client09; colleague's PC auto-heals on next handshake!
        admin_mig = admin_api.rename_account({"target_user_id": "unitydev09", "new_user_id": "client09"})
        assert admin_mig["status"] == "ok"
        assert peer_sc.state.require_identity().user_id == "unitydev09"  # not yet synced on colleague PC

        # Colleague's PC next heartbeat/handshake automatically adopts client09!
        handshake = peer_sc._register_owner_endpoint(peer_sc.state.require_identity())
        assert handshake["status"] == "ok"
        assert handshake["canonical_user_id"] == "client09"
        assert peer_sc.state.require_identity().user_id == "client09"
        assert peer_sc.state.get_device().owner_user_id == "client09"  # type: ignore[union-attr]
    finally:
        stop_server(server)
