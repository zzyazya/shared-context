from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from shared_context.mcp.server import _assist_checkpoint_discovery_example
from shared_context.mcp.surface import CONSUMER_MCP_TOOL_NAMES, MCP_SURFACE_ENV
from shared_context.version import __version__


def test_sdk_v2_stdio_discovers_and_calls_consumer_tools(tmp_path: Path) -> None:
    async def exercise() -> None:
        environment = {
            **os.environ,
            "SHARED_CONTEXT_HOME": str(tmp_path / "home"),
            "SHARED_CONTEXT_TEAM_HOME": str(tmp_path / "team"),
            "SHARED_CONTEXT_AUTOLOAD_ENV_FILES": "0",
            MCP_SURFACE_ENV: "consumer",
        }
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "shared_context.mcp.server"],
            env=environment,
        )
        async with Client(parameters, read_timeout_seconds=10) as client:
            assert client.server_info is not None
            assert client.server_info.name == "shared-context"
            assert client.server_info.version == __version__
            listing = await client.list_tools()
            assert {tool.name for tool in listing.tools} == set(CONSUMER_MCP_TOOL_NAMES)
            checkpoint = next(
                tool for tool in listing.tools if tool.name == "assist_checkpoint_tool"
            )
            assert checkpoint.input_schema["type"] == "object"
            assert len(checkpoint.input_schema["properties"]) == 18
            assert set(checkpoint.input_schema["required"]) == set(
                checkpoint.input_schema["properties"]
            )
            encoded_checkpoint = json.dumps(checkpoint.input_schema)
            for keyword in ("allOf", "anyOf", "oneOf", "if", "then", "else", "not", "contains"):
                assert f'"{keyword}"' not in encoded_checkpoint
            invalid = await client.call_tool("assist_checkpoint_tool", {})
            assert invalid.is_error
            assert "mcp_tool_arguments_schema_invalid" in invalid.content[0].text
            arguments = json.loads(_assist_checkpoint_discovery_example())
            arguments["workspace_ref"]["workspace_path"] = str(tmp_path)
            arguments["semantic_admission"]["context_dependencies"] = ["shared_resources"]
            wrong_domain = await client.call_tool("assist_checkpoint_tool", arguments)
            assert wrong_domain.is_error
            assert "direct_domain_required" in wrong_domain.content[0].text
            arguments["semantic_admission"]["context_dependencies"] = ["project_rules"]
            unavailable = await client.call_tool("assist_checkpoint_tool", arguments)
            assert not unavailable.is_error
            unavailable_payload = json.loads(unavailable.content[0].text)
            assert unavailable_payload["reason"] == "assist_workspace_not_enabled"
            arguments["checkpoint_type"] = "verify"
            arguments["task_id"] = "stdio-invalid-verify"
            arguments["task_generation"] = 1
            arguments["expected_task_revision"] = 1
            arguments["directive_nonce"] = "stdio-invalid-verify-nonce"
            arguments["consumption_request"]["capabilities"] = ["verify_against"]
            arguments["consumption_request"]["output_use"] = "verification"
            rejected = await client.call_tool("assist_checkpoint_tool", arguments)
            assert rejected.is_error
            assert "mcp_tool_arguments_schema_invalid" in rejected.content[0].text
            readiness = await client.call_tool(
                "ensure_workspace_ready_tool",
                {"workspace_path": str(tmp_path)},
            )
            assert not readiness.is_error
            payload = readiness.structured_content
            assert isinstance(payload, dict)
            assert payload["status"] == "identity_required"
            assert payload["agent_setup_flow"]["mode"] == "agent_chat"
            assert json.loads(readiness.content[0].text) == payload

    asyncio.run(asyncio.wait_for(exercise(), timeout=30))
