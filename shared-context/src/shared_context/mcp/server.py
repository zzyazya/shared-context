from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from ..plugin.sidecar import LocalSidecar
from ..contracts.utils import to_plain
from ..version import __version__


def route_shared_context_command(
    command_text: str,
    workspace_path: str = ".",
    user_id_hint: str = "",
    limit: int = 10,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).route_shared_context_command(command_text, workspace_path, user_id_hint, limit)


def ensure_workspace_ready(workspace_path: str = ".", user_id_hint: str = "", ctx_home: str | None = None, team_home: str | None = None) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).ensure_workspace_ready(workspace_path, user_id_hint)


def setup_workspace(
    workspace_path: str = ".",
    user_id: str = "",
    display_name: str = "",
    team_id: str = "default-team",
    workspace_id: str = "",
    opened_by_agent: str = "mcp",
    confirmed_by_user: bool = False,
    index_project_context: bool = True,
    force: bool = False,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).setup_workspace(
        workspace_path=workspace_path,
        user_id=user_id,
        display_name=display_name,
        team_id=team_id,
        workspace_id=workspace_id,
        opened_by_agent=opened_by_agent,
        confirmed_by_user=confirmed_by_user,
        index_project_context=index_project_context,
        force=force,
    )


def list_context_resources(
    query: str = "",
    scope: str = "all",
    workspace_path: str = ".",
    limit: int = 10,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).recommend_context_resources(query, scope, workspace_path, limit)


def recommend_context_resources(**kwargs: Any) -> dict[str, Any]:
    return list_context_resources(**kwargs)


def inspect_context_resource(resource_id: str, workspace_path: str = ".", ctx_home: str | None = None, team_home: str | None = None) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).inspect_context_resource(resource_id, workspace_path)


def check_context_access(resource_id: str, workspace_path: str = ".", ctx_home: str | None = None, team_home: str | None = None) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).check_context_access(resource_id, workspace_path)


def read_context_resource(
    resource_id: str,
    operation: str = "summary",
    query: str = "",
    start_line: int = 1,
    line_count: int = 80,
    max_results: int = 20,
    workspace_path: str = ".",
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).read_context_resource(
        resource_id=resource_id,
        operation=operation,
        query=query,
        start_line=start_line,
        line_count=line_count,
        max_results=max_results,
        workspace_path=workspace_path,
    )


def get_context_pack(
    resource_ids: list[str],
    task: str = "当前任务",
    load_mode: str = "full_text",
    scope: str = "workspace",
    workspace_path: str = ".",
    activation: str = "confirmed_by_user",
    max_tokens: int = 6000,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).get_context_pack(resource_ids, task, load_mode, scope, workspace_path, activation, max_tokens)


def request_context_access(resource_id: str, reason: str = "", requested_by: str = "", ctx_home: str | None = None, team_home: str | None = None) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).request_context_access(resource_id, reason, requested_by)


def submit_context_resource(
    resource_id: str,
    visibility: str = "team",
    read_principals: list[str] | None = None,
    confirmed_by_user: bool = False,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).submit_context_resource(resource_id, visibility, read_principals, confirmed_by_user)


def create_public_project_view(
    workspace_path: str = ".",
    project_id: str = "",
    display_name: str = "",
    confirmed_by_user: bool = False,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).create_public_project_view(workspace_path, project_id, display_name, confirmed_by_user)


def set_project_maintainers(
    project_id: str,
    maintainer_user_ids: list[str],
    display_name: str = "",
    create_if_missing: bool = False,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).set_project_maintainers(project_id, maintainer_user_ids, display_name, create_if_missing)


def run_central_maintenance(limit: int = 20, ctx_home: str | None = None, team_home: str | None = None) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).run_central_maintenance(limit=limit)


def revoke_context_resource(resource_id: str, ctx_home: str | None = None, team_home: str | None = None) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).revoke_context_resource(resource_id)


def doctor_context(
    workspace_path: str = ".",
    check_llm: bool = False,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).doctor_context(workspace_path, check_llm=check_llm)


def sidecar(ctx_home: str | None = None, team_home: str | None = None) -> LocalSidecar:
    return LocalSidecar(Path(ctx_home) if ctx_home else None, Path(team_home) if team_home else None)


def tool_registry() -> dict[str, Callable[..., dict[str, Any]]]:
    return {
        "route_shared_context_command_tool": route_shared_context_command,
        "ensure_workspace_ready_tool": ensure_workspace_ready,
        "setup_workspace_tool": setup_workspace,
        "recommend_context_resources_tool": recommend_context_resources,
        "list_context_resources_tool": list_context_resources,
        "inspect_context_resource_tool": inspect_context_resource,
        "check_context_access_tool": check_context_access,
        "read_context_resource_tool": read_context_resource,
        "get_context_pack_tool": get_context_pack,
        "request_context_access_tool": request_context_access,
        "submit_context_resource_tool": submit_context_resource,
        "create_public_project_view_tool": create_public_project_view,
        "set_project_maintainers_tool": set_project_maintainers,
        "run_central_maintenance_tool": run_central_maintenance,
        "revoke_context_resource_tool": revoke_context_resource,
        "doctor_context_tool": doctor_context,
    }


def tool_descriptions() -> dict[str, str]:
    return {
        "route_shared_context_command_tool": "MANDATORY router for exact shared-context mentions. If a user message starts with @shared-context, call this tool before file search, grep, shell commands, project startup, or normal task handling. If the result includes agent_setup_flow, collect the listed user_id in chat when needed and then call setup_workspace_tool; do not tell the user to run CLI commands for normal setup.",
        "ensure_workspace_ready_tool": "First-interaction setup check. Never writes state. If status is identity_required, use agent_setup_flow to ask for user_id inside the Agent chat, then call setup_workspace_tool. If status is setup_required and identity exists, call setup_workspace_tool directly.",
        "setup_workspace_tool": "Enable the current Agent-opened directory as the workspace after user_id is known. Does not auto-promote to Git or SVN root.",
        "recommend_context_resources_tool": "Recommend visible Context Resource Manifests by task intent. Returns metadata only, never raw source text.",
        "list_context_resources_tool": "List visible Context Resource Manifests. Returns metadata only, never raw source text, and does not reindex the project.",
        "inspect_context_resource_tool": "Inspect one Context Resource Manifest without returning raw source text or an internal locator. Returns usage guidance telling the Agent whether to use normal local file tools or shared-context read tools.",
        "check_context_access_tool": "Check whether shared-context can load a resource through policy and content strategy. Returns allowed progressive read operations.",
        "read_context_resource_tool": "Progressively read one visible resource by resource_id only. For current-workspace local files, return local-file-tool guidance instead of raw text; for teammate resources, never use path_display as a remote file path.",
        "get_context_pack_tool": "Resolve selected visible resources as a Context Pack. Current-workspace local files appear in local_file_references for native Agent file tools; teammate/snapshot resources may appear in loaded_resources.",
        "request_context_access_tool": "Write a local access request for a resource that cannot be loaded now.",
        "submit_context_resource_tool": "Publish a local resource manifest to the Team Broker. Central Steward will classify and route it directly. Does not upload raw source text by default.",
        "create_public_project_view_tool": "Create or update the current workspace as a public project view after project maintainer confirmation. This creates project identity, route preset, and official resource view metadata; it does not upload project source files.",
        "set_project_maintainers_tool": "Set project maintainer user ids in gz#### format. Use this administrative path to decide who can confirm public project creation and manage official project resources.",
        "run_central_maintenance_tool": "Ask the central broker to process queued Central Steward maintenance jobs, including pending retries and non-destructive proposals.",
        "revoke_context_resource_tool": "Revoke an owner-published resource and remove it from normal recommendation and read paths.",
        "doctor_context_tool": "Run local diagnostics for Sidecar, MCP, Team Broker, registry, policy, queue, audit, and optionally Central Steward LLM connectivity.",
    }


def tool_schemas() -> dict[str, dict[str, Any]]:
    string = {"type": "string"}
    boolean = {"type": "boolean"}
    integer = {"type": "integer"}
    string_array = {"type": "array", "items": {"type": "string"}}
    def schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
        home = {
            "ctx_home": string,
            "team_home": string,
        }
        return {
            "type": "object",
            "properties": {**properties, **home},
            "required": required or [],
            "additionalProperties": False,
        }

    return {
        "route_shared_context_command_tool": schema(
            {"command_text": string, "workspace_path": string, "user_id_hint": string, "limit": integer},
            ["command_text"],
        ),
        "ensure_workspace_ready_tool": schema({"workspace_path": string, "user_id_hint": string}),
        "setup_workspace_tool": schema(
            {
                "workspace_path": string,
                "user_id": string,
                "display_name": string,
                "team_id": string,
                "workspace_id": string,
                "opened_by_agent": string,
                "confirmed_by_user": boolean,
                "index_project_context": boolean,
                "force": boolean,
            }
        ),
        "recommend_context_resources_tool": schema({"query": string, "scope": string, "workspace_path": string, "limit": integer}),
        "list_context_resources_tool": schema({"query": string, "scope": string, "workspace_path": string, "limit": integer}),
        "inspect_context_resource_tool": schema({"resource_id": string, "workspace_path": string}, ["resource_id"]),
        "check_context_access_tool": schema({"resource_id": string, "workspace_path": string}, ["resource_id"]),
        "read_context_resource_tool": schema(
            {
                "resource_id": string,
                "operation": string,
                "query": string,
                "start_line": integer,
                "line_count": integer,
                "max_results": integer,
                "workspace_path": string,
            },
            ["resource_id"],
        ),
        "get_context_pack_tool": schema(
            {
                "resource_ids": string_array,
                "task": string,
                "load_mode": string,
                "scope": string,
                "workspace_path": string,
                "activation": string,
                "max_tokens": integer,
            },
            ["resource_ids"],
        ),
        "request_context_access_tool": schema({"resource_id": string, "reason": string, "requested_by": string}, ["resource_id"]),
        "submit_context_resource_tool": schema(
            {"resource_id": string, "visibility": string, "read_principals": string_array, "confirmed_by_user": boolean},
            ["resource_id"],
        ),
        "create_public_project_view_tool": schema(
            {"workspace_path": string, "project_id": string, "display_name": string, "confirmed_by_user": boolean}
        ),
        "set_project_maintainers_tool": schema(
            {"project_id": string, "maintainer_user_ids": string_array, "display_name": string, "create_if_missing": boolean},
            ["project_id", "maintainer_user_ids"],
        ),
        "run_central_maintenance_tool": schema({"limit": integer}),
        "revoke_context_resource_tool": schema({"resource_id": string}, ["resource_id"]),
        "doctor_context_tool": schema({"workspace_path": string, "check_llm": boolean}),
    }


def serve_fastmcp() -> bool:
    try:
        from mcp.server.fastmcp import FastMCP
    except Exception:
        return False
    mcp = FastMCP("shared-context")
    registry = tool_registry()
    descriptions = tool_descriptions()

    def logged(name: str, callback: Callable[..., dict[str, Any]], kwargs: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        call_id = uuid4().hex[:10]
        try:
            result = callback(**kwargs)
        except Exception as exc:
            return {"status": "error", "call_id": call_id, "error_type": type(exc).__name__, "error": str(exc)}
        result.setdefault("call_id", call_id)
        result.setdefault("duration_ms", int((time.monotonic() - started) * 1000))
        return result

    for tool_name, callback in registry.items():
        def make_tool(name: str, func: Callable[..., dict[str, Any]]):
            def tool(**kwargs: Any) -> dict[str, Any]:
                return logged(name, func, kwargs)
            tool.__name__ = name
            tool.__doc__ = descriptions[name]
            return tool

        mcp.tool()(make_tool(tool_name, callback))
    mcp.run()
    return True


def serve_json_rpc() -> None:
    registry = tool_registry()
    descriptions = tool_descriptions()
    for raw_line in sys.stdin:
        if not raw_line.strip():
            continue
        try:
            request = json.loads(raw_line)
            response = handle_json_rpc(request, registry, descriptions)
        except Exception as exc:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": str(exc)}}
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def handle_json_rpc(request: dict[str, Any], registry: dict[str, Callable[..., dict[str, Any]]], descriptions: dict[str, str]) -> dict[str, Any]:
    method = request.get("method")
    request_id = request.get("id")
    schemas = tool_schemas()
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "shared-context", "version": __version__},
            },
        }
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "tools": [
                    {
                        "name": name,
                        "description": descriptions[name],
                        "inputSchema": schemas.get(name, {"type": "object", "additionalProperties": False}),
                    }
                    for name in registry
                ]
            },
        }
    if method == "tools/call":
        params = request.get("params", {})
        name = params.get("name")
        arguments = params.get("arguments", {})
        if name not in registry:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": f"unknown tool: {name}"}}
        result = registry[name](**arguments)
        text = json.dumps(to_plain(result), ensure_ascii=False, indent=2)
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"content": [{"type": "text", "text": text}], "structuredContent": to_plain(result)},
        }
    if method == "notifications/initialized":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"unknown method: {method}"}}


def main() -> None:
    if not serve_fastmcp():
        serve_json_rpc()


if __name__ == "__main__":  # pragma: no cover
    main()
