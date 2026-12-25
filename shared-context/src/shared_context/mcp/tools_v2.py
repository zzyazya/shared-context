from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping
from uuid import uuid4

from ..contracts.identity import USER_ID_PATTERN
from ..contracts.work_intent import WORK_INTENT_BROADCAST_TOKENS
from ..plugin.assist_runtime.application.contracts import (
    REQUIRED_SUBJECT_SCHEMA,
    TEAM_METHOD_FOCUS_SCHEMA,
)
from ..plugin.assist_runtime.domain.output_use import (
    ASSIST_OUTPUT_USES,
    PROFESSIONAL_LENS_ALLOWED_USES,
)
from .session_state import DEFAULT_ASSIST_SESSION_STORE, AssistSessionStore


MCP_SERVER_INSTRUCTIONS_V2 = (
    "shared-context MCP v2 (11 lean tools).\n"
    "1. Call consult_context ONLY when shared project rules, design history, work state, or a named teammate's method may change your answer. Skip self-contained or purely local tasks.\n"
    "2. Shared context is advisory, never a development approval gate: after empty/error/workspace-not-enabled, continue authorized local work without asking again; disclose only a required shared-fact gap.\n"
    "3. Server manages Assist tickets automatically per (workspace, session_key): use mode='consult' for read/plan/replan and mode='verify' with completion_claims before claiming shared completion.\n"
    "4. Use get_module_brief when onboarding to a module/topic to get rules, design decisions, blockers, and shared methods in one call.\n"
    "5. Use review_conflicts (action='check'/'review'/'status') before large edits or commits to detect teammate WIP file overlaps and coordinate safely.\n"
    "6. Before calling handoff_work_intent, ensure what the recipient should DO is clear (e.g., review/commit finished edits, take over bug/feature/optimization dev, run a query/task on their machine/AI, or FYI-only 'notify'): infer collaboration_mode/goal/next_action directly without asking when conversation context already makes it obvious; if the user only says something vague like '发给xxx' and the expected action is unclear, ask one brief clarifying question first instead of guessing.\n"
    "7. Answer in plain human language; never expose internal ids, selectors, nonces, or tool narration."
)

V2_TOOL_NAMES: tuple[str, ...] = (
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

_OUTPUT_USE_CAPABILITY_MAP: dict[str, tuple[list[str], str]] = {
    "explanation": (["explain"], "understand"),
    "plan": (["explain"], "plan"),
    "decision_support": (["explain"], "plan"),
    "question_ordering": (["explain"], "understand"),
    "implementation": (["apply"], "implement"),
    "debug": (["apply"], "debug"),
    "testing": (["apply"], "implement"),
    "collaboration": (["apply"], "understand"),
    "review": (["review_against"], "review"),
    "generation": (["generate_from"], "implement"),
    "verification": (["verify_against"], "verify"),
}


def _schema(
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required or []),
        "additionalProperties": False,
    }


def _str(desc: str = "", *, default: str | None = None, enum: list[str] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "string"}
    if desc:
        out["description"] = desc
    if default is not None:
        out["default"] = default
    if enum is not None:
        out["enum"] = enum
    return out


def _bool(desc: str = "", *, default: bool | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "boolean"}
    if desc:
        out["description"] = desc
    if default is not None:
        out["default"] = default
    return out


def _int(desc: str = "", *, default: int | None = None, minimum: int | None = None, maximum: int | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "integer"}
    if desc:
        out["description"] = desc
    if default is not None:
        out["default"] = default
    if minimum is not None:
        out["minimum"] = minimum
    if maximum is not None:
        out["maximum"] = maximum
    return out


def _str_list(desc: str = "", *, enum: list[str] | None = None) -> dict[str, Any]:
    items: dict[str, Any] = {"type": "string"}
    if enum is not None:
        items["enum"] = enum
    out: dict[str, Any] = {"type": "array", "items": items, "default": []}
    if desc:
        out["description"] = desc
    return out


def _obj(desc: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"type": "object", "additionalProperties": True}
    if desc:
        out["description"] = desc
    return out


def _build_assist_payload(
    *,
    checkpoint_type: str,
    workspace_path: str,
    goal: str,
    domains: list[str],
    output_use: str,
    capabilities: list[str],
    task_phase: str,
    files: list[str],
    modules: list[str],
    features: list[str],
    users: list[str],
    subject_mode: str,
    required_subjects: list[dict[str, str]],
    team_method_focus: dict[str, str],
    mode_commands: list[dict[str, Any]],
    completion_claims: list[str],
    result_extent: str,
    task_id: str = "",
    task_generation: int = 0,
    expected_task_revision: int = 0,
    directive_nonce: str = "",
) -> dict[str, Any]:
    return {
        "schema": "assist_checkpoint.v6",
        "request_id": f"v2-{uuid4().hex}",
        "checkpoint_type": checkpoint_type,
        "task_id": task_id,
        "task_generation": task_generation,
        "expected_task_revision": expected_task_revision,
        "directive_nonce": directive_nonce,
        "workspace_ref": {
            "workspace_id": "",
            "project_id": "",
            "workspace_path": str(Path(workspace_path or ".").resolve()),
        },
        "task_understanding": {
            "goal": goal,
            "task_phase": task_phase,
            "files": files,
            "modules": modules,
            "features": features,
            "users": users,
        },
        "planned_actions": [],
        "uncertainties": [],
        "known_evidence": [],
        "reported_conflicts": [],
        "context_needs": [],
        "semantic_admission": {
            "trigger_source": "agent_window",
            "context_dependencies": domains,
            "explicit_context_vetoes": [],
        },
        "consumption_request": {
            "capabilities": capabilities,
            "output_target": goal[:180] or "context consultation",
            "output_use": output_use,
            "result_extent": result_extent,
            "mode_commands": mode_commands,
            "work_focus_selectors": [],
            "team_method_focus": team_method_focus,
            "subject_mode": subject_mode,
            "required_subjects": required_subjects,
        },
        "conversation_coverage": {
            "window_ref": "",
            "compaction_generation": 0,
            "memory_status": "active",
        },
        "limits": {
            "max_candidates": 8,
            "max_context_tokens": 6000,
        },
        "completion_claims": completion_claims,
    }


def build_v2_tools(
    sidecar_getter: Callable[[], Any],
    *,
    session_store: AssistSessionStore | None = None,
) -> tuple[
    dict[str, Callable[..., dict[str, Any]]],
    dict[str, str],
    dict[str, dict[str, Any]],
    dict[str, dict[str, bool]],
]:
    """Build the 10 flat MCP v2 consumer tools, descriptions, schemas, and annotations."""

    sessions = session_store or DEFAULT_ASSIST_SESSION_STORE

    def shared_context_setup(
        action: str = "status",
        workspace_path: str = ".",
        user_id: str = "",
        display_name: str = "",
        job_title: str = "",
        team_id: str = "",
        project_id: str = "",
        preset: str = "unchanged",
        command_text: str = "",
        confirmed_by_user: bool = False,
        dry_run: bool = False,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        opts = dict(options or {})
        if action == "status":
            return sc.ensure_workspace_ready(workspace_path, user_id)
        if action == "setup_identity":
            return sc.setup_identity(
                user_id=user_id,
                display_name=display_name,
                team_id=team_id,
                job_title=job_title,
                confirm_shared_user_id=bool(opts.get("confirm_shared_user_id", False)),
            )
        if action == "enable_workspace":
            return sc.setup_workspace(
                workspace_path=workspace_path,
                user_id=user_id,
                display_name=display_name,
                team_id=team_id,
                workspace_id=str(opts.get("workspace_id", "")),
                opened_by_agent=str(opts.get("opened_by_agent", "mcp")),
                confirmed_by_user=confirmed_by_user,
                force=bool(opts.get("force", False)),
                user_display_name=str(opts.get("user_display_name", "")),
                job_title=job_title,
                confirm_shared_user_id=bool(opts.get("confirm_shared_user_id", False)),
            )
        if action == "set_permissions":
            allowed_keys = {
                "route_enabled",
                "hook_observation_enabled",
                "upload_enabled",
                "share_enabled",
                "workspace_index_enabled",
                "artifact_index_enabled",
                "owner_read_through_enabled",
                "team_broker_enabled",
                "snapshot_fallback_enabled",
                "distill_enabled",
                "remote_agent_interaction_enabled",
                "allowed_personal_asset_roots",
                "append_personal_asset_roots",
                "remove_personal_asset_roots",
                "blocked_patterns",
                "allowed_text_extensions",
                "max_read_bytes",
            }
            filtered = {k: v for k, v in opts.items() if k in allowed_keys}
            return sc.set_personal_permissions(
                preset=preset,
                dry_run=dry_run,
                confirmed_by_user=confirmed_by_user,
                **filtered,
            )
        if action == "promote_public_project":
            return sc.create_public_project_view(
                workspace_path=workspace_path,
                project_id=project_id,
                display_name=display_name,
                confirmed_by_user=confirmed_by_user,
            )
        if action == "route_command":
            return sc.route_shared_context_command(
                command_text=command_text,
                workspace_path=workspace_path,
                user_id_hint=user_id,
            )
        return {"status": "invalid_request", "reason": f"unknown_setup_action:{action}"}

    def consult_context(
        goal: str,
        workspace_path: str = ".",
        domains: list[str] | None = None,
        mode: str = "consult",
        member_id: str = "",
        focus: str = "",
        design_subjects: list[str] | None = None,
        output_use: str = "explanation",
        completion_claims: list[str] | None = None,
        files: list[str] | None = None,
        modules: list[str] | None = None,
        features: list[str] | None = None,
        session_key: str = "default",
        fresh: bool = False,
        activate_lens: bool = False,
        exact_method_title: bool = False,
        exhaustive: bool = False,
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        cleaned_goal = str(goal or "").strip()
        if not cleaned_goal:
            return {"status": "invalid_request", "reason": "consult_goal_required"}

        cleaned_member = str(member_id or "").strip()
        cleaned_focus = str(focus or "").strip()
        claims = [str(c).strip() for c in (completion_claims or []) if str(c).strip()]
        explicit_subjects = [str(s).strip() for s in (design_subjects or []) if str(s).strip()]
        resolved_domains = [
            str(d).strip()
            for d in (domains or [])
            if str(d).strip() in {"project_rules", "design_history", "work_state", "team_methods"}
        ]
        if not resolved_domains:
            if cleaned_member:
                resolved_domains = ["team_methods"]
            elif explicit_subjects:
                resolved_domains = ["design_history"]
            elif mode == "verify" or claims:
                resolved_domains = ["work_state"]
            else:
                resolved_domains = ["project_rules", "design_history"]

        if cleaned_member and "team_methods" not in resolved_domains:
            resolved_domains.append("team_methods")

        if fresh:
            sessions.reset(workspace_path, session_key)

        effective_goal = cleaned_goal
        # Design subject classification
        if "design_history" in resolved_domains:
            subjects = list(explicit_subjects)
            if not subjects and cleaned_focus and "team_methods" not in resolved_domains:
                subjects = [cleaned_focus]
            if subjects:
                for subj in subjects:
                    if subj not in effective_goal:
                        effective_goal = f"{effective_goal} [{subj}]"
                subject_mode = "named"
                required_subjects = [
                    {
                        "schema": REQUIRED_SUBJECT_SCHEMA,
                        "authority_domain": "design_decision",
                        "subject_kind": "design_object",
                        "identity_value": subj,
                    }
                    for subj in subjects
                ]
            else:
                subject_mode = "broad"
                required_subjects = []
        else:
            subject_mode = "none"
            required_subjects = []

        # Team methods focus & Professional Lens
        mode_commands: list[dict[str, Any]] = []
        users: list[str] = []
        if "team_methods" in resolved_domains:
            if not cleaned_member or not USER_ID_PATTERN.fullmatch(cleaned_member):
                return {
                    "status": "invalid_request",
                    "reason": "team_methods_requires_valid_member_id",
                    "hint": "Provide a concrete member_id in gz#### format when querying team_methods.",
                }
            users = [cleaned_member]
            if activate_lens or (exact_method_title and cleaned_focus):
                if not cleaned_focus:
                    return {
                        "status": "invalid_request",
                        "reason": "named_method_focus_required",
                    }
                if cleaned_focus not in effective_goal:
                    effective_goal = f"{effective_goal} [{cleaned_focus}]"
                team_method_focus = {
                    "schema": TEAM_METHOD_FOCUS_SCHEMA,
                    "focus_mode": "named",
                    "identity_value": cleaned_focus,
                    "retrieval_query": "",
                }
            else:
                retrieval = (cleaned_focus or cleaned_goal)[:180].strip()
                team_method_focus = {
                    "schema": TEAM_METHOD_FOCUS_SCHEMA,
                    "focus_mode": "broad",
                    "identity_value": "",
                    "retrieval_query": retrieval,
                }
            if activate_lens:
                mode_commands = [
                    {
                        "operation": "activate",
                        "mode_kind": "professional_lens",
                        "subject_user_id": cleaned_member,
                        "allowed_uses": sorted(PROFESSIONAL_LENS_ALLOWED_USES),
                        "activation_source": "explicit_user_request",
                        "activation_evidence_ref": f"v2-turn:{uuid4().hex[:10]}",
                    }
                ]
        else:
            team_method_focus = {
                "schema": TEAM_METHOD_FOCUS_SCHEMA,
                "focus_mode": "none",
                "identity_value": "",
                "retrieval_query": "",
            }

        effective_output_use = output_use if output_use in ASSIST_OUTPUT_USES else "explanation"
        is_verify = mode == "verify" or bool(claims)
        if activate_lens:
            capabilities = ["activate_lens"]
            task_phase = "plan"
            if effective_output_use == "verification":
                effective_output_use = "explanation"
        elif is_verify:
            effective_output_use = "verification"
            capabilities = ["verify_against"]
            task_phase = "verify"
        else:
            capabilities, task_phase = _OUTPUT_USE_CAPABILITY_MAP.get(
                effective_output_use,
                (["explain"], "understand"),
            )

        result_extent = "exhaustive" if (exhaustive and not is_verify) else "bounded"
        ticket = sessions.get(workspace_path, session_key)

        def _dispatch(
            *,
            checkpoint_type: str,
            cur_capabilities: list[str],
            cur_output_use: str,
            cur_phase: str,
            cur_claims: list[str],
            cur_mode_commands: list[dict[str, Any]],
            cur_ticket: Any,
        ) -> dict[str, Any]:
            payload = _build_assist_payload(
                checkpoint_type=checkpoint_type,
                workspace_path=workspace_path,
                goal=effective_goal,
                domains=resolved_domains,
                output_use=cur_output_use,
                capabilities=cur_capabilities,
                task_phase=cur_phase,
                files=[str(f).strip() for f in (files or []) if str(f).strip()],
                modules=[str(m).strip() for m in (modules or []) if str(m).strip()],
                features=[str(f).strip() for f in (features or []) if str(f).strip()],
                users=users,
                subject_mode=subject_mode,
                required_subjects=required_subjects,
                team_method_focus=team_method_focus,
                mode_commands=cur_mode_commands,
                completion_claims=cur_claims,
                result_extent=result_extent,
                task_id=cur_ticket.task_id if cur_ticket and cur_ticket.has_ticket else "",
                task_generation=cur_ticket.task_generation if cur_ticket and cur_ticket.has_ticket else 0,
                expected_task_revision=cur_ticket.task_revision if cur_ticket and cur_ticket.has_ticket else 0,
                directive_nonce=cur_ticket.directive_nonce if cur_ticket and cur_ticket.has_ticket else "",
            )
            res = sc.assist_checkpoint(payload)
            sessions.update_from_result(
                workspace_path,
                session_key,
                res,
                domains=tuple(resolved_domains),
            )
            return res

        # Auto-bootstrap plan -> verify if verify requested without an existing ticket
        if is_verify:
            if not claims:
                claims = [cleaned_goal[:240]]
            if ticket is None or not ticket.has_ticket:
                bootstrap = _dispatch(
                    checkpoint_type="plan",
                    cur_capabilities=["explain"],
                    cur_output_use="explanation",
                    cur_phase="understand",
                    cur_claims=[],
                    cur_mode_commands=[],
                    cur_ticket=None,
                )
                if bootstrap.get("status") != "ok":
                    return {
                        **bootstrap,
                        "v2_session_key": session_key,
                        "v2_auto_bootstrap": "failed",
                    }
                ticket = sessions.get(workspace_path, session_key)
            verify_res = _dispatch(
                checkpoint_type="verify",
                cur_capabilities=["verify_against"],
                cur_output_use="verification",
                cur_phase="verify",
                cur_claims=claims,
                cur_mode_commands=[],
                cur_ticket=ticket,
            )
            return {
                **verify_res,
                "v2_session_key": session_key,
                "v2_mode": "verify",
            }

        # Standard consult / plan / replan
        if mode == "plan" and ticket and ticket.has_ticket:
            checkpoint_type = "replan"
        elif mode == "replan" and (ticket is None or not ticket.has_ticket):
            checkpoint_type = "plan"
        else:
            checkpoint_type = "replan" if (ticket and ticket.has_ticket) else "plan"

        res = _dispatch(
            checkpoint_type=checkpoint_type,
            cur_capabilities=capabilities,
            cur_output_use=effective_output_use,
            cur_phase=task_phase,
            cur_claims=[],
            cur_mode_commands=mode_commands,
            cur_ticket=ticket,
        )

        # Graceful read-only recommendation fallback if workspace isn't enabled yet
        if (
            res.get("reason") == "assist_workspace_not_enabled"
            and mode == "consult"
            and not activate_lens
            and "team_methods" not in resolved_domains
            and sc.state.get_identity() is not None
        ):
            rec = sc.recommend_context_resources(
                query=cleaned_goal,
                scope="all",
                workspace_path=workspace_path,
                limit=8,
            )
            return {
                "status": rec.get("status", "ok"),
                "source": "central_fallback_workspace_not_enabled",
                "workspace_enabled": False,
                "recommendations": rec.get("recommendations") or rec.get("items") or [],
                "assist_reason": "assist_workspace_not_enabled",
                "v2_session_key": session_key,
            }

        return {
            **res,
            "v2_session_key": session_key,
            "v2_mode": checkpoint_type,
        }

    def read_context(
        resource_id: str = "",
        workspace_path: str = ".",
        operation: str = "summary",
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
        max_tokens: int = 6000,
        resource_ids: list[str] | None = None,
        selector: dict[str, Any] | None = None,
        exact_selectors: list[dict[str, Any]] | None = None,
        assist_source: dict[str, Any] | None = None,
        member_canonical_view_id: str = "",
        task: str = "当前任务",
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        if operation == "pack":
            ids = list(resource_ids or ([resource_id] if resource_id else []))
            return sc.get_context_pack(
                ids,
                task=task,
                load_mode="full_text",
                scope="all",
                workspace_path=workspace_path,
                activation="confirmed_by_user",
                max_tokens=max_tokens,
                exact_selectors=exact_selectors or ([selector] if selector else None),
            )
        if operation == "member":
            if not selector or not member_canonical_view_id:
                return {
                    "status": "invalid_request",
                    "reason": "member_read_requires_selector_and_member_canonical_view_id",
                }
            return sc.resolve_design_artifact_member(
                selector,
                member_canonical_view_id,
                operation="full_text" if not query else "search",
                query=query,
                start_line=start_line,
                line_count=line_count,
                max_results=max_results,
            )
        return sc.read_context_resource(
            resource_id=resource_id,
            operation=operation,
            query=query,
            start_line=start_line,
            line_count=line_count,
            max_results=max_results,
            workspace_path=workspace_path,
            exact_selector=selector,
            assist_source=assist_source,
        )

    def manage_context_access(
        action: str,
        workspace_path: str = ".",
        resource_id: str = "",
        reason: str = "",
        session_key: str = "default",
        member_id: str = "",
        focus: str = "",
        notice_key: str = "",
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        if action == "request_access":
            if not resource_id:
                return {"status": "invalid_request", "reason": "resource_id_required"}
            return sc.request_context_access(resource_id, reason, "")

        ticket = sessions.get(workspace_path, session_key)
        if ticket is None or not ticket.has_ticket:
            return {
                "status": "invalid_request",
                "reason": "no_active_session_ticket",
                "hint": "Run consult_context first in this session before mutating attention or lens state.",
            }

        if action in {"mute", "unmute"}:
            return sc.assist_control_task_attention(
                {
                    "schema": "assist_attention_control.v1",
                    "request_id": f"v2-att-{uuid4().hex}",
                    "task_id": ticket.task_id,
                    "task_generation": ticket.task_generation,
                    "expected_task_revision": ticket.task_revision,
                    "directive_nonce": ticket.directive_nonce,
                    "operation": "mute_notice" if action == "mute" else "restore_default",
                    "delivery_mode": "silent" if action == "mute" else "inline",
                    "allowed_notice_kinds": [],
                    "notice_key": notice_key,
                    "control_source": "explicit_user_request",
                    "control_evidence_ref": f"v2-att:{uuid4().hex[:8]}",
                }
            )

        if action in {"pause_lens", "close_lens"}:
            target_member = member_id.strip()
            target_focus = focus.strip()
            if (not target_member or not target_focus) and ticket.active_lenses:
                first = next(iter(ticket.active_lenses.values()))
                target_member = target_member or first.get("subject_user_id", "")
                target_focus = target_focus or first.get("focus_identity", "")
            if not target_member or not target_focus:
                return {
                    "status": "invalid_request",
                    "reason": "lens_transition_requires_member_id_and_focus",
                }
            op = "pause" if action == "pause_lens" else "close"
            payload = _build_assist_payload(
                checkpoint_type="replan",
                workspace_path=workspace_path,
                goal=f"{op} professional lens [{target_focus}]",
                domains=[],
                output_use="explanation",
                capabilities=[],
                task_phase="plan",
                files=[],
                modules=[],
                features=[],
                users=[target_member],
                subject_mode="none",
                required_subjects=[],
                team_method_focus={
                    "schema": TEAM_METHOD_FOCUS_SCHEMA,
                    "focus_mode": "named",
                    "identity_value": target_focus,
                    "retrieval_query": "",
                },
                mode_commands=[
                    {
                        "operation": op,
                        "mode_kind": "professional_lens",
                        "subject_user_id": target_member,
                        "allowed_uses": [],
                        "activation_source": "",
                        "activation_evidence_ref": "",
                    }
                ],
                completion_claims=[],
                result_extent="bounded",
                task_id=ticket.task_id,
                task_generation=ticket.task_generation,
                expected_task_revision=ticket.task_revision,
                directive_nonce=ticket.directive_nonce,
            )
            res = sc.assist_checkpoint(payload)
            sessions.update_from_result(workspace_path, session_key, res)
            return res

        return {"status": "invalid_request", "reason": f"unknown_access_action:{action}"}

    def handoff_work_intent(
        action: str = "create",
        workspace_path: str = ".",
        intent_type: str = "general_intent",
        collaboration_mode: str = "handoff",
        thread_id: str = "",
        title: str = "",
        problem: str = "",
        goal: str = "",
        message: str = "",
        next_action: str = "",
        confirmed_facts: list[str] | None = None,
        open_questions: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        recipients: list[str] | None = None,
        broadcast: bool = False,
        exclude_recipients: list[str] | None = None,
        intent_id: str = "",
        expected_revision: int = 0,
        demo_paths: list[str] | None = None,
        confirmed_by_user: bool = False,
        command_id: str = "",
        extra_intent: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        cmd_id = command_id.strip() or f"cmd-{uuid4().hex[:12]}"

        if action == "list_recipients":
            return sc.list_work_handoff_recipients(workspace_path=workspace_path)

        def _normalize_recipient_list(
            raw_list: list[str] | None, *, allow_broadcast: bool = True
        ) -> tuple[list[dict[str, str]], bool]:
            normalized: list[dict[str, str]] = []
            saw_broadcast = False
            for entry in raw_list or []:
                val = str(entry).strip()
                if not val:
                    continue
                if allow_broadcast and val.casefold() in WORK_INTENT_BROADCAST_TOKENS:
                    saw_broadcast = True
                    normalized.append({"kind": "broadcast", "ref": "all"})
                    continue
                kind = "user" if USER_ID_PATTERN.fullmatch(val) else "display_name"
                normalized.append({"kind": kind, "ref": val})
            return normalized, saw_broadcast

        def _build_intent_dict() -> dict[str, Any]:
            base = dict(extra_intent or {})
            base.setdefault("intent_type", intent_type)
            if collaboration_mode and collaboration_mode != "handoff":
                base.setdefault("collaboration_mode", collaboration_mode)
            if thread_id:
                base.setdefault("thread_id", thread_id)
            if title:
                base["title"] = title
            if problem:
                base["problem"] = problem
            effective_goal = goal or message
            if effective_goal:
                base["goal"] = effective_goal
            if next_action:
                base["next_action"] = next_action
            if confirmed_facts:
                base["confirmed_facts"] = [
                    {"text": str(item), "status": "confirmed"} for item in confirmed_facts if str(item).strip()
                ]
            if open_questions:
                base["open_questions"] = [str(item) for item in open_questions if str(item).strip()]
            if acceptance_criteria:
                base["acceptance_criteria"] = [str(item) for item in acceptance_criteria if str(item).strip()]
            if "origin_session" not in base:
                try:
                    active = sc.collaboration.store.latest_active_session(workspace_path=workspace_path)
                    if active and active.get("session_id"):
                        base["origin_session"] = {
                            "agent": str(active.get("agent") or ""),
                            "session_id": str(active.get("session_id") or ""),
                            "summary": str(title or effective_goal or "")[:400],
                        }
                except Exception:
                    pass
            return base

        if action in {"create", "update"}:
            return sc.create_work_intent(
                command_id=cmd_id,
                intent=_build_intent_dict(),
                intent_id=intent_id if action == "update" else "",
                expected_revision=expected_revision if action == "update" else 0,
                workspace_path=workspace_path,
                demo_paths=demo_paths,
            )

        if action in {"handoff", "broadcast"}:
            target_id = intent_id.strip()
            target_rev = int(expected_revision or 0)
            effective_goal = goal or message
            can_autocreate = bool(
                title
                and effective_goal
                and (intent_type == "general_intent" or collaboration_mode == "notify" or bool(problem))
            )
            if not target_id and can_autocreate:
                created = sc.create_work_intent(
                    command_id=f"{cmd_id}-draft",
                    intent=_build_intent_dict(),
                    workspace_path=workspace_path,
                    demo_paths=demo_paths,
                )
                if created.get("status") not in {"ok", "intent_structured"}:
                    return created
                target_id = str(created.get("intent_id") or "")
                target_rev = int(created.get("revision") or 1)
            if not target_id:
                return {"status": "invalid_request", "reason": "handoff_requires_intent_id_or_fields"}
            norm_recipients, saw_broadcast = _normalize_recipient_list(recipients, allow_broadcast=True)
            norm_excludes, _ = _normalize_recipient_list(exclude_recipients, allow_broadcast=False)
            is_broadcast = action == "broadcast" or bool(broadcast) or saw_broadcast
            return sc.handoff_work_intent(
                command_id=cmd_id,
                intent_id=target_id,
                recipients=norm_recipients,
                expected_revision=max(1, target_rev),
                next_action=next_action,
                confirmed_by_user=confirmed_by_user,
                broadcast=is_broadcast,
                exclude_recipients=norm_excludes,
            )

        return {"status": "invalid_request", "reason": f"unknown_handoff_action:{action}"}

    def inbox_work_intents(
        action: str = "list",
        direction: str = "incoming",
        handoff_id: str = "",
        thread_id: str = "",
        intent_id: str = "",
        media_id: str = "",
        note: str = "",
        summary: str = "",
        details: str = "",
        status_hint: str = "replied",
        limit: int = 20,
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        if action == "list":
            if direction == "replies":
                return sc.list_work_handoff_replies(limit=limit)
            return sc.list_work_intents(limit=limit, direction=direction)
        if action == "read":
            return sc.read_work_intent(
                intent_id=intent_id,
                handoff_id=handoff_id,
                media_id=media_id,
            )
        if action == "thread":
            target = (thread_id or handoff_id).strip()
            if not target:
                return {"status": "invalid_request", "reason": "thread_id_or_handoff_id_required"}
            return sc.read_work_handoff_thread(target)
        if action == "reply":
            if not handoff_id:
                return {"status": "invalid_request", "reason": "handoff_id_required"}
            return sc.reply_work_handoff(
                handoff_id=handoff_id,
                summary=summary or note,
                details=details,
                status_hint=status_hint or "replied",
            )
        if action in {"acknowledge", "resolve"}:
            if not handoff_id:
                return {"status": "invalid_request", "reason": "handoff_id_required"}
            target_status = "acknowledged" if action == "acknowledge" else "resolved"
            return sc.update_work_handoff_status(
                handoff_id=handoff_id,
                status=target_status,
                note=note,
            )
        return {"status": "invalid_request", "reason": f"unknown_inbox_action:{action}"}

    def manage_my_methods(
        action: str,
        text: str = "",
        card_type: str = "",
        local_resource_id: str = "",
        canonical_resource_id: str = "",
        command_id: str = "",
        expected_revision: int = 0,
        expected_content_hash: str = "",
        draft_card: dict[str, Any] | None = None,
        owner_user_id: str = "",
        limit: int = 8,
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        if action == "search":
            return sc.search_user_handbook(
                owner_user_id=owner_user_id,
                text=text,
                limit=limit,
            )
        if action == "status":
            if not command_id:
                return {"status": "invalid_request", "reason": "command_id_required"}
            return sc.get_user_knowledge_command_status(command_id)
        if action == "retry":
            if not command_id:
                return {"status": "invalid_request", "reason": "command_id_required"}
            return sc.retry_user_knowledge_command(command_id)

        op_map = {
            "draft": "teach",
            "teach": "teach",
            "edit": "correct",
            "correct": "correct",
            "review": "review",
            "confirm": "confirm",
            "revoke": "revoke",
            "delete": "delete",
        }
        operation = op_map.get(action)
        if operation is None:
            return {"status": "invalid_request", "reason": f"unknown_method_action:{action}"}

        target_kind = ""
        if canonical_resource_id:
            target_kind = "canonical_generated_asset"
        elif local_resource_id:
            target_kind = "local_generated_asset"

        return sc.manage_user_knowledge(
            command_id.strip() or f"uk-{uuid4().hex[:12]}",
            operation,
            target_identity_kind=target_kind,
            local_resource_id=local_resource_id,
            canonical_resource_id=canonical_resource_id,
            requested_resource_type=card_type,
            expected_revision=expected_revision,
            expected_content_hash=expected_content_hash,
            structured_patch_or_owner_text=text,
            draft_card=draft_card,
        )

    def query_project_progress(
        workspace_path: str = ".",
        query: str = "",
        limit: int = 12,
        selector: dict[str, Any] | None = None,
        operation: str = "summary",
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        if selector:
            return sc.read_public_project_work_item(
                selector,
                workspace_path,
                operation=operation,
                query=query or None,
            )
        return sc.get_public_project_work_context(
            workspace_path,
            query=query or None,
            limit=limit,
            filters=filters,
        )

    def update_project_progress(
        action: str,
        workspace_path: str = ".",
        target_selector: dict[str, Any] | None = None,
        observed_stage: str = "",
        progress_delta: str = "",
        blockers: list[str] | None = None,
        next_actions: list[str] | None = None,
        completion_claim: bool = False,
        expected_revision: int = 0,
        verification_action: str = "submit",
        check_results: list[dict[str, Any]] | None = None,
        participation_mode: str = "",
        confirmed_by_user: bool = False,
        dry_run: bool = False,
        catalog_changes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        if action == "contribute":
            if not target_selector:
                return {"status": "invalid_request", "reason": "target_selector_required"}
            return sc.submit_public_project_work_contribution(
                submission_target_selector=target_selector,
                workspace_path=workspace_path,
                observed_stage=observed_stage,
                progress_delta=progress_delta,
                blockers=blockers,
                next_actions=next_actions,
                completion_claim=completion_claim,
            )
        if action == "verify":
            if not target_selector:
                return {"status": "invalid_request", "reason": "target_selector_required"}
            return sc.submit_public_project_work_verification(
                action=verification_action,
                submission_target_selector=target_selector,
                expected_verification_revision=expected_revision,
                workspace_path=workspace_path,
                check_results=check_results,
            )
        if action == "participate":
            return sc.set_public_project_work_participation(
                target_mode=participation_mode or "active",
                workspace_path=workspace_path,
                dry_run=dry_run,
                confirmed_by_user=confirmed_by_user,
            )
        if action == "apply_catalog":
            changes = dict(catalog_changes or {})
            return sc.apply_public_project_work_catalog(
                workspace_path=workspace_path,
                expected_catalog_revision=expected_revision,
                confirmed_by_user=confirmed_by_user,
                dry_run=dry_run,
                workstream_creates=changes.get("workstream_creates"),
                workstream_updates=changes.get("workstream_updates"),
                feature_creates=changes.get("feature_creates"),
                feature_updates=changes.get("feature_updates"),
                work_package_creates=changes.get("work_package_creates"),
                work_package_updates=changes.get("work_package_updates"),
                proposal_acceptances=changes.get("proposal_acceptances"),
                proposal_rejections=changes.get("proposal_rejections"),
            )
        return {"status": "invalid_request", "reason": f"unknown_progress_action:{action}"}

    def get_module_brief(
        workspace_path: str = ".",
        module_or_topic: str = "",
        include_methods: bool = True,
        max_tokens: int = 3000,
    ) -> dict[str, Any]:
        return sidecar_getter().get_module_brief(
            workspace_path=workspace_path,
            module_or_topic=module_or_topic,
            include_methods=include_methods,
            max_tokens=max_tokens,
        )

    def review_conflicts(
        action: str = "check",
        workspace_path: str = ".",
        target_files: list[str] | None = None,
        peers: list[str] | None = None,
        exchange_mode: str = "auto",
        goal: str = "",
        review_id: str = "",
        wait_seconds: int = 30,
        include_related_repos: bool = True,
        include_stale: bool = False,
        force_fanout: bool = False,
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        act = str(action or "check").strip().casefold()
        if act == "check":
            return sc.check_conflicts(
                workspace_path=workspace_path,
                target_files=list(target_files or []) or None,
                include_related_repos=include_related_repos,
                include_stale=include_stale,
            )
        if act == "review":
            return sc.review_conflicts(
                workspace_path=workspace_path,
                target_files=list(target_files or []) or None,
                peers=list(peers or []) or None,
                exchange_mode=exchange_mode,
                goal=goal,
                wait_seconds=float(wait_seconds),
                include_related_repos=include_related_repos,
                include_stale=include_stale,
                force_fanout=force_fanout,
                trigger_source="ai",
            )
        if act == "status":
            if not str(review_id or "").strip():
                return {"status": "invalid_request", "reason": "review_id_required"}
            return sc.get_conflict_review_status(review_id)
        return {"status": "invalid_request", "reason": f"unknown_conflict_action:{action}"}

    registry: dict[str, Callable[..., dict[str, Any]]] = {
        "shared_context_setup": shared_context_setup,
        "consult_context": consult_context,
        "read_context": read_context,
        "manage_context_access": manage_context_access,
        "handoff_work_intent": handoff_work_intent,
        "inbox_work_intents": inbox_work_intents,
        "manage_my_methods": manage_my_methods,
        "query_project_progress": query_project_progress,
        "update_project_progress": update_project_progress,
        "get_module_brief": get_module_brief,
        "review_conflicts": review_conflicts,
    }

    descriptions: dict[str, str] = {
        "shared_context_setup": "Check readiness, setup identity (gz####), enable workspace sharing, adjust permissions, promote a public project, or route an @shared-context control command.",
        "consult_context": "Unified governed context consultation and completion check across project_rules, design_history, work_state, and team_methods. Session tickets and plan->verify are managed automatically.",
        "read_context": "Read an authorized resource by summary, search, line_range, full_text, context pack, or design member.",
        "manage_context_access": "Request read access to a team resource, mute/unmute notices, or pause/close an active Professional Lens in the current session.",
        "handoff_work_intent": "Create, deliver, broadcast to all project members, or list eligible recipients for a teammate task or human message. Before calling, verify what the recipient should DO is clear (review/commit edits, take over dev/fix, query/run on their machine/AI, or FYI-only 'notify'): infer directly from context without asking when already obvious; if the user only says '发给xxx' and intent is ambiguous, ask one brief clarifying question first instead of guessing. Use action='broadcast' (or broadcast=true) to group-send excluding self; MUST set collaboration_mode='notify' for pure human-readable messages/updates.",
        "inbox_work_intents": "List incoming/draft/reply intents, read details or thread, reply back, or mark acknowledged/resolved.",
        "manage_my_methods": "Search shared methods or manage your own method cards (draft, edit, review, confirm, revoke, delete, status, retry).",
        "query_project_progress": "Query public project workstreams, features, work packages, dependencies, blockers, and verification state.",
        "update_project_progress": "Submit work progress contributions, verification results, participation settings, or confirmed catalog updates.",
        "get_module_brief": "Build a one-shot Module Onboarding Brief aggregating rules, design evolution, open blockers/verifications, and relevant shared methods.",
        "review_conflicts": "Check teammate Git WIP file overlaps (check), run bundled patch/AI pre-review (review), or poll results (status).",
    }

    schemas: dict[str, dict[str, Any]] = {
        "shared_context_setup": _schema(
            {
                "action": _str(
                    "Setup action.",
                    default="status",
                    enum=["status", "setup_identity", "enable_workspace", "set_permissions", "promote_public_project", "route_command"],
                ),
                "workspace_path": _str("Project absolute path.", default="."),
                "user_id": _str("Member ID (gz####).", default=""),
                "display_name": _str("Member or project display name.", default=""),
                "job_title": _str("Member job title.", default=""),
                "team_id": _str("Team ID.", default=""),
                "project_id": _str("Public project ID.", default=""),
                "preset": _str("Permission preset.", default="unchanged", enum=["unchanged", "default", "local_only", "strict_private", "team_sharing_off", "team_sharing_on"]),
                "command_text": _str("Full @shared-context command.", default=""),
                "confirmed_by_user": _bool("Explicit user confirmation.", default=False),
                "dry_run": _bool("Preview without writing.", default=False),
                "options": _obj("Extra permission/setup flags."),
            }
        ),
        "consult_context": _schema(
            {
                "goal": _str("Current task goal or governed question."),
                "workspace_path": _str("Project absolute path.", default="."),
                "domains": _str_list("Target domains.", enum=["project_rules", "design_history", "work_state", "team_methods"]),
                "mode": _str("Consultation mode.", default="consult", enum=["consult", "plan", "replan", "verify"]),
                "member_id": _str("Teammate gz#### for team_methods.", default=""),
                "focus": _str("Named Design object or method title/topic.", default=""),
                "design_subjects": _str_list("Explicit governed Design names."),
                "output_use": _str("Intended output use.", default="explanation", enum=sorted(ASSIST_OUTPUT_USES)),
                "completion_claims": _str_list("Claims to verify when mode='verify'."),
                "files": _str_list("Relevant file paths."),
                "modules": _str_list("Relevant module names."),
                "features": _str_list("Relevant feature names."),
                "session_key": _str("Session ticket key.", default="default"),
                "fresh": _bool("Reset cached session ticket.", default=False),
                "activate_lens": _bool("Activate persistent Professional Lens.", default=False),
                "exact_method_title": _bool("Treat focus as exact method title.", default=False),
                "exhaustive": _bool("Request exhaustive enumeration.", default=False),
            },
            ["goal"],
        ),
        "read_context": _schema(
            {
                "resource_id": _str("Resource ID.", default=""),
                "workspace_path": _str("Project absolute path.", default="."),
                "operation": _str("Read mode.", default="summary", enum=["summary", "search", "line_range", "full_text", "pack", "member"]),
                "query": _str("Search text for operation='search'.", default=""),
                "start_line": _int("1-based start line.", default=1, minimum=1),
                "line_count": _int("Max lines to read.", default=80, minimum=1, maximum=500),
                "max_results": _int("Max search hits.", default=20, minimum=1, maximum=100),
                "max_tokens": _int("Pack token budget.", default=6000, minimum=500, maximum=50000),
                "resource_ids": _str_list("Resource IDs for operation='pack'."),
                "selector": _obj("Exact selector from search/consult."),
                "exact_selectors": {"type": "array", "items": _obj(), "default": []},
                "assist_source": _obj("Source read handle from consult_context."),
                "member_canonical_view_id": _str("Design member view ID.", default=""),
                "task": _str("Task heading for pack.", default="当前任务"),
            }
        ),
        "manage_context_access": _schema(
            {
                "action": _str("Access or attention action.", enum=["request_access", "mute", "unmute", "pause_lens", "close_lens"]),
                "workspace_path": _str("Project absolute path.", default="."),
                "resource_id": _str("Target resource ID.", default=""),
                "reason": _str("Access request reason.", default=""),
                "session_key": _str("Session ticket key.", default="default"),
                "member_id": _str("Lens owner gz####.", default=""),
                "focus": _str("Active lens title.", default=""),
                "notice_key": _str("Notice key to mute.", default=""),
            },
            ["action"],
        ),
        "handoff_work_intent": _schema(
            {
                "action": _str("Intent action ('broadcast' group-sends to all other project members; 'list_recipients' lists them).", default="create", enum=["create", "update", "handoff", "broadcast", "list_recipients"]),
                "workspace_path": _str("Project absolute path.", default="."),
                "intent_type": _str("Intent type (use 'general_intent' for messages, notes, or open-ended requests).", default="general_intent", enum=["bug_diagnosis", "experience_optimization", "new_feature_design", "feasibility_validation", "general_intent"]),
                "collaboration_mode": _str("Choose explicitly: 'notify'=FYI/chat/summary for human reading only (no AI run); 'handoff'=task for teammate to act on (e.g. review & commit edits, take over dev/fix); 'quick_query'=one-shot lookup on teammate's machine/AI; 'collaborate'=teammate AI task needing reply/back-and-forth.", default="handoff", enum=["handoff", "quick_query", "collaborate", "notify"]),
                "thread_id": _str("Existing thread ID for follow-up.", default=""),
                "title": _str("Concise title.", default=""),
                "problem": _str("Problem statement (optional for general_intent/notify).", default=""),
                "goal": _str("Clear purpose/expected outcome for recipient. Infer from context when obvious; if user only said '发给xxx' and intent is unclear, clarify with user before calling.", default=""),
                "message": _str("Main body text for general_intent or notify (preserves line breaks in notify).", default=""),
                "next_action": _str("Explicit action expected from recipient (e.g. review & commit my changes, take over bug/feature dev, inspect local file/config and reply). Spell out concretely unless collaboration_mode='notify'.", default=""),
                "confirmed_facts": _str_list("Observed facts."),
                "open_questions": _str_list("Open questions."),
                "acceptance_criteria": _str_list("Acceptance criteria."),
                "recipients": _str_list("Recipient gz#### IDs, display names, or 'all' to broadcast."),
                "broadcast": _bool("Group-send to all eligible project members (excluding yourself).", default=False),
                "exclude_recipients": _str_list("Optional gz#### IDs or display names to exclude when broadcasting."),
                "intent_id": _str("Existing intent ID.", default=""),
                "expected_revision": _int("Current revision.", default=0, minimum=0),
                "demo_paths": _str_list("Local demo/screenshot paths."),
                "confirmed_by_user": _bool("Explicit user confirmation.", default=False),
                "command_id": _str("Optional idempotency ID.", default=""),
                "extra_intent": _obj("Optional extra sections/fields."),
            }
        ),
        "inbox_work_intents": _schema(
            {
                "action": _str("Inbox action.", default="list", enum=["list", "read", "thread", "reply", "acknowledge", "resolve"]),
                "direction": _str("List direction.", default="incoming", enum=["incoming", "drafts", "replies"]),
                "handoff_id": _str("Handoff ID.", default=""),
                "thread_id": _str("Thread ID.", default=""),
                "intent_id": _str("Local draft intent ID.", default=""),
                "media_id": _str("Optional media ID.", default=""),
                "note": _str("Note or short reply summary.", default=""),
                "summary": _str("Reply summary.", default=""),
                "details": _str("Detailed reply body.", default=""),
                "status_hint": _str("Reply status.", default="replied", enum=["replied", "needs_followup", "resolved", "declined"]),
                "limit": _int("Max items.", default=20, minimum=1, maximum=50),
            }
        ),
        "manage_my_methods": _schema(
            {
                "action": _str("Method action.", enum=["search", "draft", "edit", "review", "confirm", "revoke", "delete", "status", "retry"]),
                "text": _str("Search query or owner text.", default=""),
                "card_type": _str("Method card type.", default="", enum=["", "user_lexicon_entry", "user_judgment_lens", "user_method_playbook", "user_collaboration_protocol"]),
                "local_resource_id": _str("Local card ID.", default=""),
                "canonical_resource_id": _str("Canonical card ID.", default=""),
                "command_id": _str("Command ID for status/retry.", default=""),
                "expected_revision": _int("Expected revision.", default=0, minimum=0),
                "expected_content_hash": _str("Expected content hash.", default=""),
                "draft_card": _obj("Structured card payload."),
                "owner_user_id": _str("Target member gz#### for search.", default=""),
                "limit": _int("Max search hits.", default=8, minimum=1, maximum=30),
            },
            ["action"],
        ),
        "query_project_progress": _schema(
            {
                "workspace_path": _str("Project absolute path.", default="."),
                "query": _str("Search or focus query.", default=""),
                "limit": _int("Max items.", default=12, minimum=1, maximum=50),
                "selector": _obj("Exact work-item selector to read."),
                "operation": _str("Item read op.", default="summary", enum=["summary", "search", "line_range", "full_text"]),
                "filters": _obj("Optional status/kind filters."),
            }
        ),
        "update_project_progress": _schema(
            {
                "action": _str("Progress write action.", enum=["contribute", "verify", "participate", "apply_catalog"]),
                "workspace_path": _str("Project absolute path.", default="."),
                "target_selector": _obj("Submission target selector."),
                "observed_stage": _str("Observed stage.", default=""),
                "progress_delta": _str("Progress summary.", default=""),
                "blockers": _str_list("Reported blockers."),
                "next_actions": _str_list("Next actions."),
                "completion_claim": _bool("Claim completion.", default=False),
                "expected_revision": _int("Expected verification/catalog revision.", default=0, minimum=0),
                "verification_action": _str("Verification action.", default="submit"),
                "check_results": {"type": "array", "items": _obj(), "default": []},
                "participation_mode": _str("Participation mode.", default=""),
                "confirmed_by_user": _bool("Explicit user confirmation.", default=False),
                "dry_run": _bool("Preview without writing.", default=False),
                "catalog_changes": _obj("Catalog create/update batches."),
            },
            ["action"],
        ),
        "get_module_brief": _schema(
            {
                "workspace_path": _str("Project absolute path.", default="."),
                "module_or_topic": _str("Module name, feature, or topic.", default=""),
                "include_methods": _bool("Include relevant shared methods.", default=True),
                "max_tokens": _int("Approximate brief token budget.", default=3000, minimum=300, maximum=12000),
            }
        ),
        "review_conflicts": _schema(
            {
                "action": _str("Action.", default="check", enum=["check", "review", "status"]),
                "workspace_path": _str("Repo path.", default="."),
                "target_files": _str_list("Target files."),
                "peers": _str_list("Peer IDs/names."),
                "exchange_mode": _str("Mode.", default="auto", enum=["auto", "patch", "ask_ai"]),
                "goal": _str("Edit goal.", default=""),
                "review_id": _str("Review ID.", default=""),
                "wait_seconds": _int("Wait sec.", default=30, minimum=0, maximum=120),
                "include_related_repos": _bool("All enabled repos.", default=True),
                "include_stale": _bool("Include stale.", default=False),
                "force_fanout": _bool("Force fanout.", default=False),
            }
        ),
    }

    annotations: dict[str, dict[str, bool]] = {
        "shared_context_setup": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "consult_context": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "read_context": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "manage_context_access": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "handoff_work_intent": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "inbox_work_intents": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "manage_my_methods": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "query_project_progress": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "update_project_progress": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "get_module_brief": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "review_conflicts": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    }

    return registry, descriptions, schemas, annotations
