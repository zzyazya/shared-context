from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from typing import Any, Literal


MCP_SURFACE_ENV = "SHARED_CONTEXT_MCP_SURFACE"
MCP_SURFACE_CONSUMER = "consumer"
MCP_SURFACE_LEGACY = "legacy"
MCP_SURFACE_ALL = "all"
McpSurface = Literal["consumer", "legacy", "all"]

# v2 ultra-lean cross-Host consumer surface (11 flat tools, <12k chars total).
V2_CONSUMER_MCP_TOOL_NAMES = (
    "shared_context_setup",
    "consult_context",
    "read_context",
    "manage_context_access",
    "handoff_work_intent",
    "inbox_work_intents",
    "manage_my_methods",
    "query_project_progress",
    "update_project_progress",
    "get_module_brief",
    "review_conflicts",
)

# Default consumer surface now uses v2!
CONSUMER_MCP_TOOL_NAMES = V2_CONSUMER_MCP_TOOL_NAMES

# Legacy 31-tool consumer surface retained behind SHARED_CONTEXT_MCP_SURFACE=legacy.
LEGACY_CONSUMER_MCP_TOOL_NAMES = (
    "route_shared_context_command_tool",
    "ensure_workspace_ready_tool",
    "setup_identity_tool",
    "setup_workspace_tool",
    "set_personal_permissions_tool",
    "create_public_project_view_tool",
    "assist_checkpoint_tool",
    "assist_control_task_attention_tool",
    "assist_collect_work_catalog_sources_tool",
    "assist_compose_work_catalog_tool",
    "get_public_project_work_context_tool",
    "read_public_project_work_item_tool",
    "apply_public_project_work_catalog_tool",
    "submit_public_project_work_contribution_tool",
    "submit_public_project_work_verification_tool",
    "set_public_project_work_participation_tool",
    "recommend_context_resources_tool",
    "inspect_user_context_tool",
    "read_context_resource_tool",
    "resolve_design_artifact_member_tool",
    "get_context_pack_tool",
    "request_context_access_tool",
    "search_user_handbook_tool",
    "create_work_intent_tool",
    "handoff_work_intent_tool",
    "read_work_intent_tool",
    "list_work_intents_tool",
    "manage_user_knowledge_tool",
    "retry_user_knowledge_command_tool",
    "get_user_knowledge_command_status_tool",
    "manage_artifact_commands_tool",
)


def resolve_mcp_surface(value: str | None = None) -> McpSurface:
    raw = os.environ.get(MCP_SURFACE_ENV, "") if value is None else value
    normalized = raw.strip() or MCP_SURFACE_CONSUMER
    if normalized not in {MCP_SURFACE_CONSUMER, MCP_SURFACE_LEGACY, MCP_SURFACE_ALL}:
        raise ValueError(f"invalid_mcp_surface:{normalized}")
    if normalized == MCP_SURFACE_ALL:
        return MCP_SURFACE_ALL
    if normalized == MCP_SURFACE_LEGACY:
        return MCP_SURFACE_LEGACY
    return MCP_SURFACE_CONSUMER


def mcp_surface_tool_names(
    surface: McpSurface,
    all_tool_names: Iterable[str],
) -> tuple[str, ...]:
    available = tuple(all_tool_names)
    if len(set(available)) != len(available):
        raise ValueError("duplicate_mcp_tool_name")
    if surface == MCP_SURFACE_ALL:
        return available
    target = (
        LEGACY_CONSUMER_MCP_TOOL_NAMES
        if surface == MCP_SURFACE_LEGACY
        else CONSUMER_MCP_TOOL_NAMES
    )
    available_set = set(available)
    missing = [tool_name for tool_name in target if tool_name not in available_set]
    if missing:
        raise ValueError("mcp_consumer_surface_missing_tools:" + ",".join(missing))
    return target


def select_mcp_surface_catalog(
    catalog: Mapping[str, Any],
    tool_names: Iterable[str],
) -> dict[str, Any]:
    return {tool_name: catalog[tool_name] for tool_name in tool_names}
