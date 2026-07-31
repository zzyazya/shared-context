from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping

from shared_context.contracts.utils import stable_id

from ..application.contracts import CheckpointDeclaration, ModeCommand
from ..application.verification_sweep import (
    pending_sweep_targets_for_route,
    professional_lens_semantic_key,
    verification_target_key,
)
from ..domain.consumption_envelope import (
    ConsumptionEnvelope,
    ProfessionalLensViewPayload,
)
from ..domain.mode_instance import (
    ModeInstance,
    ModeTargets,
    ProfessionalLensModePayload,
    PROFESSIONAL_LENS_FORBIDDEN_USES,
)
from ..domain.verification_outcome import (
    VerificationOutcome,
    merge_verification_outcomes,
)
from ..ports.consumption import HandbookConsumptionPort
from ..profiles.consumption_profiles import PROFESSIONAL_LENS_PROFILE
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
    canonical_json,
    compact_claim,
    make_binding,
    make_claim,
    read_claim,
    selector_digest,
)


@dataclass(frozen=True)
class _LensConsumptionTarget:
    subject_user_id: str
    allowed_uses: tuple[str, ...]
    activation_ref: str
    capability: str
    persistent: bool
    existing_mode: ModeInstance | None = None


class UserProfessionalLensAdapter(BaseRouteAdapter):
    profile = PROFESSIONAL_LENS_PROFILE
    query_kind = "handbook_exact_consume"

    def __init__(self, handbook: HandbookConsumptionPort) -> None:
        self._handbook = handbook

    @staticmethod
    def _commands(declaration: CheckpointDeclaration) -> tuple[ModeCommand, ...]:
        return tuple(
            item
            for item in declaration.consumption_request.mode_commands
            if item.mode_kind == "professional_lens"
        )

    @staticmethod
    def _one_shot_capability(
        declaration: CheckpointDeclaration,
    ) -> str:
        if (
            declaration.checkpoint_type == "verify"
            or UserProfessionalLensAdapter._commands(declaration)
        ):
            return ""
        return next(
            (
                item
                for item in declaration.consumption_request.capabilities
                if item in {"explain", "generate_from"}
            ),
            "",
        )

    def match(self, declaration: CheckpointDeclaration, aggregate: Any) -> MatchResult:
        commands = self._commands(declaration)
        one_shot = bool(
            self._one_shot_capability(declaration)
            and declaration.task_understanding.users
        )
        resumable = declaration.checkpoint_type == "replan" and any(
            item.mode_kind == "professional_lens"
            and item.state in {"paused", "dirty"}
            for item in getattr(aggregate, "mode_instances", ())
        )
        verify = declaration.checkpoint_type == "verify" and any(
            item.mode_kind == "professional_lens"
            and item.state in {"active", "paused", "dirty"}
            for item in getattr(aggregate, "mode_instances", ())
        )
        verify_sweep_pending = (
            declaration.checkpoint_type == "verify"
            and bool(
                pending_sweep_targets_for_route(
                    aggregate, self.profile.route_scope
                )
            )
        )
        return MatchResult(
            bool(
                commands
                or one_shot
                or resumable
                or verify
                or verify_sweep_pending
            ),
            ("explicit_mode_command",)
            if commands
            else ("professional_lens_one_shot",)
            if one_shot
            else ("professional_lens_resume_revalidation",)
            if resumable
            else ("professional_lens_completion_revalidation",)
            if verify
            else (),
        )

    @staticmethod
    def _existing_modes(aggregate: Any, subject_user_id: str) -> tuple[ModeInstance, ...]:
        return tuple(
            item
            for item in getattr(aggregate, "mode_instances", ())
            if item.mode_kind == "professional_lens"
            and isinstance(item.payload, ProfessionalLensModePayload)
            and item.payload.subject_user_id == subject_user_id
        )

    @staticmethod
    def _question_type(declaration: CheckpointDeclaration) -> str:
        capabilities = set(declaration.consumption_request.capabilities)
        target = declaration.consumption_request.output_target
        if "review_against" in capabilities or "review" in target:
            return "understand_judgment"
        if "collabor" in target or "message" in target or "communication" in target:
            return "collaborate_with"
        return "apply_method"

    @staticmethod
    def _answer_claims(answer: Mapping[str, Any]) -> tuple[str, ...]:
        preferred = (
            "steps",
            "recommended_actions",
            "quality_gates",
            "question_ordering",
            "questions_to_ask",
            "interpretation",
            "summary",
        )
        claims: list[str] = []
        for key in preferred:
            value = answer.get(key)
            values = value if isinstance(value, list) else [value]
            for item in values:
                if isinstance(item, str) and item.strip():
                    selected = compact_claim(item, 1200)
                    if selected not in claims:
                        claims.append(selected)
        if not claims:
            for value in answer.values():
                if isinstance(value, str) and value.strip():
                    claims.append(compact_claim(value, 1200))
                if len(claims) >= 8:
                    break
        return tuple(claims[:8])

    def _transition_only(
        self, command: ModeCommand, aggregate: Any
    ) -> AdapterResult | None:
        if command.operation == "activate":
            return None
        target_state = "paused" if command.operation == "pause" else "closed"
        modes = tuple(
            item.transition(target_state)
            for item in self._existing_modes(aggregate, command.subject_user_id)
            if item.state != "closed"
        )
        return AdapterResult(
            modes=modes,
            skipped=(
                {
                    "route_scope": self.profile.route_scope,
                    "reason": f"professional_lens_{target_state}",
                    "subject_user_id": command.subject_user_id,
                },
            ),
            query_status="not_needed",
        )

    def consume(self, value: AdapterInput) -> AdapterResult:
        declaration = value.declaration
        all_bindings = []
        all_envelopes = []
        all_modes = []
        skipped: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        outcomes: list[VerificationOutcome] = []
        policy_signals = []
        advancements: list[VerificationSweepAdvance] = []
        commands = self._commands(declaration)
        explicitly_addressed = {item.subject_user_id for item in commands}
        activations: list[_LensConsumptionTarget] = []
        for command in commands:
            transitioned = self._transition_only(command, value.aggregate)
            if transitioned is not None:
                all_modes.extend(transitioned.modes)
                skipped.extend(transitioned.skipped)
                continue
            if not command.subject_user_id:
                skipped.append({"route_scope": self.profile.route_scope, "reason": "professional_lens_subject_required"})
                continue
            activations.append(
                _LensConsumptionTarget(
                    subject_user_id=command.subject_user_id,
                    allowed_uses=command.allowed_uses
                    or ("plan", "review", "explanation"),
                    activation_ref=command.activation_evidence_ref,
                    capability="activate_lens",
                    persistent=True,
                )
            )
        one_shot_capability = self._one_shot_capability(declaration)
        if one_shot_capability:
            for subject_user_id in declaration.task_understanding.users:
                activations.append(
                    _LensConsumptionTarget(
                        subject_user_id=subject_user_id,
                        allowed_uses=(one_shot_capability,),
                        activation_ref=declaration.request_id,
                        capability=one_shot_capability,
                        persistent=False,
                    )
                )
        if declaration.checkpoint_type in {"replan", "verify"}:
            eligible_states = (
                {"paused", "dirty"}
                if declaration.checkpoint_type == "replan"
                else {"active", "paused", "dirty"}
            )
            for mode in getattr(value.aggregate, "mode_instances", ()):
                if (
                    mode.mode_kind != "professional_lens"
                    or mode.state not in eligible_states
                    or not isinstance(mode.payload, ProfessionalLensModePayload)
                    or mode.payload.subject_user_id in explicitly_addressed
                ):
                    continue
                bindings_by_id = {
                    item.binding_id: item
                    for item in value.aggregate.context_lease.bindings
                }
                first_binding = next(
                    (
                        bindings_by_id.get(binding_id)
                        for binding_id in mode.evidence_binding_ids
                        if bindings_by_id.get(binding_id) is not None
                    ),
                    None,
                )
                activation_ref = (
                    first_binding.fragment_locator.split(":", 1)[-1]
                    if first_binding is not None
                    else "resume_revalidation"
                )
                activations.append(
                    _LensConsumptionTarget(
                        subject_user_id=mode.payload.subject_user_id,
                        allowed_uses=mode.payload.allowed_uses,
                        activation_ref=activation_ref,
                        capability="activate_lens",
                        persistent=True,
                        existing_mode=mode,
                    )
                )

        deduplicated_activations: list[_LensConsumptionTarget] = []
        seen_activation_keys: set[tuple[str, str, bool]] = set()
        for target in activations:
            key = (
                target.subject_user_id,
                target.capability,
                target.persistent,
            )
            if key in seen_activation_keys:
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "professional_lens_activation_duplicate",
                        "subject_user_id": target.subject_user_id,
                    }
                )
                continue
            seen_activation_keys.add(key)
            deduplicated_activations.append(target)
        aggregate_bindings = {
            item.binding_id: item
            for item in value.aggregate.context_lease.bindings
        }
        if declaration.checkpoint_type == "verify":
            # The Kernel has already selected and rotated the bounded target
            # batch.  Filter modes to that exact batch before applying the
            # Adapter read cap; otherwise unrelated earlier modes can consume
            # all slots and starve a dispatched selector indefinitely.
            dispatched_subjects: set[str] = set()
            for mode in value.aggregate.mode_instances:
                if (
                    mode.mode_kind != "professional_lens"
                    or mode.state == "closed"
                    or not isinstance(
                        mode.payload, ProfessionalLensModePayload
                    )
                ):
                    continue
                semantic_key = professional_lens_semantic_key(mode)
                if any(
                    binding_id in aggregate_bindings
                    and verification_target_key(
                        aggregate_bindings[binding_id],
                        route_semantic_key=semantic_key,
                    )
                    in value.verification_pending_target_keys
                    for binding_id in mode.evidence_binding_ids
                ):
                    dispatched_subjects.add(mode.payload.subject_user_id)
            deduplicated_activations = [
                target
                for target in deduplicated_activations
                if target.subject_user_id in dispatched_subjects
            ]
        read_limit = (
            self.profile.max_verification_exact_reads
            if declaration.checkpoint_type == "verify"
            else self.profile.max_exact_reads
        )
        overflow = deduplicated_activations[read_limit:]
        activations = deduplicated_activations[:read_limit]
        for target in overflow:
            skipped.append(
                {
                    "route_scope": self.profile.route_scope,
                    "reason": "exact_read_budget_exceeded",
                    "subject_user_id": target.subject_user_id,
                }
            )
        if declaration.checkpoint_type == "verify" and overflow:
            outcomes.append(
                VerificationOutcome(
                    "incomplete",
                    ("professional_lens.exact_read_budget_exceeded",),
                )
            )

        for target in activations:
            subject_user_id = target.subject_user_id
            allowed_uses = target.allowed_uses
            activation_ref = target.activation_ref
            existing_mode = target.existing_mode
            prior_modes = (
                (existing_mode,)
                if existing_mode is not None
                else tuple(
                    item
                    for item in self._existing_modes(
                        value.aggregate, subject_user_id
                    )
                    if item.state != "closed"
                )
            )
            prior_bindings = tuple(
                aggregate_bindings[binding_id]
                for binding_id in dict.fromkeys(
                    binding_id
                    for mode in prior_modes
                    for binding_id in mode.evidence_binding_ids
                )
                if binding_id in aggregate_bindings
            )
            pending_targets: list[tuple[Any, str]] = []
            if declaration.checkpoint_type == "verify":
                semantic_mode = (
                    existing_mode
                    if existing_mode is not None
                    else next(
                        (
                            item
                            for item in prior_modes
                            if isinstance(
                                item.payload,
                                ProfessionalLensModePayload,
                            )
                        ),
                        None,
                    )
                )
                semantic_key = (
                    professional_lens_semantic_key(semantic_mode)
                    if semantic_mode is not None
                    else ""
                )
                pending_targets = [
                    (binding, target_key)
                    for binding in prior_bindings
                    if (
                        target_key := verification_target_key(
                            binding,
                            route_semantic_key=semantic_key,
                        )
                    )
                    in value.verification_pending_target_keys
                ]
                if not pending_targets:
                    continue
            result = self._handbook.consume(
                subject_user_id=subject_user_id,
                question_type=self._question_type(declaration),
                text=declaration.task_understanding.goal,
                terms=tuple(
                    dict.fromkeys(
                        (*declaration.task_understanding.modules, *declaration.task_understanding.features)
                    )
                ),
                workspace_path=declaration.workspace_ref.workspace_path,
            )
            selected = result.get("selected_card", {})
            selected = dict(selected) if isinstance(selected, Mapping) else {}
            selector_value = selected.get("handbook_read_selector", {})
            selector = dict(selector_value) if isinstance(selector_value, Mapping) else {}
            answer_value = result.get("answer", {})
            answer = dict(answer_value) if isinstance(answer_value, Mapping) else {}
            claim_texts = self._answer_claims(answer)
            outcome = authoritative_read_outcome(
                result,
                reason_prefix="professional_lens",
                evidence_present=bool(selector and claim_texts),
            )
            prior_selector = (
                prior_bindings[0].exact_selector if prior_bindings else {}
            )
            selector_changed = bool(
                prior_selector
                and selector
                and selector_digest(prior_selector) != selector_digest(selector)
            )
            if declaration.checkpoint_type == "verify" and selector_changed:
                outcome = VerificationOutcome(
                    "unavailable", ("professional_lens.selector_changed",)
                )
            exact_outcomes: list[VerificationOutcome] = []
            exact_failure: Mapping[str, Any] | None = None
            if declaration.checkpoint_type == "verify":
                for prior_binding, _target_key in pending_targets:
                    exact_result = self._handbook.read_exact(
                        selector=prior_binding.exact_selector,
                        workspace_path=(
                            declaration.workspace_ref.workspace_path
                        ),
                        operation="summary",
                    )
                    exact_selector_value = exact_result.get(
                        "handbook_read_selector", {}
                    )
                    exact_selector = (
                        dict(exact_selector_value)
                        if isinstance(exact_selector_value, Mapping)
                        else {}
                    )
                    selector_matches = bool(
                        exact_selector
                        and selector_digest(exact_selector)
                        == selector_digest(prior_binding.exact_selector)
                    )
                    exact_outcome = authoritative_read_outcome(
                        exact_result,
                        reason_prefix="professional_lens_exact",
                        evidence_present=bool(
                            selector_matches and read_claim(exact_result)
                        ),
                    )
                    exact_outcomes.append(exact_outcome)
                    if (
                        str(exact_result.get("status", "")).casefold()
                        not in AUTHORITATIVE_READ_STATUSES
                        or not selector_matches
                        or not read_claim(exact_result)
                        or exact_outcome.status == "blocked"
                    ):
                        exact_failure = exact_result
                        break
            if declaration.checkpoint_type == "verify":
                outcomes.append(outcome)
                outcomes.extend(exact_outcomes)
            accepted = (
                str(result.get("status", "")).casefold()
                in AUTHORITATIVE_READ_STATUSES
                and bool(selector and claim_texts)
                and outcome.status != "blocked"
                and exact_failure is None
            )
            if not accepted:
                reason = str(
                    (exact_failure or {}).get("reason")
                    or (exact_failure or {}).get("status")
                    or result.get("reason")
                    or result.get("status")
                    or "handbook_exact_evidence_missing"
                )
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": reason,
                        "subject_user_id": subject_user_id,
                    }
                )
                permission_signal = authority_permission_signal(
                    exact_failure or result,
                    route_scope=self.profile.route_scope,
                    subject_ref=subject_user_id,
                )
                if permission_signal is not None:
                    policy_signals.append(permission_signal)
                terminal = outcome.status == "blocked" or authority_result_terminal(result)
                if exact_failure is not None:
                    terminal = terminal or authority_result_terminal(
                        exact_failure
                    )
                for binding in prior_bindings:
                    if binding.state in {"valid", "dirty"}:
                        all_bindings.append(
                            binding.transition("invalid" if terminal else "dirty")
                        )
                if existing_mode is not None:
                    all_modes.append(
                        existing_mode.transition("closed" if terminal else "dirty")
                    )
                if outcome.status == "blocked":
                    conflicts.append(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": outcome.reasons[0],
                            "subject_user_id": subject_user_id,
                        }
                    )
                continue
            resource_id = str(
                selector.get("canonical_resource_id")
                or selector.get("local_resource_id")
                or selected.get("resource_id")
                or subject_user_id
            )
            kind = str(selected.get("resource_type") or selected.get("card_type") or "user_method_playbook")
            fragment = (
                prior_bindings[0].fragment_locator
                if prior_bindings and not selector_changed
                else f"handbook_projection:{activation_ref}"
            )
            binding = make_binding(
                declaration=declaration,
                route_scope=self.profile.route_scope,
                resource_kind=kind,
                resource_id=resource_id,
                covered_context_types=(),
                source_applicability=binding_source_applicability(selected),
                exact_selector=selector,
                fragment_locator=fragment,
                usage_role="reference",
                invalidation_keys=self.profile.invalidation,
                existing_binding=(
                    prior_bindings[0]
                    if prior_bindings
                    and prior_bindings[0].state in {"valid", "dirty"}
                    and not selector_changed
                    else None
                ),
            )
            claims = tuple(
                make_claim(
                    selector=selector,
                    # The immutable Binding is the authority anchor for every
                    # projected method claim.  Claim text already participates
                    # in the ref, so a synthetic per-claim fragment is neither
                    # needed for uniqueness nor reproducible by the Composer.
                    fragment_locator=fragment,
                    claim=claim,
                    role="reference",
                    boundaries=(
                        f"这是 {subject_user_id} 已分享的方法投影，不是项目正式事实",
                        "只可用于用户明确允许的输出用途",
                    ),
                    must_not_claim=(
                        "不能声称自己就是该成员",
                        "不能补全该成员未分享的观点",
                        "不能代表该成员承诺或作人员判断",
                    ),
                )
                for claim in claim_texts
            )
            if selector_changed or any(
                item.binding_id != binding.binding_id
                for item in prior_bindings
            ):
                all_bindings.extend(
                    item.transition("invalid")
                    for item in prior_bindings
                    if item.state in {"valid", "dirty"}
                )
            mode: ModeInstance | None = None
            if existing_mode is not None:
                mode_id = existing_mode.mode_instance_id
                mode = replace(
                    existing_mode,
                    evidence_binding_ids=(binding.binding_id,),
                    state=(
                        "dirty"
                        if declaration.checkpoint_type == "verify"
                        and selector_changed
                        else "active"
                    ),
                )
            elif target.persistent:
                mode_id = stable_id(
                    "mode",
                    canonical_json(
                        {
                            "task_id": declaration.task_id or declaration.request_id,
                            "subject": subject_user_id,
                            "selector": selector_digest(selector),
                            "activation": activation_ref,
                        }
                    ),
                )
                mode = ModeInstance(
                    mode_instance_id=mode_id,
                    mode_kind="professional_lens",
                    profile_id=self.profile.profile_id,
                    targets=ModeTargets(
                        member_ids=(subject_user_id,),
                        modules=declaration.task_understanding.modules,
                    ),
                    evidence_binding_ids=(binding.binding_id,),
                    activation_source="explicit_user_request",
                    allowed_outputs=allowed_uses,
                    expires_on=("task_changed", "user_disabled", "permission_changed", "selector_stale"),
                    state="active",
                    payload=ProfessionalLensModePayload(
                        subject_user_id=subject_user_id,
                        allowed_uses=allowed_uses,
                    ),
                )
            else:
                mode_id = ""
            payload = ProfessionalLensViewPayload(
                subject_user_id=subject_user_id,
                allowed_uses=allowed_uses,
                forbidden_uses=tuple(sorted(PROFESSIONAL_LENS_FORBIDDEN_USES)),
                method_claims=claims,
            )
            envelope = ConsumptionEnvelope(
                envelope_id=stable_id(
                    "envelope",
                    (
                        f"{binding.binding_id}:{mode_id}"
                        if target.persistent
                        else (
                            f"{binding.binding_id}:{target.capability}:"
                            f"{declaration.consumption_request.output_target}:"
                            f"{declaration.request_id}"
                        )
                    ),
                ),
                profile_id=self.profile.profile_id,
                payload_type=self.profile.payload_type,
                evidence_binding_ids=(binding.binding_id,),
                capability=target.capability,
                output_target=declaration.consumption_request.output_target,
                authority_domain=self.profile.authority_domain,
                freshness="current",
                confidence="high",
                applies_to=applies_to(declaration),
                action_delta=(
                    f"后续仅在 {', '.join(allowed_uses)} 中应用 {subject_user_id} 已分享的方法。"
                    if target.persistent
                    else (
                        f"仅在本次 {declaration.consumption_request.output_target} "
                        f"的 {target.capability} 动作中使用 {subject_user_id} 已分享的方法。"
                    )
                ),
                must_not_claim=tuple(
                    dict.fromkeys(item for claim in claims for item in claim.must_not_claim)
                ),
                conflict_keys=(),
                invalidation_keys=self.profile.invalidation,
                payload=payload,
            )
            all_bindings.append(binding)
            if mode is not None:
                all_modes.append(mode)
            all_envelopes.append(envelope)
            if declaration.checkpoint_type == "verify" and not selector_changed:
                advancements.extend(
                    VerificationSweepAdvance(
                        target_key=target_key,
                        binding_id=binding.binding_id,
                        envelope_id=envelope.envelope_id,
                    )
                    for _prior_binding, target_key in pending_targets
                )
        return AdapterResult(
            bindings=tuple(all_bindings),
            envelopes=tuple(all_envelopes),
            modes=tuple(all_modes),
            skipped=tuple(skipped),
            conflicts=tuple(conflicts),
            policy_signals=tuple(policy_signals),
            recheck_conditions=(
                {"type": "task_changed", "description": "任务语义变化时重新确认 Professional Lens 边界"},
                {"type": "permission_changed", "description": "Handbook 卡片权限或 selector 变化"},
            ) if all_modes else (),
            query_status=(
                "verified"
                if declaration.checkpoint_type == "verify"
                and outcomes
                and merge_verification_outcomes(outcomes).status == "passed"
                else "consumed" if all_envelopes else "no_op"
            ),
            verification_outcome=(
                merge_verification_outcomes(
                    outcomes,
                    default=VerificationOutcome(
                        "incomplete",
                        ("professional_lens.verification_evidence_missing",),
                    ),
                )
                if declaration.checkpoint_type == "verify"
                else VerificationOutcome.not_applicable()
            ),
            verification_advancements=tuple(advancements),
        )


__all__ = ["UserProfessionalLensAdapter"]
