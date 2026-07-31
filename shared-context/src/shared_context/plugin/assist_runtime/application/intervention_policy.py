from __future__ import annotations

from dataclasses import dataclass

from ..domain.consumption_envelope import ConflictViewPayload, ConsumptionEnvelope


@dataclass(frozen=True)
class InterventionDecision:
    intervention: str
    reason: str
    user_message: str | None


class InterventionPolicy:
    """Choose the value and handling of a context action.

    This decision does not determine user visibility.  NotificationPolicy
    separately applies task-local attention controls after the kernel has
    produced its Consumption Envelopes and typed mandatory signals.
    """

    def decide(
        self,
        envelopes: tuple[ConsumptionEnvelope, ...],
        *,
        conflicts: tuple[dict, ...] = (),
        partial: bool = False,
    ) -> InterventionDecision:
        payload_conflicts = tuple(
            conflict
            for envelope in envelopes
            if isinstance(envelope.payload, ConflictViewPayload)
            for conflict in envelope.payload.conflicts
        )
        requires_direction = any(
            str(item.get("resolution_required", "user_direction"))
            == "user_direction"
            for item in conflicts
        ) or any(
            item.resolution_required == "user_direction"
            for item in payload_conflicts
        )
        if requires_direction:
            return InterventionDecision(
                "ask_user",
                "authoritative_conflict_requires_direction",
                "发现会影响当前动作的正式冲突，需要你确认采用哪一方向。",
            )
        automatic_precedence = any(
            str(item.get("resolution_required", ""))
            == "automatic_precedence"
            for item in conflicts
        ) or any(
            item.resolution_required == "automatic_precedence"
            for item in payload_conflicts
        )
        if automatic_precedence:
            return InterventionDecision(
                "suggest",
                "lower_authority_context_suppressed",
                "一项较低权威上下文与正式事实冲突，本轮已按权威边界停用。",
            )
        if not envelopes:
            return InterventionDecision("no_op", "no_action_delta", None)
        if partial or any(item.freshness in {"pending", "unverified"} for item in envelopes):
            return InterventionDecision(
                "suggest",
                "useful_context_requires_boundary_disclosure",
                "找到可能有帮助的上下文，但其投影或新鲜度仍需注意。",
            )
        if all(item.confidence == "high" for item in envelopes):
            return InterventionDecision(
                "silent_load",
                "exact_authorized_action_delta",
                None,
            )
        return InterventionDecision(
            "suggest",
            "context_value_not_high_confidence",
            "有一项上下文可能改变当前动作，建议先查看它的适用边界。",
        )


__all__ = ["InterventionDecision", "InterventionPolicy"]
