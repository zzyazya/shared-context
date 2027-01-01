from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from helpers import make_project, start_broker, stop_server, write_runtime_config
from shared_context.central.broker import TeamBroker
from shared_context.contracts.governance import AuthenticatedPrincipal
from shared_context.contracts.models import Identity
from shared_context.mcp.tools_v2 import build_v2_tools
from shared_context.plugin.desktop_api import DesktopControlApi
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.state import repo_fingerprint_for_path, repo_fingerprints_for_path


def _init_git_origin(repo_dir: Path, origin_url: str) -> None:
    git_dir = repo_dir / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / "config").write_text(
        f'[core]\n\trepositoryformatversion = 0\n[remote "origin"]\n\turl = {origin_url}\n',
        encoding="utf-8",
    )


def test_enable_workspace_via_mcp_never_uses_member_name_as_project_name(tmp_path: Path) -> None:
    project_dir = make_project(tmp_path, "qz_unity_chengxu")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    registry, _descs, _schemas, _ann = build_v2_tools(lambda: sidecar)

    setup_tool = registry["shared_context_setup"]
    res = setup_tool(
        action="enable_workspace",
        workspace_path=str(project_dir),
        user_id="gz0009",
        display_name="叶长辉",
        job_title="程序-Unity客户端",
        confirmed_by_user=True,
    )

    assert res["status"] == "ready"
    identity = sidecar.state.get_identity()
    assert identity is not None
    assert identity.user_id == "gz0009"
    assert identity.display_name == "叶长辉"

    ws = sidecar.state.find_workspace(workspace_path=project_dir, exact=True)
    assert ws is not None
    assert ws.display_name == "qz_unity_chengxu"
    assert ws.display_name != "叶长辉"


def test_setup_workspace_direct_guard_blocks_member_display_name_leak(tmp_path: Path) -> None:
    project_dir = make_project(tmp_path, "qz_unity_chengxu")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz0009", display_name="叶长辉", job_title="程序")

    res = sidecar.setup_workspace(
        workspace_path=str(project_dir),
        display_name="叶长辉",
        confirmed_by_user=True,
    )
    assert res["status"] == "ready"
    assert res["workspace"]["display_name"] == "qz_unity_chengxu"


def test_normalized_git_origin_merges_distinct_local_folder_names_into_one_project(tmp_path: Path) -> None:
    (tmp_path / "pc_a").mkdir(parents=True, exist_ok=True)
    (tmp_path / "pc_b").mkdir(parents=True, exist_ok=True)
    repo_a = make_project(tmp_path / "pc_a", "qz_unity_chengxu")
    repo_b = make_project(tmp_path / "pc_b", "qz_unity")
    _init_git_origin(repo_a, "https://alice@git.corp.example.com/game/QZ_Unity.git")
    _init_git_origin(repo_b, "git@git.corp.example.com:game/qz_unity")

    fps_a = repo_fingerprints_for_path(repo_a)
    fps_b = repo_fingerprints_for_path(repo_b)
    assert repo_fingerprint_for_path(repo_a) == repo_fingerprint_for_path(repo_b)
    assert fps_a[0] == fps_b[0]

    broker = TeamBroker(tmp_path / "team")
    alice = AuthenticatedPrincipal("gz0003", "ep-alice", "team-1")
    bob = AuthenticatedPrincipal("gz0009", "ep-bob", "team-1")

    first = broker.project_service.ensure_workspace_project(
        alice,
        workspace_id="qz_unity_chengxu",
        display_name="qz_unity_chengxu",
        repo_fingerprints=fps_a,
    )
    second = broker.project_service.ensure_workspace_project(
        bob,
        workspace_id="qz_unity",
        display_name="qz_unity",
        repo_fingerprints=fps_b,
    )

    assert first["status"] == "ok"
    assert second["status"] == "ok"
    assert second["project"]["project_id"] == "qz_unity_chengxu"
    assert "qz_unity" in second["project"]["workspace_ids"]
    assert len(broker.list_projects()) == 1


def test_project_governance_permissions_host_admin_and_owner_only(tmp_path: Path) -> None:
    broker = TeamBroker(tmp_path / "team")
    admin_p = AuthenticatedPrincipal("gz0001", "ep-admin", "team-1")
    owner_p = AuthenticatedPrincipal("gz0009", "ep-owner", "team-1")
    other_p = AuthenticatedPrincipal("gz0002", "ep-other", "team-1")

    admin_id = Identity("gz0001", "ep-admin", team_id="team-1")
    owner_id = Identity("gz0009", "ep-owner", team_id="team-1")
    other_id = Identity("gz0002", "ep-other", team_id="team-1")

    broker.project_service.ensure_workspace_project(
        owner_p,
        workspace_id="qz_unity_chengxu",
        display_name="叶长辉",
        access_mode="owner_only",
    )

    # Non-owner cannot see owner_only project and cannot modify it.
    other_list = broker.project_service.list_for_management(other_p)
    assert other_list["is_admin"] is False
    assert [p["project_id"] for p in other_list["projects"]] == []

    denied = broker.update_project("qz_unity_chengxu", other_id, display_name="Hacked")
    assert denied["status"] == "forbidden"
    assert denied["reason"] == "project_manage_permission_required"

    # Owner can rename and archive/restore their own project.
    owner_list = broker.project_service.list_for_management(owner_p)
    assert owner_list["is_admin"] is False
    assert len(owner_list["projects"]) == 1
    assert owner_list["projects"][0]["can_manage"] is True
    assert owner_list["projects"][0]["access_mode"] == "owner_only"

    owner_rename = broker.update_project(
        "qz_unity_chengxu",
        owner_id,
        display_name="Unity程序主仓",
        access_mode="team",
        governance_state="public",
    )
    assert owner_rename["status"] == "ok"
    assert owner_rename["project"]["display_name"] == "Unity程序主仓"
    assert owner_rename["project"]["governance_state"] == "public"
    assert owner_rename["project"]["access_principals"] == ["team:team-1"]

    # Default host admin (gz0001) sees ALL projects and can modify anyone's project!
    admin_list = broker.project_service.list_for_management(admin_p)
    assert admin_list["is_admin"] is True
    assert admin_list["projects"][0]["can_manage"] is True

    archived = broker.update_project("qz_unity_chengxu", admin_id, status="archived")
    assert archived["status"] == "ok"
    assert archived["project"]["status"] == "archived"
    assert broker.project_service.list_authorized(other_p) == []
    # Admin still sees archived projects in management list and can restore.
    assert len(broker.project_service.list_for_management(admin_p)["projects"]) == 1
    restored = broker.update_project("qz_unity_chengxu", admin_id, status="active")
    assert restored["status"] == "ok"
    assert [p.project_id for p in broker.project_service.list_authorized(other_p)] == [
        "qz_unity_chengxu"
    ]


def test_http_merge_projects_migrates_vaults_and_desktop_api_roundtrip(tmp_path: Path) -> None:
    team_home = tmp_path / "team-broker"
    server = start_broker(team_home, token="secret-token")
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        # Configure gz0001 as explicit team admin on broker host
        governance = server.governance_control_plane  # type: ignore[attr-defined]
        broker = governance.broker
        assert broker is not None
        broker.store.write_json(broker.paths.team_admins, {"team_admin_user_ids": ["gz0001"]})

        # Admin sidecar (gz0001) + colleague sidecar (gz0002)
        (tmp_path / "admin_ws").mkdir(parents=True, exist_ok=True)
        (tmp_path / "colleague_ws").mkdir(parents=True, exist_ok=True)
        ws_main = make_project(tmp_path / "admin_ws", "qz_luaworkspace")
        ws_dup = make_project(tmp_path / "colleague_ws", "119")
        _init_git_origin(ws_dup, "https://git.corp.example.com/game/119_dup.git")

        home_admin = tmp_path / "home_admin"
        home_peer = tmp_path / "home_peer"
        write_runtime_config(home_admin, base_url, "secret-token")
        write_runtime_config(home_peer, base_url, "secret-token")

        admin_sidecar = LocalSidecar(home_admin, team_home)
        reg_admin = admin_sidecar.setup_identity("gz0001", display_name="张永安", team_id="team-1")
        assert reg_admin["status"] in {"ready", "ok"}
        admin_sidecar.refresh_identity_binding()
        assert admin_sidecar._register_owner_endpoint(admin_sidecar.state.require_identity())["status"] == "ok"

        peer_sidecar = LocalSidecar(home_peer, team_home)
        reg_peer = peer_sidecar.setup_identity("gz0002", display_name="测试同事", team_id="team-1")
        assert reg_peer["status"] in {"ready", "ok"}
        peer_sidecar.refresh_identity_binding()
        assert peer_sidecar._register_owner_endpoint(peer_sidecar.state.require_identity())["status"] == "ok"

        # Create two separate projects on broker
        assert admin_sidecar.team.ensure_workspace_project(
            workspace_id="qz_luaworkspace",
            display_name="qz_luaworkspace",
            aliases=[],
            repo_fingerprints=["repo_main_001"],
        )["status"] == "ok"
        assert peer_sidecar.team.ensure_workspace_project(
            workspace_id="119",
            display_name="119",
            aliases=[],
            repo_fingerprints=repo_fingerprints_for_path(ws_dup),
        )["status"] == "ok"

        # Seed a playbook under duplicate project "119" to verify vault migration on merge!
        governance.playbooks.vault.put(
            doc_id="pb_dup_001",
            rel_path="119/gz0002/demo__pb_dup_001.md",
            frontmatter={
                "id": "pb_dup_001",
                "project_id": "119",
                "owner_user_id": "gz0002",
                "kind": "workflow",
                "status": "confirmed",
                "visibility": "project",
                "title": "重复项目里的实战流程",
                "summary": "验证合并后自动迁移",
            },
            body="# 流程\n合并迁移测试。",
        )

        # Peer (non-admin) cannot merge into admin's project
        peer_api = DesktopControlApi(peer_sidecar)
        peer_denied = peer_api.team_projects_manage_action(
            {"action": "merge", "source_project_id": "119", "target_project_id": "qz_luaworkspace"}
        )
        assert peer_denied["status"] == "forbidden"

        # Admin uses DesktopControlApi to inspect, rename, and merge "119" -> "qz_luaworkspace"
        admin_sidecar.state.enable_workspace(ws_main, workspace_id="qz_luaworkspace", display_name="qz_luaworkspace")
        admin_api = DesktopControlApi(admin_sidecar)

        listed = admin_api.team_projects_manage()
        assert listed["status"] == "ok"
        assert listed["is_admin"] is True
        assert {p["project_id"] for p in listed["projects"]} == {"qz_luaworkspace", "119"}
        assert listed["workspace_bindings"][0]["matched_project_id"] == "qz_luaworkspace"

        merged = admin_api.team_projects_manage_action(
            {
                "action": "merge",
                "source_project_id": "119",
                "target_project_id": "qz_luaworkspace",
            }
        )
        assert merged["status"] == "ok"
        assert merged["source_project"]["status"] == "archived"
        assert "119" in merged["target_project"]["workspace_ids"]
        assert merged["migrated"].get("playbooks") == 1

        # Verify migrated playbook now lives under qz_luaworkspace!
        migrated_doc = governance.playbooks.vault.get("pb_dup_001")
        assert migrated_doc is not None
        assert migrated_doc.frontmatter["project_id"] == "qz_luaworkspace"
        assert migrated_doc.rel_path.startswith("qz_luaworkspace/")

        # Colleague's existing local workspace_id="119" now seamlessly resolves to qz_luaworkspace!
        re_ensured = peer_sidecar.team.ensure_workspace_project(
            workspace_id="119",
            display_name="119",
            aliases=[],
            repo_fingerprints=repo_fingerprints_for_path(ws_dup),
        )
        assert re_ensured["status"] == "ok"
        assert re_ensured["project"]["project_id"] == "qz_luaworkspace"

        # Bind a brand-new local workspace explicitly to qz_luaworkspace via DesktopControlApi
        ws_extra = make_project(tmp_path / "admin_ws", "my_local_alias")
        enabled_extra = admin_api.manage_workspaces(
            {
                "action": "enable",
                "workspace_path": str(ws_extra),
                "target_project_id": "qz_luaworkspace",
            }
        )
        assert enabled_extra["status"] == "ready"
        assert enabled_extra["project_binding"]["project"]["project_id"] == "qz_luaworkspace"
        assert "my_local_alias" in enabled_extra["project_binding"]["project"]["workspace_ids"]
    finally:
        stop_server(server)
