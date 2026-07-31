from __future__ import annotations

import asyncio
import json
import inspect
import os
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
    REPORTED_CONFLICTS_AGENT_GUIDANCE,
)
from ..plugin.assist_runtime.domain.attention_policy import (
    DELIVERY_MODES,
    SUPPRESSIBLE_NOTICE_KINDS,
)
from ..plugin.assist_runtime.domain.task_aggregate import TASK_PHASES
from ..contracts.design_member import DESIGN_MEMBER_QUERY_MAX_CHARS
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
from ..version import __version__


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
) -> dict[str, Any]:
    return sidecar().setup_identity(user_id=user_id, display_name=display_name, team_id=team_id)


def setup_workspace(
    workspace_path: str = ".",
    user_id: str = "",
    display_name: str = "",
    team_id: str = "",
    workspace_id: str = "",
    opened_by_agent: str = "mcp",
    confirmed_by_user: bool = False,
    force: bool = False,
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
    consumption_request: dict[str, Any],
    conversation_coverage: dict[str, Any],
    limits: dict[str, Any],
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
            "consumption_request": consumption_request,
            "conversation_coverage": conversation_coverage,
            "limits": limits,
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
    resource_id: str,
    operation: ReadOperation = "summary",
    query: str = "",
    start_line: int = 1,
    line_count: int = 80,
    max_results: int = 20,
    workspace_path: str = ".",
    exact_selector: dict[str, Any] | None = None,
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
        return _sidecar_for_runtime_roots(
            os.environ.get("SHARED_CONTEXT_HOME", ""),
            os.environ.get("SHARED_CONTEXT_TEAM_HOME", ""),
        )


def tool_registry() -> dict[str, Callable[..., dict[str, Any]]]:
    return {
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
    return {
        "route_shared_context_command_tool": "MANDATORY router for every user message that literally starts with @shared-context. Use this tool first for Chinese triggers such as “@shared-context 启用当前项目”“@shared-context 加载当前项目规则”“@shared-context 关闭团队分享”. Do not interpret “启用当前项目” as starting/running a server, npm script, backend service, database, or business app; in shared-context it means enabling/registering the current Agent-opened workspace through MCP setup. Pass command_text as the full user message and workspace_path as the absolute path of the current business project, not the shared-context plugin repository unless that repository is the target. If the result includes agent_setup_flow or next_mcp_call, continue with that exact MCP call after collecting any missing user_id in chat; do not tell normal users to run CLI commands.",
        "ensure_workspace_ready_tool": "Read-only readiness check for the current Agent-opened project. Use only for governance flows that explicitly enable, refresh, index, or publish the current project. Do not call this before normal central search/recommend/read usage; those only require identity. It never writes state. If status is identity_required for a usage-only flow, prefer setup_identity_tool; for an explicit project-enable flow, ask for gz#### user_id and then call setup_workspace_tool.",
        "setup_identity_tool": "Use to create the immutable local owner/team identity, or later update only its display name, for usage-side central search and reads. A different owner or team requires a separate local state; this endpoint is never silently rebound. This writes identity/device state and owner endpoint registration only; it does not enable, index, publish, or govern the current project.",
        "setup_workspace_tool": "Enable the current Agent-opened directory as a private local workspace after the user_id is known. This writes only the local workspace fact and a durable workspace_enabled event, then returns without waiting for any Route, project index, or central convergence. Independent background consumers handle subscriptions and retries. It does not promote to a Git/SVN root and does not create a public project. workspace_path must be the business project the user has open; confirmed_by_user should be true only after the user has accepted this workspace path.",
        "set_personal_permissions_tool": "Use to view, preview, or update the current user's local shared-context permissions. Progress Participation is intentionally not part of this tool; use set_public_project_work_participation_tool for that project-specific grant. distill_enabled is the Route 3 master permission. This tool never changes team roles, project maintainers, Progress roles, or central resource ACL records. For any real mutation, explain changed_fields and call again with confirmed_by_user=true; use dry_run=true for a preview.",
        "get_public_project_work_context_tool": "Query the current workspace's uniquely bound public project before discussing or changing scope, assignments, progress, blockers, testing, acceptance, lifecycle, or completion. Returns a complete matched-set summary plus a bounded page of role-aware compact work items, stable next cursor, Catalog revision, capabilities, pending proposals/clarifications, Participation, exact read selectors, and submission target selectors. Treat implementation claims, formal status, verification, and dependency blockers as separate dimensions: done=0 or verification=missing never proves that code is not implemented. Copy next_cursor unchanged while has_more=true when item-level completeness matters. Composer source handles are omitted unless explicitly requested. It is query-only and never performs exact content reads or writes.",
        "read_public_project_work_item_tool": "Use to exact-read one public-project Feature Progress, Work Package Note, pre-Note Work Package, or Catalog object. Copy the complete public_project_work_selector.v1 unchanged from get_public_project_work_context_tool. The selector never silently advances when Catalog, scope, ACL, Note, or frozen read material changes.",
        "apply_public_project_work_catalog_tool": "Use this maintainer-only atomic Catalog command to submit all user-confirmed Workstream, Feature, Work Package, assignment, dependency, lifecycle, stage, verification-profile, and proposal decisions in one call. The service validates the complete resultant Catalog, then uses one CAS, one transaction, and at most one new Catalog revision; any invalid item leaves all Catalog and proposal business state unchanged. Use client_ref only inside this command to express new-object relationships. Do not generate authority envelopes or make one call per object.",
        "submit_public_project_work_contribution_tool": "Submit one bounded business Contribution to an exact Work Package selector: understanding, approach, execution plan, progress, blockers, next actions, completion claim, ordinary verification claim, and opaque evidence references. The handler derives the authenticated user's authorized role and builds the internal source envelope. This is not a formal tester/acceptance Attestation and does not enable background observation.",
        "submit_public_project_work_verification_tool": "Submit or withdraw one formal Verification Attestation for an exact Feature or Work Package. Requires the exact submission target selector, current verification revision, authorized tester/acceptance role, required check results, and an independent delivery subject for attest. Copy the prior attestation id for withdraw. It never accepts ordinary chat or Contribution as formal passing evidence.",
        "set_public_project_work_participation_tool": "Use to preview or change only the current user's Progress Participation for the current workspace's public project. Always preview first with dry_run=true, explain what will and will not be read/submitted plus local gate gaps, obtain explicit user confirmation, then copy participation_preview_selector unchanged with confirmed_by_user=true and dry_run=false. This never creates roles, expands ACL, submits formal Attestations, or changes another user.",
        "assist_checkpoint_tool": "Call at the injected Assist checkpoint before the first substantive task action, again only when a returned recheck_condition becomes true, and once with checkpoint_type=verify before the final completion answer. Submit a bounded structured declaration based on the complete current Agent window, never hidden reasoning or full chat. Copy the Assist Ticket task identity, revision, and directive_nonce exactly. " + REPORTED_CONFLICTS_AGENT_GUIDANCE + " This tool may perform authorized recall and exact reads and update only the local Assist aggregate; it cannot modify source resources, Catalog state, code, files, or external systems. Apply returned Consumption Envelopes within their action_delta, authority, freshness, and must_not_claim boundaries; intervention expresses context-action value, not user visibility. Present notification_decision.message to the user only when notification_decision.delivery=deliver. When resume_context is present, restore only its bounded task state and revalidate every paused or dirty Mode/Cursor before use.",
        "assist_control_task_attention_tool": "Call only when the user explicitly asks to change proactive notices for the current Assist task; never infer or silently apply a preference from the Agent's judgment. Copy task_id, task_generation, expected_task_revision, directive_nonce, and any exact notice_key from the latest Assist result. 中文自然语言映射：‘这个任务先别主动提示’→ set_policy + critical_only；‘只在设计变化时告诉我’→ set_policy + allowlist + allowed_notice_kinds=[design_delta]；‘恢复正常提示’→ set_policy + standard，若用户要求清空本任务全部提示偏好与记录则用 reset；‘忽略这条建议’→ dismiss_notice + 精确 notice_key。control_source 必须是 explicit_user_request，control_evidence_ref 只记录该用户请求的不透明引用；本工具不修改 Route 数据、权限或公共任务业务状态，且不能静音强制边界通知。",
        "assist_collect_work_catalog_sources_tool": "Call before assist_compose_work_catalog_tool when the user explicitly wants a public Work Catalog derived or revised. This collector accepts only the enabled workspace/project ids, one bounded closed Agent declaration for the current turn, an optional filter over Conversation Runtime safe projections, and already-disclosed local Artifact view ids with closed full/line ranges. It rejects paths, central resource ids, Exact Selectors, raw chats, arbitrary chat summaries, and caller-authored authority fields. Current-turn material is always sealed as agent_report, never as Host-attested or maintainer authority. Copy the three returned handle arrays directly into the matching assist_compose_work_catalog_tool arrays; acquire Central and Progress handles only from their existing exact query/read responses.",
        "assist_compose_work_catalog_tool": "Use only when the user explicitly wants to derive or revise a public Work Catalog structure from already-issued Authorized Source Handles. Provide each sealed source kind in its dedicated array and never pass bare paths, resource IDs, arbitrary summaries, raw chats, or guessed handles. The tool resolves exact sources locally, aligns them to the current Catalog, compresses decisions, and returns a non-authoritative proposal plus application_business_args only after the existing compiler and dry-run accept it. It never writes Catalog state. After showing the whole proposal and receiving user confirmation, pass application_business_args once to apply_public_project_work_catalog_tool; do not submit per object.",
        "run_context_trigger_tool": "Run one explicit shared-context trigger. Use explicit_refresh when the user or Agent asks to refresh project context, and service_reconcile for low-frequency Sidecar startup/recovery compensation across enabled workspaces. Observed-context events such as agent_window_long_silence_observed enter through the generic event pipeline rather than this manual trigger tool. This does not watch files, does not poll continuously, and does not enable a workspace; call setup_workspace_tool first when the workspace is not ready.",
        "inspect_background_recovery_tool": "Use to inspect the opaque fail-closed window/guard targets that currently prevent automatic background work in one enabled workspace. It returns no native identifiers or chat text and never changes liveness. Call it before asking the user whether a crashed or stale Agent window has really ended.",
        "confirm_background_recovery_tool": "Use to resolve exactly one opaque unknown window or permanent anonymous operation guard only after the user explicitly confirms that the old Agent operation ended. Copy the exact target fields from inspect_background_recovery_tool, provide a reason, and set confirmed_by_user=true. It rejects known-active work, is audited, and is not a TTL cleanup or Route-specific control.",
        "get_background_recovery_status_tool": "Use to read the durable local receipt for one exact background recovery id after a lost response or retry. It is owner-local, returns no chat text, never changes window state, and cannot be used to clear another target.",
        "recommend_context_resources_tool": "Recommend visible Context Resource Manifests for a specific task/query. Use when the user asks whether there is an available workflow, skill, rule, method, teammate resource, example, demo flow, reusable context, or current design方案, including Chinese requests like “有没有做 demo 的工作流” and “有没有 AIMC2 的设计方案”. Requires shared-context identity but does not require the current project to be enabled; workspace_path is optional relevance context only. Returns metadata, summaries, reasons, and resource_id values only; never returns raw source text. Design results are folded by governed scope + design_object_key: the query-ranked current spec or evolution stays primary and same-object current/local/canonical resources appear in related_design_resources with their own exact selectors; treat them as complementary views, not competing designs. A top-level design_artifact may include design_artifact_members: report it as one current design object plus its current/candidate subplans, not as “only one document”. Each Artifact member carries its own exact_selector. If a member also has preferred_read.read_path=local_agent_file_tools_preferred, inspect/read its local_artifact_view_id to obtain the authorized native path and use Agent file tools; otherwise load the member cview with read_context_resource_tool and its exact_selector. For “为什么/如何迭代/为何改动”, prefer a matching design_evolution result; canonical revision numbers describe Central registration, never source-design history. source_observed_at and central_indexed_at are distinct and must not be described as the source document's update time. Show candidates for the user/Agent to choose, then progressively load only what the task needs.",
        "list_context_resources_tool": "List visible Context Resource Manifests with optional query/scope filters. Use for browsing or debugging available resources, not for loading content. It does not reindex and never returns raw source text or private locators. Prefer recommend_context_resources_tool when the user has a concrete task intent.",
        "inspect_user_context_tool": "Inspect one gz#### user's visible shared-context footprint across Generic resources, Artifact contributions, Design canonicals, and compact User Handbook cards. Use when the user asks what projects/resources/capabilities or reusable working knowledge a teammate has, such as “gz1188 这个用户有什么项目”. Requires identity but does not require the current project to be enabled. Every plane uses bounded permission-partitioned recall and authoritative ACL rechecks; permission-hidden resources, projects, titles, and counts are not disclosed. Handbook cards return a dedicated handbook_read_selector for the specialized exact-read tool, never a generic resource selector.",
        "search_user_handbook_tool": "Search User Collaboration Handbooks for owner-specific work terminology, judgment criteria, reusable methods, or collaboration protocols. Set owner_user_id for questions such as “他所说的心流是什么意思” or “他怎样设计 Unity 架构来减少 Bug”; leave it empty only for a real cross-member question such as “团队里谁共享过这类方法”. This is not a general user profile or personality search. Results may be system-inferred from repeated owner-directed workflows or observed patterns; use the returned claim basis, inferred marker, confidence, scope, and boundaries instead of requiring owner confirmation. It returns only ACL-filtered exact card revisions and compact component contracts, never raw evidence. If status is unknown, report insufficient evidence and use clarification_questions rather than inventing an answer.",
        "consume_user_handbook_tool": "Preferred entry for a concrete question about one member's expression, judgment, method, or collaboration signal. It performs authorized Handbook search, exact-revision read, and deterministic intent-specific projection in one call. Pass the member's gz#### owner_user_id, the user's full current question in text, and exactly one of interpret_expression, understand_judgment, apply_method, or collaborate_with. The result returns grounded meaning/actions/steps/boundaries instead of the raw Markdown body. If status is unknown, use its clarification_questions and do not fill gaps with generic knowledge or Route 2 project details. It never speaks as the owner and never reads raw conversation evidence.",
        "read_user_handbook_card_tool": "Use this to read one exact User Collaboration Handbook card selected by search_user_handbook_tool. Copy that result's complete handbook_read_selector unchanged; it is a closed central-or-local selector and must not be reconstructed from flat fields. This reads only the exact generated card snapshot, never raw chats or evidence, and supports summary/search/line_range/full_text progressive reads. Treat stale, owner_offline, and permission states as unreadable.",
        "resolve_user_handbook_step_components_tool": "Resolve only one step of an exact User Method Playbook selected by search_user_handbook_tool. Copy the complete handbook_read_selector unchanged, then pass the exact step_key and one explicit availability/summary/search/line_range/full_text operation. Local-only Playbooks resolve exact owner-private local Artifact components without falling back to Central; central selectors use the private broker wire. full_text is one bounded page for Artifact components: follow next_start_line with the same exact selector until at_source_end=true, and claim a complete source only after a contiguous read from line 1. Missing, permission_required, owner_offline, and stale components are not readable.",
        "resolve_design_artifact_member_tool": "Use this only to resolve one immutable artifact_members snapshot entry from an exact generated Design Evolution result. Copy the generated parent exact_selector unchanged and use one canonical_view_id disclosed by that result. Current design_artifact search results already disclose independently authorized design_artifact_members with exact_selector values; read those through read_context_resource_tool instead. operation=availability checks the binding without reading either parent or member body; summary/search/line_range/full_text loads only that member. Artifact full_text is one bounded page, not a promise that the source ends there: keep the same exact selector/content hash, continue from next_start_line, and only claim the complete source after contiguous pages from line 1 reach at_source_end=true. Stale parent revisions, withdrawn permission, mismatched cview/digest/scope, and offline owners fail closed.",
        "manage_user_knowledge_tool": "Explicit owner control for User Collaboration Handbook knowledge. Use only when the current user asks to teach, correct, review, confirm, revoke, delete a card, or delete its evidence. Route 3 cards are shared with the authenticated team automatically while distill_enabled=true; disable that Route permission to stop non-owner search and reads. Identity always comes from the authenticated local endpoint; this tool accepts no owner, endpoint, team, actor, or requester identity fields. Owner-authored text is not written to the shared-context audit log.",
        "retry_user_knowledge_command_tool": "Retry one previously submitted non-terminal Owner Knowledge command by its exact command_id. The stored immutable command payload is reused; do not submit replacement text or changed CAS values under the same id. Use after a retryable central/network result or an interrupted deletion/purge flow.",
        "get_user_knowledge_command_status_tool": "Read the owner-visible phase and terminal receipt for one exact Owner Knowledge command_id. This never returns the stored command payload, so owner-authored teach/correction text is not exposed through status. Use the returned exact receipt/control values before a follow-up confirm, correction, evidence deletion, or delete command.",
        "manage_artifact_commands_tool": "Low-mind Artifact Registry command control. Use action=list_pending for the current user's non-terminal commands or list_reviews for currently authorized reviews; both return status/review metadata and scan cursor without retained payloads. For accept_review, reject_review, withdraw, or cancel, copy the exact command_id and latest expected_status_cursor from a list/status result. Accept rechecks the original endpoint and current operation-specific scope; withdraw requires that exact submitter endpoint; cancel requires current maintainer/admin authority. Stale cursors fail closed.",
        "inspect_context_resource_tool": "Inspect one visible resource before loading it. For a central search result, copy its exact_selector unchanged together with resource_id so inspection cannot drift to a newer revision or grant. Returns sanitized metadata and never raw text or an owner locator.",
        "check_context_access_tool": "Check access for one selected resource. For central resources, copy the exact_selector from search; stale selectors fail closed and require a new search. Returns readable_now, summary_only, needs_permission, stale, or not_found plus allowed operations and risk policy.",
        "read_context_resource_tool": "Progressively read exactly one selected resource. Copy exact_selector unchanged from central recommendation/search; Artifact and Generated revisions, Generic manifests, hashes and scope/grants are pinned and never silently advance. For an Artifact, max_read_bytes is a per-response page budget, never a permanent file boundary. full_text uses start_line/line_count and returns content_complete, at_source_end, next_start_line and must_not_claim. If content_complete=false, do not describe the page as the complete source and do not infer that the owner's original file ends there. Continue with the same exact selector/content hash from next_start_line; only contiguous pages beginning at line 1 and ending with at_source_end=true establish a complete read. search scans the whole authorized file; if returned matches are truncated, narrow the query rather than treating the list as exhaustive. Files owned by this same endpoint use native Agent file tools even when they live in another registered workspace: follow the returned local_absolute_path, and request Agent workspace/directory access if its sandbox rejects that path instead of switching to owner-side read-through. A stale selector requires a fresh search. artifact_source_version_synchronizing is a retryable source-version synchronization state, not a permission conclusion: retain the available indexed summary, run a fresh resource search after retry_after_seconds, and retry only with the newly returned exact selector. Do not expose internal resource ids unless the user asks for diagnostics.",
        "get_context_pack_tool": "Build a Context Pack from selected resource_ids. Pass each central result's exact_selector in exact_selectors; files owned by this same endpoint return local_file_references (relative in the current workspace, absolute in another registered workspace) and are read with native Agent tools. A stale/missing central selector is skipped instead of silently reading a newer revision. Respect max_tokens and usage_instructions.",
        "request_context_access_tool": "Create a local access request for a resource_id that is not readable now. Use only after inspect/check/read/pack indicates needs_permission, owner_offline, summary_only when full text is needed, or another access blocker. Include a human-readable reason tied to the current task and requested_by if known.",
        "submit_context_resource_tool": "Publish an eligible generic local resource manifest to the Team Broker after explicit owner/user confirmation. This entry never accepts external Artifacts or Route-generated assets: external files must use Artifact Registry Commands, and Design/User generated assets must use Generated Proposals plus owner control. For eligible generic resources it publishes manifest/summary/tags/permissions without raw source text. Do not use this to create a public project.",
        "create_public_project_view_tool": "Create or update the current Agent-opened workspace as a public project view after maintainer/user confirmation. workspace_path must be the absolute path of the business project the user is talking about, such as weiguang, not the shared-context plugin repository unless explicitly requested. This creates project identity, route preset, and official resource view metadata; it does not upload project source files. If unsure, call route_shared_context_command_tool first with the user's @shared-context request.",
        "set_project_maintainers_tool": "Administrative tool to replace or initialize project maintainer user ids in gz#### format. Use only when the user is acting as a team admin or existing project maintainer and explicitly asks to manage maintainers. Maintainers can confirm public project creation and manage official resources. Do not infer maintainers from chat participants without confirmation.",
        "set_project_members_tool": "Use this administrative project tool to replace the collaboration roster of an existing project. Membership is role metadata for governance and task workflows; it never grants or revokes project access, never changes private/public governance state, and never makes a member a maintainer.",
        "set_project_access_tool": "Use this administrative project tool to replace access independently from governance state. Enabled projects default to authenticated-team access whether private or public; select restricted only after explicit user authorization, with maintainers retained automatically.",
        "revoke_context_resource_tool": "Revoke an eligible generic owner-published resource by resource_id. Artifact identities require Artifact Registry owner commands; Route-generated assets require their generated-asset owner control and are rejected here. Use only when the owner/user explicitly asks to revoke the generic resource.",
        "doctor_context_tool": "Run local diagnostics for Sidecar, MCP registration health, Team Broker connectivity and build contract, identity/workspace state, registry, policy, queue, audit, caches, local plugin LLM configuration, and Broker-owned Central Steward LLM configuration. Use when setup/install/status seems broken. check_llm asks both owning processes to make bounded live LLM probes; keep it false unless the user asks to verify connectivity.",
    }


@lru_cache(maxsize=1)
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

    def string_array(
        description: str,
        default: list[str] | None = None,
        enum: list[str] | None = None,
    ) -> dict[str, Any]:
        items: dict[str, Any] = {"type": "string"}
        if enum:
            items["enum"] = enum
        value: dict[str, Any] = {"type": "array", "items": items, "description": description}
        if default is not None:
            value["default"] = default
        return value

    def integer_array(description: str, default: list[int] | None = None) -> dict[str, Any]:
        value: dict[str, Any] = {
            "type": "array",
            "items": {"type": "integer", "minimum": 1},
            "description": description,
        }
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
    resource_id = text(
        "Exact Context Resource ID returned by central search, recommendation, or inspect. Do not invent it from a title.",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$",
    )
    selector_common = {
        "selector_version": text(
            "Closed exact-selector contract version.",
            enum=["exact_resource_selector.v1"],
        ),
        "resource_id": resource_id,
        "content_digest": text(
            "Exact selected content boundary digest.",
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
    }
    exact_selector = {
        "description": "Exact selector copied unchanged from the selected recommendation/search result. It pins plane, revision/hash, view and scope/grant so a later read cannot drift to a newer resource.",
        "oneOf": [
            {
                "type": "object",
                "properties": {
                    **selector_common,
                    "plane": text("Resource authority plane.", enum=["generic"]),
                    "manifest_digest": text(
                        "Exact Generic manifest digest.",
                        pattern=r"^sha256:[0-9a-f]{64}$",
                    ),
                },
                "required": [
                    "selector_version",
                    "plane",
                    "resource_id",
                    "manifest_digest",
                    "content_digest",
                ],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {
                    **selector_common,
                    "plane": text("Resource authority plane.", enum=["artifact"]),
                    "canonical_resource_id": text("Exact canonical Artifact id."),
                    "canonical_view_id": text("Exact canonical Artifact view id."),
                    "canonical_record_revision": integer_prop("Exact Artifact record revision.", minimum=1),
                    "canonical_view_revision": integer_prop("Exact Artifact view revision.", minimum=1),
                    "scope_ref": text("Exact governed scope selected by search.", default=""),
                },
                "required": [
                    "selector_version",
                    "plane",
                    "resource_id",
                    "canonical_resource_id",
                    "canonical_view_id",
                    "canonical_record_revision",
                    "canonical_view_revision",
                    "content_digest",
                    "scope_ref",
                ],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {
                    **selector_common,
                    "plane": text("Resource authority plane.", enum=["generated"]),
                    "canonical_resource_id": text("Exact canonical Generated id."),
                    "canonical_revision": integer_prop("Exact canonical Generated revision.", minimum=1),
                    "scope_ref": text("Exact governed scope selected by search.", default=""),
                    "grant_id": text("Exact publication grant selected by search.", default=""),
                },
                "required": [
                    "selector_version",
                    "plane",
                    "resource_id",
                    "canonical_resource_id",
                    "canonical_revision",
                    "content_digest",
                    "scope_ref",
                    "grant_id",
                ],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {
                    **selector_common,
                    "plane": text("Resource authority plane.", enum=["local_generated"]),
                    "local_revision": integer_prop("Exact local Generated revision.", minimum=1),
                },
                "required": [
                    "selector_version",
                    "plane",
                    "resource_id",
                    "local_revision",
                    "content_digest",
                ],
                "additionalProperties": False,
            },
        ],
    }
    generated_parent_exact_selector = {
        **dict(exact_selector["oneOf"][2]),
        "description": "Exact generated selector copied unchanged from the selected Design Evolution search result.",
    }
    query = {
        **text("Natural-language task or search query. Keep the user's wording when possible, e.g. “当前有没有做 demo 的工作流”.", default=""),
        "maxLength": SEARCH_QUERY_MAX_CHARS,
    }
    scope = text(
        "Resource scope filter. workspace/project both mean the one central "
        "project uniquely mapped from workspace_path; missing, ambiguous, or "
        "unauthorized mapping returns no project candidates. team returns "
        "shared team/project candidates and excludes owner-private resources.",
        default="all",
        enum=["all", "workspace", "team", "project", "personal", "private"],
    )
    pack_scope = text("Scope label to render into the Context Pack.", default="workspace", enum=["all", "workspace", "team", "project", "personal", "private"])
    limit = integer_prop("Maximum number of resources/results to return.", default=10, minimum=1, maximum=50)
    user_id = text("shared-context user id in gz#### format, collected from the user in chat.", default="", pattern=r"^gz\d{4}$")
    handbook_owner_user_id = text("Optional gz#### member whose owner-specific work knowledge should be queried. Leave empty only to search authorized shared cards across members.", default="", pattern=r"^(gz\d{4})?$")
    handbook_resource_id = text("Exact canonical User Knowledge card id returned by search_user_handbook_tool. Do not substitute a local resource id.")
    handbook_content_hash = text("Exact sha256 content hash returned with the selected Handbook card revision.", pattern=r"^sha256:[0-9a-f]{64}$")
    governed_scope_ref = text("Opaque governed scope ref returned by Handbook search. Required with grant_id for teammate exact reads; leave empty for owner-private reads.", default="")
    handbook_grant_id = text("Exact publication grant id returned by Handbook search. Required with scope_ref for teammate exact reads.", default="")
    handbook_read_selector = {
        "description": "Copy the complete closed handbook_read_selector from Handbook search unchanged; central and local selector fields cannot be mixed.",
        "oneOf": [
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "selector_version": {
                        "const": "user_handbook_read_selector.v1"
                    },
                    "source": {"const": "central"},
                    "owner_user_id": text(
                        "Exact gz#### card owner from Handbook search.",
                        pattern=r"^gz\d{4}$",
                    ),
                    "canonical_resource_id": handbook_resource_id,
                    "exact_revision": integer_prop(
                        "Exact canonical revision from Handbook search.",
                        minimum=1,
                    ),
                    "expected_content_hash": handbook_content_hash,
                    "scope_ref": governed_scope_ref,
                    "grant_id": handbook_grant_id,
                },
                "required": [
                    "selector_version",
                    "source",
                    "owner_user_id",
                    "canonical_resource_id",
                    "exact_revision",
                    "expected_content_hash",
                    "scope_ref",
                    "grant_id",
                ],
            },
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "selector_version": {
                        "const": "user_handbook_read_selector.v1"
                    },
                    "source": {"const": "local"},
                    "owner_user_id": text(
                        "Exact gz#### local card owner from Handbook search.",
                        pattern=r"^gz\d{4}$",
                    ),
                    "local_resource_id": text(
                        "Exact local User card id from Handbook search."
                    ),
                    "local_revision": integer_prop(
                        "Exact current local card revision.", minimum=1
                    ),
                    "local_content_hash": handbook_content_hash,
                },
                "required": [
                    "selector_version",
                    "source",
                    "owner_user_id",
                    "local_resource_id",
                    "local_revision",
                    "local_content_hash",
                ],
            },
        ],
    }
    owner_command_id = text(
        "Client-generated immutable Owner Knowledge command id. Reuse it only to retry the exact same intent.",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$",
    )
    artifact_status_cursor = integer_prop(
        "Exact latest Artifact command status_cursor used as a compare-and-swap fence.",
        minimum=1,
    )
    owner_relation_ref = {
        "type": "object",
        "description": "One typed relation to an exact card candidate supplied by the current owner-control input.",
        "properties": {
            "relation_type": text(
                "Typed User Knowledge relation.",
                enum=[
                    "lexicon_explains_lens",
                    "lens_guides_method",
                    "method_uses_term",
                    "method_uses_component",
                    "method_variant_of",
                    "protocol_clarifies_term",
                    "card_supported_by_artifact",
                    "card_supersedes_card",
                ],
            ),
            "target_ref": text(
                "Exact card_ref_id supplied by the current owner-control input."
            ),
        },
        "required": ["relation_type", "target_ref"],
        "additionalProperties": False,
    }
    owner_method_component = {
        "type": "object",
        "description": "One closed Method Component contract; Artifact access is controlled separately.",
        "properties": {
            "component_ref_id": text(
                "Stable component slot id; omit only when creating a new slot."
            ),
            "step_key": text("Stable Method Playbook step key."),
            "component_slot_key": text("Stable component slot key within the step."),
            "component_role": text(
                "Semantic component role, such as learning_plan_template or execution_workflow."
            ),
            "component_kind": text(
                "Component kind.",
                enum=[
                    "markdown",
                    "agent",
                    "workflow",
                    "skill",
                    "template",
                    "checklist",
                    "tool",
                    "external_service",
                    "other",
                ],
            ),
            "requiredness": text(
                "Whether this step must stop, substitute, or may skip when unavailable.",
                enum=["required", "replaceable", "optional"],
            ),
            "purpose": text("Why the method step needs this component."),
            "input_contract": text("Inputs required by this component."),
            "output_contract": text("Outputs produced by this component."),
            "quality_contract": text("Quality checks for the component output."),
            "substitution_contract": text(
                "How to replace, request access to, or stop without this component."
            ),
            "artifact_candidate_ref": text(
                "Exact Artifact candidate ref supplied by the current input; leave empty when unresolved.",
                default="",
            ),
            "content_strategy": text(
                "Explicit component content strategy.",
                enum=["owner_read_through", "local_only"],
            ),
        },
        "required": [
            "step_key",
            "component_slot_key",
            "component_role",
            "component_kind",
            "requiredness",
            "purpose",
            "input_contract",
            "output_contract",
            "quality_contract",
            "substitution_contract",
            "content_strategy",
        ],
        "additionalProperties": False,
    }
    owner_card_draft = {
        "type": "object",
        "description": "Structured owner-authored card draft for teach/correct. Supply only professional knowledge intended for the owner's Handbook.",
        "properties": {
            "title": text("Owner-facing card title."),
            "summary": text("Compact professional summary."),
            "work_domain": text("Professional work domain.", enum=["product", "technology", "art", "production_collaboration"]),
            "candidate_anchor": text("Stable term, judgment, method, or collaboration anchor."),
            "candidate_identity": text("Exact immutable candidate identity when correcting an existing card.", default=""),
            "normalized_candidate": text("Normalized candidate label when already known.", default=""),
            "content_body": text("Full owner-authored Markdown card body."),
            "structured_content": {"type": "object", "description": "Card-type-specific structured sections.", "additionalProperties": True},
            "scope_applications": {
                "type": "array",
                "description": "Governed professional scope applications with exact ACL/lifecycle versions.",
                "items": {
                    "type": "object",
                    "properties": {
                        "scope_ref": text("Exact governed scope reference."),
                        "scope_role": text("How this scope applies.", enum=["primary", "applicable"]),
                        "transfer_basis": text("Evidence basis for transfer.", enum=["current_work_application", "repeated_cross_task", "explicit_owner_transfer"]),
                        "expected_acl_version": integer_prop("Exact scope ACL version.", minimum=1),
                        "observed_scope_lifecycle_epoch": integer_prop("Exact scope lifecycle epoch.", minimum=1),
                        "safety_generalization_hash": text("Optional safety-generalization digest.", default=""),
                        "basis_evidence_refs": string_array("Evidence claim refs supporting this scope.", default=[]),
                    },
                    "required": ["scope_ref", "scope_role", "transfer_basis", "expected_acl_version", "observed_scope_lifecycle_epoch"],
                    "additionalProperties": False,
                },
            },
            "source_workspace_ids": string_array("Workspace ids where the method applies.", default=[]),
            "transferable_application_contexts": string_array(
                "Cross-project contexts where this owner-specific knowledge remains useful.",
                default=[],
            ),
            "origin_examples": string_array(
                "Compact professional examples that grounded the abstraction.",
                default=[],
            ),
            "person_specific_delta": text(
                "What is specifically different about this owner's meaning or way of acting."
            ),
            "domain_tags": string_array("Professional domain tags.", default=[]),
            "problem_types": string_array("Reusable problem types addressed by the card.", default=[]),
            "question_types": string_array("Future question types this card answers.", default=[]),
            "future_use_questions": string_array("Concrete future questions this card should answer.", default=[]),
            "relation_refs": {
                "type": "array",
                "items": owner_relation_ref,
                "maxItems": 20,
                "description": "Typed relations to other exact card refs.",
            },
            "method_components": {
                "type": "array",
                "items": owner_method_component,
                "maxItems": 20,
                "description": "Closed Method Component contracts and exact Artifact candidate refs.",
            },
            "extraction_confidence": {"type": "number", "minimum": 0, "maximum": 1, "description": "Owner-supplied confidence when applicable."},
            "change_kind": text("Correction/change classification.", default=""),
        },
        "additionalProperties": False,
    }
    affected_card_controls = {
        "type": "array",
        "description": "Complete affected-card CAS set returned by owner review for delete_evidence.",
        "items": {
            "type": "object",
            "properties": {
                "local_resource_id": text("Exact affected local card id."),
                "exact_local_revision": integer_prop("Exact local card revision.", minimum=1),
                "exact_local_content_hash": text("Exact local card content hash.", pattern=r"^sha256:[0-9a-f]{64}$"),
                "expected_local_control_revision": integer_prop("Exact local card-control revision.", minimum=1),
                "expected_local_head_generation": integer_prop("Exact local generated head generation.", minimum=1),
                "expected_local_lifecycle_epoch": integer_prop("Exact local card lifecycle epoch.", minimum=1),
                "canonical_control": {
                    "type": "object",
                    "properties": {
                        "canonical_resource_id": text("Exact affected canonical card id."),
                        "exact_canonical_revision": integer_prop("Exact canonical owner revision.", minimum=1),
                        "exact_canonical_content_hash": text("Exact canonical content hash.", pattern=r"^sha256:[0-9a-f]{64}$"),
                        "expected_canonical_head_generation": integer_prop("Exact canonical head generation.", minimum=1),
                        "expected_canonical_lifecycle_epoch": integer_prop("Exact canonical lifecycle epoch.", minimum=1),
                        "revoked_attestation_refs": {
                            **string_array("Complete non-empty set of exact central evidence attestation refs to revoke."),
                            "minItems": 1,
                            "uniqueItems": True,
                        },
                    },
                    "required": [
                        "canonical_resource_id",
                        "exact_canonical_revision",
                        "exact_canonical_content_hash",
                        "expected_canonical_head_generation",
                        "expected_canonical_lifecycle_epoch",
                        "revoked_attestation_refs",
                    ],
                    "additionalProperties": False,
                },
            },
            "required": [
                "local_resource_id",
                "exact_local_revision",
                "exact_local_content_hash",
                "expected_local_control_revision",
                "expected_local_head_generation",
                "expected_local_lifecycle_epoch",
            ],
            "additionalProperties": False,
        },
    }
    component_exact_properties = {
        "component_ref_id": text("Exact stable component slot id."),
        "canonical_artifact_resource_id": text("Exact canonical Artifact id."),
        "canonical_artifact_view_id": text("Exact owner-private user_distillation canonical Artifact view id."),
        "canonical_artifact_view_revision": integer_prop("Exact canonical Artifact view revision.", minimum=1),
        "route_scope": text("Exact Artifact view Route scope.", enum=["user_distillation"]),
        "governed_scope_ref": text("Exact governed scope bound to the canonical Artifact view."),
        "expected_canonical_artifact_record_revision": integer_prop("Exact canonical Artifact record revision.", minimum=1),
        "expected_full_content_digest": text("Exact full Artifact digest.", pattern=r"^sha256:[0-9a-f]{64}$"),
    }
    component_local_properties = {
        "local_artifact_id": text("Exact local Artifact id on this endpoint."),
        "local_binding_id": text("Exact active local binding id."),
        "expected_local_artifact_record_revision": integer_prop("Exact local Artifact record revision.", minimum=1),
    }
    component_exact_required = list(component_exact_properties)
    component_local_required = list(component_local_properties)
    component_control = {
        "description": "One explicit, operation-specific Method Component control. Bind, grant and withdraw fields cannot be mixed; no permission defaults are inferred.",
        "oneOf": [
            {
                "type": "object",
                "description": "bind_component: bind an exact local or canonical Artifact using owner_read_through.",
                "properties": {
                    **component_exact_properties,
                    **component_local_properties,
                    "expected_component_contract_hash": text("Exact current component contract hash.", pattern=r"^sha256:[0-9a-f]{64}$"),
                    "content_strategy": {"type": "string", "const": "owner_read_through"},
                },
                "required": [
                    "component_ref_id",
                    "expected_component_contract_hash",
                    "expected_full_content_digest",
                    "content_strategy",
                ],
                "anyOf": [
                    {"required": component_local_required},
                    {"required": component_exact_required},
                ],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "description": "grant_component_access: explicitly grant only the listed progressive read operations.",
                "properties": {
                    **component_exact_properties,
                    **component_local_properties,
                    "access_action": {"type": "string", "const": "grant"},
                    "read_operations": string_array("Explicit allowed progressive read operations.", enum=["summary", "search", "line_range", "full_text"]),
                    "expected_grant_id": text("Empty only for the first grant; otherwise the exact current grant id."),
                    "expected_grant_revision": integer_prop("Zero only for the first grant; otherwise the exact current revision.", minimum=0),
                    "basis_playbook_grant_id": text("Optional exact Playbook publication grant for this scope."),
                },
                "required": [
                    *component_exact_required,
                    *component_local_required,
                    "access_action",
                    "read_operations",
                    "expected_grant_id",
                    "expected_grant_revision",
                ],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "description": "grant_component_access with access_action=withdraw: contract an exact existing grant; grant-only fields are forbidden.",
                "properties": {
                    **component_exact_properties,
                    **component_local_properties,
                    "access_action": {"type": "string", "const": "withdraw"},
                    "expected_grant_id": text("Exact current component Artifact grant id."),
                    "expected_grant_revision": integer_prop("Exact current grant revision.", minimum=1),
                },
                "required": [
                    *component_exact_required,
                    "access_action",
                    "expected_grant_id",
                    "expected_grant_revision",
                ],
                "additionalProperties": False,
            },
        ],
    }
    component_resolution_common = {
        "handbook_read_selector": handbook_read_selector,
        "step_key": text(
            "Exact step_key from the selected Method Playbook's component contract."
        ),
    }
    component_resolution_required = [
        "handbook_read_selector",
        "step_key",
        "operation",
    ]
    component_resolution_schema = {
        "type": "object",
        "description": "Resolve one exact Playbook step using one explicit component operation; fields from different operations cannot be mixed.",
        "properties": {
            **component_resolution_common,
            "operation": text(
                "Explicit availability probe or exact progressive component read.",
                enum=[
                    "availability",
                    "summary",
                    "search",
                    "line_range",
                    "full_text",
                ],
            ),
            "query": {
                **text("Required search term for a search component read."),
                "maxLength": SEARCH_QUERY_MAX_CHARS,
            },
            "max_results": integer_prop(
                "Maximum matching component lines for search.",
                minimum=1,
                maximum=50,
            ),
            "start_line": integer_prop(
                "1-based first component line for line_range or a full_text continuation page.", minimum=1
            ),
            "line_count": integer_prop(
                "Maximum component lines for line_range or one full_text page.",
                minimum=1,
                maximum=500,
            ),
        },
        "required": component_resolution_required,
        "additionalProperties": False,
        "oneOf": [
            {
                "type": "object",
                "properties": {
                    **component_resolution_common,
                    "operation": {"type": "string", "const": "availability"},
                },
                "required": component_resolution_required,
                "additionalProperties": False,
            },
            *[
                {
                    "type": "object",
                    "properties": {
                        **component_resolution_common,
                        "operation": {"type": "string", "const": read_operation},
                    },
                    "required": component_resolution_required,
                    "additionalProperties": False,
                }
                for read_operation in ("summary",)
            ],
            {
                "type": "object",
                "properties": {
                    **component_resolution_common,
                    "operation": {"type": "string", "const": "full_text"},
                    "start_line": integer_prop(
                        "1-based first line for this full_text page.",
                        minimum=1,
                    ),
                    "line_count": integer_prop(
                        "Maximum lines for this full_text page.",
                        minimum=1,
                        maximum=500,
                    ),
                },
                "required": component_resolution_required,
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {
                    **component_resolution_common,
                    "operation": {"type": "string", "const": "search"},
                    "query": {
                        **text("Required search term for this component read."),
                        "maxLength": SEARCH_QUERY_MAX_CHARS,
                    },
                    "max_results": integer_prop(
                        "Maximum matching component lines.", minimum=1, maximum=50
                    ),
                },
                "required": [
                    *component_resolution_required,
                    "query",
                    "max_results",
                ],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {
                    **component_resolution_common,
                    "operation": {"type": "string", "const": "line_range"},
                    "start_line": integer_prop(
                        "1-based first component line.", minimum=1
                    ),
                    "line_count": integer_prop(
                        "Exact requested component line count.",
                        minimum=1,
                        maximum=500,
                    ),
                },
                "required": [
                    *component_resolution_required,
                    "start_line",
                    "line_count",
                ],
                "additionalProperties": False,
            },
        ],
    }
    identity_team_id = text("Team id for a new identity. Leave empty for default-team or to inherit an existing immutable binding.", default="")
    workspace_team_id = text("Team id only when creating the local identity during workspace setup. Leave empty to inherit an existing identity; the owner/team binding is immutable after creation.", default="")
    workspace_id = text("Optional stable workspace id. Leave empty to derive from the workspace path.", default="")
    opened_by_agent = text("Agent/client identifier writing this setup state.", default="mcp")
    confirmed_by_user = boolean_prop("True only after the user has confirmed the action/path in chat.", default=False)
    check_llm = boolean_prop("When true, also probe Central Steward LLM connectivity. This may call the configured LLM endpoint.", default=False)
    personal_permission_preset = text(
        "Quick local personal permission preset. unchanged only reads or applies explicit fields; default resets LocalPolicies defaults; local_only keeps local route/indexing but disables team broker/sharing/read-through; strict_private also disables distillation; team_sharing_off allows consuming Team Broker but disables publishing and owner read-through; team_sharing_on restores team sharing participation.",
        default="unchanged",
        enum=["unchanged", "default", "local_only", "strict_private", "team_sharing_off", "team_sharing_on"],
    )
    context_trigger_event = text(
        "Explicit shared-context trigger to run. explicit_refresh is a user/Agent requested refresh; service_reconcile is a low-frequency startup/recovery pass.",
        default="explicit_refresh",
        enum=["explicit_refresh", "service_reconcile"],
    )

    def schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": properties,
            "required": required or [],
            "additionalProperties": False,
        }

    progress_safe_id = {
        "type": "string",
        "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,191}$",
    }
    progress_safe_id_or_empty = {
        "type": "string",
        "pattern": r"^(?:|[A-Za-z0-9][A-Za-z0-9._-]{0,191})$",
    }
    progress_project_id = {
        "type": "string",
        "minLength": 1,
        "maxLength": MAX_PUBLIC_PROJECT_WORK_PROJECT_ID_BYTES,
        "pattern": r"^\S(?:.*\S)?$",
        "description": "Exact stable ProjectRecord identity. It may contain Unicode and must be copied unchanged from the current public-project context.",
    }
    progress_digest = {
        "type": "string",
        "pattern": r"^sha256:[0-9a-f]{64}$",
    }
    progress_digest_or_empty = {
        "type": "string",
        "pattern": r"^(?:|sha256:[0-9a-f]{64})$",
    }

    def progress_text(
        *,
        maximum: int = 24_000,
        nonempty: bool = False,
    ) -> dict[str, Any]:
        value: dict[str, Any] = {
            "type": "string",
            "maxLength": maximum,
        }
        if nonempty:
            value["minLength"] = 1
            value["pattern"] = r"\S"
        return value

    def progress_string_array(
        *,
        enum: list[str] | None = None,
        min_items: int = 0,
    ) -> dict[str, Any]:
        item: dict[str, Any] = {
            "type": "string",
            "minLength": 1,
            "maxLength": 512,
        }
        if enum is not None:
            item["enum"] = enum
        return {
            "type": "array",
            "items": item,
            "minItems": min_items,
            "maxItems": 100,
            "uniqueItems": True,
        }

    progress_target_selector_common = {
            "selector_version": {
                "const": PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION
            },
            "project_id": progress_project_id,
            "governed_scope_ref": progress_text(maximum=512, nonempty=True),
            "acl_version": integer_prop("Exact governed-scope ACL version.", minimum=1),
            "lifecycle_epoch": integer_prop("Exact governed-scope lifecycle epoch.", minimum=1),
            "catalog_revision": integer_prop("Exact Work Catalog revision.", minimum=1),
            "feature_id": progress_safe_id,
    }
    progress_work_package_target_selector = schema(
        {
            **progress_target_selector_common,
            "work_package_id": progress_safe_id,
        },
        [*progress_target_selector_common, "work_package_id"],
    )
    progress_feature_target_selector = schema(
        {
            **progress_target_selector_common,
            "work_package_id": {"const": ""},
        },
        [*progress_target_selector_common, "work_package_id"],
    )
    progress_required_check = schema(
        {
            "check_id": progress_safe_id,
            "title": progress_text(nonempty=True),
        },
        ["check_id", "title"],
    )
    progress_stage = schema(
        {
            "stage_id": progress_safe_id,
            "title": progress_text(nonempty=True),
            "sequence": integer_prop("Stable positive stage order.", minimum=1),
        },
        ["stage_id", "title", "sequence"],
    )
    progress_bound_document_ref = schema(
        {
            "document_ref": progress_text(maximum=512, nonempty=True),
            "document_revision": progress_text(maximum=512, nonempty=True),
            "content_hash": progress_digest,
            "document_role": progress_text(maximum=128, nonempty=True),
        },
        [
            "document_ref",
            "document_revision",
            "content_hash",
            "document_role",
        ],
    )
    progress_selector_common = {
        "selector_version": {"const": PUBLIC_PROJECT_WORK_SELECTOR_VERSION},
        "project_id": progress_project_id,
        "governed_scope_ref": progress_text(maximum=512, nonempty=True),
        "acl_version": integer_prop("Exact governed-scope ACL version.", minimum=1),
        "lifecycle_epoch": integer_prop("Exact governed-scope lifecycle epoch.", minimum=1),
        "catalog_revision": integer_prop("Exact Catalog revision.", minimum=0),
        "query_view_generation": integer_prop("Exact Progress query generation.", minimum=1),
        "object_read_digest": {
            **progress_digest,
            "description": "Digest of the immutable exact-read material.",
        },
    }
    progress_query_filters = schema(
        {
            "workstream_id": progress_safe_id,
            "milestone_id": progress_safe_id,
            "feature_id": progress_safe_id,
            "work_package_id": progress_safe_id,
            "owner_user_id": progress_safe_id,
            "role": {
                "type": "string",
                "enum": [
                    "primary_owner",
                    "participant",
                    "contributor",
                    "reviewer",
                    "tester",
                    "acceptance_owner",
                    "coordinator",
                    "maintainer",
                ],
            },
            "status": {
                "type": "string",
                "enum": [
                    "current",
                    "not_started",
                    "in_progress",
                    "blocked",
                    "ready_for_verification",
                    "verification_failed",
                    "done",
                ],
            },
            "business_lifecycle": {
                "type": "string",
                "enum": sorted(CATALOG_BUSINESS_LIFECYCLES),
            },
            "freshness": {
                "type": "string",
                "enum": ["fresh", "pending_merge"],
            },
            "dependency_id": progress_safe_id,
        }
    )

    # Progress is a six-tool business API.  These are deliberately ordinary
    # closed objects: target MCP bridges must never infer a union branch or
    # degrade an argument to ``unknown``.
    progress_context_tool_schema = schema(
        {
            "workspace_path": workspace_path,
            "query": query,
            "filters": {
                **progress_query_filters,
                "description": "Optional exact project-work query filters.",
            },
            "limit": integer_prop(
                "Maximum compact project-work results in one page.",
                default=20,
                minimum=1,
                maximum=20,
            ),
            "cursor": {
                **schema(
                    {
                    "schema": {
                        "type": "string",
                        "enum": ["public_project_work_query_cursor.v1"],
                    },
                    "query_digest": progress_digest,
                    "query_view_generation": integer_prop(
                        "Pinned Progress query generation.", minimum=1
                    ),
                    "next_offset": integer_prop(
                        "Next stable result offset.", minimum=1
                    ),
                    "page_size": integer_prop(
                        "Pinned page size.", minimum=1, maximum=20
                    ),
                    "seal": progress_digest,
                    },
                    [
                        "schema",
                        "query_digest",
                        "query_view_generation",
                        "next_offset",
                        "page_size",
                        "seal",
                    ],
                ),
                "description": "Copy next_cursor unchanged from the preceding page. It is signed and pinned to the same query, filters, principal, generation, and page size.",
            },
            "include_composer_source_handles": boolean_prop(
                "Generate Catalog Composer-only source handles for this bounded page. Keep false for normal progress queries.",
                default=False,
            ),
        }
    )
    progress_exact_selector = schema(
        {
            **progress_selector_common,
            "object_kind": {
                "type": "string",
                "enum": ["catalog", "feature", "work_package"],
            },
            "feature_id": progress_safe_id_or_empty,
            "work_package_id": progress_safe_id_or_empty,
            "note_canonical_resource_id": progress_safe_id_or_empty,
            "note_revision": integer_prop(
                "Exact Work Package Note revision or zero.", minimum=0
            ),
            "note_content_hash": progress_digest_or_empty,
            "feature_progress_revision": integer_prop(
                "Exact Feature Progress revision or zero.", minimum=0
            ),
            "input_note_revision_set_digest": progress_digest_or_empty,
        },
        [
            *progress_selector_common,
            "object_kind",
            "feature_id",
            "work_package_id",
            "note_canonical_resource_id",
            "note_revision",
            "note_content_hash",
            "feature_progress_revision",
            "input_note_revision_set_digest",
        ],
    )
    progress_read_tool_schema = schema(
        {
            "workspace_path": workspace_path,
            "selector": {
                **progress_exact_selector,
                "description": "Copy the complete exact selector unchanged from the query result.",
            },
            "operation": {
                "type": "string",
                "enum": ["summary", "search", "line_range", "full_text"],
                "default": "summary",
                "description": "Exact read operation supported by the copied selector; unsupported selector/operation combinations fail closed.",
            },
            "query": text(
                "Required non-empty only for search; otherwise leave empty.",
                default="",
            ),
            "start_line": integer_prop(
                "1-based frozen line/item start where supported.",
                default=1,
                minimum=1,
            ),
            "line_count": integer_prop(
                "Maximum frozen lines/items where supported.",
                default=80,
                minimum=1,
                maximum=400,
            ),
        },
        ["selector"],
    )

    progress_required_checks_business = {
        "type": "array",
        "items": progress_required_check,
        "maxItems": 100,
    }
    progress_user_ids = progress_string_array()
    progress_policy_business_properties = {
        "verification_profile_id": progress_text(maximum=64),
        "verification_kind": {
            "type": "string",
            "enum": ["automated_test", "manual_test", "integration_test", "acceptance"],
        },
        "required_checks": progress_required_checks_business,
        "verification_owner_user_ids": progress_user_ids,
        "verification_role": {
            "type": "string",
            "enum": ["", "tester", "acceptance_owner"],
        },
        "allowed_delivery_subject_kinds": progress_string_array(
            enum=sorted(DELIVERY_SUBJECT_KINDS)
        ),
        "require_subject_digest": {"type": "boolean"},
    }
    progress_workstream_create = schema(
        {
            "client_ref": progress_safe_id,
            "title": progress_text(nonempty=True),
            "goal_and_boundary": progress_text(nonempty=True),
            "milestone_id": progress_safe_id_or_empty,
            "planned_start": progress_text(maximum=128),
            "planned_end": progress_text(maximum=128),
            "business_lifecycle": {
                "type": "string",
                "enum": sorted(CATALOG_BUSINESS_LIFECYCLES),
            },
        },
        ["client_ref", "title", "goal_and_boundary"],
    )
    progress_workstream_update = schema(
        {
            "workstream_id": progress_safe_id,
            "title": progress_text(nonempty=True),
            "goal_and_boundary": progress_text(),
            "milestone_id": progress_safe_id_or_empty,
            "planned_start": progress_text(maximum=128),
            "planned_end": progress_text(maximum=128),
            "business_lifecycle": {
                "type": "string",
                "enum": sorted(CATALOG_BUSINESS_LIFECYCLES),
            },
        },
        ["workstream_id"],
    )
    progress_feature_business_properties = {
        "title": progress_text(nonempty=True),
        "goal_and_boundary": progress_text(nonempty=True),
        "primary_owner_user_id": progress_safe_id_or_empty,
        "participant_user_ids": progress_user_ids,
        "coordinator_user_ids": progress_user_ids,
        "dependency_feature_refs": progress_string_array(),
        "business_lifecycle": {
            "type": "string",
            "enum": sorted(CATALOG_BUSINESS_LIFECYCLES),
        },
        "current_stage_id": progress_safe_id_or_empty,
        "milestone_id": progress_safe_id_or_empty,
        "module_id": progress_safe_id_or_empty,
        "area": progress_text(),
        "release": progress_text(),
        "planned_start": progress_text(maximum=128),
        "planned_end": progress_text(maximum=128),
        **progress_policy_business_properties,
    }
    progress_feature_create = schema(
        {
            "client_ref": progress_safe_id,
            "workstream_ref": progress_safe_id_or_empty,
            **progress_feature_business_properties,
        },
        ["client_ref", "title", "goal_and_boundary"],
    )
    progress_feature_update = schema(
        {
            "submission_target_selector": progress_feature_target_selector,
            **progress_feature_business_properties,
        },
        ["submission_target_selector"],
    )
    progress_work_package_business_properties = {
        "title": progress_text(nonempty=True),
        "goal_and_boundary": progress_text(nonempty=True),
        "primary_owner_user_id": progress_safe_id_or_empty,
        "contributor_user_ids": progress_user_ids,
        "reviewer_user_ids": progress_user_ids,
        "tester_user_ids": progress_user_ids,
        "acceptance_owner_user_ids": progress_user_ids,
        "dependency_work_package_refs": progress_string_array(),
        "required": {"type": "boolean"},
        "business_lifecycle": {
            "type": "string",
            "enum": sorted(CATALOG_BUSINESS_LIFECYCLES),
        },
        "current_stage_id": progress_safe_id_or_empty,
        "stage_profile_id": {
            "type": "string",
            "enum": ["standard_delivery", "custom"],
        },
        "stages": {
            "type": "array",
            "items": progress_stage,
            "maxItems": 100,
        },
        "planned_start": progress_text(maximum=128),
        "planned_end": progress_text(maximum=128),
        "bound_development_document_refs": {
            "type": "array",
            "items": progress_bound_document_ref,
            "maxItems": 100,
        },
        **progress_policy_business_properties,
    }
    progress_work_package_create = schema(
        {
            "client_ref": progress_safe_id,
            "parent_feature_ref": progress_safe_id,
            **progress_work_package_business_properties,
        },
        [
            "client_ref",
            "parent_feature_ref",
            "title",
            "goal_and_boundary",
            "primary_owner_user_id",
        ],
    )
    progress_work_package_update = schema(
        {
            "submission_target_selector": progress_work_package_target_selector,
            **progress_work_package_business_properties,
        },
        ["submission_target_selector"],
    )
    progress_proposal_rejection = schema(
        {
            "proposal_id": progress_safe_id,
            "reason": progress_text(maximum=2_000),
        },
        ["proposal_id", "reason"],
    )

    def progress_business_array(
        item_schema: dict[str, Any], description: str
    ) -> dict[str, Any]:
        return {
            "type": "array",
            "items": item_schema,
            "maxItems": 100,
            "default": [],
            "description": description,
        }

    progress_catalog_tool_schema = schema(
        {
            "workspace_path": workspace_path,
            "expected_catalog_revision": integer_prop(
                "Exact Catalog revision returned by the latest context query.",
                minimum=0,
            ),
            "confirmed_by_user": boolean_prop(
                "True only when the user already confirmed this whole business structure in chat.",
                default=False,
            ),
            "dry_run": boolean_prop(
                "Validate and preview normalized IDs without business writes.",
                default=False,
            ),
            "workstream_creates": progress_business_array(progress_workstream_create, "New optional Catalog grouping entries; client_ref is local to this atomic command."),
            "workstream_updates": progress_business_array(progress_workstream_update, "Business-field updates for existing Workstreams."),
            "feature_creates": progress_business_array(progress_feature_create, "New deliverable Features with ownership, dependencies, lifecycle, stage, and verification profile."),
            "feature_updates": progress_business_array(progress_feature_update, "Updates to exact existing Features using the latest submission target selector."),
            "work_package_creates": progress_business_array(
                progress_work_package_create,
                "New member responsibility packages; parent/dependency refs may use client_ref values from this command.",
            ),
            "work_package_updates": progress_business_array(
                progress_work_package_update,
                "Updates to exact existing Work Packages using the latest submission target selector.",
            ),
            "proposal_acceptances": {
                **progress_string_array(),
                "description": "Exact pending proposal IDs to accept unchanged.",
                "default": [],
            },
            "proposal_rejections": progress_business_array(
                progress_proposal_rejection,
                "Exact pending proposals to reject atomically with an optional user-facing reason.",
            ),
        },
        ["expected_catalog_revision", "confirmed_by_user"],
    )
    progress_contribution_tool_schema = schema(
        {
            "workspace_path": workspace_path,
            "submission_target_selector": {**progress_work_package_target_selector, "description": "Copy the exact Work Package submission target selector from the latest context query."},
            "observed_stage": {**progress_text(), "description": "Current stable stage stated by the user, or empty when unchanged."},
            "understanding_delta": {**progress_text(), "description": "New or corrected task understanding only."},
            "approach_delta": {**progress_text(), "description": "New or corrected implementation approach only."},
            "execution_plan_delta": {**progress_text(), "description": "New or corrected execution-plan detail only."},
            "progress_delta": {**progress_text(), "description": "Concrete progress made since the prior contribution."},
            "blockers": {**progress_string_array(), "description": "Current blockers explicitly stated by the user."},
            "next_actions": {**progress_string_array(), "description": "Concrete next actions explicitly stated by the user."},
            "completion_claim": {"type": "boolean", "default": False, "description": "User's delivery-complete claim; this never bypasses Verification Policy."},
            "verification_claims": {**progress_string_array(), "description": "Ordinary review/test claims; these are not formal Attestations."},
            "opaque_evidence_refs": {**progress_string_array(), "description": "Safe opaque evidence references only; never local absolute paths or raw logs."},
        },
        ["submission_target_selector"],
    )
    progress_delivery_subject_business = schema(
        {
            "subject_kind": {
                "type": "string",
                "enum": sorted(DELIVERY_SUBJECT_KINDS),
            },
            "subject_id": progress_text(maximum=512),
            "subject_revision": progress_text(maximum=512),
            "subject_digest": progress_digest_or_empty,
            "source_system": progress_text(maximum=128),
        }
    )
    progress_check_result_business = schema(
        {
            "check_id": progress_safe_id,
            "result": {"type": "string", "enum": ["passed", "failed"]},
            "summary": progress_text(),
            "opaque_evidence_refs": progress_string_array(),
        },
        ["check_id", "result", "summary"],
    )
    progress_verification_tool_schema = schema(
        {
            "workspace_path": workspace_path,
            "action": {"type": "string", "enum": ["attest", "withdraw"], "description": "Create a formal Attestation or withdraw one exact prior Attestation."},
            "submission_target_selector": {
                **schema(
                    {
                        **progress_target_selector_common,
                        "work_package_id": progress_safe_id_or_empty,
                    },
                    [*progress_target_selector_common, "work_package_id"],
                ),
                "description": "Copy the exact Feature or Work Package submission target selector from the latest context query.",
            },
            "expected_verification_revision": integer_prop(
                "Exact current Verification revision.", minimum=0
            ),
            "attestation_selector": {**progress_safe_id_or_empty, "description": "Exact prior attestation id for withdraw; leave empty for attest."},
            "delivery_subject_selector": {**progress_delivery_subject_business, "description": "Independent immutable delivery subject for attest; leave its fields absent/empty for withdraw."},
            "check_results": {
                "type": "array",
                "items": progress_check_result_business,
                "maxItems": 100,
                "default": [],
                "description": "Results for the exact required checks in the current Verification Policy.",
            },
            "opaque_evidence_refs": {**progress_string_array(), "description": "Safe opaque evidence references applied to each supplied check result."},
        },
        [
            "action",
            "submission_target_selector",
            "expected_verification_revision",
        ],
    )
    progress_participation_tool_schema = schema(
        {
            "workspace_path": workspace_path,
            "target_mode": {
                "type": "string",
                "enum": sorted(PARTICIPATION_MODES),
                "description": "Target self-owned project Participation mode.",
            },
            "allowed_attention_modes": {**progress_string_array(enum=sorted(ATTENTION_MODES)), "description": "Allowed background attention modes; required non-empty only for background_contribution."},
            "dry_run": {"type": "boolean", "default": True, "description": "True returns the exact privacy/permission preview and makes no change."},
            "confirmed_by_user": {"type": "boolean", "default": False, "description": "True only after the user explicitly confirms the exact preview."},
            "participation_preview_selector": {
                **progress_text(maximum=256),
                "description": "Copy unchanged from the immediately preceding dry-run preview when committing.",
            },
        },
        ["target_mode"],
    )

    def assist_strings(
        description: str,
        *,
        maximum_items: int,
        maximum_length: int,
        minimum_items: int = 0,
    ) -> dict[str, Any]:
        return {
            "type": "array",
            "description": description,
            "items": {
                "type": "string",
                "minLength": 1,
                "maxLength": maximum_length,
            },
            "minItems": minimum_items,
            "maxItems": maximum_items,
            "uniqueItems": True,
        }

    assist_workspace_ref = schema(
        {
            "workspace_id": {
                "type": "string",
                "maxLength": 256,
                "description": "Stable workspace identity when known. For an explicit first plan it may be empty: Sidecar derives the canonical id only from the enabled WorkspaceRecord matching workspace_path. For an existing Assist Ticket it may be empty because the bound Aggregate is authoritative.",
            },
            "project_id": {
                "type": "string",
                "maxLength": 256,
                "description": "Exact Project id when already known; otherwise empty. For an explicit first plan Sidecar derives the binding from the current authorized workspace Project scope and rejects a conflicting caller value.",
            },
            "workspace_path": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "description": "Absolute path of the current Agent workspace; it remains local.",
            },
        },
        ["workspace_id", "project_id", "workspace_path"],
    )
    assist_task_understanding = schema(
        {
            "goal": {"type": "string", "minLength": 1, "maxLength": 4000},
            "task_phase": {
                "type": "string",
                "enum": sorted(TASK_PHASES),
            },
            "files": assist_strings(
                "Only files directly involved in this task; never scan the workspace for this field.",
                maximum_items=128,
                maximum_length=1024,
            ),
            "modules": assist_strings(
                "Modules directly involved in the task.",
                maximum_items=128,
                maximum_length=256,
            ),
            "features": assist_strings(
                "Product or code features directly involved in the task.",
                maximum_items=128,
                maximum_length=512,
            ),
            "users": assist_strings(
                "Explicitly involved shared-context user ids only.",
                maximum_items=32,
                maximum_length=128,
            ),
        },
        ["goal", "task_phase", "files", "modules", "features", "users"],
    )
    assist_known_evidence = schema(
        {
            "kind": {"type": "string", "minLength": 1, "maxLength": 96},
            "ref": {"type": "string", "minLength": 1, "maxLength": 2048},
            "exact_selector": {
                "type": "object",
                "description": "Complete selector already held by the Agent, or an empty object for local window evidence.",
            },
            "content_digest": {"type": "string", "maxLength": 128},
            "origin_window_ref": {"type": "string", "maxLength": 256},
        },
        [
            "kind",
            "ref",
            "exact_selector",
            "content_digest",
            "origin_window_ref",
        ],
    )
    assist_reported_current_fact = schema(
        {
            "source_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2048,
                "description": "Bounded file/line or other current-window evidence reference; never raw code.",
            },
            "claim": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2000,
                "description": "Bounded observable implementation fact, not hidden reasoning.",
            },
            "content_digest": {
                "type": "string",
                "pattern": "^sha256:[0-9a-f]{64}$",
                "description": "Digest of the exact current evidence observed by the Agent.",
            },
        },
        ["source_ref", "claim", "content_digest"],
    )
    assist_reported_conflict = schema(
        {
            "conflict_type": {"const": "code_vs_official_design"},
            "conflict_key": {
                "type": "string",
                "minLength": 1,
                "maxLength": 512,
            },
            "current_fact": assist_reported_current_fact,
            "authoritative_binding_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 256,
                "description": "Exact Design Evidence Binding previously returned by Assist.",
            },
            "authoritative_evidence_claim_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": 256,
                "description": "Exact authoritative claim ref previously returned with that Binding.",
            },
            "authoritative_claim": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2000,
                "description": "Exact bounded authoritative claim text copied from the referenced Assist envelope.",
            },
            "impact": {"type": "string", "minLength": 1, "maxLength": 2000},
            "options": assist_strings(
                "Concrete user-selectable ways to resolve the conflict.",
                maximum_items=8,
                maximum_length=1000,
            ),
        },
        [
            "conflict_type",
            "conflict_key",
            "current_fact",
            "authoritative_binding_id",
            "authoritative_evidence_claim_ref",
            "authoritative_claim",
            "impact",
            "options",
        ],
    )
    assist_mode_command = schema(
        {
            "operation": {
                "type": "string",
                "enum": ["activate", "pause", "close"],
            },
            "mode_kind": {
                "type": "string",
                "enum": ["professional_lens", "project_context_guard"],
            },
            "subject_user_id": {"type": "string", "maxLength": 128},
            "allowed_uses": assist_strings(
                "Explicitly allowed outputs for this mode.",
                maximum_items=16,
                maximum_length=64,
            ),
            "activation_source": {"type": "string", "maxLength": 64},
            "activation_evidence_ref": {
                "type": "string",
                "maxLength": 256,
            },
        },
        [
            "operation",
            "mode_kind",
            "subject_user_id",
            "allowed_uses",
            "activation_source",
            "activation_evidence_ref",
        ],
    )
    assist_work_focus = schema(
        {
            "object_kind": {
                "type": "string",
                "enum": ["workstream", "feature", "work_package"],
            },
            "object_id": {"type": "string", "minLength": 1, "maxLength": 256},
        },
        ["object_kind", "object_id"],
    )
    assist_consumption_request = schema(
        {
            "capabilities": assist_strings(
                "How authorized context may help the current output, such as apply, review_against, explain, or verify_against.",
                maximum_items=16,
                maximum_length=64,
            ),
            "output_target": {
                "type": "string",
                "minLength": 1,
                "maxLength": 128,
            },
            "mode_commands": {
                "type": "array",
                "items": assist_mode_command,
                "maxItems": 16,
            },
            "work_focus_selectors": {
                "type": "array",
                "items": assist_work_focus,
                "maxItems": 64,
            },
        },
        [
            "capabilities",
            "output_target",
            "mode_commands",
            "work_focus_selectors",
        ],
    )
    assist_checkpoint_tool_schema = schema(
        {
            "schema": {
                "const": "assist_checkpoint.v2",
                "description": "Closed Assist checkpoint request schema.",
            },
            "request_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 192,
                "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,191}$",
                "description": "Immutable idempotency key for this exact checkpoint payload.",
            },
            "checkpoint_type": {
                "type": "string",
                "enum": ["plan", "replan", "verify"],
                "description": "Plan once, replan only on a returned recheck condition, and verify before completion.",
            },
            "task_id": {
                "type": "string",
                "maxLength": 192,
                "pattern": r"^(?:|[A-Za-z0-9][A-Za-z0-9._:-]{0,191})$",
                "description": "Exact task id from the Assist Ticket; empty only for an explicit first plan without Hook support.",
            },
            "task_generation": {
                "type": "integer",
                "minimum": 0,
                "description": "Exact task generation from the Assist Ticket; zero only with an empty task_id first plan.",
            },
            "expected_task_revision": {
                "type": "integer",
                "minimum": 0,
                "description": "Exact aggregate revision observed by the Agent.",
            },
            "directive_nonce": {
                "type": "string",
                "maxLength": 192,
                "pattern": r"^(?:|[A-Za-z0-9][A-Za-z0-9._:-]{0,191})$",
                "description": "Exact nonce from the injected directive; empty only for explicit no-Hook task establishment.",
            },
            "workspace_ref": {
                **assist_workspace_ref,
                "description": "Current local workspace and optional public-project binding.",
            },
            "task_understanding": {
                **assist_task_understanding,
                "description": "Bounded task semantics derived from the complete current window.",
            },
            "planned_actions": assist_strings(
                "Bounded action summaries, never hidden reasoning.",
                maximum_items=64,
                maximum_length=1000,
            ),
            "uncertainties": assist_strings(
                "Current uncertainties the context system may help resolve.",
                maximum_items=64,
                maximum_length=1000,
            ),
            "known_evidence": {
                "type": "array",
                "items": assist_known_evidence,
                "maxItems": 128,
                "description": "Evidence the current Agent already holds, used to suppress duplicate or same-window reads.",
            },
            "reported_conflicts": {
                "type": "array",
                "items": assist_reported_conflict,
                "maxItems": 16,
                "description": REPORTED_CONFLICTS_AGENT_GUIDANCE
                + " Sidecar accepts a report only after re-reading the exact authoritative Design Binding and reproducing its claim ref.",
            },
            "context_needs": assist_strings(
                "Semantic context gaps, not Route names.",
                maximum_items=64,
                maximum_length=192,
            ),
            "consumption_request": {
                **assist_consumption_request,
                "description": "Requested usage capabilities, output target, explicit modes, and Progress focus.",
            },
            "conversation_coverage": {
                **schema(
                    {
                        "window_ref": {"type": "string", "maxLength": 256},
                        "compaction_generation": {"type": "integer", "minimum": 0},
                        "memory_status": {
                            "type": "string",
                            "enum": ["active", "compacted", "unknown"],
                        },
                    },
                    ["window_ref", "compaction_generation", "memory_status"],
                ),
                "description": "Opaque window coverage state; never full conversation text.",
            },
            "limits": {
                **schema(
                    {
                        "max_candidates": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 16,
                        },
                        "max_context_tokens": {
                            "type": "integer",
                            "minimum": 256,
                            "maximum": 8000,
                        },
                    },
                    ["max_candidates", "max_context_tokens"],
                ),
                "description": "Per-checkpoint candidate and context budgets.",
            },
            "completion_claims": assist_strings(
                "Claims to verify before completion; verify requires at least one.",
                maximum_items=64,
                maximum_length=2000,
            ),
        },
        [
            "schema",
            "request_id",
            "checkpoint_type",
            "task_id",
            "task_generation",
            "expected_task_revision",
            "directive_nonce",
            "workspace_ref",
            "task_understanding",
            "planned_actions",
            "uncertainties",
            "known_evidence",
            "reported_conflicts",
            "context_needs",
            "consumption_request",
            "conversation_coverage",
            "limits",
            "completion_claims",
        ],
    )

    assist_control_task_attention_tool_schema = schema(
        {
            "schema": {
                "type": "string",
                "const": ATTENTION_COMMAND_SCHEMA,
                "description": "Closed task-attention command schema.",
            },
            "request_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 192,
                "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,191}$",
                "description": "Immutable idempotency key for this exact control command; use a new id for a different command.",
            },
            "task_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 192,
                "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,191}$",
                "description": "Exact task id copied from the latest Assist Ticket.",
            },
            "task_generation": {
                "type": "integer",
                "minimum": 1,
                "description": "Exact positive task generation copied from the latest Assist Ticket.",
            },
            "expected_task_revision": {
                "type": "integer",
                "minimum": 1,
                "description": "Exact positive aggregate revision copied from the latest Assist Ticket for CAS.",
            },
            "directive_nonce": {
                "type": "string",
                "minLength": 1,
                "maxLength": 192,
                "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,191}$",
                "description": "Exact directive nonce copied from the latest Assist Ticket.",
            },
            "operation": {
                "type": "string",
                "enum": sorted(ATTENTION_COMMAND_OPERATIONS),
                "description": "Explicit user-requested control operation: replace policy, dismiss or restore one exact notice, or reset task-local attention state.",
            },
            "delivery_mode": {
                "type": "string",
                "enum": ["", *sorted(DELIVERY_MODES)],
                "description": "For set_policy use standard, critical_only, or allowlist; submit an empty string for every other operation.",
            },
            "allowed_notice_kinds": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": sorted(SUPPRESSIBLE_NOTICE_KINDS),
                },
                "maxItems": len(SUPPRESSIBLE_NOTICE_KINDS),
                "uniqueItems": True,
                "description": "For allowlist, the suppressible notice kinds the user explicitly permits; otherwise submit an empty array.",
            },
            "notice_key": {
                "type": "string",
                "pattern": r"^(?:|sha256:[0-9a-f]{64})$",
                "description": "For dismiss_notice or restore_notice, copy the exact sha256 notice_key from the Assist result; otherwise submit an empty string.",
            },
            "control_source": {
                "type": "string",
                "enum": sorted(ATTENTION_CONTROL_SOURCES),
                "description": "Authority boundary proving this control came from an explicit user request; Agent inference is forbidden.",
            },
            "control_evidence_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": 192,
                "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,191}$",
                "description": "Opaque reference to the explicit user request; never include prompt text or hidden reasoning.",
            },
        },
        [
            "schema",
            "request_id",
            "task_id",
            "task_generation",
            "expected_task_revision",
            "directive_nonce",
            "operation",
            "delivery_mode",
            "allowed_notice_kinds",
            "notice_key",
            "control_source",
            "control_evidence_ref",
        ],
    )

    assist_sha256 = {"type": "string", "pattern": r"^sha256:[0-9a-f]{64}$"}
    assist_safe_id = {
        "type": "string",
        "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,191}$",
    }
    assist_allowed_range = schema(
        {
            "range_kind": {
                "type": "string",
                "enum": ["full", "anchor", "cursor", "section", "line_range"],
            },
            "range_ref": {"type": "string", "maxLength": 512},
            "start": {"type": "integer", "minimum": 0},
            "end": {"type": "integer", "minimum": 0},
        },
        ["range_kind", "range_ref", "start", "end"],
    )
    def assist_source_collection_texts(description: str) -> dict[str, Any]:
        return assist_strings(
            description,
            maximum_items=32,
            maximum_length=2000,
        )
    assist_source_collection_declaration = schema(
        {
            "declaration_schema": {
                "const": "assist_agent_current_turn_declaration.v1",
                "description": "Closed Agent declaration schema; this is always treated as agent_report, never as an authenticated user quote.",
            },
            "task_goal": {
                "type": "string",
                "maxLength": 4000,
                "description": "Bounded current task goal reported by the Agent; use an empty string when no current-turn source should be issued.",
            },
            "reported_requirements": assist_source_collection_texts(
                "Bounded requirements the Agent reports from the current turn."
            ),
            "reported_constraints": assist_source_collection_texts(
                "Bounded constraints the Agent reports from the current turn."
            ),
            "reported_deliverables": assist_source_collection_texts(
                "Bounded requested deliverables reported by the Agent."
            ),
            "reported_assignments": assist_source_collection_texts(
                "Possible assignment statements reported by the Agent; they remain non-authoritative until the whole Catalog proposal is confirmed."
            ),
            "reported_acceptance_conditions": assist_source_collection_texts(
                "Bounded acceptance conditions reported by the Agent."
            ),
            "uncertainties": assist_source_collection_texts(
                "Uncertainties that must remain explicit during composition."
            ),
        },
        [
            "declaration_schema",
            "task_goal",
            "reported_requirements",
            "reported_constraints",
            "reported_deliverables",
            "reported_assignments",
            "reported_acceptance_conditions",
            "uncertainties",
        ],
    )
    assist_source_collection_artifact_range = schema(
        {
            "range_kind": {
                "type": "string",
                "enum": ["full", "line_range"],
            },
            "range_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": 512,
            },
            "start": {"type": "integer", "minimum": 0},
            "end": {"type": "integer", "minimum": 0},
        },
        ["range_kind", "range_ref", "start", "end"],
    )
    assist_source_collection_artifact = schema(
        {
            "local_artifact_view_id": assist_safe_id,
            "allowed_ranges": {
                "type": "array",
                "items": assist_source_collection_artifact_range,
                "minItems": 1,
                "maxItems": 64,
                "uniqueItems": True,
            },
        },
        ["local_artifact_view_id", "allowed_ranges"],
    )
    assist_source_collection_binding = {
        "type": "string",
        "minLength": 1,
        "maxLength": 192,
        "pattern": r"^(?![A-Za-z]:)(?![Ff][Ii][Ll][Ee]:)[^/\\]+$",
    }
    assist_collect_sources_tool_schema = schema(
        {
            "schema": {
                "const": "assist_work_catalog_source_collection.v1",
                "description": "Closed Authorized Source Collector request schema.",
            },
            "request_id": {
                **assist_safe_id,
                "description": "Immutable idempotency key for this exact collection request; use a new id after a stale handle expires.",
            },
            "workspace_ref": {
                **schema(
                    {
                        "workspace_id": assist_source_collection_binding,
                        "project_id": assist_source_collection_binding,
                    },
                    ["workspace_id", "project_id"],
                ),
                "description": "Exact enabled local workspace id and its current public Project binding; no path is accepted.",
            },
            "current_turn_source": {
                **assist_source_collection_declaration,
                "description": "One bounded closed Agent report for the current turn; leave every semantic field empty to omit this source.",
            },
            "include_conversation_projections": {
                "type": "boolean",
                "description": "When true, collect only current safe projections already materialized by Conversation Runtime.",
            },
            "origin_window_id_hash": {
                "type": "string",
                "pattern": r"^(?:|sha256:[0-9a-f]{64})$",
                "default": "",
                "description": "Optional reliable opaque window hash used only to narrow Conversation Runtime projections.",
            },
            "artifact_views": {
                "type": "array",
                "items": assist_source_collection_artifact,
                "maxItems": 16,
                "uniqueItems": True,
                "description": "Already-disclosed local Artifact view ids and closed ranges; all authority is re-derived from the Registry.",
            },
        },
        [
            "schema",
            "request_id",
            "workspace_ref",
            "current_turn_source",
            "include_conversation_projections",
            "artifact_views",
        ],
    )
    assist_source_common = {
        "handle_schema": {"const": "authorized_source_handle.v1"},
        "handle_id": assist_safe_id,
        "principal_fingerprint": assist_sha256,
        "project_binding": {"type": "string", "minLength": 1, "maxLength": 192},
        "actor_attribution_basis": {
            "type": "string",
            "enum": [
                "authenticated_user_message",
                "authenticated_attachment",
                "maintainer_authored_material",
                "member_self_statement",
                "formal_resource_author",
                "agent_report",
                "unattributed_supporting",
            ],
        },
        "content_digest": assist_sha256,
        "allowed_ranges": {
            "type": "array",
            "items": assist_allowed_range,
            "minItems": 1,
            "maxItems": 64,
            "uniqueItems": True,
        },
        "created_at": {"type": "string", "minLength": 1, "maxLength": 128},
    }

    def assist_source_handle(
        *,
        kind: str,
        authorization_basis: list[str],
        version_fence: dict[str, Any],
    ) -> dict[str, Any]:
        return schema(
            {
                **assist_source_common,
                "handle_kind": {"const": kind},
                "authorization_basis": {
                    "type": "string",
                    "enum": authorization_basis,
                },
                "version_fence": version_fence,
            },
            [
                "handle_schema",
                "handle_kind",
                "handle_id",
                "principal_fingerprint",
                "project_binding",
                "authorization_basis",
                "actor_attribution_basis",
                "version_fence",
                "content_digest",
                "allowed_ranges",
                "created_at",
            ],
        )

    assist_current_turn_handle = assist_source_handle(
        kind="current_turn_anchor",
        authorization_basis=[
            "host_attested_user_input",
            "agent_declared_user_input",
        ],
        version_fence=schema(
            {
                "request_ref": {"type": "string", "minLength": 1, "maxLength": 512},
                "anchor_ref": {"type": "string", "minLength": 1, "maxLength": 512},
                "host_event_nonce": {"type": "string", "minLength": 1, "maxLength": 512},
                "turn_generation": {"type": "integer", "minimum": 1},
            },
            ["request_ref", "anchor_ref", "host_event_nonce", "turn_generation"],
        ),
    )
    assist_conversation_handle = assist_source_handle(
        kind="conversation_slice",
        authorization_basis=["conversation_projection_grant"],
        version_fence=schema(
            {
                "source_ref_id": {"type": "string", "minLength": 1, "maxLength": 512},
                "source_generation": {"type": "integer", "minimum": 1},
                "cursor_from": {"type": "integer", "minimum": 0},
                "cursor_to": {"type": "integer", "minimum": 1},
                "origin_window_id_hash": assist_sha256,
                "projection_digest": assist_sha256,
            },
            [
                "source_ref_id",
                "source_generation",
                "cursor_from",
                "cursor_to",
                "origin_window_id_hash",
                "projection_digest",
            ],
        ),
    )
    assist_artifact_handle = assist_source_handle(
        kind="artifact_view",
        authorization_basis=["artifact_exact_view_grant"],
        version_fence=schema(
            {
                "local_artifact_id": {"type": "string", "minLength": 1, "maxLength": 512},
                "artifact_view_id": {"type": "string", "minLength": 1, "maxLength": 512},
                "artifact_view_revision": {"type": "integer", "minimum": 1},
                "record_revision": {"type": "integer", "minimum": 1},
                "binding_id": {"type": "string", "minLength": 1, "maxLength": 512},
                "grant_id": {"type": "string", "minLength": 1, "maxLength": 512},
                "grant_revision": {"type": "integer", "minimum": 1},
                "scope_ref": {"type": "string", "minLength": 1, "maxLength": 512},
                "acl_version": {"type": "integer", "minimum": 1},
                "lifecycle_epoch": {"type": "integer", "minimum": 1},
                "canonical_resource_id": {"type": "string", "minLength": 1, "maxLength": 512},
                "canonical_view_id": {"type": "string", "minLength": 1, "maxLength": 512},
                "canonical_view_revision": {"type": "integer", "minimum": 1},
                "route_scope": {"type": "string", "minLength": 1, "maxLength": 512},
                "governed_scope_ref": {"type": "string", "minLength": 1, "maxLength": 512},
            },
            [
                "local_artifact_id",
                "artifact_view_id",
                "artifact_view_revision",
                "record_revision",
                "binding_id",
                "grant_id",
                "grant_revision",
                "scope_ref",
                "acl_version",
                "lifecycle_epoch",
                "canonical_resource_id",
                "canonical_view_id",
                "canonical_view_revision",
                "route_scope",
                "governed_scope_ref",
            ],
        ),
    )
    assist_central_handle = assist_source_handle(
        kind="central_exact_resource",
        authorization_basis=["central_exact_read_grant"],
        version_fence=schema(
            {
                "selector_schema": {"type": "string", "minLength": 1, "maxLength": 512},
                "exact_selector": exact_selector,
                "exact_selector_digest": assist_sha256,
                "route_scope": {"type": "string", "minLength": 1, "maxLength": 512},
                "governed_scope_ref": {"type": "string", "minLength": 1, "maxLength": 512},
                "acl_version": {"type": "integer", "minimum": 1},
                "lifecycle_epoch": {"type": "integer", "minimum": 1},
                "grant_id": {"type": "string", "minLength": 1, "maxLength": 512},
                "grant_revision": {"type": "integer", "minimum": 1},
                "resource_id": resource_id,
                "resource_revision": {"type": "integer", "minimum": 1},
            },
            [
                "selector_schema",
                "exact_selector",
                "exact_selector_digest",
                "route_scope",
                "governed_scope_ref",
                "acl_version",
                "lifecycle_epoch",
                "grant_id",
                "grant_revision",
                "resource_id",
                "resource_revision",
            ],
        ),
    )
    assist_progress_handle = assist_source_handle(
        kind="public_work_item",
        authorization_basis=["progress_exact_read_grant"],
        version_fence=schema(
            {"exact_selector": progress_exact_selector},
            ["exact_selector"],
        ),
    )
    assist_decision_answer = schema(
        {
            "decision_id": assist_safe_id,
            "answer_kind": {
                "type": "string",
                "enum": [
                    "accept_default",
                    "select_options",
                    "provide_value",
                    "defer",
                ],
            },
            "selected_option_ids": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 512},
                "maxItems": 32,
                "uniqueItems": True,
            },
            "value": {"type": "string", "maxLength": 4000},
        },
        ["decision_id", "answer_kind", "selected_option_ids", "value"],
    )
    assist_compose_tool_schema = schema(
        {
            "schema": {
                "const": "assist_work_catalog_composition.v1",
                "description": "Closed Work Catalog Composition request schema.",
            },
            "request_id": {
                **assist_safe_id,
                "description": "Immutable idempotency key for this exact composition operation.",
            },
            "operation": {
                "type": "string",
                "enum": ["compose", "refine", "discard"],
                "description": "Create, CAS-refine, or atomically discard one local non-authoritative composition session.",
            },
            "workspace_ref": {
                **schema(
                    {
                        "workspace_id": {"type": "string", "minLength": 1, "maxLength": 192},
                        "project_id": {"type": "string", "minLength": 1, "maxLength": 192},
                    },
                    ["workspace_id", "project_id"],
                ),
                "description": "Exact local workspace and public Project binding for all sources.",
            },
            "composition_session_id": {
                "type": "string",
                "maxLength": 192,
                "description": "Empty for compose; exact existing session id for refine or discard.",
            },
            "expected_composition_revision": {
                "type": "integer",
                "minimum": 0,
                "description": "Zero for compose; exact session CAS revision for refine or discard.",
            },
            "current_turn_anchors": {
                "type": "array",
                "items": assist_current_turn_handle,
                "maxItems": 32,
                "description": "Host-attested or Agent-declared current-user anchors issued by the local source authority.",
            },
            "conversation_slice_handles": {
                "type": "array",
                "items": assist_conversation_handle,
                "maxItems": 32,
                "description": "Authorized bounded Conversation Runtime projection handles.",
            },
            "artifact_view_handles": {
                "type": "array",
                "items": assist_artifact_handle,
                "maxItems": 32,
                "description": "Authorized exact Artifact Registry view handles.",
            },
            "central_resource_handles": {
                "type": "array",
                "items": assist_central_handle,
                "maxItems": 32,
                "description": "Authorized central Exact Selector handles with scope and lifecycle fences.",
            },
            "progress_item_handles": {
                "type": "array",
                "items": assist_progress_handle,
                "maxItems": 32,
                "description": "Authorized exact public-project work item handles.",
            },
            "decision_answers": {
                "type": "array",
                "items": assist_decision_answer,
                "maxItems": 64,
                "description": "Answers to stable decision ids returned by the preceding session revision.",
            },
            "limits": {
                **schema(
                    {
                        "max_sources": {"type": "integer", "minimum": 1, "maximum": 32},
                        "max_evidence_chars": {
                            "type": "integer",
                            "minimum": 1000,
                            "maximum": 64000,
                        },
                    },
                    ["max_sources", "max_evidence_chars"],
                ),
                "description": "Local source count and bounded extraction budget.",
            },
        },
        [
            "schema",
            "request_id",
            "operation",
            "workspace_ref",
            "composition_session_id",
            "expected_composition_revision",
            "current_turn_anchors",
            "conversation_slice_handles",
            "artifact_view_handles",
            "central_resource_handles",
            "progress_item_handles",
            "decision_answers",
            "limits",
        ],
    )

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
                "team_id": identity_team_id,
            },
            ["user_id"],
        ),
        "setup_workspace_tool": schema(
            {
                "workspace_path": workspace_path,
                "user_id": user_id,
                "display_name": display_name,
                "team_id": workspace_team_id,
                "workspace_id": workspace_id,
                "opened_by_agent": opened_by_agent,
                "confirmed_by_user": confirmed_by_user,
                "force": boolean_prop("Create a new workspace enable generation and publish a new workspace_enabled fact even when already enabled. For an ordinary context refresh, use run_context_trigger_tool instead.", default=False),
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
                "artifact_index_enabled": boolean_prop("Local switch for dedicated Artifact Registry discovery, registration, and exact-view reads. Omit to leave unchanged."),
                "owner_read_through_enabled": boolean_prop("Local personal switch: allow other authorized users to read owner-side resources through this machine by resource_id. Omit to leave unchanged."),
                "team_broker_enabled": boolean_prop("Local personal switch: allow Team Broker connectivity for team catalog, publish, read-through, and access requests. Omit to leave unchanged."),
                "snapshot_fallback_enabled": boolean_prop("Local personal switch: allow authorized summary snapshot fallback when an owner is offline. Omit to leave unchanged."),
                "distill_enabled": boolean_prop("Local privacy switch for the User Distillation route. When true, authorized work conversations may be distilled into owner-specific work-knowledge cards; raw chats remain local. Omit to leave unchanged."),
                "allowed_personal_asset_roots": string_array("Replace the complete list of local directories that Artifact Registry resolvers may access when an authorized Route or owner action references an external file. This does not start a directory scan. Use absolute paths; empty list clears the authorization. Omit to leave unchanged."),
                "append_personal_asset_roots": string_array("Append local directories to allowed_personal_asset_roots without replacing the existing list. Omit to leave unchanged."),
                "remove_personal_asset_roots": string_array("Remove local directories from allowed_personal_asset_roots. Omit to leave unchanged."),
                "blocked_patterns": string_array("Advanced: replace local blocked path patterns. Required safety patterns such as .env, .git/**, and .shared-context/** are always kept."),
                "allowed_text_extensions": string_array("Advanced: replace allowed text extensions for local source reads, such as .md or .json. Omit to leave unchanged."),
                "max_read_bytes": integer_prop("Advanced: maximum bytes in one source-read response page; the authorized file remains progressively addressable. Omit to leave unchanged.", minimum=1024, maximum=1048576),
                "dry_run": boolean_prop("When true, preview changed_fields and policy_logic without writing local state.", default=False),
                "confirmed_by_user": boolean_prop("Required true for any mutation after the Agent has explained changed_fields to the user. Not needed for read-only/no-change or dry_run preview.", default=False),
            }
        ),
        "get_public_project_work_context_tool": progress_context_tool_schema,
        "read_public_project_work_item_tool": progress_read_tool_schema,
        "apply_public_project_work_catalog_tool": progress_catalog_tool_schema,
        "submit_public_project_work_contribution_tool": progress_contribution_tool_schema,
        "submit_public_project_work_verification_tool": progress_verification_tool_schema,
        "set_public_project_work_participation_tool": progress_participation_tool_schema,
        "assist_checkpoint_tool": assist_checkpoint_tool_schema,
        "assist_control_task_attention_tool": assist_control_task_attention_tool_schema,
        "assist_collect_work_catalog_sources_tool": assist_collect_sources_tool_schema,
        "assist_compose_work_catalog_tool": assist_compose_tool_schema,
        "run_context_trigger_tool": schema(
            {
                "event": context_trigger_event,
                "workspace_path": workspace_path,
                "all_workspaces": boolean_prop("When true, run the trigger against every enabled local workspace. Usually only service_reconcile should use this.", default=False),
                "min_interval_seconds": integer_prop("Optional throttle override in seconds. Omit to use the trigger default; 0 disables throttling for this call.", minimum=0),
                "force": boolean_prop("Bypass trigger throttling. Use for explicit user refreshes or diagnostics, not for normal service reconciliation.", default=False),
            }
        ),
        "inspect_background_recovery_tool": schema(
            {"workspace_path": workspace_path}
        ),
        "confirm_background_recovery_tool": schema(
            {
                "workspace_path": workspace_path,
                "reason": text("Why the user knows this exact stale operation has ended."),
                "window_id_hash": text("Exact opaque reliable unknown window id returned by inspect; leave empty when resolving an anonymous guard.", default=""),
                "agent_name": text("Exact agent name returned for an anonymous permanent guard; leave empty when resolving a reliable window.", default=""),
                "guard_kind": text("Exact anonymous guard kind. Only operation_liveness_unknown is recoverable.", default="", enum=["", "operation_liveness_unknown"]),
                "expected_generation": integer_prop("Exact generation returned by inspect for this target. A stale generation is rejected.", minimum=1),
                "confirmed_by_user": boolean_prop("Must be true only after the user explicitly confirms this exact old operation ended.", default=False),
            },
            ["workspace_path", "reason", "expected_generation"],
        ),
        "get_background_recovery_status_tool": schema(
            {
                "recovery_id": text("Exact recovery_id returned by a completed confirmation."),
            },
            ["recovery_id"],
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
        "search_user_handbook_tool": schema(
            {
                "owner_user_id": handbook_owner_user_id,
                "question_type": text(
                    "The user's question intent; leave empty when the structured filters already express it.",
                    default="",
                    enum=["", "interpret_expression", "compare_term_senses", "understand_judgment", "apply_method", "collaborate_with", "compare_methods"],
                ),
                "text": {
                    **text("Natural-language question about this member's work terminology, judgment, method, or collaboration protocol.", default=""),
                    "maxLength": SEARCH_QUERY_MAX_CHARS,
                },
                "resource_types": string_array(
                    "Optional card type filter.",
                    default=[],
                    enum=["user_lexicon_entry", "user_judgment_lens", "user_method_playbook", "user_collaboration_protocol"],
                ),
                "work_domains": string_array(
                    "Optional professional work-domain filter.",
                    default=[],
                    enum=["product", "technology", "art", "production_collaboration"],
                ),
                "terms": {
                    **string_array("Owner-specific terms or lexical anchors to match, such as 心流 or 舒适的美术调性.", default=[]),
                    "maxItems": SEARCH_QUERY_MAX_TERMS,
                },
                "problem_types": string_array("Reusable work problem types to match, such as learn_new_framework.", default=[]),
                "question_types": string_array("Question-type tags stored on the card, such as apply_method.", default=[]),
                "component_roles": string_array("Method component roles required by the current task, such as learning_plan_template.", default=[]),
                "governed_scope_ref": governed_scope_ref,
                "include_inferred": boolean_prop("Include system-inferred cards. Shared inferred cards remain subject to the same exact active scope grant and maintenance checks.", default=True),
                "maintenance_states": string_array(
                    "Maintenance states to include. Normal discovery should keep only clean; owner diagnostics may explicitly request needs_refresh or conflict.",
                    default=["clean"],
                    enum=["clean", "needs_refresh", "conflict"],
                ),
                "limit": integer_prop("Maximum ACL-filtered exact card revisions to return.", default=8, minimum=1, maximum=20),
            },
            [],
        ),
        "consume_user_handbook_tool": schema(
            {
                "owner_user_id": text(
                    "Required gz#### member whose Handbook should answer this question.",
                    pattern=r"^gz\d{4}$",
                ),
                "question_type": text(
                    "Required intent for the concrete owner-specific question.",
                    enum=[
                        "interpret_expression",
                        "understand_judgment",
                        "apply_method",
                        "collaborate_with",
                    ],
                ),
                "text": {
                    **text(
                        "The user's complete current question, including the expression, behavior, or work situation."
                    ),
                    "minLength": 1,
                    "maxLength": SEARCH_QUERY_MAX_CHARS,
                },
                "work_domains": string_array(
                    "Optional professional work-domain filter.",
                    default=[],
                    enum=[
                        "product",
                        "technology",
                        "art",
                        "production_collaboration",
                    ],
                ),
                "terms": {
                    **string_array(
                        "Optional owner-specific terms or lexical anchors.",
                        default=[],
                    ),
                    "maxItems": SEARCH_QUERY_MAX_TERMS,
                },
                "problem_types": string_array(
                    "Optional reusable work-problem filters.",
                    default=[],
                ),
                "governed_scope_ref": governed_scope_ref,
                "include_inferred": boolean_prop(
                    "Include system-inferred formal cards.",
                    default=True,
                ),
            },
            ["owner_user_id", "question_type", "text"],
        ),
        "read_user_handbook_card_tool": schema(
            {
                "handbook_read_selector": handbook_read_selector,
                "operation": text("Progressive exact-card read operation.", default="full_text", enum=["summary", "search", "line_range", "full_text"]),
                "query": {
                    **text("Search term when operation is search.", default=""),
                    "maxLength": SEARCH_QUERY_MAX_CHARS,
                },
                "start_line": integer_prop("1-based starting line when operation is line_range.", default=1, minimum=1),
                "line_count": integer_prop("Number of lines when operation is line_range.", default=80, minimum=1, maximum=500),
            },
            ["handbook_read_selector"],
        ),
        "resolve_user_handbook_step_components_tool": component_resolution_schema,
        "resolve_design_artifact_member_tool": schema(
            {
                "parent_exact_selector": generated_parent_exact_selector,
                "member_canonical_view_id": text(
                    "Exact canonical Design Artifact cview id disclosed in the selected parent result's compact artifact_members.",
                    pattern=r"^cview_[A-Za-z0-9_.-]{1,185}$",
                ),
                "operation": text(
                    "One progressive member operation. availability reads no body.",
                    enum=["availability", "summary", "search", "line_range", "full_text"],
                ),
                "query": {
                    **text("Required only when operation is search.", default=""),
                    "maxLength": DESIGN_MEMBER_QUERY_MAX_CHARS,
                },
                "start_line": integer_prop("1-based starting line for line_range or a full_text continuation page.", default=1, minimum=1),
                "line_count": integer_prop("Maximum lines for line_range or one full_text page.", default=80, minimum=1, maximum=500),
                "max_results": integer_prop("Maximum matches for search.", default=20, minimum=1, maximum=50),
            },
            [
                "parent_exact_selector",
                "member_canonical_view_id",
                "operation",
            ],
        ),
        "manage_user_knowledge_tool": schema(
            {
                "command_id": owner_command_id,
                "operation": text(
                    "Explicit owner operation. Automatic distillation never calls this tool.",
                    enum=["teach", "correct", "review", "confirm", "revoke", "delete", "delete_evidence", "bind_component", "grant_component_access"],
                ),
                "target_identity_kind": text(
                    "Target namespace. Leave empty only for teach or delete_evidence; otherwise select the exact namespace returned by owner review/search.",
                    default="",
                    enum=["", "local_generated_asset", "canonical_generated_asset"],
                ),
                "local_resource_id": text("Exact local generated card id; valid only with local_generated_asset.", default=""),
                "canonical_resource_id": text("Exact central canonical card id; valid only with canonical_generated_asset.", default=""),
                "requested_resource_type": text(
                    "Required only for teach.",
                    default="",
                    enum=["", "user_lexicon_entry", "user_judgment_lens", "user_method_playbook", "user_collaboration_protocol"],
                ),
                "expected_revision": integer_prop("Exact revision from the latest owner review/status. Required for correct, confirm, and delete.", default=0, minimum=0),
                "expected_content_hash": text("Exact sha256 content hash paired with expected_revision.", default=""),
                "expected_head_generation": integer_prop("Exact generated head generation from the latest owner review/status.", default=0, minimum=0),
                "expected_lifecycle_epoch": integer_prop("Exact card lifecycle epoch from the latest owner review/status.", default=0, minimum=0),
                "scope_ref": text("Exact governed scope for a Playbook component Artifact access grant.", default=""),
                "expected_acl_version": integer_prop("Exact governed-scope ACL version for the component Artifact grant.", default=0, minimum=0),
                "expected_scope_lifecycle_epoch": integer_prop("Exact governed-scope lifecycle epoch for the component Artifact grant.", default=0, minimum=0),
                "structured_patch_or_owner_text": text("Owner-authored teaching/correction text or a JSON object string. It is stored only in the command/evidence repositories and is never written to AuditLog.", default=""),
                "draft_card": owner_card_draft,
                "evidence_claim_ids": string_array("Exact evidence claim ids to delete.", default=[]),
                "expected_ledger_revisions": integer_array("One exact ledger revision per evidence_claim_id, in the same order.", default=[]),
                "affected_card_controls": affected_card_controls,
                "component_control": component_control,
                "card_evidence_mode": text("When deleting a card, detach its evidence or also delete evidence no longer referenced by another live card.", default="detach_only", enum=["detach_only", "delete_unreferenced"]),
            },
            ["command_id", "operation"],
        ),
        "retry_user_knowledge_command_tool": schema(
            {"command_id": owner_command_id},
            ["command_id"],
        ),
        "get_user_knowledge_command_status_tool": schema(
            {"command_id": owner_command_id},
            ["command_id"],
        ),
        "manage_artifact_commands_tool": schema(
            {
                "action": text(
                    "One explicit list or mutation action.",
                    enum=[
                        "list_pending",
                        "list_reviews",
                        "accept_review",
                        "reject_review",
                        "withdraw",
                        "cancel",
                    ],
                ),
                "command_id": text(
                    "Exact Artifact command id; required for mutation actions.",
                    default="",
                    pattern=r"^(|[A-Za-z0-9][A-Za-z0-9_.:-]{0,191})$",
                ),
                "expected_status_cursor": {
                    **artifact_status_cursor,
                    "default": 0,
                    "minimum": 0,
                },
                "cursor": integer_prop(
                    "Scan cursor returned by a previous list page.",
                    default=0,
                    minimum=0,
                ),
                "limit": integer_prop(
                    "Maximum visible statuses or reviews to return.",
                    default=50,
                    minimum=1,
                    maximum=200,
                ),
            },
            ["action"],
        ),
        "inspect_context_resource_tool": schema(
            {
                "resource_id": resource_id,
                "workspace_path": workspace_path,
                "exact_selector": exact_selector,
            },
            ["resource_id"],
        ),
        "check_context_access_tool": schema(
            {
                "resource_id": resource_id,
                "workspace_path": workspace_path,
                "exact_selector": exact_selector,
            },
            ["resource_id"],
        ),
        "read_context_resource_tool": schema(
            {
                "resource_id": resource_id,
                "operation": text("Progressive read operation.", default="summary", enum=["summary", "search", "line_range", "full_text"]),
                "query": {
                    **text("Search query when operation is search. Ignored for summary/full_text/line_range.", default=""),
                    "maxLength": SEARCH_QUERY_MAX_CHARS,
                },
                "start_line": integer_prop("1-based starting line for line_range or a full_text continuation page.", default=1, minimum=1),
                "line_count": integer_prop("Maximum lines for line_range or one full_text page; the byte budget may end the page earlier.", default=80, minimum=1, maximum=500),
                "max_results": integer_prop("Maximum matches when operation is search.", default=20, minimum=1, maximum=100),
                "workspace_path": workspace_path,
                "exact_selector": exact_selector,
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
                "exact_selectors": {
                    "type": "array",
                    "items": exact_selector,
                    "description": "Exact selectors copied unchanged for the selected resource_ids. Central resources require one matching selector; local workspace files do not.",
                    "default": [],
                },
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
        "set_project_members_tool": schema(
            {
                "project_id": text("Existing project id whose explicit member list should be replaced."),
                "member_user_ids": string_array("Complete project member user id list in gz#### format. Maintainers are retained automatically."),
            },
            ["project_id", "member_user_ids"],
        ),
        "set_project_access_tool": schema(
            {
                "project_id": text("Existing project id whose access policy should be replaced."),
                "access_mode": text(
                    "team shares the enabled project with the authenticated team; restricted allows only maintainers plus allowed_user_ids.",
                    default="team",
                    enum=["team", "restricted"],
                ),
                "allowed_user_ids": string_array(
                    "Complete extra reader list for restricted mode; maintainers are retained automatically.",
                    default=[],
                ),
            },
            ["project_id", "access_mode"],
        ),
        "revoke_context_resource_tool": schema({"resource_id": resource_id}, ["resource_id"]),
        "doctor_context_tool": schema({"workspace_path": workspace_path, "check_llm": check_llm}),
    }


@lru_cache(maxsize=None)
def _tool_argument_validator(tool_name: str) -> Any:
    """Compile the one authoritative MCP input schema for runtime use."""

    from jsonschema.validators import validator_for

    schema = tool_schemas().get(tool_name)
    if schema is None:
        raise KeyError(f"mcp_tool_schema_missing:{tool_name}")
    validator_type = validator_for(schema)
    validator_type.check_schema(schema)
    return validator_type(schema)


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
        return
    error = errors[0]
    path = ".".join(str(part) for part in error.absolute_path) or "root"
    validator = str(error.validator or "schema")
    raise ValueError(
        f"mcp_tool_arguments_schema_invalid:{tool_name}:{path}:{validator}"
    )


def make_fastmcp_tool(name: str, callback: Callable[..., dict[str, Any]], description: str) -> Callable[..., Any]:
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


def build_fastmcp_server() -> Any:
    """Build the sole MCP runtime from the authoritative tool schemas.

    FastMCP normally derives a second, weaker schema from Python annotations.
    These Tool instances advertise and validate ``tool_schemas()`` directly so
    portable business objects, bounds, patterns and nested closed properties
    cannot drift or degrade to unknown arguments during client discovery.
    """

    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.tools import Tool

    class AuthoritativeSchemaTool(Tool):
        async def run(
            self,
            arguments: dict[str, Any],
            context: Any = None,
            convert_result: bool = False,
        ) -> Any:
            validate_mcp_tool_arguments(self.name, arguments)
            return await super().run(
                arguments,
                context=context,
                convert_result=convert_result,
            )

    registry = tool_registry()
    descriptions = tool_descriptions()
    schemas = tool_schemas()
    if set(registry) != set(descriptions) or set(registry) != set(schemas):
        raise ValueError("mcp_tool_catalog_authority_mismatch")
    tools: list[Tool] = []
    for tool_name, callback in registry.items():
        tool = AuthoritativeSchemaTool.from_function(
            make_fastmcp_tool(
                tool_name,
                callback,
                descriptions[tool_name],
            ),
            name=tool_name,
            description=descriptions[tool_name],
        )
        tool.parameters = schemas[tool_name]
        tools.append(tool)
    server = FastMCP("shared-context", tools=tools)
    # FastMCP currently exposes no constructor argument for the application
    # version even though its low-level Server does.  Keep the installed
    # shared-context version authoritative in the real initialize response.
    server._mcp_server.version = __version__  # noqa: SLF001
    return server


def main() -> None:
    build_fastmcp_server().run()


if __name__ == "__main__":  # pragma: no cover
    main()
