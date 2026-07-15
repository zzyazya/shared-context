from __future__ import annotations

from typing import Any

from .lease_heartbeat import LeaseLostError
from .window_activity import WindowActivityTracker


class WorkspaceBackgroundAdmission:
    """Route-neutral background execution admission.

    Consumers ask whether a workspace may still run in the background; they do
    not know which producer claim or window lease caused the opportunity.
    """

    def __init__(self, state: Any) -> None:
        self._tracker = WindowActivityTracker(state)

    def assert_allowed(
        self,
        workspace_id: str,
        *,
        allow_recent_agent: str = "",
        allow_recent_through_observed_order: int = 0,
    ) -> None:
        admission = self._tracker.background_admission(
            workspace_id,
            allow_recent_agent=allow_recent_agent,
            allow_recent_through_observed_order=(
                allow_recent_through_observed_order
            ),
        )
        if not admission["allowed"]:
            raise LeaseLostError(str(admission["reason"]))


__all__ = ["WorkspaceBackgroundAdmission"]
