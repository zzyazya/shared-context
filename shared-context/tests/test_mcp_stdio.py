from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from shared_context.mcp.server import _assist_checkpoint_discovery_example
from shared_context.mcp.surface import (
    CONSUMER_MCP_TOOL_NAMES,
    LEGACY_CONSUMER_MCP_TOOL_NAMES,
    MCP_SURFACE_ENV,
)
from shared_context.version import __version__


def test_sdk_v2_stdio_discovers_and_calls_consumer_tools(tmp_path: Path) -> None:
    async def exercise_v2() -> None:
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
            assert len(listing.tools) == 10

            prompts_listing = await client.list_prompts()
            assert {"help", "brief", "roleplay", "workflows", "conflict", "handoff"} <= {
                prompt.name for prompt in prompts_listing.prompts
            }

            help_call = await client.call_tool(
                "shared_context_help",
                {"action": "overview", "workspace_path": str(tmp_path)},
            )
            assert not help_call.is_error
            help_payload = json.loads(help_call.content[0].text)
            assert help_payload["status"] == "ok"
            assert len(help_payload["capabilities"]) >= 6

            consult = next(tool for tool in listing.tools if tool.name == "consult_context")
            assert consult.input_schema["type"] == "object"
            assert "goal" in consult.input_schema["required"]
            encoded_consult = json.dumps(consult.input_schema)
            for keyword in ("allOf", "anyOf", "oneOf", "if", "then", "else", "not", "contains"):
                assert f'"{keyword}"' not in encoded_consult

            unavailable = await client.call_tool(
                "consult_context",
                {"goal": "检查规则", "workspace_path": str(tmp_path), "domains": ["project_rules"]},
            )
            assert not unavailable.is_error
            unavailable_payload = json.loads(unavailable.content[0].text)
            assert unavailable_payload["reason"] == "assist_workspace_not_enabled"

            readiness = await client.call_tool(
                "shared_context_setup",
                {"action": "status", "workspace_path": str(tmp_path)},
            )
            assert not readiness.is_error
            payload = readiness.structured_content
            assert isinstance(payload, dict)
            assert payload["status"] == "identity_required"
            assert payload["agent_setup_flow"]["mode"] == "agent_chat"

            brief = await client.call_tool(
                "get_module_brief",
                {"workspace_path": str(tmp_path), "module_or_topic": "combat"},
            )
            assert not brief.is_error
            brief_payload = brief.structured_content or json.loads(brief.content[0].text)
            assert brief_payload["status"] == "identity_required"

    async def exercise_legacy() -> None:
        environment = {
            **os.environ,
            "SHARED_CONTEXT_HOME": str(tmp_path / "home_leg"),
            "SHARED_CONTEXT_TEAM_HOME": str(tmp_path / "team_leg"),
            "SHARED_CONTEXT_AUTOLOAD_ENV_FILES": "0",
            MCP_SURFACE_ENV: "legacy",
        }
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "shared_context.mcp.server"],
            env=environment,
        )
        async with Client(parameters, read_timeout_seconds=10) as client:
            listing = await client.list_tools()
            assert {tool.name for tool in listing.tools} == set(LEGACY_CONSUMER_MCP_TOOL_NAMES)
            arguments = json.loads(_assist_checkpoint_discovery_example())
            arguments["workspace_ref"]["workspace_path"] = str(tmp_path)
            arguments["semantic_admission"]["context_dependencies"] = ["project_rules"]
            unavailable = await client.call_tool("assist_checkpoint_tool", arguments)
            assert not unavailable.is_error
            unavailable_payload = json.loads(unavailable.content[0].text)
            assert unavailable_payload["reason"] == "assist_workspace_not_enabled"

    asyncio.run(asyncio.wait_for(exercise_v2(), timeout=30))
    asyncio.run(asyncio.wait_for(exercise_legacy(), timeout=30))
