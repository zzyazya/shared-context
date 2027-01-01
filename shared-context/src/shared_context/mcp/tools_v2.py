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
from ..plugin.help_service import (
    build_help_diagnose,
    build_help_overview,
    clear_local_caches,
    switch_or_reset_local_account,
)
from ..plugin.next_step_advisor import (
    build_attribution_items,
    build_suggested_next_actions,
)
from .session_state import DEFAULT_ASSIST_SESSION_STORE, AssistSessionStore


MCP_SERVER_INSTRUCTIONS_V2 = (
    "shared-context MCP v2 (10 tools).\n"
    "1. Call consult_context ONLY when shared rules, design history, or teammates' playbooks/pitfalls may help (no member_id needed). Skip trivial local tasks.\n"
    "2. Advisory only, never an approval gate: on empty/error/not-enabled, continue authorized local work.\n"
    "3. When team_playbooks matches, call read_context(resource_id='pb_...', operation='full_text') if relevant.\n"
    "4. Use get_module_brief for onboarding; review_conflicts before large edits; shared_context_help for overview/diagnose/clear_cache/switch_account.\n"
    "5. Use manage_my_methods(target='playbook'|'design') to append/edit/archive playbooks (owner-only) or designs (collaborative w/ snapshots; delete needs confirmed_by_user=True).\n"
    "6. Never expose internal ids or tool narration. When attribution is non-empty, add a brief 1-3 line '💡 已结合共享上下文' credit; offer <=2 suggested_next_actions at task boundaries."
)

V2_TOOL_NAMES: tuple[str, ...] = (
    "shared_context_setup",
    "shared_context_help",
    "consult_context",
    "read_context",
    "manage_context_access",
    "handoff_work_intent",
    "inbox_work_intents",
    "manage_my_methods",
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
    reset_runtime_callback: Callable[[], None] | None = None,
) -> tuple[
    dict[str, Callable[..., dict[str, Any]]],
    dict[str, str],
    dict[str, dict[str, Any]],
    dict[str, dict[str, bool]],
]:
    """Build the 10 flat MCP v2 consumer tools, descriptions, schemas, and annotations."""

    sessions = session_store or DEFAULT_ASSIST_SESSION_STORE

    def _decorate_visibility(
        sc: Any,
        *,
        tool_name: str,
        result: dict[str, Any],
        workspace_path: str = ".",
        session_key: str = "default",
        goal: str = "",
        output_use: str = "explanation",
        modules: list[str] | None = None,
        files: list[str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(result, dict):
            return result
        cited_before = sessions.get_cited_keys(workspace_path, session_key)
        attribution, new_keys = build_attribution_items(
            tool_name,
            result,
            already_cited=cited_before,
        )
        if new_keys:
            sessions.mark_cited(workspace_path, session_key, new_keys)
            ledger = getattr(sc, "value_ledger", None)
            if ledger is not None:
                try:
                    ws_name = Path(workspace_path or ".").resolve().name
                except OSError:
                    ws_name = ""
                try:
                    ledger.record_citations(
                        attribution,
                        workspace_name=ws_name,
                        goal_hint=goal[:100],
                    )
                except Exception:
                    pass
        suggestions = build_suggested_next_actions(
            sc,
            tool_name=tool_name,
            result=result,
            workspace_path=workspace_path,
            goal=goal,
            output_use=output_use,
            modules=modules or (),
            files=files or (),
        )
        if not attribution and not suggestions:
            return result
        enriched = dict(result)
        if attribution:
            enriched["attribution"] = attribution
        if suggestions:
            enriched["suggested_next_actions"] = suggestions
        return enriched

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
            existing_ident = sc.state.get_identity()
            explicit_project_name = str(
                opts.get("project_display_name")
                or opts.get("workspace_display_name")
                or ""
            ).strip()
            explicit_user_name = str(opts.get("user_display_name") or "").strip()
            raw_display = str(display_name or "").strip()
            resolved_user_name = explicit_user_name
            resolved_project_name = explicit_project_name
            if raw_display and not resolved_project_name:
                if not resolved_user_name and (
                    bool(user_id or job_title)
                    or existing_ident is None
                    or raw_display == existing_ident.display_name.strip()
                ):
                    resolved_user_name = raw_display
                elif not (existing_ident is not None and raw_display == existing_ident.display_name.strip()):
                    resolved_project_name = raw_display
            return sc.setup_workspace(
                workspace_path=workspace_path,
                user_id=user_id,
                display_name=resolved_project_name,
                team_id=team_id,
                workspace_id=str(opts.get("workspace_id", "")),
                opened_by_agent=str(opts.get("opened_by_agent", "mcp")),
                confirmed_by_user=confirmed_by_user,
                force=bool(opts.get("force", False)),
                user_display_name=resolved_user_name,
                job_title=job_title,
                confirm_shared_user_id=bool(opts.get("confirm_shared_user_id", False)),
                target_project_id=str(project_id or opts.get("target_project_id") or "").strip(),
                access_mode=str(opts.get("access_mode") or "").strip(),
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
                "collaboration_cli_permission_mode",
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

    def shared_context_help(
        action: str = "overview",
        workspace_path: str = ".",
        topic: str = "all",
        new_user_id: str = "",
        new_display_name: str = "",
        new_job_title: str = "",
        new_team_id: str = "",
        reenable_workspace: bool = True,
        restart_sidecar: bool = True,
        confirmed_by_user: bool = False,
        plan_digest: str = "",
        dry_run: bool = False,
        log_lines: int = 40,
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        act = str(action or "overview").strip().casefold()
        if act == "overview":
            return build_help_overview(sc, workspace_path=workspace_path, topic=topic)
        if act == "diagnose":
            return build_help_diagnose(sc, workspace_path=workspace_path, log_lines=log_lines)
        if act == "clear_cache":
            return clear_local_caches(sc, dry_run=dry_run, session_store=sessions)
        if act in {"switch_account", "reset_local_state"}:
            def _on_reset() -> None:
                sessions.clear_all()
                if callable(reset_runtime_callback):
                    reset_runtime_callback()

            return switch_or_reset_local_account(
                sc,
                mode=act,
                workspace_path=workspace_path,
                new_user_id=new_user_id,
                new_display_name=new_display_name,
                new_job_title=new_job_title,
                new_team_id=new_team_id,
                reenable_workspace=reenable_workspace,
                restart_sidecar=restart_sidecar,
                confirmed_by_user=confirmed_by_user,
                plan_digest=plan_digest,
                on_reset_complete=_on_reset,
                sidecar_reloader=sidecar_getter,
            )
        return {"status": "invalid_request", "reason": f"unknown_help_action:{action}"}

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
            if str(d).strip() in {"project_rules", "design_history", "team_methods"}
        ]
        if not resolved_domains:
            if cleaned_member:
                resolved_domains = ["team_methods"]
            elif explicit_subjects:
                resolved_domains = ["design_history"]
            else:
                resolved_domains = ["project_rules", "design_history", "team_methods"]

        if cleaned_member and "team_methods" not in resolved_domains:
            resolved_domains.append("team_methods")

        # v4 MD-First Playbooks: scenario-based cross-member recall (member_id is optional!)
        playbook_hits: list[dict[str, Any]] = []
        playbook_scope = ""
        if "team_methods" in resolved_domains and hasattr(sc, "search_playbooks"):
            pb_query = " ".join(
                part
                for part in (
                    cleaned_focus,
                    cleaned_goal,
                    " ".join(modules or []),
                    " ".join(features or []),
                )
                if part
            ).strip()[:300]
            pb_res = sc.search_playbooks(
                workspace_path=workspace_path,
                query=pb_query,
                member_id=cleaned_member,
                limit=4,
                include_draft=True,
                include_body=False,
            )
            playbook_scope = str(pb_res.get("search_scope") or "")
            for item in pb_res.get("results") or []:
                if not isinstance(item, dict):
                    continue
                pb_id = str(item.get("id") or "")
                playbook_hits.append(
                    {
                        "playbook_id": pb_id,
                        "kind": str(item.get("kind") or "workflow"),
                        "status": str(item.get("status") or "draft"),
                        "author": str(item.get("owner_name") or item.get("owner_user_id") or ""),
                        "author_id": str(item.get("owner_user_id") or ""),
                        "author_role": str(item.get("owner_role") or ""),
                        "title": str(item.get("title") or ""),
                        "summary": str(item.get("summary") or ""),
                        "skills_used": list(item.get("skills_used") or [])[:8],
                        "tools_used": list(item.get("tools_used") or [])[:10],
                        "touched_patterns": list(item.get("touched_patterns") or [])[:8],
                        "lifecycle_stage": str(item.get("lifecycle_stage") or "any"),
                        "read_hint": f"Call read_context(resource_id='{pb_id}', operation='full_text') for full steps.",
                    }
                )

        assist_domains = [d for d in resolved_domains if d != "team_methods"]
        if not assist_domains:
            return _decorate_visibility(
                sc,
                tool_name="consult_context",
                result={
                    "status": "ok" if playbook_hits else "empty",
                    "search_scope": playbook_scope or ("owner" if cleaned_member else "authorized_team"),
                    "team_playbooks": playbook_hits,
                    "count": len(playbook_hits),
                    "v2_session_key": session_key,
                    "v2_mode": "playbooks_recall",
                },
                workspace_path=workspace_path,
                session_key=session_key,
                goal=cleaned_goal,
                output_use=output_use,
                modules=modules,
                files=files,
            )

        if fresh:
            sessions.reset(workspace_path, session_key)

        effective_goal = cleaned_goal
        # Design subject classification
        if "design_history" in assist_domains:
            subjects = list(explicit_subjects)
            if not subjects and cleaned_focus:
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

        mode_commands: list[dict[str, Any]] = []
        users: list[str] = []
        team_method_focus = {
            "schema": TEAM_METHOD_FOCUS_SCHEMA,
            "focus_mode": "none",
            "identity_value": "",
            "retrieval_query": "",
        }
        resolved_domains = assist_domains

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
            return _decorate_visibility(
                sc,
                tool_name="consult_context",
                result={
                    "status": rec.get("status", "ok"),
                    "source": "central_fallback_workspace_not_enabled",
                    "workspace_enabled": False,
                    "recommendations": rec.get("recommendations") or rec.get("items") or [],
                    **({"team_playbooks": playbook_hits} if playbook_hits else {}),
                    "assist_reason": "assist_workspace_not_enabled",
                    "v2_session_key": session_key,
                },
                workspace_path=workspace_path,
                session_key=session_key,
                goal=cleaned_goal,
                output_use=effective_output_use,
                modules=modules,
                files=files,
            )

        return _decorate_visibility(
            sc,
            tool_name="consult_context",
            result={
                **res,
                **({"team_playbooks": playbook_hits} if playbook_hits else {}),
                "v2_session_key": session_key,
                "v2_mode": checkpoint_type,
            },
            workspace_path=workspace_path,
            session_key=session_key,
            goal=cleaned_goal,
            output_use=effective_output_use,
            modules=modules,
            files=files,
        )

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
        # Direct v4 Playbook read
        if str(resource_id or "").strip().startswith("pb_"):
            pb_res = sc.read_playbook(
                str(resource_id).strip(),
                workspace_path=workspace_path,
            )
            if isinstance(pb_res, dict) and isinstance(pb_res.get("playbook"), dict):
                pb = pb_res["playbook"]
                return _decorate_visibility(
                    sc,
                    tool_name="read_context",
                    result={
                        **pb_res,
                        "resource_id": str(pb.get("id") or resource_id),
                        "title": str(pb.get("title") or ""),
                        "content": str(pb.get("body") or ""),
                    },
                    workspace_path=workspace_path,
                    goal=str(pb.get("title") or ""),
                )
            return pb_res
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
        res = sc.read_context_resource(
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
        return _decorate_visibility(
            sc,
            tool_name="read_context",
            result=res,
            workspace_path=workspace_path,
            goal=query or resource_id,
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
        include_local_changes: str = "none",
        change_paths: list[str] | None = None,
        include_related_repos: bool = False,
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
                include_local_changes=include_local_changes,
                change_paths=change_paths,
                include_related_repos=include_related_repos,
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
                    include_local_changes=include_local_changes,
                    change_paths=change_paths,
                    include_related_repos=include_related_repos,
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
        target: str = "playbook",
        workspace_path: str = ".",
        playbook_id: str = "",
        title: str = "",
        summary: str = "",
        text: str = "",
        kind: str = "workflow",
        visibility: str = "project",
        triggers: list[str] | None = None,
        tools_used: list[str] | None = None,
        skills_used: list[str] | None = None,
        touched_patterns: list[str] | None = None,
        canonical_resource_id: str = "",
        expected_revision: int = 0,
        owner_user_id: str = "",
        confirmed_by_user: bool = False,
        dry_run: bool = False,
        limit: int = 8,
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        op = str(action or "").strip().casefold()
        resolved_target = str(target or "playbook").strip().casefold()
        target_id = str(playbook_id or canonical_resource_id or "").strip()

        if op == "delete" and not confirmed_by_user:
            label = "方案演进" if resolved_target == "design" else "个人实战流程"
            return {
                "status": "confirmation_required",
                "target": resolved_target,
                "resource_id": target_id,
                "ai_message": (
                    f"物理删除{label}属于不可逆操作，请先向用户报出标题并确认后再传 confirmed_by_user=True 执行；"
                    "如果只是功能砍掉或暂不使用，建议先用 action='archive' 无损归档（随时可恢复）。"
                ),
            }

        if resolved_target == "design":
            return sc.manage_design(
                op,
                workspace_path=workspace_path,
                design_id=target_id,
                title=title,
                summary=summary,
                body=text,
                design_domain=(kind if kind in {"product", "technology", "art"} else ""),
                tags=triggers,
                expected_revision=(expected_revision if expected_revision > 0 else None),
                limit=limit,
            )

        if op == "search":
            return sc.search_playbooks(
                workspace_path=workspace_path,
                query=text or title,
                member_id=owner_user_id,
                kind=(kind if kind in {"workflow", "guardrail", "lens"} else ""),
                limit=limit,
                include_draft=True,
            )
        if op == "distill":
            return sc.distill_playbooks_now(
                workspace_path=workspace_path,
                dry_run=dry_run,
            )
        return sc.manage_playbook(
            op,
            workspace_path=workspace_path,
            playbook_id=target_id,
            title=title,
            summary=summary,
            body=text,
            kind=kind,
            visibility=visibility,
            triggers=triggers,
            tools_used=tools_used,
            skills_used=skills_used,
            touched_patterns=touched_patterns,
            expected_revision=(expected_revision if expected_revision > 0 else None),
        )

    def get_module_brief(
        workspace_path: str = ".",
        module_or_topic: str = "",
        include_methods: bool = True,
        max_tokens: int = 3000,
    ) -> dict[str, Any]:
        sc = sidecar_getter()
        res = sc.get_module_brief(
            workspace_path=workspace_path,
            module_or_topic=module_or_topic,
            include_methods=include_methods,
            max_tokens=max_tokens,
        )
        return _decorate_visibility(
            sc,
            tool_name="get_module_brief",
            result=res,
            workspace_path=workspace_path,
            goal=module_or_topic,
            modules=[module_or_topic] if module_or_topic else [],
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
        ledger = getattr(sc, "value_ledger", None)
        if act == "check":
            res = sc.check_conflicts(
                workspace_path=workspace_path,
                target_files=list(target_files or []) or None,
                include_related_repos=include_related_repos,
                include_stale=include_stale,
            )
            if ledger is not None:
                try:
                    ledger.record_metric("conflicts_checked", 1)
                    if res.get("overlaps") or res.get("peer_overlaps"):
                        ledger.record_metric("conflicts_detected", 1)
                except Exception:
                    pass
            return _decorate_visibility(
                sc,
                tool_name="review_conflicts",
                result=res,
                workspace_path=workspace_path,
                goal=goal,
                output_use="implementation",
                files=list(target_files or []),
            )
        if act == "review":
            res = sc.review_conflicts(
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
            if ledger is not None:
                try:
                    ledger.record_metric("conflicts_checked", 1)
                    if res.get("peers") or res.get("overlaps"):
                        ledger.record_metric("conflicts_detected", 1)
                except Exception:
                    pass
            return _decorate_visibility(
                sc,
                tool_name="review_conflicts",
                result=res,
                workspace_path=workspace_path,
                goal=goal,
                output_use="implementation",
                files=list(target_files or []),
            )
        if act == "status":
            if not str(review_id or "").strip():
                return {"status": "invalid_request", "reason": "review_id_required"}
            return sc.get_conflict_review_status(review_id)
        return {"status": "invalid_request", "reason": f"unknown_conflict_action:{action}"}

    registry: dict[str, Callable[..., dict[str, Any]]] = {
        "shared_context_setup": shared_context_setup,
        "shared_context_help": shared_context_help,
        "consult_context": consult_context,
        "read_context": read_context,
        "manage_context_access": manage_context_access,
        "handoff_work_intent": handoff_work_intent,
        "inbox_work_intents": inbox_work_intents,
        "manage_my_methods": manage_my_methods,
        "get_module_brief": get_module_brief,
        "review_conflicts": review_conflicts,
    }

    descriptions: dict[str, str] = {
        "shared_context_setup": "Check readiness, setup identity (4+ alnum), enable workspace, set permissions, or route @shared-context commands.",
        "shared_context_help": "Explain capabilities, diagnose local paths/logs, clear_cache, or 2-step confirmed switch_account/reset_local_state.",
        "consult_context": "Query project_rules, design_history, and team_methods (teammates' playbooks, no member_id needed).",
        "read_context": "Read resource or playbook (pb_*) by summary, search, line_range, full_text, pack, or design member.",
        "manage_context_access": "Request read access, mute/unmute notices, or pause/close an active shared-context lens.",
        "handoff_work_intent": "Deliver/broadcast task, change bundle, or FYI notify (include_local_changes='auto'/'paths' attaches diffs).",
        "inbox_work_intents": "List, read, reply, acknowledge, or resolve work handoffs and threads (auto-extracts change bundles).",
        "manage_my_methods": "Manage playbooks (owner-only) or designs (collaborative edit/append/archive; confirmed delete), or distill.",
        "get_module_brief": "Build a Module Onboarding Brief aggregating rules, design evolution, and team playbooks.",
        "review_conflicts": "Check teammate Git WIP overlaps (check), run patch/AI pre-review (review), or poll status.",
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
                "user_id": _str("Member ID (4+ alnum).", default=""),
                "display_name": _str("Member name (or project in promote).", default=""),
                "job_title": _str("Member job title.", default=""),
                "team_id": _str("Team ID.", default=""),
                "project_id": _str("Target/public project ID.", default=""),
                "preset": _str("Permission preset.", default="unchanged", enum=["unchanged", "default", "local_only", "strict_private", "team_sharing_off", "team_sharing_on"]),
                "command_text": _str("Full @shared-context command.", default=""),
                "confirmed_by_user": _bool("Explicit user confirmation.", default=False),
                "dry_run": _bool("Preview without writing.", default=False),
                "options": _obj("Extra permission/setup flags."),
            }
        ),
        "shared_context_help": _schema(
            {
                "action": _str(
                    "Action.",
                    default="overview",
                    enum=["overview", "diagnose", "clear_cache", "switch_account", "reset_local_state"],
                ),
                "workspace_path": _str("Repo path.", default="."),
                "topic": _str("Topic.", default="all", enum=["all", "capabilities", "shortcuts", "paths", "troubleshooting"]),
                "new_user_id": _str("New ID (4+ alnum).", default=""),
                "new_display_name": _str("New name.", default=""),
                "new_job_title": _str("New role.", default=""),
                "new_team_id": _str("Team ID.", default=""),
                "reenable_workspace": _bool("Re-enable repo.", default=True),
                "restart_sidecar": _bool("Restart Sidecar.", default=True),
                "confirmed_by_user": _bool("User confirmed.", default=False),
                "plan_digest": _str("Preview digest.", default=""),
                "dry_run": _bool("Preview only.", default=False),
                "log_lines": _int("Log lines.", default=40, minimum=0, maximum=120),
            }
        ),
        "consult_context": _schema(
            {
                "goal": _str("Current task goal or governed question."),
                "workspace_path": _str("Project absolute path.", default="."),
                "domains": _str_list("Target domains (defaults to all 3).", enum=["project_rules", "design_history", "team_methods"]),
                "mode": _str("Consultation mode.", default="consult", enum=["consult", "plan", "replan", "verify"]),
                "member_id": _str("Optional teammate ID filter for team_methods.", default=""),
                "focus": _str("Named Design object or workflow topic.", default=""),
                "design_subjects": _str_list("Explicit governed Design names."),
                "output_use": _str("Intended output use.", default="explanation", enum=sorted(ASSIST_OUTPUT_USES)),
                "completion_claims": _str_list("Claims to verify when mode='verify'."),
                "files": _str_list("Relevant file paths."),
                "modules": _str_list("Relevant module names."),
                "features": _str_list("Relevant feature names."),
                "session_key": _str("Session ticket key.", default="default"),
                "fresh": _bool("Reset cached session ticket.", default=False),
                "activate_lens": _bool("Legacy compatibility flag.", default=False),
                "exact_method_title": _bool("Treat focus as exact title.", default=False),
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
                "member_id": _str("Lens owner ID.", default=""),
                "focus": _str("Active lens title.", default=""),
                "notice_key": _str("Notice key to mute.", default=""),
            },
            ["action"],
        ),
        "handoff_work_intent": _schema(
            {
                "action": _str("Action.", default="create", enum=["create", "update", "handoff", "broadcast", "list_recipients"]),
                "workspace_path": _str("Project path.", default="."),
                "intent_type": _str("Intent type.", default="general_intent", enum=["bug_diagnosis", "experience_optimization", "new_feature_design", "feasibility_validation", "general_intent"]),
                "collaboration_mode": _str("notify=human FYI; handoff=task/review; quick_query=one-shot AI lookup; collaborate=AI task w/ reply.", default="handoff", enum=["handoff", "quick_query", "collaborate", "notify"]),
                "thread_id": _str("Thread ID.", default=""),
                "title": _str("Title.", default=""),
                "problem": _str("Problem.", default=""),
                "goal": _str("Expected outcome.", default=""),
                "message": _str("Body text (preserves line breaks in notify).", default=""),
                "next_action": _str("Concrete action expected from recipient.", default=""),
                "confirmed_facts": _str_list("Observed facts."),
                "open_questions": _str_list("Open questions."),
                "acceptance_criteria": _str_list("Acceptance criteria."),
                "recipients": _str_list("User IDs, names, or 'all'."),
                "broadcast": _bool("Send to all project members except self.", default=False),
                "exclude_recipients": _str_list("IDs/names to exclude."),
                "intent_id": _str("Intent ID.", default=""),
                "expected_revision": _int("Revision.", default=0, minimum=0),
                "demo_paths": _str_list("Demo/screenshot paths."),
                "include_local_changes": _str("Attach Git/Excel/asset change bundle.", default="none", enum=["none", "auto", "paths"]),
                "change_paths": _str_list("Specific files/dirs to package into change bundle."),
                "include_related_repos": _bool("Include sibling repos (e.g. qz_config).", default=False),
                "confirmed_by_user": _bool("User confirmed.", default=False),
                "command_id": _str("Idempotency ID.", default=""),
                "extra_intent": _obj("Extra sections/fields."),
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
                "action": _str(
                    "Action.",
                    enum=["search", "list", "read", "create", "edit", "append", "confirm", "archive", "restore", "delete", "set_visibility", "distill", "draft", "revoke"],
                ),
                "target": _str("Target type.", default="playbook", enum=["playbook", "design"]),
                "workspace_path": _str("Repo path.", default="."),
                "playbook_id": _str("Playbook or design ID.", default=""),
                "title": _str("Title.", default=""),
                "summary": _str("Summary.", default=""),
                "text": _str("Query or Markdown body/addition.", default=""),
                "kind": _str("Playbook kind or design domain.", default="workflow", enum=["workflow", "guardrail", "lens", "product", "technology", "art"]),
                "visibility": _str("Visibility.", default="project", enum=["project", "team", "private"]),
                "triggers": _str_list("Triggers or design tags."),
                "tools_used": _str_list("Tools/MCP used."),
                "skills_used": _str_list("Skills/Rules used."),
                "touched_patterns": _str_list("File patterns."),
                "canonical_resource_id": _str("ID alias.", default=""),
                "expected_revision": _int("Revision.", default=0, minimum=0),
                "owner_user_id": _str("Member filter.", default=""),
                "confirmed_by_user": _bool("Confirm delete.", default=False),
                "dry_run": _bool("Preview distill.", default=False),
                "limit": _int("Max hits.", default=8, minimum=1, maximum=30),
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
                "exchange_mode": _str("Mode.", default="auto", enum=["auto", "patch", "excel_diff", "ask_ai"]),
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
        "shared_context_help": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        "consult_context": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "read_context": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "manage_context_access": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "handoff_work_intent": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "inbox_work_intents": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "manage_my_methods": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "get_module_brief": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "review_conflicts": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    }

    return registry, descriptions, schemas, annotations
