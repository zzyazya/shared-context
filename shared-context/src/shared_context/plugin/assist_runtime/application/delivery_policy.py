from __future__ import annotations

from ..domain.consumption_envelope import (
    ConsumptionEnvelope,
    ProfessionalLensViewPayload,
)
from .contracts import CheckpointDeclaration


def envelope_is_agent_deliverable(
    envelope: ConsumptionEnvelope,
    declaration: CheckpointDeclaration,
) -> bool:
    """Return whether an Envelope may shape the current Agent output.

    Persistent Lens reads can establish or revalidate local Mode evidence even
    when the current deliverable is outside the user's allowed output uses.
    Those Envelopes are maintenance proof only: they must not enter composition,
    the Agent context budget, interaction guidance, delivery, or the usage
    Ledger.  One-shot Lens Envelopes already carry an explicit per-call
    capability contract and remain ordinary deliverables.
    """

    payload = envelope.payload
    return not (
        isinstance(payload, ProfessionalLensViewPayload)
        and payload.use_contract_kind == "persistent_output"
        and declaration.consumption_request.output_use
        not in payload.allowed_uses
    )


__all__ = ["envelope_is_agent_deliverable"]
