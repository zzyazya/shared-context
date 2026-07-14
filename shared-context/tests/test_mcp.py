from __future__ import annotations

from pathlib import Path

import pytest

from helpers import make_project
from shared_context.mcp.server import handle_json_rpc, make_fastmcp_tool, tool_descriptions, tool_registry
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.version import __version__


def test_mcp_tool_descriptions_use_single_formal_trigger() -> None:
    descriptions = tool_descriptions()
    joined = "\n".join(descriptions.values())

    assert "@shared-context" in descriptions["route_shared_context_command_tool"]
    assert "启用当前项目" in descriptions["route_shared_context_command_tool"]
    assert "starting/running a server" in descriptions["route_shared_context_command_tool"]
    assert "@user-shared-context" not in joined


def test_mcp_json_rpc_lists_and_calls_tools(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    registry = tool_registry()
    descriptions = tool_descriptions()

    listed = handle_json_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, registry, descriptions)
    called = handle_json_rpc(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "ensure_workspace_ready_tool",
                "arguments": {"workspace_path": str(project), "ctx_home": str(tmp_path / "home"), "team_home": str(tmp_path / "team")},
            },
        },
        registry,
        descriptions,
    )
    tool_names = {item["name"] for item in listed["result"]["tools"]}

    assert "setup_workspace_tool" in tool_names
    assert "setup_identity_tool" in tool_names
    assert "get_context_pack_tool" in tool_names
    assert "read_context_resource_tool" in tool_names
    assert "inspect_user_context_tool" in tool_names
    assert "run_context_trigger_tool" in tool_names
    assert listed["result"]["tools"]
    assert called["result"]["structuredContent"]["status"] == "identity_required"
    flow = called["result"]["structuredContent"]["agent_setup_flow"]
    assert flow["mode"] == "agent_chat"
    assert flow["next_mcp_call"]["tool_name"] == "setup_workspace_tool"
    assert flow["next_mcp_call"]["arguments"]["user_id"] == "$USER_ID_FROM_CHAT"
    assert "命令行" in flow["purpose"] or "弹窗" in flow["fallback_only"]


def test_mcp_json_rpc_uses_package_version_and_explicit_tool_schemas() -> None:
    registry = tool_registry()
    descriptions = tool_descriptions()

    initialized = handle_json_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, registry, descriptions)
    listed = handle_json_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, registry, descriptions)
    schemas = {item["name"]: item["inputSchema"] for item in listed["result"]["tools"]}

    assert initialized["result"]["serverInfo"]["version"] == __version__
    assert schemas["setup_workspace_tool"]["additionalProperties"] is False
    assert schemas["setup_identity_tool"]["additionalProperties"] is False
    assert schemas["setup_identity_tool"]["required"] == ["user_id"]
    assert "workspace_path" not in schemas["setup_identity_tool"]["properties"]
    assert "workspace_path" in schemas["setup_workspace_tool"]["properties"]
    assert schemas["get_context_pack_tool"]["additionalProperties"] is False
    assert schemas["get_context_pack_tool"]["properties"]["resource_ids"]["type"] == "array"
    assert schemas["read_context_resource_tool"]["additionalProperties"] is False
    assert "operation" in schemas["read_context_resource_tool"]["properties"]
    assert schemas["inspect_user_context_tool"]["required"] == ["target_user_id"]
    assert schemas["inspect_user_context_tool"]["properties"]["target_user_id"]["pattern"] == r"^gz\d{4}$"
    assert "check_llm" in schemas["doctor_context_tool"]["properties"]
    assert "run_central_maintenance_tool" in schemas
    assert "limit" in schemas["run_central_maintenance_tool"]["properties"]
    assert "set_personal_permissions_tool" in schemas
    assert schemas["set_personal_permissions_tool"]["properties"]["preset"]["enum"] == [
        "unchanged",
        "default",
        "local_only",
        "strict_private",
        "team_sharing_off",
        "team_sharing_on",
    ]
    assert "confirmed_by_user" in schemas["set_personal_permissions_tool"]["properties"]
    assert schemas["run_context_trigger_tool"]["properties"]["event"]["enum"] == [
        "explicit_refresh",
        "service_reconcile",
    ]
    assert schemas["create_public_project_view_tool"]["properties"]["workspace_path"]["description"]
    assert "kwargs" not in schemas["create_public_project_view_tool"]["properties"]


def test_all_mcp_tools_have_actionable_descriptions_and_parameter_guidance() -> None:
    registry = tool_registry()
    descriptions = tool_descriptions()
    listed = handle_json_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, registry, descriptions)
    schemas = {item["name"]: item["inputSchema"] for item in listed["result"]["tools"]}

    assert len(registry) == 20
    assert set(descriptions) == set(registry)
    assert set(schemas) == set(registry)
    for name, description in descriptions.items():
        assert len(description) > 120, name
        assert any(marker in description for marker in ["Use", "Call", "Returns", "Create", "Run", "Publish", "Revoke", "Enable", "Inspect", "Check", "Build", "Progressively"]), name
    for name, schema in schemas.items():
        assert schema["additionalProperties"] is False
        assert "kwargs" not in schema["properties"]
        for prop_name, prop_schema in schema["properties"].items():
            assert "description" in prop_schema, f"{name}.{prop_name}"
    assert schemas["read_context_resource_tool"]["properties"]["operation"]["enum"] == ["summary", "search", "line_range", "full_text"]
    assert schemas["get_context_pack_tool"]["properties"]["load_mode"]["enum"] == ["summary", "full_text"]
    assert schemas["submit_context_resource_tool"]["properties"]["visibility"]["enum"] == ["team", "project"]
    assert schemas["set_personal_permissions_tool"]["properties"]["preset"]["enum"]
    assert schemas["run_context_trigger_tool"]["properties"]["event"]["enum"]
    assert "not" in descriptions["set_personal_permissions_tool"] or "never" in descriptions["set_personal_permissions_tool"]
    assert "does not watch files" in descriptions["run_context_trigger_tool"]
    assert "business project" in schemas["route_shared_context_command_tool"]["properties"]["workspace_path"]["description"]


def test_usage_query_without_identity_requests_identity_not_workspace(tmp_path: Path) -> None:
    private_project = tmp_path / "private_project"
    private_project.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.route_shared_context_command("@shared-context 有没有做 demo 的工作流", workspace_path=str(private_project))

    assert result["status"] == "identity_required"
    assert result["workspace"]["required_for_central_usage"] is False
    assert result["next_mcp_call"]["tool_name"] == "setup_identity_tool"


def test_user_project_query_routes_to_identity_or_user_inspect(tmp_path: Path) -> None:
    private_project = tmp_path / "private_project"
    private_project.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    missing_identity = sidecar.route_shared_context_command("@shared-context 帮我查一下 gz1188 这个用户有什么项目", workspace_path=str(private_project))
    sidecar.setup_identity("gz1270")
    routed = sidecar.route_shared_context_command("@shared-context 帮我查一下 gz1188 这个用户有什么项目", workspace_path=str(private_project))

    assert missing_identity["status"] == "identity_required"
    assert missing_identity["next_mcp_call"]["tool_name"] == "setup_identity_tool"
    assert routed["target_user_id"] == "gz1188"


def test_setup_identity_does_not_enable_workspace(tmp_path: Path) -> None:
    private_project = tmp_path / "private_project"
    private_project.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.setup_identity("gz1270")

    assert result["status"] == "ready"
    assert result["workspace"]["enabled"] is False
    assert sidecar.state.find_workspace(workspace_path=private_project, exact=True) is None


def test_fastmcp_wrapper_preserves_explicit_function_signatures_for_cursor() -> None:
    tool_base = pytest.importorskip("mcp.server.fastmcp.tools.base")
    registry = tool_registry()
    descriptions = tool_descriptions()

    tools = {}
    for name, callback in registry.items():
        wrapped = make_fastmcp_tool(name, callback, descriptions[name])
        tools[name] = tool_base.Tool.from_function(wrapped, name=name, description=descriptions[name])

    for name, tool in tools.items():
        assert "kwargs" not in tool.parameters["properties"], name
        assert tool.description == descriptions[name]
    tool = tools["create_public_project_view_tool"]
    assert "workspace_path" in tool.parameters["properties"]
    assert "confirmed_by_user" in tool.parameters["properties"]
    assert "query" in tools["recommend_context_resources_tool"].parameters["properties"]
    assert "scope" in tools["recommend_context_resources_tool"].parameters["properties"]
    assert "preset" in tools["set_personal_permissions_tool"].parameters["properties"]
    assert "confirmed_by_user" in tools["set_personal_permissions_tool"].parameters["properties"]
    assert "event" in tools["run_context_trigger_tool"].parameters["properties"]
    assert "business project" in tool.description


def test_run_context_trigger_tool_refreshes_enabled_workspace(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    registry = tool_registry()
    descriptions = tool_descriptions()
    home = tmp_path / "home"
    team = tmp_path / "team"
    LocalSidecar(home, team).setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = handle_json_rpc(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "run_context_trigger_tool",
                "arguments": {
                    "event": "explicit_refresh",
                    "workspace_path": str(project),
                    "ctx_home": str(home),
                    "team_home": str(team),
                },
            },
        },
        registry,
        descriptions,
    )["result"]["structuredContent"]

    assert result["status"] == "ok"
    assert result["trigger_name"] == "explicit_refresh"
    assert result["routes_executed"] == 2
    assert result["results"][0]["event_name"] == "explicit_refresh"
    assert result["results"][0]["dispatch_result"]["event"]["action"] == "explicit_refresh"
    assert result["results"][0]["dispatch_result"]["route_results"][0]["route_action"] == "refresh_project_context_assets"
    assert result["results"][0]["dispatch_result"]["route_results"][1]["route_scope"] == "design_thinking"


def test_personal_permissions_tool_previews_and_updates_only_local_policy(tmp_path: Path) -> None:
    registry = tool_registry()
    descriptions = tool_descriptions()
    home = tmp_path / "home"
    team = tmp_path / "team"

    preview = handle_json_rpc(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "set_personal_permissions_tool",
                "arguments": {"preset": "local_only", "ctx_home": str(home), "team_home": str(team)},
            },
        },
        registry,
        descriptions,
    )["result"]["structuredContent"]
    unchanged = LocalSidecar(home, team).state.get_policies()

    updated = handle_json_rpc(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "set_personal_permissions_tool",
                "arguments": {
                    "preset": "local_only",
                    "append_personal_asset_roots": [str(tmp_path / "notes")],
                    "confirmed_by_user": True,
                    "ctx_home": str(home),
                    "team_home": str(team),
                },
            },
        },
        registry,
        descriptions,
    )["result"]["structuredContent"]
    policies = LocalSidecar(home, team).state.get_policies()

    assert preview["status"] == "confirmation_required"
    assert preview["requires_user_confirmation"] is True
    assert preview["updated"] is False
    assert preview["not_team_permission"] is True
    assert unchanged.team_broker_enabled is True
    assert updated["status"] == "ok"
    assert updated["updated"] is True
    assert updated["does_not_modify_project_maintainers"] is True
    assert policies.team_broker_enabled is False
    assert policies.upload_enabled is False
    assert policies.share_enabled is False
    assert policies.owner_read_through_enabled is False
    assert str((tmp_path / "notes").resolve()) in policies.allowed_personal_asset_roots


def test_personal_permissions_tool_dry_run_does_not_write(tmp_path: Path) -> None:
    registry = tool_registry()
    descriptions = tool_descriptions()
    home = tmp_path / "home"
    team = tmp_path / "team"

    result = handle_json_rpc(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "set_personal_permissions_tool",
                "arguments": {"route_enabled": False, "dry_run": True, "ctx_home": str(home), "team_home": str(team)},
            },
        },
        registry,
        descriptions,
    )["result"]["structuredContent"]
    policies = LocalSidecar(home, team).state.get_policies()

    assert result["status"] == "preview"
    assert result["changed_fields"]["route_enabled"]["after"] is False
    assert policies.route_enabled is True


def test_shared_context_router_recognizes_personal_permission_intent_before_setup(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.route_shared_context_command("@shared-context 关闭团队分享，只保留本机推荐", str(project))

    assert result["status"] == "personal_permission_change_suggested"
    assert result["requires_user_confirmation"] is True
    assert result["preset"] == "local_only"
    assert result["next_mcp_call"]["tool_name"] == "set_personal_permissions_tool"
    assert result["next_mcp_call"]["arguments"] == {"preset": "local_only", "confirmed_by_user": True}


def test_shared_context_router_can_read_personal_permissions_without_confirmation(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.route_shared_context_command("@shared-context 查看当前权限", str(project))

    assert result["status"] == "personal_permissions_current"
    assert result["requires_user_confirmation"] is False
    assert result["updated"] is False
    assert "next_mcp_call" not in result


def test_mcp_notifications_do_not_return_response() -> None:
    registry = tool_registry()
    descriptions = tool_descriptions()

    assert handle_json_rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, registry, descriptions) is None
    assert handle_json_rpc({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}, registry, descriptions) is None


def test_agent_chat_setup_flow_can_complete_workspace_setup(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    registry = tool_registry()
    descriptions = tool_descriptions()

    ready = handle_json_rpc(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "route_shared_context_command_tool",
                "arguments": {"command_text": "@shared-context 当前项目规则", "workspace_path": str(project), "ctx_home": str(tmp_path / "home"), "team_home": str(tmp_path / "team")},
            },
        },
        registry,
        descriptions,
    )["result"]["structuredContent"]
    setup_args = dict(ready["agent_setup_flow"]["next_mcp_call"]["arguments"])
    setup_args.update({"user_id": "gz1270", "ctx_home": str(tmp_path / "home"), "team_home": str(tmp_path / "team")})

    setup = handle_json_rpc(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "setup_workspace_tool", "arguments": setup_args},
        },
        registry,
        descriptions,
    )["result"]["structuredContent"]

    assert ready["status"] == "identity_required"
    assert ready["agent_setup_flow"]["mode"] == "agent_chat"
    assert setup["status"] == "ready"
    assert setup["identity"]["user_id"] == "gz1270"
    assert setup["workspace"]["root_path"] == str(project.resolve())


def test_enable_current_project_phrase_routes_to_workspace_setup_not_server_start(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.route_shared_context_command("@shared-context 启用当前项目", str(project))

    assert result["status"] == "identity_required"
    assert result["trigger_intent"] == "enable_current_workspace"
    assert "agent_setup_flow" in result
    assert result["agent_setup_flow"]["next_mcp_call"]["tool_name"] == "setup_workspace_tool"
    assert "不是启动服务器" in result["anti_confusion"]


def test_enable_current_project_phrase_returns_ready_when_workspace_already_enabled(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = sidecar.route_shared_context_command("@shared-context 启用当前项目", str(project))

    assert result["status"] == "ready"
    assert result["trigger_intent"] == "enable_current_workspace"
    assert result["workspace"]["workspace_root"] == str(project.resolve())
    assert "resources" not in result


def test_route_requires_exact_shared_context_trigger(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    ignored = sidecar.route_shared_context_command("shared-context 状态", str(project))

    assert ignored["status"] == "ignored"
