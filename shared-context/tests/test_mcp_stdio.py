from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

from mcp import Client
from mcp.client.stdio import StdioServerParameters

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
