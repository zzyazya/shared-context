from __future__ import annotations

import asyncio
import hashlib
import json
import inspect
import os
import re
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal
from uuid import uuid4

from ..plugin.sidecar import LocalSidecar
from ..plugin.assist_runtime.application.attention_contracts import (
    ATTENTION_COMMAND_OPERATIONS,
    ATTENTION_COMMAND_SCHEMA,
    ATTENTION_CONTROL_SOURCES,
)
from ..plugin.assist_runtime.application.contracts import (
    CONSUMPTION_RESULT_EXTENTS,
    MAX_OUTPUT_TARGET_LENGTH,
    REPORTED_CONFLICTS_AGENT_GUIDANCE,
    SEMANTIC_CONTEXT_DEPENDENCIES,
    SEMANTIC_TRIGGER_SOURCES,
    SEMANTIC_EXPLICIT_CONTEXT_VETOES,
    TEAM_METHOD_FOCUS_SCHEMA,
)
from ..plugin.assist_runtime.domain.attention_policy import (
    DELIVERY_MODES,
    SUPPRESSIBLE_NOTICE_KINDS,
)
from ..plugin.assist_runtime.domain.output_use import (
    ASSIST_OUTPUT_USES,
    PROFESSIONAL_LENS_ALLOWED_USES,
)
from ..plugin.assist_runtime.domain.mode_instance import (
    professional_lens_focus_identity_is_valid,
)
from ..plugin.assist_runtime.domain.task_aggregate import TASK_PHASES
from ..plugin.assist_runtime.profiles.consumption_profiles import (
    DEFAULT_PROFILES,
    DIRECT_SEMANTIC_DEPENDENCIES,
)
from ..contracts.design_member import DESIGN_MEMBER_QUERY_MAX_CHARS
from ..contracts.identity import DISPLAY_NAME_MAX_LENGTH, JOB_TITLE_MAX_LENGTH, USER_ID_BODY, USER_ID_PATTERN
from ..contracts.public_project_work import (
    ATTENTION_MODES,
    CATALOG_BUSINESS_LIFECYCLES,
    DELIVERY_SUBJECT_KINDS,
    MAX_PUBLIC_PROJECT_WORK_PROJECT_ID_BYTES,
    PARTICIPATION_MODES,
    PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
    PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
)
from ..contracts.query import SEARCH_QUERY_MAX_CHARS, SEARCH_QUERY_MAX_TERMS
from ..contracts.work_intent import (
    WORK_INTENT_ATTACHMENT_ROLES,
    WORK_INTENT_EVIDENCE_STATUSES,
    WORK_INTENT_ID_PATTERN,
    WORK_INTENT_LINK_KINDS,
    WORK_INTENT_SECTION_KEYS,
    WORK_INTENT_STATUSES,
    WORK_INTENT_TYPES,
)
from ..version import __version__
from .surface import (
    MCP_SURFACE_CONSUMER,
    mcp_surface_tool_names,
    resolve_mcp_surface,
    select_mcp_surface_catalog,
)
from .prompts import register_mcp_prompts
from .tools_v2 import MCP_SERVER_INSTRUCTIONS_V2, V2_TOOL_NAMES, build_v2_tools
from .legacy_catalog import (
    MCP_SERVER_INSTRUCTIONS,
    _ASSIST_CAPABILITIES,
    _ASSIST_DEFAULT_LIMITS,
    _ASSIST_DISCOVERY_SCHEMA_GUIDANCE,
    _ASSIST_MEMBER_ID_RE,
    _ASSIST_TEAM_METHODS_MEMBER_HINT,
    _assist_checkpoint_discovery_description,
    _assist_checkpoint_discovery_example,
    _compact_metadata_text,
    _schema_without_conditions,
    _schema_without_descriptions,
    legacy_tool_descriptions,
    legacy_tool_discovery_descriptions,
    legacy_tool_discovery_schemas,
    legacy_tool_schemas,
)


_SIDECAR_COMPOSITION_ROOT_LOCK = threading.Lock()
def route_shared_context_command(
    command_text: str,
    workspace_path: str = ".",
    user_id_hint: str = "",
    limit: int = 10,
) -> dict[str, Any]:
    return sidecar().route_shared_context_command(command_text, workspace_path, user_id_hint, limit)


def ensure_workspace_ready(workspace_path: str = ".", user_id_hint: str = "") -> dict[str, Any]:
    return sidecar().ensure_workspace_ready(workspace_path, user_id_hint)


def setup_identity(
    user_id: str,
    display_name: str = "",
    team_id: str = "",
    job_title: str = "",
) -> dict[str, Any]:
    return sidecar().setup_identity(
        user_id=user_id, display_name=display_name, team_id=team_id, job_title=job_title,
    )


def setup_workspace(
    workspace_path: str = ".",
    user_id: str = "",
    display_name: str = "",
    team_id: str = "",
    workspace_id: str = "",
    opened_by_agent: str = "mcp",
    confirmed_by_user: bool = False,
    force: bool = False,
    user_display_name: str = "",
    job_title: str = "",
) -> dict[str, Any]:
    return sidecar().setup_workspace(
        workspace_path=workspace_path,
        user_id=user_id,
        display_name=display_name,
        team_id=team_id,
        workspace_id=workspace_id,
        opened_by_agent=opened_by_agent,
        confirmed_by_user=confirmed_by_user,
        force=force,
        user_display_name=user_display_name,
        job_title=job_title,
    )


ResourceScope = Literal["all", "workspace", "team", "project", "personal", "private"]
ReadOperation = Literal["summary", "search", "line_range", "full_text"]
LoadMode = Literal["summary", "full_text"]
PublishVisibility = Literal["team", "project"]
PackActivation = Literal["confirmed_by_user", "explicit_context", "task_required"]
PersonalPermissionPreset = Literal["unchanged", "default", "local_only", "strict_private", "team_sharing_off", "team_sharing_on"]
ContextTriggerName = Literal["explicit_refresh", "service_reconcile"]
HandbookQuestionType = Literal[
    "",
    "interpret_expression",
    "compare_term_senses",
    "understand_judgment",
    "apply_method",
    "collaborate_with",
    "compare_methods",
]
HandbookConsumptionQuestionType = Literal[
    "interpret_expression",
    "understand_judgment",
    "apply_method",
    "collaborate_with",
]
ComponentResolutionOperation = Literal[
    "availability",
    "summary",
    "search",
    "line_range",
    "full_text",
]
DesignMemberOperation = Literal[
    "availability",
    "summary",
    "search",
    "line_range",
    "full_text",
]
OwnerKnowledgeOperation = Literal[
    "teach",
    "correct",
    "review",
    "confirm",
    "revoke",
    "delete",
    "delete_evidence",
    "bind_component",
    "grant_component_access",
]
OwnerKnowledgeTargetKind = Literal["", "local_generated_asset", "canonical_generated_asset"]
OwnerKnowledgeCardType = Literal[
    "",
    "user_lexicon_entry",
    "user_judgment_lens",
    "user_method_playbook",
    "user_collaboration_protocol",
]
OwnerKnowledgeEvidenceMode = Literal["detach_only", "delete_unreferenced"]
ArtifactCommandControlAction = Literal[
    "list_pending",
    "list_reviews",
    "accept_review",
    "reject_review",
    "withdraw",
    "cancel",
]


def set_personal_permissions(
    preset: PersonalPermissionPreset = "unchanged",
    route_enabled: bool | None = None,
    hook_observation_enabled: bool | None = None,
    upload_enabled: bool | None = None,
    share_enabled: bool | None = None,
    workspace_index_enabled: bool | None = None,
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
) -> dict[str, Any]:
    return sidecar().set_personal_permissions(
        preset=preset,
        route_enabled=route_enabled,
        hook_observation_enabled=hook_observation_enabled,
        upload_enabled=upload_enabled,
        share_enabled=share_enabled,
        workspace_index_enabled=workspace_index_enabled,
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


def get_public_project_work_context(
    workspace_path: str = ".",
    query: str | None = None,
    limit: int | None = None,
    filters: dict[str, Any] | None = None,
    cursor: dict[str, Any] | None = None,
    include_composer_source_handles: bool = False,
) -> dict[str, Any]:
    return sidecar().get_public_project_work_context(
        workspace_path,
        query=query,
        limit=limit,
        filters=filters,
        cursor=cursor,
        include_authorized_source_handles=include_composer_source_handles,
    )


def read_public_project_work_item(
    selector: dict[str, Any],
    workspace_path: str = ".",
    operation: str = "summary",
    query: str | None = None,
    start_line: int | None = None,
    line_count: int | None = None,
) -> dict[str, Any]:
    return sidecar().read_public_project_work_item(
        selector,
        workspace_path,
        operation=operation,
        query=query,
        start_line=start_line,
        line_count=line_count,
    )


def apply_public_project_work_catalog(
    expected_catalog_revision: int,
    confirmed_by_user: bool,
    workspace_path: str = ".",
    dry_run: bool = False,
    workstream_creates: list[dict[str, Any]] | None = None,
    workstream_updates: list[dict[str, Any]] | None = None,
    feature_creates: list[dict[str, Any]] | None = None,
    feature_updates: list[dict[str, Any]] | None = None,
    work_package_creates: list[dict[str, Any]] | None = None,
    work_package_updates: list[dict[str, Any]] | None = None,
    proposal_acceptances: list[str] | None = None,
    proposal_rejections: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return sidecar().apply_public_project_work_catalog(
        workspace_path=workspace_path,
        expected_catalog_revision=expected_catalog_revision,
        confirmed_by_user=confirmed_by_user,
        dry_run=dry_run,
        workstream_creates=workstream_creates,
        workstream_updates=workstream_updates,
        feature_creates=feature_creates,
        feature_updates=feature_updates,
        work_package_creates=work_package_creates,
        work_package_updates=work_package_updates,
        proposal_acceptances=proposal_acceptances,
        proposal_rejections=proposal_rejections,
    )


def submit_public_project_work_contribution(
    submission_target_selector: dict[str, Any],
    workspace_path: str = ".",
    observed_stage: str = "",
    understanding_delta: str = "",
    approach_delta: str = "",
    execution_plan_delta: str = "",
    progress_delta: str = "",
    blockers: list[str] | None = None,
    next_actions: list[str] | None = None,
    completion_claim: bool = False,
    verification_claims: list[str] | None = None,
    opaque_evidence_refs: list[str] | None = None,
) -> dict[str, Any]:
    return sidecar().submit_public_project_work_contribution(
        submission_target_selector=submission_target_selector,
        workspace_path=workspace_path,
        observed_stage=observed_stage,
        understanding_delta=understanding_delta,
        approach_delta=approach_delta,
        execution_plan_delta=execution_plan_delta,
        progress_delta=progress_delta,
        blockers=blockers,
        next_actions=next_actions,
        completion_claim=completion_claim,
        verification_claims=verification_claims,
        opaque_evidence_refs=opaque_evidence_refs,
    )


def submit_public_project_work_verification(
    action: str,
    submission_target_selector: dict[str, Any],
    expected_verification_revision: int,
    workspace_path: str = ".",
    attestation_selector: str = "",
    delivery_subject_selector: dict[str, Any] | None = None,
    check_results: list[dict[str, Any]] | None = None,
    opaque_evidence_refs: list[str] | None = None,
) -> dict[str, Any]:
    return sidecar().submit_public_project_work_verification(
        action=action,
        submission_target_selector=submission_target_selector,
        expected_verification_revision=expected_verification_revision,
        workspace_path=workspace_path,
        attestation_selector=attestation_selector,
        delivery_subject_selector=delivery_subject_selector,
        check_results=check_results,
        opaque_evidence_refs=opaque_evidence_refs,
    )


def set_public_project_work_participation(
    target_mode: str,
    allowed_attention_modes: list[str] | None = None,
    workspace_path: str = ".",
    dry_run: bool = True,
    confirmed_by_user: bool = False,
    participation_preview_selector: str = "",
) -> dict[str, Any]:
    return sidecar().set_public_project_work_participation(
        target_mode=target_mode,
        allowed_attention_modes=allowed_attention_modes,
        workspace_path=workspace_path,
        dry_run=dry_run,
        confirmed_by_user=confirmed_by_user,
        participation_preview_selector=participation_preview_selector,
    )


def assist_checkpoint(
    schema: str,
    request_id: str,
    checkpoint_type: str,
    task_id: str,
    task_generation: int,
    expected_task_revision: int,
    directive_nonce: str,
    workspace_ref: dict[str, Any],
    task_understanding: dict[str, Any],
    planned_actions: list[str],
    uncertainties: list[str],
    known_evidence: list[dict[str, Any]],
    reported_conflicts: list[dict[str, Any]],
    context_needs: list[str],
    semantic_admission: dict[str, Any],
    consumption_request: dict[str, Any],
    conversation_coverage: dict[str, Any],
    completion_claims: list[str],
) -> dict[str, Any]:
    return sidecar().assist_checkpoint(
        {
            "schema": schema,
            "request_id": request_id,
            "checkpoint_type": checkpoint_type,
            "task_id": task_id,
            "task_generation": task_generation,
            "expected_task_revision": expected_task_revision,
            "directive_nonce": directive_nonce,
            "workspace_ref": workspace_ref,
            "task_understanding": task_understanding,
            "planned_actions": planned_actions,
            "uncertainties": uncertainties,
            "known_evidence": known_evidence,
            "reported_conflicts": reported_conflicts,
            "context_needs": context_needs,
            "semantic_admission": semantic_admission,
            "consumption_request": consumption_request,
            "conversation_coverage": conversation_coverage,
            "limits": dict(_ASSIST_DEFAULT_LIMITS),
            "completion_claims": completion_claims,
        }
    )


def assist_control_task_attention(
    schema: str,
    request_id: str,
    task_id: str,
    task_generation: int,
    expected_task_revision: int,
    directive_nonce: str,
    operation: str,
    delivery_mode: str,
    allowed_notice_kinds: list[str],
    notice_key: str,
    control_source: str,
    control_evidence_ref: str,
) -> dict[str, Any]:
    return sidecar().assist_control_task_attention(
        {
            "schema": schema,
            "request_id": request_id,
            "task_id": task_id,
            "task_generation": task_generation,
            "expected_task_revision": expected_task_revision,
            "directive_nonce": directive_nonce,
            "operation": operation,
            "delivery_mode": delivery_mode,
            "allowed_notice_kinds": allowed_notice_kinds,
            "notice_key": notice_key,
            "control_source": control_source,
            "control_evidence_ref": control_evidence_ref,
        }
    )


def assist_compose_work_catalog(
    schema: str,
    request_id: str,
    operation: str,
    workspace_ref: dict[str, Any],
    composition_session_id: str,
    expected_composition_revision: int,
    current_turn_anchors: list[dict[str, Any]],
    conversation_slice_handles: list[dict[str, Any]],
    artifact_view_handles: list[dict[str, Any]],
    central_resource_handles: list[dict[str, Any]],
    progress_item_handles: list[dict[str, Any]],
    decision_answers: list[dict[str, Any]],
    limits: dict[str, Any],
) -> dict[str, Any]:
    return sidecar().assist_compose_work_catalog(
        {
            "schema": schema,
            "request_id": request_id,
            "operation": operation,
            "workspace_ref": workspace_ref,
            "composition_session_id": composition_session_id,
            "expected_composition_revision": expected_composition_revision,
            "current_turn_anchors": current_turn_anchors,
            "conversation_slice_handles": conversation_slice_handles,
            "artifact_view_handles": artifact_view_handles,
            "central_resource_handles": central_resource_handles,
            "progress_item_handles": progress_item_handles,
            "decision_answers": decision_answers,
            "limits": limits,
        }
    )


def assist_collect_work_catalog_sources(
    schema: str,
    request_id: str,
    workspace_ref: dict[str, Any],
    current_turn_source: dict[str, Any],
    include_conversation_projections: bool,
    artifact_views: list[dict[str, Any]],
    origin_window_id_hash: str = "",
) -> dict[str, Any]:
    return sidecar().assist_collect_work_catalog_sources(
        {
            "schema": schema,
            "request_id": request_id,
            "workspace_ref": workspace_ref,
            "current_turn_source": current_turn_source,
            "include_conversation_projections": (
                include_conversation_projections
            ),
            "origin_window_id_hash": origin_window_id_hash,
            "artifact_views": artifact_views,
        }
    )


def run_context_trigger(
    event: ContextTriggerName = "explicit_refresh",
    workspace_path: str = ".",
    all_workspaces: bool = False,
    min_interval_seconds: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    return sidecar().run_context_triggers(
        workspace_path=workspace_path,
        trigger_name=event,
        min_interval_seconds=min_interval_seconds,
        force=force,
        all_workspaces=all_workspaces,
    )


def inspect_background_recovery(
    workspace_path: str = ".",
) -> dict[str, Any]:
    return sidecar().inspect_background_recovery(workspace_path)


def confirm_background_recovery(
    workspace_path: str = ".",
    reason: str = "",
    window_id_hash: str = "",
    agent_name: str = "",
    guard_kind: str = "",
    expected_generation: int = 0,
    confirmed_by_user: bool = False,
) -> dict[str, Any]:
    return sidecar().confirm_background_recovery(
        workspace_path,
        reason=reason,
        window_id_hash=window_id_hash,
        agent_name=agent_name,
        guard_kind=guard_kind,
        expected_generation=expected_generation,
        confirmed_by_user=confirmed_by_user,
    )


def get_background_recovery_status(
    recovery_id: str,
) -> dict[str, Any]:
    return sidecar().get_background_recovery_status(recovery_id)


def list_context_resources(
    query: str = "",
    scope: ResourceScope = "all",
    workspace_path: str = ".",
    limit: int = 10,
) -> dict[str, Any]:
    return sidecar().recommend_context_resources(query, scope, workspace_path, limit)


def recommend_context_resources(
    query: str = "",
    scope: ResourceScope = "all",
    workspace_path: str = ".",
    limit: int = 10,
) -> dict[str, Any]:
    return list_context_resources(query=query, scope=scope, workspace_path=workspace_path, limit=limit)


def inspect_user_context(target_user_id: str, workspace_path: str = ".", limit: int = 20) -> dict[str, Any]:
    return sidecar().inspect_user_context(target_user_id=target_user_id, workspace_path=workspace_path, limit=limit)


def search_user_handbook(
    owner_user_id: str = "",
    question_type: HandbookQuestionType = "",
    text: str = "",
    resource_types: list[str] | None = None,
    work_domains: list[str] | None = None,
    terms: list[str] | None = None,
    problem_types: list[str] | None = None,
    question_types: list[str] | None = None,
    component_roles: list[str] | None = None,
    governed_scope_ref: str = "",
    include_inferred: bool = True,
    maintenance_states: list[str] | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    return sidecar().search_user_handbook(
        owner_user_id,
        question_type=question_type,
        text=text,
        resource_types=resource_types,
        work_domains=work_domains,
        terms=terms,
        problem_types=problem_types,
        question_types=question_types,
        component_roles=component_roles,
        governed_scope_ref=governed_scope_ref,
        include_inferred=include_inferred,
        maintenance_states=maintenance_states,
        limit=limit,
    )


def create_work_intent(
    command_id: str,
    intent: dict[str, Any],
    intent_id: str = "",
    expected_revision: int = 0,
    workspace_path: str = ".",
    demo_paths: list[str] | None = None,
    evidence_paths: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return sidecar().create_work_intent(
        command_id=command_id,
        intent=intent,
        intent_id=intent_id,
        expected_revision=expected_revision,
        workspace_path=workspace_path,
        demo_paths=demo_paths,
        evidence_paths=evidence_paths,
    )


def handoff_work_intent(
    command_id: str,
    intent_id: str,
    recipients: list[dict[str, Any]],
    expected_revision: int,
    next_action: str = "",
    confirmed_by_user: bool = False,
) -> dict[str, Any]:
    return sidecar().handoff_work_intent(
        command_id=command_id,
        intent_id=intent_id,
        recipients=recipients,
        expected_revision=expected_revision,
        next_action=next_action,
        confirmed_by_user=confirmed_by_user,
    )


def read_work_intent(intent_id: str = "", handoff_id: str = "", media_id: str = "") -> dict[str, Any]:
    return sidecar().read_work_intent(intent_id=intent_id, handoff_id=handoff_id, media_id=media_id)


def list_work_intents(
    statuses: list[str] | None = None,
    limit: int = 20,
    direction: Literal["drafts", "incoming"] = "drafts",
) -> dict[str, Any]:
    return sidecar().list_work_intents(statuses=statuses, limit=limit, direction=direction)


def consume_user_handbook(
    owner_user_id: str,
    question_type: HandbookConsumptionQuestionType,
    text: str,
    work_domains: list[str] | None = None,
    terms: list[str] | None = None,
    problem_types: list[str] | None = None,
    governed_scope_ref: str = "",
    include_inferred: bool = True,
) -> dict[str, Any]:
    return sidecar().consume_user_handbook(
        owner_user_id,
        question_type=question_type,
        text=text,
        work_domains=work_domains,
        terms=terms,
        problem_types=problem_types,
        governed_scope_ref=governed_scope_ref,
        include_inferred=include_inferred,
    )


def read_user_handbook_card(
    handbook_read_selector: dict[str, Any],
    operation: ReadOperation = "full_text",
    query: str = "",
    start_line: int = 1,
    line_count: int = 80,
) -> dict[str, Any]:
    return sidecar().read_user_handbook_card(
        handbook_read_selector,
        operation=operation,
        query=query,
        start_line=start_line,
        line_count=line_count,
    )


def resolve_user_handbook_step_components(
    handbook_read_selector: dict[str, Any],
    step_key: str,
    operation: ComponentResolutionOperation,
    query: str = "",
    start_line: int = 1,
    line_count: int = 80,
    max_results: int = 20,
) -> dict[str, Any]:
    return sidecar().resolve_user_handbook_step_components(
        handbook_read_selector,
        step_key=step_key,
        operation=operation,
        query=query,
        start_line=start_line,
        line_count=line_count,
        max_results=max_results,
    )


def resolve_design_artifact_member(
    parent_exact_selector: dict[str, Any],
    member_canonical_view_id: str,
    operation: DesignMemberOperation,
    query: str = "",
    start_line: int = 1,
    line_count: int = 80,
    max_results: int = 20,
) -> dict[str, Any]:
    return sidecar().resolve_design_artifact_member(
        parent_exact_selector,
        member_canonical_view_id,
        operation=operation,
        query=query,
        start_line=start_line,
        line_count=line_count,
        max_results=max_results,
    )


def manage_user_knowledge(
    command_id: str,
    operation: OwnerKnowledgeOperation,
    target_identity_kind: OwnerKnowledgeTargetKind = "",
    local_resource_id: str = "",
    canonical_resource_id: str = "",
    requested_resource_type: OwnerKnowledgeCardType = "",
    expected_revision: int = 0,
    expected_content_hash: str = "",
    expected_head_generation: int = 0,
    expected_lifecycle_epoch: int = 0,
    scope_ref: str = "",
    expected_acl_version: int = 0,
    expected_scope_lifecycle_epoch: int = 0,
    structured_patch_or_owner_text: str = "",
    draft_card: dict[str, Any] | None = None,
    evidence_claim_ids: list[str] | None = None,
    expected_ledger_revisions: list[int] | None = None,
    affected_card_controls: list[dict[str, Any]] | None = None,
    component_control: dict[str, Any] | None = None,
    card_evidence_mode: OwnerKnowledgeEvidenceMode = "detach_only",
) -> dict[str, Any]:
    return sidecar().manage_user_knowledge(
        command_id,
        operation,
        target_identity_kind=target_identity_kind,
        local_resource_id=local_resource_id,
        canonical_resource_id=canonical_resource_id,
        requested_resource_type=requested_resource_type,
        expected_revision=expected_revision,
        expected_content_hash=expected_content_hash,
        expected_head_generation=expected_head_generation,
        expected_lifecycle_epoch=expected_lifecycle_epoch,
        scope_ref=scope_ref,
        expected_acl_version=expected_acl_version,
        expected_scope_lifecycle_epoch=expected_scope_lifecycle_epoch,
        structured_patch_or_owner_text=structured_patch_or_owner_text,
        draft_card=draft_card,
        evidence_claim_ids=evidence_claim_ids,
        expected_ledger_revisions=expected_ledger_revisions,
        affected_card_controls=affected_card_controls,
        component_control=component_control,
        card_evidence_mode=card_evidence_mode,
    )


def retry_user_knowledge_command(
    command_id: str,
) -> dict[str, Any]:
    return sidecar().retry_user_knowledge_command(command_id)


def get_user_knowledge_command_status(
    command_id: str,
) -> dict[str, Any]:
    return sidecar().get_user_knowledge_command_status(command_id)


def manage_artifact_commands(
    action: ArtifactCommandControlAction,
    command_id: str = "",
    expected_status_cursor: int = 0,
    cursor: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    allowed_actions = {
        "list_pending",
        "list_reviews",
        "accept_review",
        "reject_review",
        "withdraw",
        "cancel",
    }
    if action not in allowed_actions:
        return {
            "status": "invalid_request",
            "reason": "artifact_command_control_action_invalid",
        }
    if action in {"list_pending", "list_reviews"}:
        if command_id or int(expected_status_cursor) != 0:
            return {
                "status": "invalid_request",
                "reason": "artifact_command_list_mutation_fields_forbidden",
            }
    elif int(cursor) != 0 or int(limit) != 50:
        return {
            "status": "invalid_request",
            "reason": "artifact_command_mutation_pagination_fields_forbidden",
        }
    current = sidecar()
    if action == "list_pending":
        return current.list_pending_artifact_commands(cursor, limit)
    if action == "list_reviews":
        return current.list_artifact_reviews(cursor, limit)
    if not command_id:
        return {
            "status": "invalid_request",
            "reason": "artifact_command_id_required",
        }
    if int(expected_status_cursor) <= 0:
        return {
            "status": "invalid_request",
            "reason": "artifact_command_status_cursor_required",
        }
    if action in {"accept_review", "reject_review"}:
        return current.resolve_artifact_review(
            command_id,
            "accept" if action == "accept_review" else "reject",
            expected_status_cursor,
        )
    if action == "withdraw":
        return current.withdraw_artifact_command(
            command_id,
            expected_status_cursor,
        )
    return current.cancel_artifact_command(
        command_id,
        expected_status_cursor,
    )


def inspect_context_resource(
    resource_id: str,
    workspace_path: str = ".",
    exact_selector: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return sidecar().inspect_context_resource(
        resource_id,
        workspace_path,
        exact_selector=exact_selector,
    )


def check_context_access(
    resource_id: str,
    workspace_path: str = ".",
    exact_selector: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return sidecar().check_context_access(
        resource_id,
        workspace_path,
        exact_selector=exact_selector,
    )


def read_context_resource(
    resource_id: str = "",
    operation: ReadOperation = "summary",
    query: str = "",
    start_line: int = 1,
    line_count: int = 80,
    max_results: int = 20,
    workspace_path: str = ".",
    exact_selector: dict[str, Any] | None = None,
    assist_source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return sidecar().read_context_resource(
        resource_id=resource_id,
        operation=operation,
        query=query,
        start_line=start_line,
        line_count=line_count,
        max_results=max_results,
        workspace_path=workspace_path,
        exact_selector=exact_selector,
        assist_source=assist_source,
    )


def get_context_pack(
    resource_ids: list[str],
    task: str = "当前任务",
    load_mode: LoadMode = "full_text",
    scope: ResourceScope = "workspace",
    workspace_path: str = ".",
    activation: PackActivation = "confirmed_by_user",
    max_tokens: int = 6000,
    exact_selectors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return sidecar().get_context_pack(
        resource_ids,
        task,
        load_mode,
        scope,
        workspace_path,
        activation,
        max_tokens,
        exact_selectors=exact_selectors,
    )


def request_context_access(resource_id: str, reason: str = "", requested_by: str = "") -> dict[str, Any]:
    return sidecar().request_context_access(resource_id, reason, requested_by)


def submit_context_resource(
    resource_id: str,
    visibility: PublishVisibility = "team",
    read_principals: list[str] | None = None,
    confirmed_by_user: bool = False,
) -> dict[str, Any]:
    return sidecar().submit_context_resource(resource_id, visibility, read_principals, confirmed_by_user)


def create_public_project_view(
    workspace_path: str = ".",
    project_id: str = "",
    display_name: str = "",
    confirmed_by_user: bool = False,
) -> dict[str, Any]:
    return sidecar().create_public_project_view(workspace_path, project_id, display_name, confirmed_by_user)


def set_project_maintainers(
    project_id: str,
    maintainer_user_ids: list[str],
    display_name: str = "",
    create_if_missing: bool = False,
) -> dict[str, Any]:
    return sidecar().set_project_maintainers(project_id, maintainer_user_ids, display_name, create_if_missing)


def set_project_members(
    project_id: str,
    member_user_ids: list[str],
) -> dict[str, Any]:
    return sidecar().set_project_members(project_id, member_user_ids)


def set_project_access(
    project_id: str,
    access_mode: str = "team",
    allowed_user_ids: list[str] | None = None,
) -> dict[str, Any]:
    return sidecar().set_project_access(
        project_id,
        access_mode,
        allowed_user_ids,
    )


def revoke_context_resource(resource_id: str) -> dict[str, Any]:
    return sidecar().revoke_context_resource(resource_id)


def doctor_context(
    workspace_path: str = ".",
    check_llm: bool = False,
) -> dict[str, Any]:
    return sidecar().doctor_context(workspace_path, check_llm=check_llm)


@lru_cache(maxsize=1)
def _sidecar_for_runtime_roots(
    shared_home: str,
    team_home: str,
) -> LocalSidecar:
    return LocalSidecar(
        Path(shared_home) if shared_home else None,
        Path(team_home) if team_home else None,
    )


def sidecar() -> LocalSidecar:
    """Return the composition root for this MCP process and runtime roots."""

    with _SIDECAR_COMPOSITION_ROOT_LOCK:
        runtime = _sidecar_for_runtime_roots(
            os.environ.get("SHARED_CONTEXT_HOME", ""),
            os.environ.get("SHARED_CONTEXT_TEAM_HOME", ""),
        )
        runtime.refresh_identity_binding()
        return runtime


def reset_cached_sidecar() -> None:
    """Clear the cached in-process LocalSidecar after local identity reset/switch."""

    with _SIDECAR_COMPOSITION_ROOT_LOCK:
        _sidecar_for_runtime_roots.cache_clear()


@lru_cache(maxsize=1)
def _v2_catalog() -> tuple[
    dict[str, Callable[..., dict[str, Any]]],
    dict[str, str],
    dict[str, dict[str, Any]],
    dict[str, dict[str, bool]],
]:
    return build_v2_tools(
        lambda: sidecar(),
        reset_runtime_callback=reset_cached_sidecar,
    )


def tool_registry() -> dict[str, Callable[..., dict[str, Any]]]:
    v2_registry, _, _, _ = _v2_catalog()
    return {
        **v2_registry,
        "route_shared_context_command_tool": route_shared_context_command,
        "ensure_workspace_ready_tool": ensure_workspace_ready,
        "setup_identity_tool": setup_identity,
        "setup_workspace_tool": setup_workspace,
        "set_personal_permissions_tool": set_personal_permissions,
        "get_public_project_work_context_tool": get_public_project_work_context,
        "read_public_project_work_item_tool": read_public_project_work_item,
        "apply_public_project_work_catalog_tool": apply_public_project_work_catalog,
        "submit_public_project_work_contribution_tool": submit_public_project_work_contribution,
        "submit_public_project_work_verification_tool": submit_public_project_work_verification,
        "set_public_project_work_participation_tool": set_public_project_work_participation,
        "assist_checkpoint_tool": assist_checkpoint,
        "assist_control_task_attention_tool": assist_control_task_attention,
        "assist_collect_work_catalog_sources_tool": assist_collect_work_catalog_sources,
        "assist_compose_work_catalog_tool": assist_compose_work_catalog,
        "run_context_trigger_tool": run_context_trigger,
        "inspect_background_recovery_tool": inspect_background_recovery,
        "confirm_background_recovery_tool": confirm_background_recovery,
        "get_background_recovery_status_tool": get_background_recovery_status,
        "recommend_context_resources_tool": recommend_context_resources,
        "list_context_resources_tool": list_context_resources,
        "inspect_user_context_tool": inspect_user_context,
        "search_user_handbook_tool": search_user_handbook,
        "create_work_intent_tool": create_work_intent,
        "handoff_work_intent_tool": handoff_work_intent,
        "read_work_intent_tool": read_work_intent,
        "list_work_intents_tool": list_work_intents,
        "consume_user_handbook_tool": consume_user_handbook,
        "read_user_handbook_card_tool": read_user_handbook_card,
        "resolve_user_handbook_step_components_tool": resolve_user_handbook_step_components,
        "resolve_design_artifact_member_tool": resolve_design_artifact_member,
        "manage_user_knowledge_tool": manage_user_knowledge,
        "retry_user_knowledge_command_tool": retry_user_knowledge_command,
        "get_user_knowledge_command_status_tool": get_user_knowledge_command_status,
        "manage_artifact_commands_tool": manage_artifact_commands,
        "inspect_context_resource_tool": inspect_context_resource,
        "check_context_access_tool": check_context_access,
        "read_context_resource_tool": read_context_resource,
        "get_context_pack_tool": get_context_pack,
        "request_context_access_tool": request_context_access,
        "submit_context_resource_tool": submit_context_resource,
        "create_public_project_view_tool": create_public_project_view,
        "set_project_maintainers_tool": set_project_maintainers,
        "set_project_members_tool": set_project_members,
        "set_project_access_tool": set_project_access,
        "revoke_context_resource_tool": revoke_context_resource,
        "doctor_context_tool": doctor_context,
    }


def tool_descriptions() -> dict[str, str]:
    _, v2_descriptions, _, _ = _v2_catalog()
    return {**v2_descriptions, **legacy_tool_descriptions()}


@lru_cache(maxsize=1)
def tool_discovery_descriptions() -> dict[str, str]:
    _, v2_descriptions, _, _ = _v2_catalog()
    return legacy_tool_discovery_descriptions(v2_descriptions)


@lru_cache(maxsize=1)
def tool_discovery_schemas() -> dict[str, dict[str, Any]]:
    _, _, v2_schemas, _ = _v2_catalog()
    return legacy_tool_discovery_schemas(v2_schemas)


@lru_cache(maxsize=2)
def tool_schemas(
    *,
    include_cross_field_conditions: bool = False,
) -> dict[str, dict[str, Any]]:
    _, _, v2_schemas, _ = _v2_catalog()
    return {
        **legacy_tool_schemas(include_cross_field_conditions=include_cross_field_conditions),
        **v2_schemas,
    }


_READ_ONLY_MCP_TOOLS = frozenset(
    {
        "ensure_workspace_ready_tool",
        "get_public_project_work_context_tool",
        "read_public_project_work_item_tool",
        "inspect_background_recovery_tool",
        "get_background_recovery_status_tool",
        "recommend_context_resources_tool",
        "list_context_resources_tool",
        "inspect_user_context_tool",
        "search_user_handbook_tool",
        "read_work_intent_tool",
        "list_work_intents_tool",
        "read_user_handbook_card_tool",
        "resolve_user_handbook_step_components_tool",
        "resolve_design_artifact_member_tool",
        "get_user_knowledge_command_status_tool",
        "inspect_context_resource_tool",
        "check_context_access_tool",
        "read_context_resource_tool",
    }
)
_DESTRUCTIVE_MCP_TOOLS = frozenset({"revoke_context_resource_tool"})


@lru_cache(maxsize=1)
def tool_annotation_hints() -> dict[str, dict[str, bool]]:
    """Conservative MCP hints; empty means the mixed effect is unspecified."""

    _, _, _, v2_annotations = _v2_catalog()
    hints = {tool_name: {} for tool_name in tool_registry()}
    hints.update(v2_annotations)
    for tool_name in _READ_ONLY_MCP_TOOLS:
        hints[tool_name] = {"readOnlyHint": True, "destructiveHint": False}
    for tool_name in _DESTRUCTIVE_MCP_TOOLS:
        hints[tool_name] = {"readOnlyHint": False, "destructiveHint": True}
    return hints


@lru_cache(maxsize=None)
def _tool_argument_validator(tool_name: str) -> Any:
    """Compile the one authoritative MCP input schema for runtime use."""

    from jsonschema.validators import validator_for

    schema = tool_schemas(include_cross_field_conditions=True).get(tool_name)
    if schema is None:
        raise KeyError(f"mcp_tool_schema_missing:{tool_name}")
    validator_type = validator_for(schema)
    validator_type.check_schema(schema)
    return validator_type(schema)


_SAFE_SCHEMA_TOKEN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def _safe_schema_token(value: Any) -> str:
    """Expose only bounded field identifiers, never arbitrary user-authored keys."""

    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    text = str(value)
    if _SAFE_SCHEMA_TOKEN.fullmatch(text):
        return text
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return f"unexpected#{digest}"


def _schema_error_path(error: Any) -> str:
    parts = tuple(_safe_schema_token(part) for part in error.absolute_path)
    return ".".join(parts) or "root"


def _unexpected_schema_properties(error: Any) -> tuple[str, ...]:
    if not isinstance(error.instance, dict) or not isinstance(error.schema, dict):
        return ()
    properties = error.schema.get("properties", {})
    allowed = set(properties) if isinstance(properties, dict) else set()
    raw_patterns = error.schema.get("patternProperties", {})
    patterns = tuple(raw_patterns) if isinstance(raw_patterns, dict) else ()
    unexpected: list[str] = []
    for key in error.instance:
        if not isinstance(key, str) or key in allowed:
            continue
        if any(re.search(pattern, key) is not None for pattern in patterns):
            continue
        token = _safe_schema_token(key)
        if token not in unexpected:
            unexpected.append(token)
    return tuple(sorted(unexpected))


def validate_mcp_tool_arguments(
    tool_name: str,
    arguments: Any,
) -> None:
    """Validate raw MCP arguments without echoing owner-authored values."""

    if not isinstance(arguments, dict):
        raise ValueError(
            f"mcp_tool_arguments_schema_invalid:{tool_name}:root:type"
        )
    errors = sorted(
        _tool_argument_validator(tool_name).iter_errors(arguments),
        key=lambda item: (
            tuple(str(part) for part in item.absolute_path),
            tuple(str(part) for part in item.absolute_schema_path),
        ),
    )
    if not errors:
        if tool_name == "assist_checkpoint_tool":
            semantic = arguments["semantic_admission"]
            dependencies = set(semantic["context_dependencies"])
            if (
                dependencies
                and not dependencies.intersection(DIRECT_SEMANTIC_DEPENDENCIES)
                and not semantic["explicit_context_vetoes"]
            ):
                raise ValueError(
                    "mcp_tool_arguments_schema_invalid:assist_checkpoint_tool:"
                    "semantic_admission.context_dependencies:direct_domain_required;"
                    "hint:choose_from_project_rules_design_history_work_state_team_methods;"
                    "rules_skills_workflows_usage_guides_use_project_rules;"
                    "shared_resources_is_a_modifier_not_a_query_domain;"
                    "correct_once_with_new_request_id_keep_complete_shape;"
                    "do_not_ask_user_to_choose_protocol_fields"
                )
            consumption_request = arguments.get("consumption_request")
            team_method_focus = (
                consumption_request.get("team_method_focus")
                if isinstance(consumption_request, dict)
                else None
            )
            if (
                isinstance(team_method_focus, dict)
                and team_method_focus.get("focus_mode") == "named"
                and not professional_lens_focus_identity_is_valid(
                    team_method_focus.get("identity_value")
                )
            ):
                raise ValueError(
                    "mcp_tool_arguments_schema_invalid:assist_checkpoint_tool:"
                    "consumption_request.team_method_focus.identity_value:"
                    "runtimeLexical"
                )
        return
    details: list[str] = []
    for error in errors:
        path = _schema_error_path(error)
        validator = str(error.validator or "schema")
        if (
            validator == "required"
            and isinstance(error.instance, dict)
            and isinstance(error.validator_value, list)
        ):
            missing = tuple(
                _safe_schema_token(field)
                for field in error.validator_value
                if isinstance(field, str) and field not in error.instance
            )
            if missing:
                validator += ":missing=" + ",".join(missing)
        elif validator == "additionalProperties":
            unexpected = _unexpected_schema_properties(error)
            if unexpected:
                validator += ":unexpected=" + ",".join(unexpected)
        elif validator == "type":
            expected = error.validator_value
            if isinstance(expected, str):
                validator += ":expected=" + expected
            elif isinstance(expected, list) and all(
                isinstance(item, str) for item in expected
            ):
                validator += ":expected=" + ",".join(expected)
        elif validator == "enum" and isinstance(
            error.validator_value, list
        ):
            allowed = tuple(
                str(item)
                for item in error.validator_value
                if isinstance(item, (str, int, float, bool))
            )
            if allowed:
                validator += ":allowed=" + ",".join(allowed)
        elif validator == "const" and isinstance(
            error.validator_value, (str, int, float, bool)
        ):
            validator += ":expected=" + str(error.validator_value)
        elif validator in {
            "maxItems",
            "minItems",
            "maxLength",
            "minLength",
            "maximum",
            "minimum",
        } and isinstance(error.validator_value, (int, float)):
            validator += ":expected=" + str(error.validator_value)
        detail = f"{path}:{validator}"
        if detail not in details:
            details.append(detail)
    selected = details[:16]
    if len(details) > len(selected):
        selected.append(f"remaining_error_count={len(details) - len(selected)}")
    if tool_name == "assist_checkpoint_tool" and (
        set(arguments).issubset({"checkpoint_type"})
        or any(
            field in arguments
            for field in ("task", "constraints", "generate_from", "output_use")
        )
    ):
        selected.append(
            "hint:retry_with_complete_assist_checkpoint.v6_nested_input;"
            "do_not_send_shorthand_or_tool_root_fields"
        )
    if tool_name == "assist_checkpoint_tool":
        if any(
            error.absolute_path
            and error.absolute_path[0] == "known_evidence"
            for error in errors
        ):
            selected.append(
                "hint:known_evidence_requires_closed_objects_or_empty_array;"
                "required_fields=kind,ref,exact_selector,content_digest,origin_window_ref;"
                "without_typed_evidence_use_known_evidence=[];"
                "do_not_invent_selectors_or_digests;"
                "correct_once_do_not_repeat_unchanged_request"
            )
        semantic_admission = arguments.get("semantic_admission")
        task_understanding = arguments.get("task_understanding")
        dependencies = (
            semantic_admission.get("context_dependencies")
            if isinstance(semantic_admission, dict)
            else None
        )
        users = (
            task_understanding.get("users")
            if isinstance(task_understanding, dict)
            else None
        )
        if (
            isinstance(dependencies, list)
            and "team_methods" in dependencies
            and (
                not isinstance(users, list)
                or len(users) != 1
                or any(
                    not isinstance(user_id, str)
                    or _ASSIST_MEMBER_ID_RE.fullmatch(user_id) is None
                    for user_id in users
                )
            )
        ):
            selected.append(_ASSIST_TEAM_METHODS_MEMBER_HINT)
        completion_claims = arguments.get("completion_claims")
        if (
            arguments.get("checkpoint_type") in {"plan", "replan"}
            and isinstance(completion_claims, list)
            and completion_claims
        ):
            selected.append(
                "hint:completion_claims_require_checkpoint_type=verify;"
                "reuse_latest_ticket_or_establish_empty_plan_first"
            )
    raise ValueError(
        f"mcp_tool_arguments_schema_invalid:{tool_name}:"
        + "|".join(selected)
    )


def make_mcp_tool(name: str, callback: Callable[..., dict[str, Any]], description: str) -> Callable[..., Any]:
    signature = inspect.signature(callback, eval_str=True)

    if name == "run_context_trigger_tool":
        async def tool(*args: Any, **kwargs: Any) -> dict[str, Any]:
            bound = signature.bind_partial(*args, **kwargs)
            return await asyncio.to_thread(
                logged_tool_call,
                name,
                callback,
                dict(bound.arguments),
            )
    else:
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


def build_mcp_server(surface: str | None = None) -> Any:
    """Build the sole MCP runtime from the authoritative tool schemas.

    MCPServer normally derives a second, weaker schema from Python annotations.
    These Tool instances advertise ``tool_discovery_schemas()`` and validate
    against the full ``tool_schemas()`` contract so compact metadata cannot
    weaken bounds, closed objects, or cross-field fail-closed rules.
    """

    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.tools import Tool
    from mcp.types import CallToolResult, TextContent, ToolAnnotations

    class AuthoritativeSchemaTool(Tool):
        async def run(
            self,
            arguments: dict[str, Any],
            context: Any = None,
            convert_result: bool = False,
        ) -> Any:
            try:
                validate_mcp_tool_arguments(self.name, arguments)
            except ValueError as error:
                if self.name != "assist_checkpoint_tool" or not convert_result:
                    raise
                return CallToolResult(
                    content=[TextContent(type="text", text=str(error))],
                    isError=True,
                )
            if self.name in {"assist_checkpoint_tool", "consult_context"} and convert_result:
                # Current Assist wire contract: one compact text projection,
                # never MCPServer's duplicated text + structured-output pair.
                raw_result = await super().run(
                    arguments,
                    context=context,
                    convert_result=False,
                )
                return CallToolResult(
                    content=[
                        TextContent(
                            type="text",
                            text=json.dumps(
                                raw_result,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                        )
                    ],
                )
            return await super().run(
                arguments,
                context=context,
                convert_result=convert_result,
            )

    resolved_surface = resolve_mcp_surface(surface)
    registry = tool_registry()
    descriptions = tool_discovery_descriptions()
    schemas = tool_discovery_schemas()
    annotation_hints = tool_annotation_hints()
    if (
        set(registry) != set(descriptions)
        or set(registry) != set(schemas)
        or set(registry) != set(annotation_hints)
    ):
        raise ValueError("mcp_tool_catalog_authority_mismatch")
    selected_names = mcp_surface_tool_names(
        resolved_surface,
        registry,
    )
    registry = select_mcp_surface_catalog(registry, selected_names)
    descriptions = select_mcp_surface_catalog(descriptions, selected_names)
    schemas = select_mcp_surface_catalog(schemas, selected_names)
    annotation_hints = select_mcp_surface_catalog(
        annotation_hints,
        selected_names,
    )
    tools: list[Tool] = []
    for tool_name, callback in registry.items():
        tool = AuthoritativeSchemaTool.from_function(
            make_mcp_tool(
                tool_name,
                callback,
                descriptions[tool_name],
            ),
            name=tool_name,
            description=descriptions[tool_name],
            annotations=(
                ToolAnnotations(**annotation_hints[tool_name])
                if annotation_hints[tool_name]
                else None
            ),
            structured_output=(
                False if tool_name in {"assist_checkpoint_tool", "consult_context"} else None
            ),
        )
        tool.parameters = schemas[tool_name]
        tools.append(tool)
    server = MCPServer(
        "shared-context",
        version=__version__,
        instructions=(
            MCP_SERVER_INSTRUCTIONS_V2
            if resolved_surface == MCP_SURFACE_CONSUMER
            else MCP_SERVER_INSTRUCTIONS
        ),
        tools=tools,
    )
    register_mcp_prompts(server)
    return server


def main() -> None:
    from ..contracts.llm_usage import configure_usage_home
    from ..contracts.paths import default_home

    configure_usage_home(default_home())
    build_mcp_server().run()


if __name__ == "__main__":  # pragma: no cover
    main()
