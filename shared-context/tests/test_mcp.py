from __future__ import annotations

from pathlib import Path

from helpers import make_project
from shared_context.mcp.server import handle_json_rpc, tool_descriptions, tool_registry
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.version import __version__


def test_mcp_tool_descriptions_use_single_formal_trigger() -> None:
    descriptions = tool_descriptions()
    joined = "\n".join(descriptions.values())

    assert "@shared-context" in descriptions["route_shared_context_command_tool"]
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
    assert "get_context_pack_tool" in tool_names
    assert "read_context_resource_tool" in tool_names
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
    assert "workspace_path" in schemas["setup_workspace_tool"]["properties"]
    assert schemas["get_context_pack_tool"]["additionalProperties"] is False
    assert schemas["get_context_pack_tool"]["properties"]["resource_ids"]["type"] == "array"
    assert schemas["read_context_resource_tool"]["additionalProperties"] is False
    assert "operation" in schemas["read_context_resource_tool"]["properties"]
    assert "check_llm" in schemas["doctor_context_tool"]["properties"]
    assert "run_central_maintenance_tool" in schemas
    assert "limit" in schemas["run_central_maintenance_tool"]["properties"]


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


def test_route_requires_exact_shared_context_trigger(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    ignored = sidecar.route_shared_context_command("shared-context 状态", str(project))

    assert ignored["status"] == "ignored"
