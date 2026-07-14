from __future__ import annotations

import json
import inspect
import sys
import time
from pathlib import Path
from typing import Any, Callable, Literal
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


def setup_identity(
    user_id: str,
    display_name: str = "",
    team_id: str = "default-team",
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).setup_identity(user_id=user_id, display_name=display_name, team_id=team_id)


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


ResourceScope = Literal["all", "workspace", "team", "project", "personal", "private"]
ReadOperation = Literal["summary", "search", "line_range", "full_text"]
LoadMode = Literal["summary", "full_text"]
PublishVisibility = Literal["team", "project"]
PackActivation = Literal["confirmed_by_user", "explicit_context", "task_required"]
PersonalPermissionPreset = Literal["unchanged", "default", "local_only", "strict_private", "team_sharing_off", "team_sharing_on"]
ContextTriggerName = Literal["explicit_refresh", "service_reconcile"]


def set_personal_permissions(
    preset: PersonalPermissionPreset = "unchanged",
    route_enabled: bool | None = None,
    hook_observation_enabled: bool | None = None,
    upload_enabled: bool | None = None,
    share_enabled: bool | None = None,
    workspace_index_enabled: bool | None = None,
    personal_asset_discovery_enabled: bool | None = None,
    artifact_index_enabled: bool | None = None,
    owner_read_through_enabled: bool | None = None,
    team_broker_enabled: bool | None = None,
    snapshot_fallback_enabled: bool | None = None,
    distill_enabled: bool | None = None,
    allowed_personal_asset_roots: list[str] | None = None,
    append_personal_asset_roots: list[str] | None = None,
    remove_personal_asset_roots: list[str] | None = None,
    blocked_patterns: list[str] | None = None,
    allowed_text_extensions: list[str] | None = None,
    max_read_bytes: int | None = None,
    dry_run: bool = False,
    confirmed_by_user: bool = False,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).set_personal_permissions(
        preset=preset,
        route_enabled=route_enabled,
        hook_observation_enabled=hook_observation_enabled,
        upload_enabled=upload_enabled,
        share_enabled=share_enabled,
        workspace_index_enabled=workspace_index_enabled,
        personal_asset_discovery_enabled=personal_asset_discovery_enabled,
        artifact_index_enabled=artifact_index_enabled,
        owner_read_through_enabled=owner_read_through_enabled,
        team_broker_enabled=team_broker_enabled,
        snapshot_fallback_enabled=snapshot_fallback_enabled,
        distill_enabled=distill_enabled,
        allowed_personal_asset_roots=allowed_personal_asset_roots,
        append_personal_asset_roots=append_personal_asset_roots,
        remove_personal_asset_roots=remove_personal_asset_roots,
        blocked_patterns=blocked_patterns,
        allowed_text_extensions=allowed_text_extensions,
        max_read_bytes=max_read_bytes,
        dry_run=dry_run,
        confirmed_by_user=confirmed_by_user,
    )


def run_context_trigger(
    event: ContextTriggerName = "explicit_refresh",
    workspace_path: str = ".",
    all_workspaces: bool = False,
    min_interval_seconds: int | None = None,
    force: bool = False,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).run_context_triggers(
        workspace_path=workspace_path,
        trigger_name=event,
        min_interval_seconds=min_interval_seconds,
        force=force,
        all_workspaces=all_workspaces,
    )


def list_context_resources(
    query: str = "",
    scope: ResourceScope = "all",
    workspace_path: str = ".",
    limit: int = 10,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).recommend_context_resources(query, scope, workspace_path, limit)


def recommend_context_resources(
    query: str = "",
    scope: ResourceScope = "all",
    workspace_path: str = ".",
    limit: int = 10,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return list_context_resources(query=query, scope=scope, workspace_path=workspace_path, limit=limit, ctx_home=ctx_home, team_home=team_home)


def inspect_user_context(target_user_id: str, workspace_path: str = ".", limit: int = 20, ctx_home: str | None = None, team_home: str | None = None) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).inspect_user_context(target_user_id=target_user_id, workspace_path=workspace_path, limit=limit)


def inspect_context_resource(resource_id: str, workspace_path: str = ".", ctx_home: str | None = None, team_home: str | None = None) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).inspect_context_resource(resource_id, workspace_path)


def check_context_access(resource_id: str, workspace_path: str = ".", ctx_home: str | None = None, team_home: str | None = None) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).check_context_access(resource_id, workspace_path)


def read_context_resource(
    resource_id: str,
    operation: ReadOperation = "summary",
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
    load_mode: LoadMode = "full_text",
    scope: ResourceScope = "workspace",
    workspace_path: str = ".",
    activation: PackActivation = "confirmed_by_user",
    max_tokens: int = 6000,
    ctx_home: str | None = None,
    team_home: str | None = None,
) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).get_context_pack(resource_ids, task, load_mode, scope, workspace_path, activation, max_tokens)


def request_context_access(resource_id: str, reason: str = "", requested_by: str = "", ctx_home: str | None = None, team_home: str | None = None) -> dict[str, Any]:
    return sidecar(ctx_home, team_home).request_context_access(resource_id, reason, requested_by)


def submit_context_resource(
    resource_id: str,
    visibility: PublishVisibility = "team",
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
        "setup_identity_tool": setup_identity,
        "setup_workspace_tool": setup_workspace,
        "set_personal_permissions_tool": set_personal_permissions,
        "run_context_trigger_tool": run_context_trigger,
        "recommend_context_resources_tool": recommend_context_resources,
        "list_context_resources_tool": list_context_resources,
        "inspect_user_context_tool": inspect_user_context,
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
        "route_shared_context_command_tool": "MANDATORY router for every user message that literally starts with @shared-context. Use this tool first for Chinese triggers such as “@shared-context 启用当前项目”“@shared-context 加载当前项目规则”“@shared-context 关闭团队分享”. Do not interpret “启用当前项目” as starting/running a server, npm script, backend service, database, or business app; in shared-context it means enabling/registering the current Agent-opened workspace through MCP setup. Pass command_text as the full user message and workspace_path as the absolute path of the current business project, not the shared-context plugin repository unless that repository is the target. If the result includes agent_setup_flow or next_mcp_call, continue with that exact MCP call after collecting any missing user_id in chat; do not tell normal users to run CLI commands.",
        "ensure_workspace_ready_tool": "Read-only readiness check for the current Agent-opened project. Use only for governance flows that explicitly enable, refresh, index, or publish the current project. Do not call this before normal central search/recommend/read usage; those only require identity. It never writes state. If status is identity_required for a usage-only flow, prefer setup_identity_tool; for an explicit project-enable flow, ask for gz#### user_id and then call setup_workspace_tool.",
        "setup_identity_tool": "Use to register or update only the local shared-context identity for usage-side central search and reads. Call when the user wants to find or load shared resources from an unenabled/private project and no identity exists. This writes identity/device state and owner endpoint registration only; it does not enable, index, publish, or govern the current project.",
        "setup_workspace_tool": "Enable the current Agent-opened directory as a private local workspace after the user_id is known. This writes identity/workspace/index state and may index project context. It does not promote to a Git/SVN root and does not create a public project. workspace_path must be the business project the user has open; confirmed_by_user should be true only after the user has accepted this workspace path.",
        "set_personal_permissions_tool": "Use to view, preview, or update the current user's local personal shared-context permissions in Agent chat. This controls only LocalPolicies on this machine, such as local routing, publishing/sharing, Team Broker participation, owner read-through, workspace indexing, personal asset discovery, artifact indexing, snapshot fallback, allowed personal roots, text extensions, and max read size. It never grants team access, never changes project maintainers, and never modifies central resource ACLs. For any real mutation, first explain changed_fields to the user and call again with confirmed_by_user=true; use dry_run=true for a preview.",
        "run_context_trigger_tool": "Run one explicit shared-context trigger. Use explicit_refresh when the user or Agent asks to refresh project context, and service_reconcile for low-frequency Sidecar startup/recovery compensation across enabled workspaces. Observed-context events such as agent_window_long_silence_observed enter through the generic event pipeline rather than this manual trigger tool. This does not watch files, does not poll continuously, and does not enable a workspace; call setup_workspace_tool first when the workspace is not ready.",
        "recommend_context_resources_tool": "Recommend visible Context Resource Manifests for a specific task/query. Use when the user asks whether there is an available workflow, skill, rule, method, teammate resource, example, demo flow, or reusable context, including Chinese requests like “有没有做 demo 的工作流”. Requires shared-context identity but does not require the current project to be enabled; workspace_path is optional relevance context only. Returns metadata, summaries, reasons, and resource_id values only; never returns raw source text. Show candidates for the user/Agent to choose, then use get_context_pack_tool or read_context_resource_tool for authorized loading.",
        "list_context_resources_tool": "List visible Context Resource Manifests with optional query/scope filters. Use for browsing or debugging available resources, not for loading content. It does not reindex and never returns raw source text or private locators. Prefer recommend_context_resources_tool when the user has a concrete task intent.",
        "inspect_user_context_tool": "Inspect one gz#### user's visible shared-context footprint: user profile, owner endpoint status, visible projects inferred from authorized resources, visible resource summaries, and capability summaries. Use when the user asks what projects/resources/capabilities a teammate has, such as “gz1188 这个用户有什么项目”. Requires identity but does not require the current project to be enabled. It returns only resources visible to the requester; permission-hidden resources are not disclosed beyond aggregate counts.",
        "inspect_context_resource_tool": "Inspect one visible resource by resource_id before loading it. Returns sanitized manifest metadata, applicability, limitations, usage_guidance, and next actions. It never returns raw source text or an internal owner locator. Use this when you need to decide whether to use local file tools, read_context_resource_tool, get_context_pack_tool, or request access.",
        "check_context_access_tool": "Check policy and content-strategy access for one visible resource_id. Returns statuses such as readable_now, summary_only, needs_permission, or not_found plus allowed operations and risk policy. Call before loading if the resource looks sensitive or if the user asks why something cannot be read.",
        "read_context_resource_tool": "Progressively read exactly one visible resource_id. operation must be summary, search, line_range, or full_text. Requires identity but not an enabled current project for team/teammate resources. For current-workspace local files this returns guidance to use native Agent file tools instead of duplicating file reads; for teammate/team resources it reads only through shared-context authorization. Never treat path_display as a local path for remote resources.",
        "get_context_pack_tool": "Build a Context Pack from selected resource_ids for the current task. Use after recommendations or user confirmation when multiple resources should be loaded together. Requires identity but not an enabled current project for team/teammate resources. Current-workspace local files appear in local_file_references for native Agent file tools; teammate/snapshot resources may appear in loaded_resources; skipped_resources must not be claimed as read. Respect max_tokens and usage_instructions.",
        "request_context_access_tool": "Create a local access request for a resource_id that is not readable now. Use only after inspect/check/read/pack indicates needs_permission, owner_offline, summary_only when full text is needed, or another access blocker. Include a human-readable reason tied to the current task and requested_by if known.",
        "submit_context_resource_tool": "Publish an already indexed local resource manifest to the Team Broker. Use when the owner/user explicitly confirms sharing a resource. This publishes manifest/summary/tags/permissions for central discovery; it does not upload raw source text by default. Central Steward will classify and route it after publication. Do not use this to create a public project.",
        "create_public_project_view_tool": "Create or update the current Agent-opened workspace as a public project view after maintainer/user confirmation. workspace_path must be the absolute path of the business project the user is talking about, such as weiguang, not the shared-context plugin repository unless explicitly requested. This creates project identity, route preset, and official resource view metadata; it does not upload project source files. If unsure, call route_shared_context_command_tool first with the user's @shared-context request.",
        "set_project_maintainers_tool": "Administrative tool to replace or initialize project maintainer user ids in gz#### format. Use only when the user is acting as a team admin or existing project maintainer and explicitly asks to manage maintainers. Maintainers can confirm public project creation and manage official resources. Do not infer maintainers from chat participants without confirmation.",
        "run_central_maintenance_tool": "Ask the central broker to process queued Central Steward maintenance jobs, such as pending LLM retries, non-destructive merge proposals, and official-resource candidates. Use for admin/diagnostic maintenance, not for normal user recommendation or loading. It returns processed job summaries and should not be treated as user-facing content.",
        "revoke_context_resource_tool": "Revoke an owner-published resource by resource_id so it disappears from normal recommendation and read paths. Use only when the owner/user explicitly asks to unpublish or revoke that resource. This affects central visibility; it does not delete the original local file.",
        "doctor_context_tool": "Run local diagnostics for Sidecar, MCP registration health, Team Broker connectivity, identity/workspace state, registry, policy, queue, audit, caches, and optionally Central Steward LLM connectivity. Use when setup/install/status seems broken. check_llm may make a live LLM connectivity probe; keep it false unless the user asks to verify LLM configuration.",
    }


def tool_schemas() -> dict[str, dict[str, Any]]:
    def text(description: str, default: str | None = None, enum: list[str] | None = None, pattern: str | None = None) -> dict[str, Any]:
        value: dict[str, Any] = {"type": "string", "description": description}
        if default is not None:
            value["default"] = default
        if enum:
            value["enum"] = enum
        if pattern:
            value["pattern"] = pattern
        return value

    def boolean_prop(description: str, default: bool | None = None) -> dict[str, Any]:
        value: dict[str, Any] = {"type": "boolean", "description": description}
        if default is not None:
            value["default"] = default
        return value

    def integer_prop(description: str, default: int | None = None, minimum: int | None = None, maximum: int | None = None) -> dict[str, Any]:
        value: dict[str, Any] = {"type": "integer", "description": description}
        if default is not None:
            value["default"] = default
        if minimum is not None:
            value["minimum"] = minimum
        if maximum is not None:
            value["maximum"] = maximum
        return value

    def string_array(description: str, default: list[str] | None = None) -> dict[str, Any]:
        value: dict[str, Any] = {"type": "array", "items": {"type": "string"}, "description": description}
        if default is not None:
            value["default"] = default
        return value

    workspace_path = {
        "type": "string",
        "description": "Absolute path of the current Agent-opened business project. Do not use the shared-context plugin repository unless that is the user's actual target.",
        "default": ".",
    }
    project_id = {
        "type": "string",
        "description": "Stable project id. Leave empty to derive it from the enabled workspace.",
        "default": "",
    }
    display_name = {
        "type": "string",
        "description": "Human-readable project display name. Leave empty to derive it from the workspace.",
        "default": "",
    }
    resource_id = text("Exact Context Resource ID returned by central search, recommendation, or inspect. Do not invent it from a title.", pattern=r"^(res|ctx)_[A-Za-z0-9_\-]+$")
    query = text("Natural-language task or search query. Keep the user's wording when possible, e.g. “当前有没有做 demo 的工作流”.", default="")
    scope = text("Resource scope filter.", default="all", enum=["all", "workspace", "team", "project", "personal", "private"])
    pack_scope = text("Scope label to render into the Context Pack.", default="workspace", enum=["all", "workspace", "team", "project", "personal", "private"])
    limit = integer_prop("Maximum number of resources/results to return.", default=10, minimum=1, maximum=50)
    ctx_home = text("Advanced test override for SHARED_CONTEXT_HOME. Usually omit.", default="")
    team_home = text("Advanced test override for SHARED_CONTEXT_TEAM_HOME. Usually omit.", default="")
    user_id = text("shared-context user id in gz#### format, collected from the user in chat.", default="", pattern=r"^gz\d{4}$")
    team_id = text("Team id for the identity. Usually keep default-team unless the user/team config says otherwise.", default="default-team")
    workspace_id = text("Optional stable workspace id. Leave empty to derive from the workspace path.", default="")
    opened_by_agent = text("Agent/client identifier writing this setup state.", default="mcp")
    confirmed_by_user = boolean_prop("True only after the user has confirmed the action/path in chat.", default=False)
    check_llm = boolean_prop("When true, also probe Central Steward LLM connectivity. This may call the configured LLM endpoint.", default=False)
    personal_permission_preset = text(
        "Quick local personal permission preset. unchanged only reads or applies explicit fields; default resets LocalPolicies defaults; local_only keeps local route/indexing but disables team broker/sharing/read-through; strict_private also disables personal asset discovery; team_sharing_off allows consuming Team Broker but disables publishing and owner read-through; team_sharing_on restores team sharing participation.",
        default="unchanged",
        enum=["unchanged", "default", "local_only", "strict_private", "team_sharing_off", "team_sharing_on"],
    )
    context_trigger_event = text(
        "Explicit shared-context trigger to run. explicit_refresh is a user/Agent requested refresh; service_reconcile is a low-frequency startup/recovery pass.",
        default="explicit_refresh",
        enum=["explicit_refresh", "service_reconcile"],
    )

    def schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
        home = {
            "ctx_home": ctx_home,
            "team_home": team_home,
        }
        return {
            "type": "object",
            "properties": {**properties, **home},
            "required": required or [],
            "additionalProperties": False,
        }

    return {
        "route_shared_context_command_tool": schema(
            {
                "command_text": text("Full user message beginning with @shared-context. Preserve the original language and intent."),
                "workspace_path": workspace_path,
                "user_id_hint": text("Optional known gz#### user id if the user already provided it.", default="", pattern=r"^gz\d{4}$"),
                "limit": limit,
            },
            ["command_text"],
        ),
        "ensure_workspace_ready_tool": schema(
            {
                "workspace_path": workspace_path,
                "user_id_hint": text("Optional known gz#### user id if already collected in chat.", default="", pattern=r"^gz\d{4}$"),
            }
        ),
        "setup_identity_tool": schema(
            {
                "user_id": user_id,
                "display_name": text("Optional human-readable user display name. Leave empty unless the user provided one.", default=""),
                "team_id": team_id,
            },
            ["user_id"],
        ),
        "setup_workspace_tool": schema(
            {
                "workspace_path": workspace_path,
                "user_id": user_id,
                "display_name": display_name,
                "team_id": team_id,
                "workspace_id": workspace_id,
                "opened_by_agent": opened_by_agent,
                "confirmed_by_user": confirmed_by_user,
                "index_project_context": boolean_prop("Backward-compatible setup option: whether subscribed routes should perform initial processing after workspace_enabled. The workspace_enabled fact is always emitted after a real enable; false makes Route 1 skip its initial indexing without suppressing the event.", default=True),
                "force": boolean_prop("Force re-enable/re-index when state already exists. Use only when user asks to refresh.", default=False),
            },
            ["workspace_path", "user_id"],
        ),
        "set_personal_permissions_tool": schema(
            {
                "preset": personal_permission_preset,
                "route_enabled": boolean_prop("Local personal switch: allow local recommendation/routing. Omit to leave unchanged."),
                "hook_observation_enabled": boolean_prop("Local personal switch: allow registered Agent hooks to emit low-frequency observed-context events into Sidecar. Omit to leave unchanged."),
                "upload_enabled": boolean_prop("Local personal switch: allow publishing local manifests to Team Broker. Omit to leave unchanged."),
                "share_enabled": boolean_prop("Local personal switch: allow this machine to participate in team sharing. Omit to leave unchanged."),
                "workspace_index_enabled": boolean_prop("Local personal switch: allow enabled workspaces to be indexed locally. Omit to leave unchanged."),
                "personal_asset_discovery_enabled": boolean_prop("Local personal switch: allow discovery under explicitly authorized personal roots. Omit to leave unchanged."),
                "artifact_index_enabled": boolean_prop("Local personal switch: allow indexing a selected artifact file. Omit to leave unchanged."),
                "owner_read_through_enabled": boolean_prop("Local personal switch: allow other authorized users to read owner-side resources through this machine by resource_id. Omit to leave unchanged."),
                "team_broker_enabled": boolean_prop("Local personal switch: allow Team Broker connectivity for team catalog, publish, read-through, and access requests. Omit to leave unchanged."),
                "snapshot_fallback_enabled": boolean_prop("Local personal switch: allow authorized summary snapshot fallback when an owner is offline. Omit to leave unchanged."),
                "distill_enabled": boolean_prop("Reserved local personal switch for future local distillation. Omit to leave unchanged."),
                "allowed_personal_asset_roots": string_array("Replace the complete list of local directories that personal asset discovery may scan. Use absolute paths; empty list clears the authorization. Omit to leave unchanged."),
                "append_personal_asset_roots": string_array("Append local directories to allowed_personal_asset_roots without replacing the existing list. Omit to leave unchanged."),
                "remove_personal_asset_roots": string_array("Remove local directories from allowed_personal_asset_roots. Omit to leave unchanged."),
                "blocked_patterns": string_array("Advanced: replace local blocked path patterns. Required safety patterns such as .env, .git/**, and .shared-context/** are always kept."),
                "allowed_text_extensions": string_array("Advanced: replace allowed text extensions for local source reads, such as .md or .json. Omit to leave unchanged."),
                "max_read_bytes": integer_prop("Advanced: local maximum bytes per source read. Omit to leave unchanged.", minimum=1024, maximum=1048576),
                "dry_run": boolean_prop("When true, preview changed_fields and policy_logic without writing local state.", default=False),
                "confirmed_by_user": boolean_prop("Required true for any mutation after the Agent has explained changed_fields to the user. Not needed for read-only/no-change or dry_run preview.", default=False),
            }
        ),
        "run_context_trigger_tool": schema(
            {
                "event": context_trigger_event,
                "workspace_path": workspace_path,
                "all_workspaces": boolean_prop("When true, run the trigger against every enabled local workspace. Usually only service_reconcile should use this.", default=False),
                "min_interval_seconds": integer_prop("Optional throttle override in seconds. Omit to use the trigger default; 0 disables throttling for this call.", minimum=0),
                "force": boolean_prop("Bypass trigger throttling. Use for explicit user refreshes or diagnostics, not for normal service reconciliation.", default=False),
            }
        ),
        "recommend_context_resources_tool": schema({"query": query, "scope": scope, "workspace_path": workspace_path, "limit": limit}),
        "list_context_resources_tool": schema({"query": query, "scope": scope, "workspace_path": workspace_path, "limit": limit}),
        "inspect_user_context_tool": schema(
            {
                "target_user_id": text("Target shared-context user id to inspect, in gz#### format.", pattern=r"^gz\d{4}$"),
                "workspace_path": workspace_path,
                "limit": integer_prop("Maximum projects/resources/capabilities to return.", default=20, minimum=1, maximum=50),
            },
            ["target_user_id"],
        ),
        "inspect_context_resource_tool": schema({"resource_id": resource_id, "workspace_path": workspace_path}, ["resource_id"]),
        "check_context_access_tool": schema({"resource_id": resource_id, "workspace_path": workspace_path}, ["resource_id"]),
        "read_context_resource_tool": schema(
            {
                "resource_id": resource_id,
                "operation": text("Progressive read operation.", default="summary", enum=["summary", "search", "line_range", "full_text"]),
                "query": text("Search query when operation is search. Ignored for summary/full_text/line_range.", default=""),
                "start_line": integer_prop("1-based starting line when operation is line_range.", default=1, minimum=1),
                "line_count": integer_prop("Number of lines to read when operation is line_range.", default=80, minimum=1, maximum=500),
                "max_results": integer_prop("Maximum matches when operation is search.", default=20, minimum=1, maximum=100),
                "workspace_path": workspace_path,
            },
            ["resource_id"],
        ),
        "get_context_pack_tool": schema(
            {
                "resource_ids": string_array("Resource IDs selected from central search, recommendation, or inspect results.", default=[]),
                "task": text("Current user task; used as the Context Pack heading and relevance hint.", default="当前任务"),
                "load_mode": text("How much authorized remote/snapshot content to load.", default="full_text", enum=["summary", "full_text"]),
                "scope": pack_scope,
                "workspace_path": workspace_path,
                "activation": text("Why these resources are being loaded.", default="confirmed_by_user", enum=["confirmed_by_user", "explicit_context", "task_required"]),
                "max_tokens": integer_prop("Approximate pack token budget; content may be trimmed with explanation.", default=6000, minimum=500, maximum=50000),
            },
            ["resource_ids"],
        ),
        "request_context_access_tool": schema(
            {
                "resource_id": resource_id,
                "reason": text("Human-readable reason tied to the current task and why access is needed.", default=""),
                "requested_by": text("Requesting user id if known; otherwise omit and shared-context uses current identity.", default=""),
            },
            ["resource_id"],
        ),
        "submit_context_resource_tool": schema(
            {
                "resource_id": resource_id,
                "visibility": text("Publication target. team makes it team-visible; project associates with project governance.", default="team", enum=["team", "project"]),
                "read_principals": string_array("Optional allowed reader principals/user ids. Empty means default policy.", default=[]),
                "confirmed_by_user": confirmed_by_user,
            },
            ["resource_id"],
        ),
        "create_public_project_view_tool": schema(
            {"workspace_path": workspace_path, "project_id": project_id, "display_name": display_name, "confirmed_by_user": confirmed_by_user},
            ["workspace_path", "confirmed_by_user"],
        ),
        "set_project_maintainers_tool": schema(
            {
                "project_id": text("Project id whose maintainer list should be replaced/initialized."),
                "maintainer_user_ids": string_array("Complete maintainer user id list in gz#### format. This is replacement semantics."),
                "display_name": display_name,
                "create_if_missing": boolean_prop("Allow creating the project record if it does not exist. Use only for admin/bootstrap flows.", default=False),
            },
            ["project_id", "maintainer_user_ids"],
        ),
        "run_central_maintenance_tool": schema({"limit": integer_prop("Maximum queued maintenance jobs to process.", default=20, minimum=1, maximum=100)}),
        "revoke_context_resource_tool": schema({"resource_id": resource_id}, ["resource_id"]),
        "doctor_context_tool": schema({"workspace_path": workspace_path, "check_llm": check_llm}),
    }


def make_fastmcp_tool(name: str, callback: Callable[..., dict[str, Any]], description: str) -> Callable[..., dict[str, Any]]:
    signature = inspect.signature(callback, eval_str=True)

    def tool(*args: Any, **kwargs: Any) -> dict[str, Any]:
        bound = signature.bind_partial(*args, **kwargs)
        return logged_tool_call(name, callback, dict(bound.arguments))

    tool.__name__ = name
    tool.__qualname__ = name
    tool.__doc__ = description
    tool.__annotations__ = dict(getattr(callback, "__annotations__", {}))
    tool.__signature__ = signature  # type: ignore[attr-defined]
    return tool


def logged_tool_call(name: str, callback: Callable[..., dict[str, Any]], kwargs: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    call_id = uuid4().hex[:10]
    try:
        result = callback(**kwargs)
    except Exception as exc:
        return {"status": "error", "call_id": call_id, "tool_name": name, "error_type": type(exc).__name__, "error": str(exc)}
    result.setdefault("call_id", call_id)
    result.setdefault("tool_name", name)
    result.setdefault("duration_ms", int((time.monotonic() - started) * 1000))
    return result


def serve_fastmcp() -> bool:
    try:
        from mcp.server.fastmcp import FastMCP
    except Exception:
        return False
    mcp = FastMCP("shared-context")
    registry = tool_registry()
    descriptions = tool_descriptions()

    for tool_name, callback in registry.items():
        mcp.tool(name=tool_name, description=descriptions[tool_name])(make_fastmcp_tool(tool_name, callback, descriptions[tool_name]))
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
        if response is None:
            continue
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def handle_json_rpc(request: dict[str, Any], registry: dict[str, Callable[..., dict[str, Any]]], descriptions: dict[str, str]) -> dict[str, Any] | None:
    method = request.get("method")
    request_id = request.get("id")
    schemas = tool_schemas()
    # JSON-RPC notifications have no id and must not receive a response.
    if isinstance(method, str) and method.startswith("notifications/"):
        return None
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
    if request_id is None:
        return None
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"unknown method: {method}"}}


def main() -> None:
    if not serve_fastmcp():
        serve_json_rpc()


if __name__ == "__main__":  # pragma: no cover
    main()
