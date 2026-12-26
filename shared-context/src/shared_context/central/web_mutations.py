from __future__ import annotations

import json
import os
from typing import Any, Callable, Mapping
from uuid import uuid4

from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernanceAuthorizationError,
)
from ..contracts.hybrid_search import LOCAL_EMBEDDING_URL_ENV
from ..contracts.http_server import HttpConflictError
from ..contracts.llm_transport import is_truthy_env
from ..contracts.llm_usage import usage_summary
from ..contracts.utils import stable_id
from ..contracts.work_intent import AGENT_ACTIONABLE_COLLABORATION_MODES
from .artifact_registry import artifact_steward_batching_enabled
from .feedback_store import CentralFeedbackStore
from .generated_assets import GeneratedAssetConflictError, generated_command_payload_hash
from .steward_llm import central_search_rerank_mode
from .work_intent import CentralWorkHandoffs


def handle_web_inbox_status(
    principal: AuthenticatedPrincipal,
    payload: Mapping[str, Any],
    work_handoffs: CentralWorkHandoffs,
) -> dict[str, Any]:
    handoff_id = str(payload.get("handoff_id") or "").strip()
    status = str(payload.get("status") or "").strip().lower()
    note = str(payload.get("note") or "").strip()
    if not handoff_id or status not in {"pending", "acknowledged", "resolved"}:
        raise ValueError("web_inbox_status_invalid")
    return work_handoffs.update_recipient_status(principal, handoff_id, status, note)


def handle_web_inbox_launch_cli(
    principal: AuthenticatedPrincipal,
    payload: Mapping[str, Any],
    *,
    work_handoffs: CentralWorkHandoffs,
    broker: Any,
    can_access_artifact: Callable[[dict[str, Any]], bool],
) -> dict[str, Any]:
    handoff_id = str(payload.get("handoff_id") or "").strip()
    agent = str(payload.get("agent") or "codex").strip().lower()
    auto_reply = payload.get("auto_reply", False)
    if not handoff_id or agent not in {"codex", "antigravity", "claude-code", "codemaker"} or not isinstance(auto_reply, bool):
        raise ValueError("web_inbox_launch_invalid")
    entry = work_handoffs.read(principal, handoff_id, can_access_artifact)
    if entry.get("status") != "ok":
        raise PermissionError("work_handoff_recipient_not_found")
    collaboration_mode = str(entry.get("collaboration_mode") or "handoff").strip().lower()
    if collaboration_mode not in AGENT_ACTIONABLE_COLLABORATION_MODES:
        raise ValueError("web_inbox_launch_not_agent_actionable")
    mode = "quick_query" if collaboration_mode == "quick_query" else "interactive"
    result = broker.launch_owner_cli(
        principal.user_id,
        {
            "actor_user_id": principal.user_id,
            "handoff_id": handoff_id,
            "workspace_id": str(entry.get("workspace_id") or ""),
            "collaboration_mode": collaboration_mode,
            "agent": agent,
            "mode": mode,
            "auto_reply": auto_reply,
            "source": "web_workspace",
        },
        preferred_endpoint_id=principal.endpoint_id,
    )
    if result.get("status") in {"ok", "fallback_clipboard"} and str(entry.get("recipient_status") or "") != "resolved":
        try:
            work_handoffs.update_recipient_status(
                principal,
                handoff_id,
                "acknowledged",
                note=f"已从网页端通过 {agent} 启动处理",
            )
        except Exception:
            pass
    return {
        "handoff_id": handoff_id,
        "agent": agent,
        "collaboration_mode": collaboration_mode,
        **result,
    }


def handle_web_feedback(
    principal: AuthenticatedPrincipal,
    payload: Mapping[str, Any],
    feedback_store: CentralFeedbackStore,
    *,
    can_read_resource: Callable[[str], bool],
    can_curate_resource: Callable[[str], bool],
) -> dict[str, Any]:
    resource_id = str(payload.get("resource_id") or "").strip()
    if not resource_id or len(resource_id) > 256:
        raise ValueError("web_feedback_resource_id_invalid")
    if not can_read_resource(resource_id):
        raise PermissionError("web_feedback_resource_forbidden")

    has_curation = any(payload.get(key) is not None for key in ("archived", "pinned", "summary_override"))
    if has_curation and not can_curate_resource(resource_id):
        raise PermissionError("web_curation_owner_or_maintainer_required")
    for key in ("archived", "pinned"):
        if payload.get(key) is not None and not isinstance(payload[key], bool):
            raise ValueError("web_feedback_boolean_required")
    return feedback_store.apply_feedback(
        team_id=principal.team_id, user_id=principal.user_id, resource_id=resource_id,
        vote=str(payload["vote"]) if payload.get("vote") is not None else None,
        note=str(payload.get("note") or ""), archived=payload.get("archived"),
        pinned=payload.get("pinned"), summary_override=payload.get("summary_override"),
    )


def handle_web_design_action(
    principal: AuthenticatedPrincipal,
    payload: Mapping[str, Any],
    feedback_store: CentralFeedbackStore,
    *,
    can_curate_resource: Callable[[str], bool],
) -> dict[str, Any]:
    resource_id = str(payload.get("resource_id") or "").strip()
    if not resource_id or len(resource_id) > 256:
        raise ValueError("web_design_resource_id_invalid")
    if not can_curate_resource(resource_id):
        raise PermissionError("web_design_curation_forbidden")
    action = str(payload.get("action") or "").strip().lower()
    archived: bool | None = None
    pinned: bool | None = None
    summary_override: str | None = None
    if action == "archive":
        archived = True
    elif action == "unarchive":
        archived = False
    elif action == "pin":
        pinned = True
    elif action == "unpin":
        pinned = False
    elif action == "edit_summary":
        summary_override = str(payload.get("summary") or "").strip()
    else:
        raise ValueError("web_design_action_invalid")
    return feedback_store.set_curation(
        team_id=principal.team_id,
        actor_user_id=principal.user_id,
        resource_id=resource_id,
        archived=archived,
        pinned=pinned,
        summary_override=summary_override,
    )


def handle_web_method_action(
    principal: AuthenticatedPrincipal,
    payload: Mapping[str, Any],
    *,
    governance: Any,
    invalidate_handbook_projection: Callable[[Any, str], None],
) -> dict[str, Any]:
    canonical_id = str(payload.get("canonical_resource_id") or "").strip()
    action = str(payload.get("action") or "").strip().lower()
    if not canonical_id or action not in {"confirm", "revoke"}:
        raise ValueError("web_method_action_invalid")

    manifest = governance.generated_repository.get_manifest(canonical_id)
    if not manifest:
        raise FileNotFoundError("canonical_generated_asset_not_found")
    partition = dict(manifest.get("acl_partition") or {})
    if (
        manifest.get("route_scope") != "user_distillation"
        or manifest.get("owner_user_id") != principal.user_id
        or partition.get("kind") != "project"
        or not partition.get("scope_ref")
    ):
        raise PermissionError("web_method_owner_required")

    heads = governance.generated_repository.get_heads(canonical_id) or {}
    grant_id = str(payload.get("grant_id") or "")
    grant = (heads.get("latest_shared") or {}).get(grant_id) or {}
    latest_revision = int(grant.get("canonical_revision") or 0)
    latest_hash = str(grant.get("canonical_content_hash") or "")
    if (
        not grant_id or grant.get("state") != "active"
        or grant.get("scope_ref") != partition["scope_ref"]
        or payload.get("scope_ref") != partition["scope_ref"]
        or latest_revision < 1 or latest_revision != payload.get("resolved_revision")
        or not latest_hash or latest_hash != payload.get("content_hash")
        or "generation" not in heads
    ):
        raise HttpConflictError("web_method_version_changed")

    command_seed = f"web-{principal.user_id}-{canonical_id}-{action}-{uuid4().hex[:10]}"
    internal = {
        "command_id": stable_id("generated-control", command_seed),
        "route_scope": "user_distillation",
        "canonical_resource_id": canonical_id,
        "operation": action,
        "expected_head_generation": int(heads["generation"]),
        "expected_lifecycle_epoch": int(manifest.get("lifecycle_epoch") or 1),
        "exact_canonical_revision": latest_revision,
        "exact_canonical_content_hash": latest_hash,
    }
    internal["command_payload_hash"] = generated_command_payload_hash(internal)
    try:
        receipt = governance.generated_repository.apply_control_transition(principal, internal)
    except GeneratedAssetConflictError as error:
        raise HttpConflictError("web_method_version_changed") from error
    invalidate_handbook_projection(governance.user_handbook, principal.user_id)
    return {
        "status": "ok",
        "action": action,
        "canonical_resource_id": canonical_id,
        "confirmation_state": "owner_confirmed" if action == "confirm" else "revoked",
        "receipt": receipt,
    }


def handle_web_diagnostics(
    principal: AuthenticatedPrincipal,
    *,
    broker: Any,
    feedback_store: CentralFeedbackStore,
    maintenance_state: Mapping[str, Any],
) -> dict[str, Any]:
    """Return sanitized Broker health, active cost flags, feedback stats, and LLM telemetry."""

    projects = broker.list_projects()
    active_projects = sum(1 for item in projects if str(getattr(item, "status", "")) == "active")
    try:
        owner = json.loads(broker.paths.identity.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        owner = {}
    local_owner = (
        isinstance(owner, dict) and owner.get("user_id") == principal.user_id
        and owner.get("team_id") == principal.team_id
    )
    return {
        "status": "ok",
        "viewer_user_id": principal.user_id,
        "team_id": principal.team_id,
        "broker": {
            "active_projects": active_projects,
            "total_projects": len(projects),
            "maintenance_status": str(maintenance_state.get("status") or "unknown"),
        },
        "optimization_flags": {
            "search_rerank_mode": central_search_rerank_mode(),
            "artifact_steward_batching": artifact_steward_batching_enabled(),
            "artifact_fast_path": is_truthy_env("SHARED_CONTEXT_CENTRAL_ARTIFACT_FAST_PATH", default=False),
            "design_zero_candidate_fast_path": is_truthy_env("SHARED_CONTEXT_CENTRAL_DESIGN_ZERO_CANDIDATE_FAST_PATH", default=False),
            "design_incremental_merge": is_truthy_env("SHARED_CONTEXT_CENTRAL_DESIGN_INCREMENTAL_MERGE", default=False),
            "user_zero_candidate_fast_path": is_truthy_env("SHARED_CONTEXT_CENTRAL_USER_ZERO_CANDIDATE_FAST_PATH", default=False),
            "hybrid_search_enabled": True,
            "local_embedding_configured": bool(os.environ.get(LOCAL_EMBEDDING_URL_ENV, "").strip()),
        },
        "feedback_stats": feedback_store.summary_stats(principal.team_id),
        "llm_usage": usage_summary(broker.paths.root, include_plugin=local_owner),
    }
