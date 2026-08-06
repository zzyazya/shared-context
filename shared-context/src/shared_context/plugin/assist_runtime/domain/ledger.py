from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from ._validation import (
    AssistDomainError,
    MAX_OUTPUT_TARGET_LENGTH,
    bounded_text,
    bounded_token,
    opaque_id,
    positive_int,
    require_exact_fields,
    require_mapping,
    string_tuple,
)
from .output_use import ASSIST_OUTPUT_USES


LEDGER_ENTRY_SCHEMA = "assist_context_ledger_entry.v2"


def timestamp(value: Any, label: str) -> str:
    normalized = bounded_text(value, label, maximum=64, required=True)
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AssistDomainError(f"{label}_invalid") from exc
    if parsed.tzinfo is None:
        raise AssistDomainError(f"{label}_timezone_required")
    return normalized


@dataclass(frozen=True)
class LedgerEntry:
    entry_id: str
    ledger_sequence: int
    task_id: str
    task_generation: int
    aggregate_revision: int
    decision_id: str
    request_id: str
    evidence_binding_id: str
    evidence_claim_ref: str
    consumption_capability: str
    output_target: str
    output_use: str
    action_delta: str
    usage_boundary: tuple[str, ...]
    delivered_at: str

    def __post_init__(self) -> None:
        opaque_id(self.entry_id, "ledger_entry_id")
        positive_int(self.ledger_sequence, "ledger_sequence")
        opaque_id(self.task_id, "task_id")
        positive_int(self.task_generation, "task_generation")
        positive_int(self.aggregate_revision, "aggregate_revision")
        opaque_id(self.decision_id, "decision_id")
        opaque_id(self.request_id, "request_id")
        opaque_id(self.evidence_binding_id, "evidence_binding_id")
        opaque_id(self.evidence_claim_ref, "evidence_claim_ref")
        bounded_token(self.consumption_capability, "consumption_capability")
        # Keep the ledger representation identical to ConsumptionRequest and
        # ConsumptionEnvelope: Agents may provide a bounded natural-language
        # output target, including whitespace and Unicode.
        bounded_text(
            self.output_target,
            "output_target",
            maximum=MAX_OUTPUT_TARGET_LENGTH,
            required=True,
        )
        output_use = bounded_token(self.output_use, "output_use")
        if output_use not in ASSIST_OUTPUT_USES:
            raise AssistDomainError("ledger_output_use_invalid")
        bounded_text(self.action_delta, "action_delta", maximum=4000, required=True)
        string_tuple(
            self.usage_boundary,
            "usage_boundary",
            maximum_items=32,
            item_maximum=512,
            allow_empty=False,
        )
        timestamp(self.delivered_at, "delivered_at")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": LEDGER_ENTRY_SCHEMA,
            "entry_id": self.entry_id,
            "ledger_sequence": self.ledger_sequence,
            "task_id": self.task_id,
            "task_generation": self.task_generation,
            "aggregate_revision": self.aggregate_revision,
            "decision_id": self.decision_id,
            "request_id": self.request_id,
            "evidence_binding_id": self.evidence_binding_id,
            "evidence_claim_ref": self.evidence_claim_ref,
            "consumption_capability": self.consumption_capability,
            "output_target": self.output_target,
            "output_use": self.output_use,
            "action_delta": self.action_delta,
            "usage_boundary": list(self.usage_boundary),
            "delivered_at": self.delivered_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "LedgerEntry":
        data = require_mapping(value, "ledger_entry")
        require_exact_fields(
            data,
            {
                "schema",
                "entry_id",
                "ledger_sequence",
                "task_id",
                "task_generation",
                "aggregate_revision",
                "decision_id",
                "request_id",
                "evidence_binding_id",
                "evidence_claim_ref",
                "consumption_capability",
                "output_target",
                "output_use",
                "action_delta",
                "usage_boundary",
                "delivered_at",
            },
            "ledger_entry",
        )
        if data["schema"] != LEDGER_ENTRY_SCHEMA:
            raise AssistDomainError("ledger_entry_schema_invalid")
        return cls(
            entry_id=opaque_id(data["entry_id"], "ledger_entry_id"),
            ledger_sequence=positive_int(data["ledger_sequence"], "ledger_sequence"),
            task_id=opaque_id(data["task_id"], "task_id"),
            task_generation=positive_int(data["task_generation"], "task_generation"),
            aggregate_revision=positive_int(
                data["aggregate_revision"], "aggregate_revision"
            ),
            decision_id=opaque_id(data["decision_id"], "decision_id"),
            request_id=opaque_id(data["request_id"], "request_id"),
            evidence_binding_id=opaque_id(
                data["evidence_binding_id"], "evidence_binding_id"
            ),
            evidence_claim_ref=opaque_id(
                data["evidence_claim_ref"], "evidence_claim_ref"
            ),
            consumption_capability=bounded_token(
                data["consumption_capability"], "consumption_capability"
            ),
            output_target=bounded_text(
                data["output_target"],
                "output_target",
                maximum=MAX_OUTPUT_TARGET_LENGTH,
                required=True,
            ),
            output_use=bounded_token(data["output_use"], "output_use"),
            action_delta=bounded_text(
                data["action_delta"], "action_delta", maximum=4000, required=True
            ),
            usage_boundary=string_tuple(
                data["usage_boundary"],
                "usage_boundary",
                maximum_items=32,
                item_maximum=512,
                allow_empty=False,
            ),
            delivered_at=timestamp(data["delivered_at"], "delivered_at"),
        )


__all__ = ["LEDGER_ENTRY_SCHEMA", "LedgerEntry", "timestamp"]
