from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
import threading
import time
from typing import Any

import pytest

import shared_context.mcp.server as mcp_server

from helpers import make_project
from shared_context.mcp.server import (
    build_fastmcp_server,
    handle_json_rpc,
    make_fastmcp_tool,
    tool_descriptions,
    tool_registry,
    tool_schemas,
)
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.version import __version__


@pytest.fixture(autouse=True)
def install_mcp_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SHARED_CONTEXT_TEAM_HOME", str(tmp_path / "team"))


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
                "arguments": {"workspace_path": str(project)},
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
    assert "run_central_maintenance_tool" not in schemas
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
    for name, callback in registry.items():
        parameters = inspect.signature(callback).parameters
        assert "ctx_home" not in parameters, name
        assert "team_home" not in parameters, name
    for name, schema in schemas.items():
        object_schemas = [schema] if "properties" in schema else schema["oneOf"]
        for object_schema in object_schemas:
            assert "ctx_home" not in object_schema["properties"], name
            assert "team_home" not in object_schema["properties"], name


def test_fastmcp_uses_the_authoritative_closed_input_schemas_and_validates_raw_arguments() -> None:
    async def inspect_runtime() -> None:
        server = build_fastmcp_server()
        runtime_schemas = {
            tool.name: tool.inputSchema for tool in await server.list_tools()
        }
        assert runtime_schemas == tool_schemas()

        progress_names = {
            "get_public_project_work_context_tool",
            "read_public_project_work_item_tool",
            "apply_public_project_work_catalog_tool",
            "submit_public_project_work_contribution_tool",
            "submit_public_project_work_verification_tool",
            "set_public_project_work_participation_tool",
        }

        def assert_portable_progress_schema(
            node: dict[str, Any], path: str
        ) -> None:
            for keyword in ("oneOf", "allOf", "anyOf", "if", "then"):
                assert keyword not in node, (path, keyword)
            if node.get("type") == "object":
                assert isinstance(node.get("properties"), dict), path
                assert node.get("additionalProperties") is False, path
            if node.get("type") == "array":
                item_schema = node.get("items")
                assert isinstance(item_schema, dict), path
                assert "type" in item_schema, path
            for key, value in node.items():
                if isinstance(value, dict):
                    assert_portable_progress_schema(value, f"{path}.{key}")
                elif isinstance(value, list):
                    for index, item in enumerate(value):
                        if isinstance(item, dict):
                            assert_portable_progress_schema(
                                item, f"{path}.{key}[{index}]"
                            )

        for name in progress_names:
            assert_portable_progress_schema(runtime_schemas[name], name)

        component_schema = runtime_schemas[
            "resolve_user_handbook_step_components_tool"
        ]
        assert len(component_schema["oneOf"]) == 5
        assert all(
            branch["additionalProperties"] is False
            for branch in component_schema["oneOf"]
        )
        line_branch = next(
            branch
            for branch in component_schema["oneOf"]
            if branch["properties"]["operation"]["const"] == "line_range"
        )
        assert line_branch["properties"]["line_count"]["maximum"] == 500

        manage_schema = runtime_schemas["manage_user_knowledge_tool"]
        draft_schema = manage_schema["properties"]["draft_card"]
        assert draft_schema["additionalProperties"] is False
        assert draft_schema["properties"]["method_components"]["items"][
            "additionalProperties"
        ] is False
        assert all(
            branch["additionalProperties"] is False
            for branch in manage_schema["properties"]["component_control"][
                "oneOf"
            ]
        )

        resolver = server._tool_manager.get_tool(  # noqa: SLF001
            "resolve_user_handbook_step_components_tool"
        )
        assert resolver is not None
        common = {
            "canonical_resource_id": "generated_user_card",
            "exact_revision": 1,
            "expected_content_hash": "sha256:" + "0" * 64,
            "step_key": "learn",
        }
        invalid_resolver_arguments = [
            {**common, "operation": "summary", "query": "cross-field"},
            {
                **common,
                "operation": "line_range",
                "start_line": 1,
                "line_count": 501,
            },
        ]
        for arguments in invalid_resolver_arguments:
            with pytest.raises(
                ValueError,
                match="mcp_tool_arguments_schema_invalid",
            ):
                await resolver.run(arguments)

        owner_control = server._tool_manager.get_tool(  # noqa: SLF001
            "manage_user_knowledge_tool"
        )
        assert owner_control is not None
        invalid_owner_arguments = [
            {
                "command_id": "closed-draft",
                "operation": "teach",
                "draft_card": {"unexpected": "must-not-pass"},
            },
            {
                "command_id": "closed-method-component",
                "operation": "teach",
                "draft_card": {
                    "method_components": [
                        {
                            "step_key": "learn",
                            "component_slot_key": "workflow",
                            "component_role": "execution_workflow",
                            "component_kind": "workflow",
                            "requiredness": "required",
                            "purpose": "execute",
                            "input_contract": "plan",
                            "output_contract": "notes",
                            "quality_contract": "verified",
                            "substitution_contract": "stop",
                            "content_strategy": "local_only",
                            "unexpected": "must-not-pass",
                        }
                    ]
                },
            },
            {
                "command_id": "closed-component-control",
                "operation": "bind_component",
                "component_control": {
                    "component_ref_id": "component-a",
                    "local_artifact_id": "local-a",
                    "local_binding_id": "binding-a",
                    "expected_local_artifact_record_revision": 1,
                    "expected_component_contract_hash": "sha256:" + "1" * 64,
                    "expected_full_content_digest": "sha256:" + "2" * 64,
                    "content_strategy": "owner_read_through",
                    "unexpected": "must-not-pass",
                },
            },
        ]
        for arguments in invalid_owner_arguments:
            with pytest.raises(
                ValueError,
                match="mcp_tool_arguments_schema_invalid",
            ):
                await owner_control.run(arguments)

    asyncio.run(inspect_runtime())


def test_fastmcp_long_context_trigger_does_not_block_other_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()

    def slow_trigger(
        event: str = "explicit_refresh",
        workspace_path: str = ".",
        all_workspaces: bool = False,
        min_interval_seconds: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        del event, workspace_path, all_workspaces, min_interval_seconds, force
        started.set()
        release.wait(timeout=2)
        return {"status": "ok"}

    def quick_doctor(
        workspace_path: str = ".",
        check_llm: bool = False,
    ) -> dict[str, Any]:
        del workspace_path, check_llm
        return {"status": "ok", "checks": []}

    monkeypatch.setattr(mcp_server, "run_context_trigger", slow_trigger)
    monkeypatch.setattr(mcp_server, "doctor_context", quick_doctor)

    async def exercise() -> None:
        server = build_fastmcp_server()
        trigger = server._tool_manager.get_tool(  # noqa: SLF001
            "run_context_trigger_tool"
        )
        doctor = server._tool_manager.get_tool(  # noqa: SLF001
            "doctor_context_tool"
        )
        assert trigger is not None
        assert doctor is not None
        trigger_task = asyncio.create_task(
            trigger.run(
                {
                    "event": "explicit_refresh",
                    "workspace_path": ".",
                    "all_workspaces": False,
                    "force": True,
                }
            )
        )
        try:
            for _ in range(100):
                if started.is_set():
                    break
                await asyncio.sleep(0.005)
            assert started.is_set()
            doctor_started = time.monotonic()
            doctor_result = await asyncio.wait_for(
                doctor.run({"workspace_path": ".", "check_llm": False}),
                timeout=0.25,
            )
            assert doctor_result["status"] == "ok"
            assert time.monotonic() - doctor_started < 0.25
            trigger_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await trigger_task
        finally:
            release.set()

    asyncio.run(exercise())


def test_all_mcp_tools_have_actionable_descriptions_and_parameter_guidance() -> None:
    registry = tool_registry()
    descriptions = tool_descriptions()
    listed = handle_json_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, registry, descriptions)
    schemas = {item["name"]: item["inputSchema"] for item in listed["result"]["tools"]}

    assert len(registry) == 39
    assert set(descriptions) == set(registry)
    assert set(schemas) == set(registry)
    for name, description in descriptions.items():
        assert len(description) > 120, name
        assert any(marker in description for marker in ["Use", "Call", "Returns", "Create", "Run", "Publish", "Revoke", "Enable", "Inspect", "Check", "Build", "Progressively", "Submit", "Preferred"]), name
    for name, schema in schemas.items():
        object_schemas = [schema] if "properties" in schema else schema["oneOf"]
        for object_schema in object_schemas:
            assert object_schema["additionalProperties"] is False
            assert "kwargs" not in object_schema["properties"]
            for prop_name, prop_schema in object_schema["properties"].items():
                assert "description" in prop_schema, f"{name}.{prop_name}"
    assert schemas["read_context_resource_tool"]["properties"]["operation"]["enum"] == ["summary", "search", "line_range", "full_text"]
    assert schemas["get_context_pack_tool"]["properties"]["load_mode"]["enum"] == ["summary", "full_text"]
    assert schemas["submit_context_resource_tool"]["properties"]["visibility"]["enum"] == ["team", "project"]
    assert schemas["set_personal_permissions_tool"]["properties"]["preset"]["enum"]
    assert schemas["run_context_trigger_tool"]["properties"]["event"]["enum"]
    progress_names = {
        "get_public_project_work_context_tool",
        "read_public_project_work_item_tool",
        "apply_public_project_work_catalog_tool",
        "submit_public_project_work_contribution_tool",
        "submit_public_project_work_verification_tool",
        "set_public_project_work_participation_tool",
    }
    assert progress_names.issubset(schemas)
    assert "submit_public_project_work_observation_tool" not in schemas
    assert "progress_participation" not in schemas[
        "set_personal_permissions_tool"
    ]["properties"]
    for name in progress_names:
        assert schemas[name]["type"] == "object"
        assert schemas[name]["additionalProperties"] is False
        serialized = json.dumps(schemas[name], ensure_ascii=False)
        for keyword in ('"oneOf"', '"allOf"', '"anyOf"', '"if"', '"then"'):
            assert keyword not in serialized, (name, keyword)
    catalog_schema = schemas["apply_public_project_work_catalog_tool"]
    assert catalog_schema["properties"]["feature_creates"]["items"][
        "required"
    ] == ["client_ref", "title", "goal_and_boundary"]
    assert catalog_schema["properties"]["work_package_creates"]["items"][
        "required"
    ] == [
        "client_ref",
        "parent_feature_ref",
        "title",
        "goal_and_boundary",
        "primary_owner_user_id",
    ]
    assert schemas["confirm_background_recovery_tool"]["required"] == [
        "workspace_path",
        "reason",
        "expected_generation",
    ]
    assert schemas["confirm_background_recovery_tool"]["properties"][
        "guard_kind"
    ]["enum"] == ["", "operation_liveness_unknown"]
    assert schemas["get_background_recovery_status_tool"]["required"] == [
        "recovery_id"
    ]
    assert schemas["search_user_handbook_tool"]["required"] == []
    assert schemas["read_user_handbook_card_tool"]["required"] == [
        "handbook_read_selector"
    ]
    assert "requester" not in schemas["search_user_handbook_tool"]["properties"]
    assert "requester" not in schemas["read_user_handbook_card_tool"]["properties"]
    component_schema = schemas["resolve_user_handbook_step_components_tool"]
    assert len(component_schema["oneOf"]) == 5
    assert {
        branch["properties"]["operation"]["const"]
        for branch in component_schema["oneOf"]
    } == {"availability", "summary", "search", "line_range", "full_text"}
    assert all("operation" in branch["required"] for branch in component_schema["oneOf"])
    assert all("load_content" not in branch["properties"] for branch in component_schema["oneOf"])
    design_member_schema = schemas["resolve_design_artifact_member_tool"]
    assert design_member_schema["required"] == [
        "parent_exact_selector",
        "member_canonical_view_id",
        "operation",
    ]
    assert design_member_schema["properties"]["operation"]["enum"] == [
        "availability",
        "summary",
        "search",
        "line_range",
        "full_text",
    ]
    assert design_member_schema["properties"]["parent_exact_selector"][
        "properties"
    ]["plane"]["enum"] == ["generated"]
    assert "not" in descriptions["set_personal_permissions_tool"] or "never" in descriptions["set_personal_permissions_tool"]
    assert schemas["manage_artifact_commands_tool"]["properties"]["action"]["enum"] == [
        "list_pending",
        "list_reviews",
        "accept_review",
        "reject_review",
        "withdraw",
        "cancel",
    ]
    assert schemas["manage_artifact_commands_tool"]["required"] == ["action"]
    assert "does not watch files" in descriptions["run_context_trigger_tool"]
    assert "business project" in schemas["route_shared_context_command_tool"]["properties"]["workspace_path"]["description"]


def test_artifact_command_control_rejects_unknown_or_ambiguous_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context.mcp.server import manage_artifact_commands

    def must_not_construct_sidecar():
        raise AssertionError("invalid control input reached sidecar")

    monkeypatch.setattr(
        "shared_context.mcp.server.sidecar",
        must_not_construct_sidecar,
    )

    assert manage_artifact_commands("typo_cancel") == {
        "status": "invalid_request",
        "reason": "artifact_command_control_action_invalid",
    }
    assert manage_artifact_commands(
        "list_reviews",
        command_id="cmd-must-not-be-used",
    ) == {
        "status": "invalid_request",
        "reason": "artifact_command_list_mutation_fields_forbidden",
    }
    assert manage_artifact_commands(
        "cancel",
        command_id="cmd-a",
        expected_status_cursor=3,
        cursor=1,
    ) == {
        "status": "invalid_request",
        "reason": "artifact_command_mutation_pagination_fields_forbidden",
    }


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
        assert "ctx_home" not in tool.parameters["properties"], name
        assert "team_home" not in tool.parameters["properties"], name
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
                },
            },
        },
        registry,
        descriptions,
    )["result"]["structuredContent"]

    assert result["status"] == "ok"
    assert result["trigger_name"] == "explicit_refresh"
    assert result["routes_executed"] == 3
    assert result["results"][0]["event_name"] == "explicit_refresh"
    assert result["results"][0]["dispatch_result"]["event"]["action"] == "explicit_refresh"
    route_results = result["results"][0]["dispatch_result"]["route_results"]
    by_scope = {item["route_scope"]: item for item in route_results}
    assert by_scope["project_context_assets"]["route_action"] == "refresh_project_context_assets"
    assert by_scope["design_thinking"]["route_scope"] == "design_thinking"
    assert by_scope["public_project_work_progress"]["status"] == "ok"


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
                "arguments": {"preset": "local_only"},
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
                "arguments": {"route_enabled": False, "dry_run": True},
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
                "arguments": {"command_text": "@shared-context 当前项目规则", "workspace_path": str(project)},
            },
        },
        registry,
        descriptions,
    )["result"]["structuredContent"]
    setup_args = dict(ready["agent_setup_flow"]["next_mcp_call"]["arguments"])
    setup_args.update({"user_id": "gz1270"})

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
