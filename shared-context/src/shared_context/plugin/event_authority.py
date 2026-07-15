from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class ProducerExecutionAuthority:
    """Opaque producer-owned authority passed beside, never inside, an event.

    Payload fields describe an observation.  This envelope proves that the
    producer still owns the durable lease which makes consuming that
    observation safe.  Generic emitters cannot obtain authority by copying an
    event payload.
    """

    event_name: str
    authority_owner: str
    authority_kind: str
    workspace_id: str
    authority_id: str
    generation: int
    lease_token: str = field(repr=False)
    facts: Mapping[str, Any] = field(default_factory=dict)


__all__ = ["ProducerExecutionAuthority"]
