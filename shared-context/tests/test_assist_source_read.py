from __future__ import annotations

import json
from pathlib import Path
import threading
from uuid import uuid4

import pytest

from helpers import call_mcp_tool, start_broker, stop_server, write_runtime_config
import shared_context.mcp.server as mcp_server
from shared_context.contracts.models import ContextEvent
from shared_context.plugin.extraction.engine import ProjectContextAssetExtractionEngine
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.sidecar import LocalSidecar
from test_scope_artifact_http_integration import deterministic_hints, sync_until_bound


def checkpoint(sidecar: LocalSidecar, workspace: Path, *, ticket=None, new_generation=False):
    arguments = json.loads(mcp_server._assist_checkpoint_discovery_example())
    arguments["request_id"] = str(uuid4())
    arguments["workspace_ref"]["workspace_path"] = str(workspace.resolve())
    arguments["task_understanding"]["goal"] = "Explain integration-token project rules."
    arguments["semantic_admission"]["context_dependencies"] = ["project_rules"]
    arguments["context_needs"] = ["integration-token project rules"]
    if ticket:
        arguments["checkpoint_type"] = "plan" if new_generation else "replan"
        if new_generation:
            arguments["semantic_admission"]["trigger_source"] = "hook_directive"
        for field in ("task_id", "task_generation", "expected_task_revision", "directive_nonce"):
            arguments[field] = ticket[field]
    result = call_mcp_tool("assist_checkpoint_tool", arguments)
    assert result["status"] == "ok", result
    claim = next(
        claim
        for envelope in result["consumption_envelopes"]
        for claim in envelope.get("payload", {}).get("claims", [])
        if "source_read" in claim
    )
    return result, claim["source_read"]["arguments"]


@pytest.fixture
def source_setup(tmp_path, monkeypatch, request):
    same_device = getattr(request, "param", True)
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        deterministic_hints,
    )
    team = tmp_path / "team"
    home = tmp_path / "owner"
    source = tmp_path / "source"
    source.mkdir()
    (source / ".git").mkdir()
    source_file = source / "AGENTS.md"
    source_file.write_text(
        "# Integration rules\n\n" + "Source rule line\n" * 140 + "SOURCE_BODY_END\n",
        encoding="utf-8",
    )
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    broker = start_broker(team)
    broker.maintenance_stop_event.set()
    owner_http = make_sidecar_server("127.0.0.1", 0, home, team, token="owner-token")
    owner_http.maintenance_stop_event.set()
    threading.Thread(target=owner_http.serve_forever, daemon=True).start()
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    write_runtime_config(
        home,
        broker_url,
        owner_url=f"http://127.0.0.1:{owner_http.server_port}",
        owner_token="owner-token",
    )
    owner = LocalSidecar(home, team)
    try:
        identity = owner.state.register_identity("gz1001", team_id="team-a")
        workspace = owner.state.enable_workspace(source, workspace_id="shared-source")
        assert owner._register_owner_endpoint(identity)["status"] == "ok"
        assert owner.create_public_project_view(
            str(source), project_id="source-read-project", confirmed_by_user=True
        )["status"] == "ok"
        reader = owner
        if not same_device:
            reader_home = tmp_path / "reader"
            write_runtime_config(reader_home, broker_url)
            reader = LocalSidecar(reader_home, tmp_path / "reader-team")
            reader_identity = reader.state.register_identity("gz1002", team_id="team-a")
            assert reader._register_owner_endpoint(reader_identity)["status"] == "ok"
            assert owner.set_project_members(
                "source-read-project", [reader_identity.user_id]
            )["status"] == "ok"
        reader.state.enable_workspace(consumer, workspace_id="shared-source" if not same_device else "consumer")
        indexed = ProjectContextAssetExtractionEngine(
            owner.state, scope_directory=owner.scope_directory
        ).run_event(
            ContextEvent(identity.user_id, "index_workspace", "test", workspace_path=str(source)),
            identity,
            workspace,
            owner.state.get_policies(),
        )
        assert indexed["local_artifact_ids"], indexed
        sync_until_bound(owner, indexed["local_artifact_ids"][0], broker)
        reader.governance_sync.sync_scopes(reader.state.require_identity())
        monkeypatch.setattr(mcp_server, "sidecar", lambda: reader)
        yield owner, reader, consumer, source_file, broker
    finally:
        owner_http.shutdown()
        owner_http.server_close()
        stop_server(broker)


@pytest.mark.parametrize("source_setup", [True, False], indirect=True)
def test_assist_summary_to_exact_source_through_mcp(source_setup):
    owner, reader, consumer, source_file, broker = source_setup
    result, arguments = checkpoint(reader, consumer)
    delivered = json.dumps(result["consumption_envelopes"])
    assert "exact_selector" not in delivered
    assert str(source_file) not in delivered
    assert "SOURCE_BODY_END" not in delivered
    expanded = call_mcp_tool("read_context_resource_tool", arguments)
    assert "exact_selector" not in expanded
    assert expanded["assist_source"] == arguments["assist_source"]
    if reader is owner:
        assert expanded["status"] == "use_local_file_tools"
        assert expanded["local_absolute_path"] == str(source_file.resolve())
        assert "SOURCE_BODY_END" in Path(expanded["local_absolute_path"]).read_text()
        assert expanded["content"] == ""
    else:
        assert expanded["status"] == "readable_now", expanded
        assert expanded["source_boundary"] == "owner_side_read_through"
        assert expanded["content_complete"] is False
        assert expanded["at_source_end"] is False
        assert "SOURCE_BODY_END" not in expanded["content"]
        second = call_mcp_tool(
            "read_context_resource_tool",
            {**arguments, "start_line": expanded["next_start_line"]},
        )
        assert second["status"] == "readable_now", second
        assert second["at_source_end"] is True
        assert "SOURCE_BODY_END" in second["content"]
        assert expanded["content_hash"] == second["content_hash"]
        assert str(source_file) not in json.dumps([expanded, second])
        broker.governance_control_plane.broker.set_owner_endpoint_status(
            owner.state.require_identity().local_device_id, "offline"
        )
        offline = call_mcp_tool("read_context_resource_tool", arguments)
        assert offline["status"] == "owner_offline", offline


def test_assist_source_ref_is_exact_and_survives_ordinary_replan(source_setup):
    owner, reader, consumer, source_file, broker = source_setup
    first, arguments = checkpoint(reader, consumer)
    replay = call_mcp_tool("read_context_resource_tool", arguments)
    assert replay["status"] == "use_local_file_tools"
    changed = {**arguments["assist_source"], "detail_ref": "claim_not_delivered"}
    assert reader.read_context_resource(
        assist_source=changed, workspace_path=str(consumer)
    )["reason"] == "assist_source_not_found"
    assert reader.read_context_resource(
        **{**arguments, "workspace_path": str(source_file.parent)}
    )["reason"] == "assist_source_workspace_mismatch"
    assert reader.read_context_resource(
        **arguments, resource_id="cview_guessed"
    )["reason"] == "assist_source_excludes_resource_selector"
    assert reader.read_context_resource(
        **arguments, exact_selector={}
    )["reason"] == "assist_source_excludes_resource_selector"
    checkpoint(reader, consumer, ticket=first["assist_ticket"])
    assert call_mcp_tool("read_context_resource_tool", arguments)["status"] == "use_local_file_tools"
    selected = reader.assist_orchestrator.resolve_source_read(
        arguments["assist_source"], workspace_path=str(consumer)
    )
    source_file.write_text("# Changed source version\n", encoding="utf-8")
    stale = call_mcp_tool("read_context_resource_tool", arguments)
    assert stale["status"] != "use_local_file_tools", stale
    assert str(source_file) not in json.dumps(stale)
    in_source_workspace = reader.read_context_resource(
        selected["resource_id"],
        operation="full_text",
        exact_selector=selected["exact_selector"],
        workspace_path=str(source_file.parent),
    )
    assert in_source_workspace["status"] != "use_local_file_tools"
    assert "# Changed source version" not in in_source_workspace.get("content", "")


def test_assist_source_ref_cannot_cross_task_generation(source_setup):
    owner, reader, consumer, source_file, broker = source_setup
    first, arguments = checkpoint(reader, consumer)
    checkpoint(reader, consumer, ticket=first["assist_ticket"], new_generation=True)
    stale = call_mcp_tool("read_context_resource_tool", arguments)
    assert stale["reason"] == "assist_source_binding_stale"
    assert str(source_file) not in json.dumps(stale)


@pytest.mark.parametrize("source_setup", [False], indirect=True)
def test_assist_source_read_rechecks_current_acl(source_setup):
    owner, reader, consumer, source_file, broker = source_setup
    _, arguments = checkpoint(reader, consumer)
    assert owner.set_project_members("source-read-project", [])["status"] == "ok"
    assert owner.set_project_access(
        "source-read-project", access_mode="restricted", allowed_user_ids=[]
    )["status"] == "ok"
    denied = call_mcp_tool("read_context_resource_tool", arguments)
    assert denied["status"] in {"needs_permission", "not_found", "forbidden"}, denied
    assert "SOURCE_BODY_END" not in json.dumps(denied)
    assert str(source_file) not in json.dumps(denied)
