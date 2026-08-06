from __future__ import annotations

import json
from typing import TYPE_CHECKING

from shared_context.contracts.utils import sha256_text

from ..domain.attention_policy import TaskAttentionPolicy
from ..domain.notification_decision import (
    MAX_NOTIFICATION_ITEMS,
    NotificationDecision,
    NotificationNoticeItem,
    NotificationOpportunity,
)

if TYPE_CHECKING:
    from .consumption_kernel import KernelDecision


_PROFILE_NOTICE_KINDS: dict[str, str | None] = {
    "project_context.v1": "project_context_delta",
    # Route 2 owns design-delta semantics because only the Adapter can
    # distinguish an initial explain/apply Envelope from a real semantic
    # watch delta.  ``None`` prevents this presentation policy from guessing
    # a delta merely from the transport profile.
    "design_decision.v1": None,
    "user_professional_lens.v1": "professional_lens",
    "public_work.v1": "work_delta",
}


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _message(
    values: tuple[NotificationOpportunity, ...],
    *,
    limit: int = 4000,
) -> str:
    selected: list[str] = []
    used = 0
    for value in values:
        message = value.message
        if message in selected:
            continue
        separator = 1 if selected else 0
        remaining = limit - used - separator
        if remaining <= 0:
            break
        selected.append(message[:remaining])
        used += len(selected[-1]) + separator
    return "\n".join(selected)


class NotificationPolicy:
    """Decide user visibility without changing context consumption.

    Consumption Envelopes have already been delivered to the Agent when this
    policy runs.  Suppression therefore changes only the user-facing prompt;
    Evidence Bindings, Context Lease, Cursor, Mode and Ledger state remain
    governed by the independent consumption decision.
    """

    @staticmethod
    def _optional_opportunities(
        decision: "KernelDecision",
    ) -> tuple[NotificationOpportunity, ...]:
        if decision.intervention.intervention != "suggest":
            return ()
        message = (
            decision.intervention.user_message
            or "有一项上下文可能改变当前动作，请留意它的适用边界。"
        )
        values: list[NotificationOpportunity] = []
        for envelope in decision.envelopes:
            notice_kind = _PROFILE_NOTICE_KINDS.get(
                envelope.profile_id,
                "general_context_suggestion",
            )
            if notice_kind is None:
                continue
            values.append(
                NotificationOpportunity(
                    notice_key=sha256_text(
                        _canonical_json(
                            {
                                "notice_kind": notice_kind,
                                "envelope_id": envelope.envelope_id,
                                "action_delta": envelope.action_delta,
                            }
                        )
                    ),
                    notice_kind=notice_kind,
                    message=message,
                )
            )
        return tuple(values)

    @staticmethod
    def _bounded_opportunities(
        values: tuple[NotificationOpportunity, ...],
    ) -> tuple[NotificationOpportunity, ...]:
        ordered = tuple(
            sorted(
                values,
                key=lambda item: (
                    0 if item.required else 1,
                    item.notice_kind,
                    item.notice_key,
                ),
            )
        )
        if len(ordered) <= MAX_NOTIFICATION_ITEMS:
            return ordered
        # Never truncate a mandatory boundary merely to fit the response.
        # A pathological fan-out is compressed by kind into an exact set
        # identity, keeping the public decision bounded to at most nine kinds.
        grouped: dict[str, list[NotificationOpportunity]] = {}
        for item in ordered:
            grouped.setdefault(item.notice_kind, []).append(item)
        return tuple(
            NotificationOpportunity(
                notice_key=sha256_text(
                    _canonical_json(
                        {
                            "notice_kind": kind,
                            "notice_keys": [item.notice_key for item in items],
                        }
                    )
                ),
                notice_kind=kind,
                # A compressed opportunity is itself a domain object whose
                # message contract is 2,000 characters.  The final delivered
                # NotificationDecision may still combine kinds up to 4,000.
                message=_message(tuple(items), limit=2000),
            )
            for kind, items in sorted(
                grouped.items(),
                key=lambda pair: (
                    0 if pair[1][0].required else 1,
                    pair[0],
                ),
            )
        )

    def decide(
        self,
        decision: "KernelDecision",
        attention_policy: TaskAttentionPolicy,
        *,
        observed_at: str,
    ) -> tuple[NotificationDecision, TaskAttentionPolicy]:
        if not isinstance(attention_policy, TaskAttentionPolicy):
            raise ValueError("notification_attention_policy_required")
        by_key: dict[str, NotificationOpportunity] = {}
        for item in (
            *decision.policy_signals,
            *self._optional_opportunities(decision),
        ):
            by_key.setdefault(item.notice_key, item)
        opportunities = self._bounded_opportunities(
            tuple(by_key.values())
        )
        if not opportunities:
            return NotificationDecision.none(), attention_policy

        current = attention_policy
        delivered: list[NotificationOpportunity] = []
        suppressed: list[tuple[NotificationOpportunity, str]] = []
        for opportunity in opportunities:
            current, should_deliver, reason = (
                current.evaluate_notification_opportunity(
                    notice_key=opportunity.notice_key,
                    notice_kind=opportunity.notice_kind,
                    observed_at=observed_at,
                )
            )
            if should_deliver:
                delivered.append(opportunity)
            else:
                suppressed.append((opportunity, reason))

        if delivered:
            selected = tuple(delivered)
            return (
                NotificationDecision(
                    delivery="deliver",
                    required=any(item.required for item in selected),
                    reason=(
                        "required_notice_delivered"
                        if any(item.required for item in selected)
                        else "notice_delivered"
                    ),
                    message=_message(selected),
                    notice_items=tuple(
                        NotificationNoticeItem(
                            notice_key=item.notice_key,
                            notice_kind=item.notice_kind,
                        )
                        for item in selected
                    ),
                ),
                current,
            )

        selected = tuple(item for item, _ in suppressed)
        reasons = tuple(dict.fromkeys(reason for _, reason in suppressed))
        return (
            NotificationDecision(
                delivery="suppressed",
                required=any(item.required for item in selected),
                reason=(
                    reasons[0]
                    if len(reasons) == 1
                    else "all_notice_opportunities_suppressed"
                ),
                message="",
                notice_items=tuple(
                    NotificationNoticeItem(
                        notice_key=item.notice_key,
                        notice_kind=item.notice_kind,
                    )
                    for item in selected
                ),
            ),
            current,
        )


__all__ = ["NotificationPolicy"]
