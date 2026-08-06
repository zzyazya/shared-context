from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping

from shared_context.contracts.identity import (
    USER_ID_PATTERN,
    normalize_user_id,
)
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
    normalize_professional_lens_focus_identity as _focus_key,
    professional_lens_focus_identity_is_valid,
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
    focus_mode: str
    focus_identity: str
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
                if item in {
                    "explain",
                    "apply",
                    "review_against",
                    "generate_from",
                }
            ),
            "",
        )

    @staticmethod
    def _one_shot_subjects(
        declaration: CheckpointDeclaration,
    ) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                normalized
                for raw in declaration.task_understanding.users
                if (normalized := normalize_user_id(raw))
                and USER_ID_PATTERN.fullmatch(normalized)
            )
        )

    @classmethod
    def _subjects_requiring_one_shot(
        cls,
        declaration: CheckpointDeclaration,
        aggregate: Any,
    ) -> tuple[str, ...]:
        del aggregate
        # Declaring ``team_methods`` means this Checkpoint requests a fresh,
        # typed Route 3 lookup. Reusing a persistent Lens is represented by a
        # dependency-free Checkpoint with focus_mode=none instead.
        return cls._one_shot_subjects(declaration)

    def match(self, declaration: CheckpointDeclaration, aggregate: Any) -> MatchResult:
        commands = self._commands(declaration)
        dependency_reasons = self.semantic_dependency_reasons(declaration)
        one_shot_capability = self._one_shot_capability(declaration)
        one_shot = bool(
            one_shot_capability
            and dependency_reasons
            and self._subjects_requiring_one_shot(
                declaration, aggregate
            )
        )
        resumable = declaration.checkpoint_type == "replan" and any(
            item.mode_kind == "professional_lens"
            and item.state in {"pending_delivery", "dirty"}
            and isinstance(item.payload, ProfessionalLensModePayload)
            and declaration.consumption_request.output_use
            in item.payload.allowed_uses
            for item in getattr(aggregate, "mode_instances", ())
        )
        verify = declaration.checkpoint_type == "verify" and any(
            item.mode_kind == "professional_lens"
            and item.state in {"active", "dirty"}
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
            else dependency_reasons + ("professional_lens_one_shot",)
            if one_shot
            else ("professional_lens_resume_revalidation",)
            if resumable
            else ("professional_lens_completion_revalidation",)
            if verify
            else (),
        )

    @staticmethod
    def _existing_modes(
        aggregate: Any,
        subject_user_id: str,
        focus_identity: str,
    ) -> tuple[ModeInstance, ...]:
        focus_key = _focus_key(focus_identity)
        return tuple(
            item
            for item in getattr(aggregate, "mode_instances", ())
            if item.mode_kind == "professional_lens"
            and isinstance(item.payload, ProfessionalLensModePayload)
            and item.payload.subject_user_id == subject_user_id
            and _focus_key(item.payload.focus_identity) == focus_key
        )

    @staticmethod
    def _question_types(
        declaration: CheckpointDeclaration,
    ) -> tuple[str, ...]:
        capabilities = set(declaration.consumption_request.capabilities)
        target = declaration.consumption_request.output_target.casefold()
        if (
            declaration.consumption_request.mode_commands
            or "activate_lens" in capabilities
        ):
            return (
                "apply_method",
                "understand_judgment",
                "collaborate_with",
                "interpret_expression",
            )
        if (
            "collabor" in target
            or "message" in target
            or "communication" in target
        ):
            return (
                "collaborate_with",
                "understand_judgment",
                "apply_method",
                "interpret_expression",
            )
        if capabilities.intersection(
            {"generate_from", "apply", "review_against"}
        ):
            return (
                "apply_method",
                "understand_judgment",
                "collaborate_with",
                "interpret_expression",
            )
        return (
            "understand_judgment",
            "interpret_expression",
            "apply_method",
            "collaborate_with",
        )

    @staticmethod
    def _answer_claims(answer: Mapping[str, Any]) -> tuple[str, ...]:
        preferred = (
            "core_meaning",
            "decision_question",
            "applicable_situation",
            "situation",
            "applicability",
            "non_applicability",
            "signal_priority",
            "tradeoffs",
            "exceptions",
            "steps",
            "decision_points",
            "recommended_actions",
            "quality_gates",
            "failure_modes",
            "stopping_conditions",
            "trigger_signals",
            "collaboration_intent",
            "recommended_responses",
            "prohibited_responses",
            "invalidation_conditions",
            "boundaries",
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
        self,
        command: ModeCommand,
        aggregate: Any,
        *,
        focus_identity: str,
    ) -> AdapterResult | None:
        if command.operation == "activate":
            return None
        target_state = "paused" if command.operation == "pause" else "closed"
        modes = tuple(
            item.transition(target_state)
            for item in self._existing_modes(
                aggregate,
                command.subject_user_id,
                focus_identity,
            )
            if item.state != "closed"
        )
        return AdapterResult(
            modes=modes,
            skipped=(
                {
                    "route_scope": self.profile.route_scope,
                    "reason": (
                        f"professional_lens_{target_state}"
                        if modes
                        else "professional_lens_named_mode_not_found"
                    ),
                    "subject_user_id": command.subject_user_id,
                    "focus_identity": focus_identity,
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
        local_transition_count = 0
        has_non_transition_command = False
        commands = self._commands(declaration)
        declared_focus = declaration.consumption_request.team_method_focus
        activations: list[_LensConsumptionTarget] = []
        for command in commands:
            transitioned = self._transition_only(
                command,
                value.aggregate,
                focus_identity=declared_focus.identity_value,
            )
            if transitioned is not None:
                local_transition_count += 1
                all_modes.extend(transitioned.modes)
                skipped.extend(transitioned.skipped)
                continue
            has_non_transition_command = True
            if not command.subject_user_id:
                skipped.append({"route_scope": self.profile.route_scope, "reason": "professional_lens_subject_required"})
                continue
            activations.append(
                _LensConsumptionTarget(
                    subject_user_id=command.subject_user_id,
                    focus_mode=declared_focus.focus_mode,
                    focus_identity=declared_focus.identity_value,
                    allowed_uses=command.allowed_uses,
                    activation_ref=command.activation_evidence_ref,
                    capability="activate_lens",
                    persistent=True,
                )
            )
        one_shot_capability = self._one_shot_capability(declaration)
        if (
            one_shot_capability
            and declared_focus.focus_mode in {"broad", "named"}
        ):
            for subject_user_id in self._subjects_requiring_one_shot(
                declaration, value.aggregate
            ):
                activations.append(
                    _LensConsumptionTarget(
                        subject_user_id=subject_user_id,
                        focus_mode=declared_focus.focus_mode,
                        focus_identity=declared_focus.identity_value,
                        allowed_uses=(one_shot_capability,),
                        activation_ref=declaration.request_id,
                        capability=one_shot_capability,
                        persistent=False,
                    )
                )
        if not commands and declaration.checkpoint_type in {"replan", "verify"}:
            eligible_states = (
                {"pending_delivery", "dirty"}
                if declaration.checkpoint_type == "replan"
                else {"active", "dirty"}
            )
            for mode in getattr(value.aggregate, "mode_instances", ()):
                if (
                    mode.mode_kind != "professional_lens"
                    or mode.state not in eligible_states
                    or not isinstance(mode.payload, ProfessionalLensModePayload)
                    or (
                        declaration.checkpoint_type == "replan"
                        and declaration.consumption_request.output_use
                        not in mode.payload.allowed_uses
                    )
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
                        focus_mode="named",
                        focus_identity=mode.payload.focus_identity,
                        allowed_uses=mode.payload.allowed_uses,
                        activation_ref=activation_ref,
                        capability="activate_lens",
                        persistent=True,
                        existing_mode=mode,
                    )
                )

        deduplicated_activations: list[_LensConsumptionTarget] = []
        seen_activation_keys: set[tuple[str, str, str, bool]] = set()
        for target in activations:
            key = (
                target.subject_user_id,
                _focus_key(target.focus_identity),
                target.capability,
                target.persistent,
            )
            if key in seen_activation_keys:
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "professional_lens_activation_duplicate",
                        "subject_user_id": target.subject_user_id,
                        "focus_identity": target.focus_identity,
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
            dispatched_identities: set[tuple[str, str]] = set()
            for mode in value.aggregate.mode_instances:
                if (
                    mode.mode_kind != "professional_lens"
                    or mode.state not in {"active", "dirty"}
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
                    dispatched_identities.add(
                        (
                            mode.payload.subject_user_id,
                            _focus_key(mode.payload.focus_identity),
                        )
                    )
            deduplicated_activations = [
                target
                for target in deduplicated_activations
                if (
                    target.subject_user_id,
                    _focus_key(target.focus_identity),
                )
                in dispatched_identities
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
                    "focus_identity": target.focus_identity,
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
            # A one-shot use has its own immutable evidence lifecycle.  It
            # must never treat a persistent Lens Binding as its prior version,
            # otherwise a different applicability scope could retire evidence
            # still required by the active Mode.
            prior_modes = () if not target.persistent else (
                (existing_mode,)
                if existing_mode is not None
                else tuple(
                    item
                    for item in self._existing_modes(
                        value.aggregate,
                        subject_user_id,
                        target.focus_identity,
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
                question_types=self._question_types(declaration),
                text=declaration.task_understanding.goal,
                retrieval_query=(
                    declared_focus.retrieval_query
                    if target.focus_mode == "broad"
                    else ""
                ),
                focus_mode=target.focus_mode,
                focus_identity=target.focus_identity,
                workspace_path=declaration.workspace_ref.workspace_path,
            )
            selected = result.get("selected_card", {})
            selected = dict(selected) if isinstance(selected, Mapping) else {}
            selected_title = str(selected.get("title", "")).strip()
            named_identity_matches = (
                target.focus_mode != "named"
                or (
                    bool(selected_title)
                    and _focus_key(selected_title)
                    == _focus_key(target.focus_identity)
                )
            )
            named_identity_conflicts = (
                target.focus_mode == "named"
                and bool(selected_title)
                and not named_identity_matches
            )
            resolved_focus_identity = (
                target.focus_identity
                if target.focus_mode == "named"
                else selected_title
            )
            resolved_focus_is_valid = bool(resolved_focus_identity) and (
                professional_lens_focus_identity_is_valid(
                    resolved_focus_identity
                )
            )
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
            if named_identity_conflicts:
                outcome = VerificationOutcome(
                    "unavailable",
                    ("professional_lens.named_identity_mismatch",),
                )
            if selected_title and not resolved_focus_is_valid:
                outcome = VerificationOutcome(
                    "unavailable",
                    ("professional_lens.focus_identity_invalid",),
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
                and named_identity_matches
                and resolved_focus_is_valid
                and outcome.status != "blocked"
                and exact_failure is None
            )
            if not accepted:
                reason = str(
                    (exact_failure or {}).get("reason")
                    or (exact_failure or {}).get("status")
                    or (
                        "professional_lens_named_identity_mismatch"
                        if named_identity_conflicts
                        else (
                            "professional_lens_focus_identity_invalid"
                            if selected_title and not resolved_focus_is_valid
                            else ""
                        )
                    )
                    or result.get("reason")
                    or result.get("status")
                    or "handbook_exact_evidence_missing"
                )
                skipped.append(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": reason,
                        "subject_user_id": subject_user_id,
                        "focus_identity": target.focus_identity,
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
                for prior_mode in prior_modes:
                    if prior_mode.state == "closed":
                        continue
                    next_state = (
                        "closed"
                        if terminal
                        else "paused"
                        if prior_mode.state == "paused"
                        else "dirty"
                    )
                    all_modes.append(
                        prior_mode
                        if prior_mode.state == next_state
                        else prior_mode.transition(next_state)
                    )
                if outcome.status == "blocked":
                    conflicts.append(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": outcome.reasons[0],
                            "subject_user_id": subject_user_id,
                            "focus_identity": target.focus_identity,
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
                        (
                            f"这是 {subject_user_id} 已分享的"
                            f"“{resolved_focus_identity}”方法投影，不是项目正式事实"
                        ),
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
                            "focus": _focus_key(resolved_focus_identity),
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
                    # A future-only activation has established its selector
                    # and authorization but has not delivered method claims
                    # into the Agent window.  Keep that distinct from dirty
                    # evidence so it cannot block formal completion.
                    state=(
                        "active"
                        if declaration.consumption_request.output_use
                        in allowed_uses
                        else "pending_delivery"
                    ),
                    payload=ProfessionalLensModePayload(
                        subject_user_id=subject_user_id,
                        focus_identity=resolved_focus_identity,
                        allowed_uses=allowed_uses,
                    ),
                )
            else:
                mode_id = ""
            payload = ProfessionalLensViewPayload(
                subject_user_id=subject_user_id,
                focus_identity=resolved_focus_identity,
                use_contract_kind=(
                    "persistent_output"
                    if target.persistent
                    else "one_shot_capability"
                ),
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
                    (
                        f"后续仅在 {', '.join(allowed_uses)} 中应用 "
                        f"{subject_user_id} 已分享的“{resolved_focus_identity}”。"
                    )
                    if target.persistent
                    else (
                        f"仅在本次 {declaration.consumption_request.output_target} "
                        f"的 {target.capability} 动作中使用 {subject_user_id} "
                        f"已分享的“{resolved_focus_identity}”。"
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
            dependency_requirement=(
                "not_required"
                if local_transition_count
                and not has_non_transition_command
                and not activations
                else "required"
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
