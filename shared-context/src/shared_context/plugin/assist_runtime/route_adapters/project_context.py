from __future__ import annotations

from dataclasses import replace
from typing import Any, Mapping

from shared_context.contracts.utils import stable_id
from shared_context.plugin.recommendation import candidate_relevance_score

from ..application.contracts import CheckpointDeclaration
from ..application.recall_query import compose_declaration_search_query
from ..application.verification_sweep import (
    pending_sweep_targets_for_route,
)
from ..domain.consumption_envelope import (
    ActionGuidance,
    ConsumptionEnvelope,
    EvidenceClaimsPayload,
)
from ..domain.mode_instance import (
    ModeInstance,
    ModeTargets,
    ProjectContextGuardModePayload,
)
from ..domain.verification_outcome import (
    VerificationOutcome,
    merge_verification_outcomes,
)
from ..ports.consumption import ExactReadPort
from ..profiles.consumption_profiles import PROJECT_CONTEXT_PROFILE
from .base import (
    AdapterInput,
    AdapterResult,
    BaseRouteAdapter,
    MatchResult,
    VerificationSweepAdvance,
)
from .shared import (
    applies_to,
    AUTHORITATIVE_READ_STATUSES,
    authority_permission_signal,
    authority_result_terminal,
    authoritative_read_outcome,
    binding_source_applicability,
    candidate_applicability,
    candidate_covers_declaration_scope,
    candidate_claim_semantics,
    candidate_kind,
    candidate_route,
    candidate_selector,
    candidate_string_values,
    candidate_title,
    capability_for,
    exact_selector_already_known,
    existing_binding_for_candidate,
    is_recalled_current_candidate,
    is_revalidation_candidate,
    make_binding,
    make_claim,
    read_claim,
    same_window_echo,
    selector_digest,
    source_bound_context_types,
)


PROJECT_CONTEXT_NEEDS = frozenset(
    {
        "project_rules",
        "module_constraints",
        "stable_protocols",
        "workflow",
        "tooling",
        "release_requirements",
        "acceptance_requirements",
    }
)


def _project_binding_context_types(
    candidate: Mapping[str, Any],
    read: Mapping[str, Any],
    kind: str,
) -> tuple[str, ...]:
    defaults: list[str] = []
    if kind in {"project_rule", "cursor_rule"}:
        defaults.append("project_rules")
    elif kind == "workflow":
        defaults.append("workflow")
    elif kind in {"codex_skill", "cursor_skill", "project_skill"}:
        defaults.append("tooling")
    return source_bound_context_types(
        candidate,
        read,
        allowed=PROJECT_CONTEXT_NEEDS,
        defaults=defaults,
    )


class ProjectContextAdapter(BaseRouteAdapter):
    profile = PROJECT_CONTEXT_PROFILE
    query_kind = "resource_recall"

    def __init__(self, exact_read: ExactReadPort) -> None:
        self._exact_read = exact_read

    @staticmethod
    def _guidance_values(
        read: Mapping[str, Any],
        candidate: Mapping[str, Any],
        key: str,
    ) -> tuple[str, ...]:
        result: list[str] = []
        for source in (read.get("action_guidance"), candidate.get("action_guidance")):
            if not isinstance(source, Mapping):
                continue
            raw = source.get(key, [])
            values = raw if isinstance(raw, (list, tuple)) else (raw,)
            for item in values:
                if isinstance(item, str) and item.strip():
                    selected = " ".join(item.split())[:1000]
                    if selected not in result:
                        result.append(selected)
        return tuple(result[:24])

    @staticmethod
    def _guidance_kind(kind: str) -> str:
        if kind in {"project_rule", "cursor_rule"}:
            return "rule"
        if kind in {"codex_skill", "cursor_skill", "project_skill"}:
            return "skill"
        if kind == "workflow":
            return "workflow"
        return "context_asset"

    @classmethod
    def _compile_guidance(
        cls,
        *,
        binding_id: str,
        kind: str,
        title: str,
        claim_text: str,
        applicability: tuple[str, ...],
        read: Mapping[str, Any],
        candidate: Mapping[str, Any],
        declaration: CheckpointDeclaration,
    ) -> ActionGuidance:
        guidance_kind = cls._guidance_kind(kind)
        steps = cls._guidance_values(read, candidate, "steps")
        preconditions = cls._guidance_values(read, candidate, "preconditions")
        checks = cls._guidance_values(read, candidate, "checks")
        if not preconditions:
            preconditions = applicability
        if not steps:
            if guidance_kind == "rule":
                steps = (
                    f"在 {declaration.consumption_request.output_target} 中落实项目约束：{claim_text}",
                )
            elif guidance_kind in {"skill", "workflow"}:
                steps = (f"按「{title}」执行当前动作：{claim_text}",)
            else:
                steps = (f"将「{title}」应用到当前动作：{claim_text}",)
        if not checks:
            if declaration.task_understanding.task_phase in {"review", "verify"}:
                checks = (f"逐项检查当前结果是否满足：{claim_text}",)
            else:
                checks = (f"完成动作后依据「{title}」复核适用边界与结果。",)
        return ActionGuidance(
            guidance_id=stable_id("guidance", binding_id),
            guidance_kind=guidance_kind,
            steps=steps,
            preconditions=preconditions,
            checks=checks,
        )

    @staticmethod
    def _action_delta(
        declaration: CheckpointDeclaration,
        *,
        title: str,
        guidance: ActionGuidance,
    ) -> str:
        phase = declaration.task_understanding.task_phase
        if phase == "review":
            return f"在 Review 中新增「{title}」的 {len(guidance.checks)} 项项目检查。"
        if phase == "verify":
            return f"在完成声明前执行「{title}」的 {len(guidance.checks)} 项验证检查。"
        if phase in {"plan", "understand", "resume"}:
            return (
                f"把「{title}」的 {len(guidance.preconditions)} 项前置条件、"
                f"{len(guidance.steps)} 个执行步骤加入当前计划。"
            )
        return f"按「{title}」的 {len(guidance.steps)} 个步骤约束当前实现。"

    def match(self, declaration: CheckpointDeclaration, aggregate: Any) -> MatchResult:
        closed_need_match = self.allows_closed_need_match(declaration)
        needs = (
            PROJECT_CONTEXT_NEEDS.intersection(declaration.context_needs)
            if closed_need_match
            else frozenset()
        )
        dependency_reasons = self.semantic_dependency_reasons(declaration)
        verify_bindings = declaration.checkpoint_type == "verify" and any(
            item.route_scope == self.profile.route_scope
            and item.state in {"valid", "dirty"}
            for item in aggregate.context_lease.bindings
        )
        verify_sweep_pending = (
            declaration.checkpoint_type == "verify"
            and bool(
                pending_sweep_targets_for_route(
                    aggregate, self.profile.route_scope
                )
            )
        )
        resumable_guard = declaration.checkpoint_type == "replan" and any(
            item.mode_kind == "project_context_guard"
            and item.state in {"paused", "dirty"}
            for item in aggregate.mode_instances
        )
        dirty_bindings = declaration.checkpoint_type == "replan" and any(
            item.route_scope == self.profile.route_scope and item.state == "dirty"
            for item in aggregate.context_lease.bindings
        )
        matched = (
            verify_bindings
            or verify_sweep_pending
            or resumable_guard
            or dirty_bindings
            or (
                declaration.checkpoint_type != "verify"
                and (bool(needs) or bool(dependency_reasons))
            )
        )
        return MatchResult(
            matched,
            tuple(sorted(needs))
            + dependency_reasons
            + (("completion_revalidation",) if verify_bindings else ())
            + (("guard_resume_revalidation",) if resumable_guard else ())
            + (("dirty_binding_revalidation",) if dirty_bindings else ()),
        )

    def consume(self, value: AdapterInput) -> AdapterResult:
        declaration = value.declaration
        bindings = []
        envelopes = []
        skipped: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        outcomes: list[VerificationOutcome] = []
        policy_signals = []
        advancements: list[VerificationSweepAdvance] = []
        revalidated_binding_ids: set[str] = set()
        partial_scope_resources: set[str] = set()
        terminal_binding_ids: set[str] = set()
        superseded_binding_ids: set[str] = set()
        selected = []
        for item in value.candidates:
            route_scope = candidate_route(item)
            if (
                candidate_kind(item) not in self.profile.resource_kinds
                or (
                    route_scope
                    and route_scope != self.profile.route_scope
                )
            ):
                continue
            source_workspaces = candidate_string_values(item, "workspace_id")
            foreign_reference = (
                bool(source_workspaces)
                and declaration.workspace_ref.workspace_id not in source_workspaces
            ) or item.get("_assist_usage_role") == "reference"
            if foreign_reference:
                if not declaration.consumption_request.is_explanation_only:
                    skipped.append({
                        "route_scope": self.profile.route_scope,
                        "reason": "cross_workspace_reference_not_current_rule",
                        "resource_id": str(item.get("resource_id", "")),
                    })
                    continue
                item = {**item, "_assist_cross_workspace_reference": True}
            applicable, reason, applicability = candidate_applicability(
                item, declaration
            )
            if not applicable:
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": reason,
                        "resource_id": str(item.get("resource_id", "")),
                    }
                )
                continue
            selected.append((item, applicability))
        current_selector_variants: dict[tuple[str, str], set[str]] = {}
        for item, applicability in selected:
            resource_id = str(item.get("resource_id", ""))
            selector = candidate_selector(item)
            key = (candidate_kind(item), resource_id)
            recalled_current = is_recalled_current_candidate(item)
            if (
                (not is_revalidation_candidate(item) or recalled_current)
                and resource_id
                and selector
            ):
                current_selector_variants.setdefault(key, set()).add(
                    selector_digest(selector)
                )
        ambiguous_resources = {
            key
            for key, variants in current_selector_variants.items()
            if len(variants) > 1
        }
        unique_selected = []
        seen_current_selectors: set[tuple[tuple[str, str], str]] = set()
        for item, applicability in selected:
            resource_id = str(item.get("resource_id", ""))
            selector = candidate_selector(item)
            key = (candidate_kind(item), resource_id)
            current_candidate = (
                not is_revalidation_candidate(item)
                or is_recalled_current_candidate(item)
            )
            if (
                current_candidate
                and resource_id
                and selector
                and key in ambiguous_resources
            ):
                existing_binding = existing_binding_for_candidate(
                    item, value.aggregate
                )
                if existing_binding is not None and existing_binding.state in {
                    "valid",
                    "dirty",
                }:
                    bindings.append(existing_binding.transition("dirty"))
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "multiple_current_selectors",
                        "resource_id": resource_id,
                    }
                )
                continue
            if current_candidate and resource_id and selector:
                selector_key = (key, selector_digest(selector))
                if selector_key in seen_current_selectors:
                    continue
                seen_current_selectors.add(selector_key)
            unique_selected.append((item, applicability))
        selected = unique_selected
        incoming_selectors: dict[str, set[str]] = {}
        for item, _ in selected:
            if (
                is_revalidation_candidate(item)
                and not is_recalled_current_candidate(item)
            ):
                continue
            resource_id = str(item.get("resource_id", ""))
            selector = candidate_selector(item)
            if resource_id and selector:
                incoming_selectors.setdefault(resource_id, set()).add(
                    selector_digest(selector)
                )
        filtered_selected = []
        for item, applicability in selected:
            resource_id = str(item.get("resource_id", ""))
            selector = candidate_selector(item)
            replacement_selectors = incoming_selectors.get(resource_id, set())
            if (
                is_revalidation_candidate(item)
                and replacement_selectors
                and selector_digest(selector) not in replacement_selectors
            ):
                binding_id = str(item.get("_assist_binding_id", ""))
                if binding_id:
                    superseded_binding_ids.add(binding_id)
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "selector_superseded_by_recall",
                        "resource_id": resource_id,
                    }
                )
                continue
            filtered_selected.append((item, applicability))
        selected = filtered_selected
        if declaration.checkpoint_type != "verify" and selected:
            query = compose_declaration_search_query(
                declaration, reason_prefix="project_context_query"
            ).value
            selected.sort(
                key=lambda item: candidate_relevance_score(item[0], query),
                reverse=True,
            )
        overflow = selected[self.profile.max_exact_reads :]
        for candidate, _ in overflow:
            skipped.append(
                {
                    "route_scope": self.profile.route_scope,
                    "reason": "exact_read_budget_exceeded",
                    "resource_id": str(candidate.get("resource_id", "")),
                }
            )
        if declaration.checkpoint_type == "verify" and overflow:
            outcomes.append(
                VerificationOutcome(
                    "incomplete",
                    ("project_context.exact_read_budget_exceeded",),
                )
            )
        for candidate, applicability in selected[: self.profile.max_exact_reads]:
            resource_id = str(candidate.get("resource_id", ""))
            selector = candidate_selector(candidate)
            existing_binding = existing_binding_for_candidate(
                candidate, value.aggregate
            )
            revalidation = is_revalidation_candidate(candidate)
            if not resource_id or not selector:
                skipped.append({"route_scope": self.profile.route_scope, "reason": "exact_selector_required", "resource_id": resource_id})
                if declaration.checkpoint_type == "verify":
                    outcomes.append(
                        VerificationOutcome(
                            "incomplete",
                            ("project_context.selector_missing",),
                        )
                    )
                continue
            if not revalidation and same_window_echo(candidate, declaration):
                skipped.append({"route_scope": self.profile.route_scope, "reason": "same_window_echo", "resource_id": resource_id})
                continue
            if not revalidation and declaration.checkpoint_type != "verify" and exact_selector_already_known(selector, declaration, value.aggregate):
                skipped.append({"route_scope": self.profile.route_scope, "reason": "exact_selector_already_covered", "resource_id": resource_id})
                continue
            read = self._exact_read.read(
                resource_id=resource_id,
                exact_selector=selector,
                workspace_path=declaration.workspace_ref.workspace_path,
                operation="summary",
                query="",
            )
            claim_text = read_claim(read)
            read_outcome = authoritative_read_outcome(
                read,
                reason_prefix="project_context",
                evidence_present=bool(claim_text),
            )
            if declaration.checkpoint_type == "verify":
                outcomes.append(read_outcome)
            if (
                str(read.get("status", "")).casefold()
                not in AUTHORITATIVE_READ_STATUSES
                or not claim_text
                or read_outcome.status == "blocked"
            ):
                skipped.append({"route_scope": self.profile.route_scope, "reason": str(read.get("reason") or read.get("status") or "exact_read_failed"), "resource_id": resource_id})
                permission_signal = authority_permission_signal(
                    read,
                    route_scope=self.profile.route_scope,
                    subject_ref=resource_id,
                )
                if permission_signal is not None:
                    policy_signals.append(permission_signal)
                if existing_binding is not None and existing_binding.state in {"valid", "dirty"}:
                    terminal = read_outcome.status == "blocked" or authority_result_terminal(read)
                    bindings.append(
                        existing_binding.transition("invalid" if terminal else "dirty")
                    )
                    if terminal:
                        terminal_binding_ids.add(existing_binding.binding_id)
                if read_outcome.status == "blocked":
                    conflicts.append(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": read_outcome.reasons[0],
                            "resource_id": resource_id,
                        }
                    )
                continue
            kind = candidate_kind(candidate)
            reference_only = bool(candidate.get("_assist_cross_workspace_reference"))
            role = (
                "reference"
                if reference_only
                else "must_follow"
                if kind in {"project_rule", "cursor_rule"}
                else "should_follow"
            )
            fragment = "exact:summary"
            scope_complete, scope_reason = candidate_covers_declaration_scope(
                candidate,
                declaration,
            )
            covered_context_types = (
                _project_binding_context_types(candidate, read, kind)
                if scope_complete and not reference_only
                else ()
            )
            if not scope_complete:
                partial_scope_resources.add(resource_id)
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "partial_applicability_scope",
                        "scope_dimension": scope_reason.rsplit(":", 1)[-1],
                        "resource_id": resource_id,
                    }
                )
                if declaration.checkpoint_type == "verify":
                    outcomes.append(
                        VerificationOutcome(
                            "incomplete",
                            ("project_context.partial_applicability_scope",),
                        )
                    )
            binding = make_binding(
                declaration=declaration,
                route_scope=self.profile.route_scope,
                resource_kind=kind,
                resource_id=resource_id,
                covered_context_types=covered_context_types,
                source_applicability=binding_source_applicability(candidate),
                exact_selector=selector,
                fragment_locator=fragment,
                usage_role=role,
                invalidation_keys=self.profile.invalidation,
                existing_binding=(existing_binding if revalidation else None),
            )
            comparison_key, semantic_value = candidate_claim_semantics(
                candidate, read
            )
            claim = make_claim(
                selector=selector,
                fragment_locator=fragment,
                claim=claim_text,
                role=role,
                boundaries=(
                    (
                        "来自其他工作区的授权参考资料，不能作为当前项目的规则或验收依据"
                        if reference_only
                        else "仅适用于当前 workspace 与匹配模块"
                    ),
                    "资源正文以 Exact Selector 固定的版本为准",
                ),
                must_not_claim=(
                    ("不能将其他工作区的规则声称为当前项目的要求",)
                    if reference_only else ()
                ) + ("不能据此声称实现或验证已经完成",) + (
                    ("本次仅展开排序靠前的候选，不能据此断言共享库中不存在其他匹配资料",)
                    if overflow else ()
                ),
                comparison_key=comparison_key,
                semantic_value=semantic_value,
            )
            capability = (
                "verify_against"
                if declaration.checkpoint_type == "verify"
                else capability_for(
                    declaration,
                    self.profile.supported_capabilities,
                    "apply",
                )
            )
            title = str(read.get("title") or candidate_title(candidate))[:1000]
            guidance = self._compile_guidance(
                binding_id=binding.binding_id,
                kind=kind,
                title=title,
                claim_text=claim_text,
                applicability=applicability,
                read=read,
                candidate=candidate,
                declaration=declaration,
            )
            action_delta = (
                f"依据其他工作区的授权资料「{title}」回答当前问题，并说明来源边界。"
                if reference_only
                else self._action_delta(declaration, title=title, guidance=guidance)
            )
            envelope = ConsumptionEnvelope(
                envelope_id=stable_id("envelope", f"{binding.binding_id}:{capability}:{selector_digest(selector)}"),
                profile_id=self.profile.profile_id,
                payload_type=self.profile.payload_type,
                evidence_binding_ids=(binding.binding_id,),
                capability=capability,
                output_target=declaration.consumption_request.output_target,
                authority_domain=self.profile.authority_domain,
                freshness="current",
                confidence="high",
                applies_to=applies_to(declaration),
                action_delta=action_delta,
                must_not_claim=claim.must_not_claim,
                conflict_keys=(),
                invalidation_keys=self.profile.invalidation,
                payload=EvidenceClaimsPayload(
                    claims=(claim,),
                    action_guidance=() if reference_only else (guidance,),
                ),
            )
            bindings.append(binding)
            envelopes.append(envelope)
            target_key = str(
                candidate.get("_assist_verification_target_key", "")
            )
            if (
                declaration.checkpoint_type == "verify"
                and scope_complete
                and target_key
                and target_key in value.verification_pending_target_keys
            ):
                advancements.append(
                    VerificationSweepAdvance(
                        target_key=target_key,
                        binding_id=binding.binding_id,
                        envelope_id=envelope.envelope_id,
                    )
                )
            if existing_binding is not None:
                revalidated_binding_ids.add(existing_binding.binding_id)
        modes = ()
        existing_guards = tuple(
            item
            for item in value.aggregate.mode_instances
            if item.mode_kind == "project_context_guard"
            and item.state != "closed"
        )
        if existing_guards and declaration.checkpoint_type in {"replan", "verify"}:
            transitioned: list[ModeInstance] = []
            aggregate_bindings_by_id = {
                item.binding_id: item
                for item in value.aggregate.context_lease.bindings
            }
            valid_replacement_coverages = {
                (item.route_scope, item.coverage_key)
                for item in bindings
                if item.state == "valid"
            }
            effective_superseded_binding_ids = {
                binding_id
                for binding_id in superseded_binding_ids
                if binding_id in aggregate_bindings_by_id
                and (
                    aggregate_bindings_by_id[binding_id].route_scope,
                    aggregate_bindings_by_id[binding_id].coverage_key,
                )
                in valid_replacement_coverages
            }
            for binding_id in (
                superseded_binding_ids - effective_superseded_binding_ids
            ):
                previous = aggregate_bindings_by_id.get(binding_id)
                if previous is not None and previous.state in {"valid", "dirty"}:
                    bindings.append(previous.transition("dirty"))
            binding_states = {
                item.binding_id: item.state
                for item in (*value.aggregate.context_lease.bindings, *bindings)
            }
            binding_values = {
                item.binding_id: item
                for item in (*value.aggregate.context_lease.bindings, *bindings)
            }
            for mode in existing_guards:
                referenced = set(mode.evidence_binding_ids)
                replacement_ids = tuple(
                    dict.fromkeys(
                        item.binding_id
                        for item in bindings
                        if item.state == "valid"
                    )
                )
                next_binding_ids = tuple(
                    dict.fromkeys(
                        (
                            *(
                                binding_id
                                for binding_id in mode.evidence_binding_ids
                                if binding_id
                                not in (
                                    effective_superseded_binding_ids
                                    | revalidated_binding_ids
                                )
                            ),
                            *replacement_ids,
                        )
                    )
                )[-128:]
                if referenced.intersection(terminal_binding_ids):
                    state = "closed"
                elif referenced and referenced.issubset(
                    revalidated_binding_ids
                    | effective_superseded_binding_ids
                ) and next_binding_ids and all(
                    binding_states.get(binding_id) == "valid"
                    for binding_id in next_binding_ids
                ):
                    state = "active"
                else:
                    state = "dirty"
                context_types = tuple(
                    dict.fromkeys(
                        context_type
                        for binding_id in next_binding_ids
                        if binding_states.get(binding_id) == "valid"
                        for context_type in binding_values[
                            binding_id
                        ].covered_context_types
                    )
                )
                transitioned_mode = replace(
                    mode.transition(state),
                    evidence_binding_ids=next_binding_ids,
                    payload=(
                        replace(
                            mode.payload,
                            context_types=context_types,
                        )
                        if context_types
                        else mode.payload
                    ),
                )
                if declaration.checkpoint_type == "replan":
                    transitioned_mode = replace(
                        transitioned_mode,
                        targets=ModeTargets(
                            member_ids=mode.targets.member_ids,
                            modules=tuple(
                                dict.fromkeys(
                                    (
                                        *mode.targets.modules,
                                        *declaration.task_understanding.modules,
                                    )
                                )
                            )[-64:],
                            workspace_ids=mode.targets.workspace_ids,
                            feature_ids=tuple(
                                dict.fromkeys(
                                    (
                                        *mode.targets.feature_ids,
                                        *declaration.task_understanding.features,
                                    )
                                )
                            )[-64:],
                        ),
                    )
                transitioned.append(transitioned_mode)
            modes = tuple(transitioned)
        elif any(binding.usage_role != "reference" for binding in bindings) and declaration.checkpoint_type != "verify":
            workspace_id = (
                declaration.workspace_ref.workspace_id
                or stable_id("workspace", declaration.workspace_ref.workspace_path)
            )
            context_types = tuple(
                dict.fromkeys(
                    context_type
                    for binding in bindings
                    if binding.state == "valid"
                    for context_type in binding.covered_context_types
                )
            )
            modes = (
                ModeInstance(
                    mode_instance_id=stable_id(
                        "mode",
                        f"project-context:{declaration.task_id}:{declaration.task_generation}:{workspace_id}",
                    ),
                    mode_kind="project_context_guard",
                    profile_id=self.profile.profile_id,
                    targets=ModeTargets(
                        modules=declaration.task_understanding.modules,
                        workspace_ids=(workspace_id,),
                        feature_ids=declaration.task_understanding.features,
                    ),
                    evidence_binding_ids=tuple(item.binding_id for item in bindings),
                    activation_source="task_established",
                    allowed_outputs=("plan", "implementation", "review", "verify"),
                    expires_on=("task_changed", "module_changed", "permission_changed"),
                    state="active",
                    payload=ProjectContextGuardModePayload(
                        workspace_id=workspace_id,
                        task_generation=declaration.task_generation,
                        context_types=tuple(context_types),
                    ),
                ),
            )
        return AdapterResult(
            bindings=tuple(bindings),
            envelopes=tuple(envelopes),
            modes=modes,
            skipped=tuple(skipped),
            conflicts=tuple(conflicts),
            policy_signals=tuple(policy_signals),
            recheck_conditions=(
                {"type": "module_changed", "description": "进入当前证据未覆盖的新模块"},
                {"type": "selector_stale", "description": "项目资源 Exact Selector 失效"},
                *(
                    (
                        {
                            "type": "partial_applicability_scope",
                            "description": "当前来源只覆盖任务中的部分实体；缩小或拆分任务后重新声明",
                        },
                    )
                    if partial_scope_resources
                    else ()
                ),
            ) if bindings else (),
            query_status=(
                "verified"
                if declaration.checkpoint_type == "verify"
                and outcomes
                and merge_verification_outcomes(outcomes).status == "passed"
                else "consumed" if envelopes else "no_op"
            ),
            verification_outcome=(
                merge_verification_outcomes(
                    outcomes,
                    default=VerificationOutcome(
                        "incomplete",
                        ("project_context.verification_evidence_missing",),
                    ),
                )
                if declaration.checkpoint_type == "verify"
                else VerificationOutcome.not_applicable()
            ),
            verification_advancements=tuple(advancements),
        )


__all__ = ["PROJECT_CONTEXT_NEEDS", "ProjectContextAdapter"]
