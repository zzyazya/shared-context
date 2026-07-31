from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ._validation import (
    AssistDomainError,
    bounded_token,
    require_exact_fields,
    require_mapping,
    string_tuple,
)


VERIFICATION_OUTCOME_SCHEMA = "assist_verification_outcome.v1"
VERIFICATION_STATUSES = frozenset(
    {"not_applicable", "passed", "blocked", "incomplete", "unavailable"}
)
_VERIFICATION_PRECEDENCE = {
    "not_applicable": 0,
    "passed": 1,
    "incomplete": 2,
    "unavailable": 3,
    "blocked": 4,
}


@dataclass(frozen=True)
class VerificationOutcome:
    """Authority-backed verification result for one checkpoint.

    Reasons are stable machine tokens.  Human completion claims deliberately
    do not appear in this contract: they are inputs to verification, never
    proof that verification passed.
    """

    status: str
    reasons: tuple[str, ...]

    def __post_init__(self) -> None:
        status = bounded_token(self.status, "verification_status")
        if status not in VERIFICATION_STATUSES:
            raise AssistDomainError("verification_status_invalid")
        reasons = string_tuple(
            self.reasons,
            "verification_reasons",
            maximum_items=128,
            item_maximum=192,
            allow_empty=False,
        )
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "reasons", reasons)

    @classmethod
    def not_applicable(cls) -> "VerificationOutcome":
        return cls("not_applicable", ("checkpoint.not_verify",))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": VERIFICATION_OUTCOME_SCHEMA,
            "status": self.status,
            "reasons": list(self.reasons),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "VerificationOutcome":
        data = require_mapping(value, "verification_outcome")
        require_exact_fields(
            data,
            {"schema", "status", "reasons"},
            "verification_outcome",
        )
        if data["schema"] != VERIFICATION_OUTCOME_SCHEMA:
            raise AssistDomainError("verification_outcome_schema_invalid")
        return cls(
            status=bounded_token(data["status"], "verification_status"),
            reasons=string_tuple(
                data["reasons"],
                "verification_reasons",
                maximum_items=128,
                item_maximum=192,
                allow_empty=False,
            ),
        )


def merge_verification_outcomes(
    values: Iterable[VerificationOutcome],
    *,
    default: VerificationOutcome | None = None,
) -> VerificationOutcome:
    outcomes = tuple(values)
    if not outcomes:
        if default is None:
            raise AssistDomainError("verification_outcome_required")
        return default
    if any(not isinstance(item, VerificationOutcome) for item in outcomes):
        raise AssistDomainError("verification_outcome_invalid")
    selected_status = max(
        (item.status for item in outcomes),
        key=lambda status: _VERIFICATION_PRECEDENCE[status],
    )
    reasons = tuple(
        dict.fromkeys(
            reason
            for item in outcomes
            if item.status != "not_applicable"
            for reason in item.reasons
        )
    )
    if not reasons:
        reasons = tuple(
            dict.fromkeys(reason for item in outcomes for reason in item.reasons)
        )
    return VerificationOutcome(selected_status, reasons)


__all__ = [
    "VERIFICATION_OUTCOME_SCHEMA",
    "VERIFICATION_STATUSES",
    "VerificationOutcome",
    "merge_verification_outcomes",
]
