from __future__ import annotations

import threading
from pathlib import Path

from helpers import make_project, resource_ids, start_broker, stop_server, write_runtime_config
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.owner_endpoint import OwnerLocalSidecar


def test_owner_read_through_loads_by_resource_id_only(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker, broker_url = configured_broker(team)
    owner_server = make_sidecar_server("127.0.0.1", 0, owner_home, team, token="owner-token")
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    try:
        write_runtime_config(owner_home, broker_url, owner_url=f"http://127.0.0.1:{owner_server.server_port}", owner_token="owner-token")
        write_runtime_config(requester_home, broker_url)
        owner_server_thread = threading.Thread(target=owner_server.serve_forever, daemon=True)
        owner_server_thread.start()
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_ids = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))

        publish = owner.submit_context_resource(owner_ids[0], visibility="team", confirmed_by_user=True)
        listed = requester.recommend_context_resources(query="Chinese", workspace_path=str(requester_project))
        packed = requester.get_context_pack([publish["resource_id"]], task="读取团队能力", workspace_path=str(requester_project))
        direct_path_attempt = OwnerLocalSidecar(owner_home, team).read_resource_content(str(owner_project / "AGENTS.md"), "gz1002")
    finally:
        stop_server(owner_server)
        stop_server(broker)

    assert publish["status"] == "ok"
    assert publish["resource_id"] in resource_ids(listed)
    assert packed["loaded_resources"][0]["resource_id"] == publish["resource_id"]
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" in packed["pack"]
    assert direct_path_attempt.status in {"forbidden", "missing"}


def test_usage_side_can_search_and_read_without_enabled_current_workspace(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker, broker_url = configured_broker(team)
    owner_server = make_sidecar_server("127.0.0.1", 0, owner_home, team, token="owner-token")
    owner_project = make_project(tmp_path, "owner_project")
    private_project = tmp_path / "private_project"
    private_project.mkdir()
    try:
        write_runtime_config(owner_home, broker_url, owner_url=f"http://127.0.0.1:{owner_server.server_port}", owner_token="owner-token")
        write_runtime_config(requester_home, broker_url)
        owner_thread = threading.Thread(target=owner_server.serve_forever, daemon=True)
        owner_thread.start()
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_identity("gz1002", team_id="weiguang")
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)

        listed = requester.recommend_context_resources(query="Chinese", workspace_path=str(private_project))
        access = requester.check_context_access(published["resource_id"], workspace_path=str(private_project))
        packed = requester.get_context_pack([published["resource_id"]], task="未启用项目里读取团队能力", workspace_path=str(private_project))
        searched = requester.read_context_resource(
            published["resource_id"],
            operation="search",
            query="UNIQUE_FULL_BODY",
            workspace_path=str(private_project),
        )
    finally:
        stop_server(owner_server)
        stop_server(broker)

    assert requester.state.find_workspace(workspace_path=private_project, exact=True) is None
    assert published["resource_id"] in resource_ids(listed)
    assert access["status"] == "readable_now"
    assert packed["loaded_resources"][0]["resource_id"] == published["resource_id"]
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" in packed["pack"]
    assert searched["status"] == "readable_now"
    assert searched["source_boundary"] == "owner_side_read_through"


def test_inspect_user_context_lists_visible_projects_and_resources(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker, broker_url = configured_broker(team)
    owner_project = make_project(tmp_path, "owner_project")
    private_project = tmp_path / "private_project"
    private_project.mkdir()
    try:
        write_runtime_config(owner_home, broker_url)
        write_runtime_config(requester_home, broker_url)
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_identity("gz1002", team_id="weiguang")
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
        owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)

        result = requester.inspect_user_context("gz1001", workspace_path=str(private_project), limit=10)
    finally:
        stop_server(broker)

    assert result["status"] == "ok"
    assert result["target_user"]["user_id"] == "gz1001"
    assert result["counts"]["visible_projects"] >= 1
    assert result["counts"]["visible_resources"] >= 1
    assert result["projects"][0]["visible_resource_count"] >= 1
    assert result["projects"][0]["sample_resources"]
    assert result["does_not_return_raw_text"] is True


def test_owner_read_through_supports_resource_scoped_search_and_lines(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker, broker_url = configured_broker(team)
    owner_server = make_sidecar_server("127.0.0.1", 0, owner_home, team, token="owner-token")
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    try:
        write_runtime_config(owner_home, broker_url, owner_url=f"http://127.0.0.1:{owner_server.server_port}", owner_token="owner-token")
        write_runtime_config(requester_home, broker_url)
        owner_thread = threading.Thread(target=owner_server.serve_forever, daemon=True)
        owner_thread.start()
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)

        inspected = requester.inspect_context_resource(published["resource_id"], workspace_path=str(requester_project))
        searched = requester.read_context_resource(
            published["resource_id"],
            operation="search",
            query="UNIQUE_FULL_BODY",
            workspace_path=str(requester_project),
        )
        ranged = requester.read_context_resource(
            published["resource_id"],
            operation="line_range",
            start_line=1,
            line_count=2,
            workspace_path=str(requester_project),
        )
        fingerprint_text = (requester_home / "cache" / "hashes" / "source_fingerprints.json").read_text(encoding="utf-8")
    finally:
        stop_server(owner_server)
        stop_server(broker)

    assert inspected["usage_guidance"]["read_path"] == "shared_context_read"
    assert inspected["usage_guidance"]["must_not_use_path_for_remote"] is True
    assert searched["status"] == "readable_now"
    assert searched["source_boundary"] == "owner_side_read_through"
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" in searched["content"]
    assert ranged["status"] == "readable_now"
    assert ranged["lines"][0]["line_number"] == 1
    assert "locator" not in str(searched)
    assert searched["source_fingerprint_cache"]["status"] == "updated"
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in fingerprint_text
    assert "UNIQUE_FULL_BODY" not in fingerprint_text
    assert "does_not_cache_query" in fingerprint_text


def test_publish_directly_enters_central_steward_flow(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    broker, broker_url = configured_broker(team)
    write_runtime_config(owner_home, broker_url)
    owner_project = make_project(tmp_path, "owner_project")
    try:
        owner = LocalSidecar(owner_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]

        result = owner.submit_context_resource(owner_id, visibility="team")
        found = list((team / "resources").glob("*.json"))
    finally:
        stop_server(broker)

    assert result["status"] == "ok"
    assert found
    assert list((team / "timeline" / "steward_actions").glob("*.json"))


def test_owner_offline_uses_summary_snapshot_fallback(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker, broker_url = configured_broker(team)
    write_runtime_config(owner_home, broker_url)
    write_runtime_config(requester_home, broker_url)
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    try:
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        owner.team.set_owner_endpoint_status(owner.state.require_identity().local_device_id, "offline")

        packed = requester.get_context_pack([published["resource_id"]], task="读取团队能力", workspace_path=str(requester_project))
    finally:
        stop_server(broker)

    assert packed["loaded_resources"][0]["loaded_mode"] == "summary_snapshot"
    assert packed["loaded_resources"][0]["source_boundary"] == "central_resources_authorized_summary_snapshot"


def test_revoke_removes_resource_from_recommendation(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker, broker_url = configured_broker(team)
    write_runtime_config(owner_home, broker_url)
    write_runtime_config(requester_home, broker_url)
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    try:
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)

        revoked = owner.revoke_context_resource(published["resource_id"])
        listed = requester.recommend_context_resources(query="Chinese", workspace_path=str(requester_project))
    finally:
        stop_server(broker)

    assert revoked["status"] == "ok"
    assert published["resource_id"] not in resource_ids(listed)


def test_local_policy_switches_gate_upload_route_and_owner_read_through(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker, broker_url = configured_broker(team)
    owner_server = make_sidecar_server("127.0.0.1", 0, owner_home, team, token="owner-token")
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    try:
        write_runtime_config(owner_home, broker_url, owner_url=f"http://127.0.0.1:{owner_server.server_port}", owner_token="owner-token")
        write_runtime_config(requester_home, broker_url)
        owner_server_thread = threading.Thread(target=owner_server.serve_forever, daemon=True)
        owner_server_thread.start()
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]

        policies = owner.state.get_policies()
        policies.upload_enabled = False
        owner.state.save_policies(policies)
        blocked_publish = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        policies.upload_enabled = True
        owner.state.save_policies(policies)
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        policies.owner_read_through_enabled = False
        owner.state.save_policies(policies)
        packed = requester.get_context_pack([published["resource_id"]], task="读取团队能力", workspace_path=str(requester_project))

        requester_policies = requester.state.get_policies()
        requester_policies.route_enabled = False
        requester.state.save_policies(requester_policies)
        blocked_recommend = requester.recommend_context_resources(query="Chinese", workspace_path=str(requester_project))
    finally:
        stop_server(owner_server)
        stop_server(broker)

    assert blocked_publish["status"] == "forbidden"
    assert blocked_publish["reason"] == "upload_disabled"
    assert packed["skipped_resources"][0]["reason"] == "owner_read_through_disabled"
    assert blocked_recommend["status"] == "forbidden"
    assert blocked_recommend["reason"] == "route_disabled"


def configured_broker(team: Path):
    broker = start_broker(team)
    return broker, f"http://127.0.0.1:{broker.server_port}"

