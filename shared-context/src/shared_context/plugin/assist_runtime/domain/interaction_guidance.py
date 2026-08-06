from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ._validation import (
    AssistDomainError,
    boolean,
    bounded_text,
    bounded_token,
    ensure_json_value,
    require_exact_fields,
    require_mapping,
    string_tuple,
)


INTERACTION_GUIDANCE_SCHEMA = "assist_interaction_guidance.v1"
DELIVERY_INTENTS = frozenset(
    {"silent", "answer", "apply", "warn", "ask", "explore"}
)
GUIDANCE_CONFIDENCE_LEVELS = frozenset({"high", "medium", "low"})
GUIDANCE_IMPACT_LEVELS = frozenset({"high", "medium", "low"})
HIDE_BY_DEFAULT_CATEGORIES = frozenset(
    {
        "internal_identifiers",
        "revision_and_selector",
        "transport_and_schema_fields",
        "diagnostic_details",
    }
)


@dataclass(frozen=True)
class InteractionGuidance:
    """One cross-Route delivery boundary for the Agent.

    This contract deliberately describes intent rather than presentation.  It
    contains no renderer, card, chart, button, Host, or Route-specific field.
    The Agent keeps responsibility for expressing the already-authorized facts
    in a form suited to the complete conversation and available Host features.
    """

    delivery_intent: str
    confidence: str
    impact: str
    decision_required: bool
    must_convey: tuple[str, ...]
    hide_by_default: tuple[str, ...]
    recommended_direction: str
    detail_refs: tuple[str, ...]
    agent_instruction: str

    def __post_init__(self) -> None:
        intent = bounded_token(
            self.delivery_intent,
            "interaction_guidance_delivery_intent",
        )
        if intent not in DELIVERY_INTENTS:
            raise AssistDomainError(
                "interaction_guidance_delivery_intent_invalid"
            )
        object.__setattr__(self, "delivery_intent", intent)

        confidence = bounded_token(
            self.confidence,
            "interaction_guidance_confidence",
        )
        if confidence not in GUIDANCE_CONFIDENCE_LEVELS:
            raise AssistDomainError("interaction_guidance_confidence_invalid")
        object.__setattr__(self, "confidence", confidence)

        impact = bounded_token(self.impact, "interaction_guidance_impact")
        if impact not in GUIDANCE_IMPACT_LEVELS:
            raise AssistDomainError("interaction_guidance_impact_invalid")
        object.__setattr__(self, "impact", impact)

        decision_required = boolean(
            self.decision_required,
            "interaction_guidance_decision_required",
        )
        object.__setattr__(self, "decision_required", decision_required)

        must_convey = string_tuple(
            self.must_convey,
            "interaction_guidance_must_convey",
            maximum_items=8,
            item_maximum=4000,
        )
        object.__setattr__(self, "must_convey", must_convey)

        hidden = string_tuple(
            self.hide_by_default,
            "interaction_guidance_hide_by_default",
            maximum_items=len(HIDE_BY_DEFAULT_CATEGORIES),
            item_maximum=64,
            allow_empty=False,
        )
        if any(item not in HIDE_BY_DEFAULT_CATEGORIES for item in hidden):
            raise AssistDomainError(
                "interaction_guidance_hide_by_default_invalid"
            )
        object.__setattr__(self, "hide_by_default", hidden)

        object.__setattr__(
            self,
            "recommended_direction",
            bounded_text(
                self.recommended_direction,
                "interaction_guidance_recommended_direction",
                maximum=1500,
            ),
        )
        object.__setattr__(
            self,
            "detail_refs",
            string_tuple(
                self.detail_refs,
                "interaction_guidance_detail_refs",
                maximum_items=32,
                item_maximum=256,
            ),
        )
        object.__setattr__(
            self,
            "agent_instruction",
            bounded_text(
                self.agent_instruction,
                "interaction_guidance_agent_instruction",
                maximum=4000,
                required=True,
            ),
        )

        if decision_required != (intent == "ask"):
            raise AssistDomainError(
                "interaction_guidance_decision_matrix_invalid"
            )
        if intent == "silent" and must_convey:
            raise AssistDomainError(
                "interaction_guidance_silent_must_convey_forbidden"
            )
        if intent in {"ask", "warn"} and not must_convey:
            raise AssistDomainError(
                "interaction_guidance_visible_boundary_required"
            )
        ensure_json_value(
            self.to_dict(),
            "interaction_guidance",
            max_bytes=24_000,
        )

    @property
    def schema(self) -> str:
        return INTERACTION_GUIDANCE_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": INTERACTION_GUIDANCE_SCHEMA,
            "delivery_intent": self.delivery_intent,
            "confidence": self.confidence,
            "impact": self.impact,
            "decision_required": self.decision_required,
            "must_convey": list(self.must_convey),
            "hide_by_default": list(self.hide_by_default),
            "recommended_direction": self.recommended_direction,
            "detail_refs": list(self.detail_refs),
            "agent_instruction": self.agent_instruction,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "InteractionGuidance":
        data = require_mapping(value, "interaction_guidance")
        require_exact_fields(
            data,
            {
                "schema",
                "delivery_intent",
                "confidence",
                "impact",
                "decision_required",
                "must_convey",
                "hide_by_default",
                "recommended_direction",
                "detail_refs",
                "agent_instruction",
            },
            "interaction_guidance",
        )
        if data["schema"] != INTERACTION_GUIDANCE_SCHEMA:
            raise AssistDomainError("interaction_guidance_schema_invalid")
        arrays: dict[str, tuple[Any, ...]] = {}
        for name in ("must_convey", "hide_by_default", "detail_refs"):
            raw = data[name]
            if isinstance(raw, (str, bytes)) or not isinstance(
                raw, (list, tuple)
            ):
                raise AssistDomainError(
                    f"interaction_guidance_{name}_array_required"
                )
            arrays[name] = tuple(raw)
        return cls(
            delivery_intent=data["delivery_intent"],
            confidence=data["confidence"],
            impact=data["impact"],
            decision_required=data["decision_required"],
            must_convey=arrays["must_convey"],
            hide_by_default=arrays["hide_by_default"],
            recommended_direction=data["recommended_direction"],
            detail_refs=arrays["detail_refs"],
            agent_instruction=data["agent_instruction"],
        )


__all__ = [
    "DELIVERY_INTENTS",
    "GUIDANCE_CONFIDENCE_LEVELS",
    "GUIDANCE_IMPACT_LEVELS",
    "HIDE_BY_DEFAULT_CATEGORIES",
    "INTERACTION_GUIDANCE_SCHEMA",
    "InteractionGuidance",
]
