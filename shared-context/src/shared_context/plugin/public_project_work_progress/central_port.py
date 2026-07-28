from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Protocol

from ...contracts.models import WorkspaceRecord
from ..state import repo_fingerprint_for_path
from .models import BackgroundSnapshot


class PublicProjectWorkBackgroundPort(Protocol):
    """Only the authority and submission surface needed by background Route work."""

    def fetch_background_snapshot(
        self,
        *,
        workspace: WorkspaceRecord,
    ) -> BackgroundSnapshot | Mapping[str, Any]: ...

    def submit_catalog_proposal(
        self,
        proposal: Mapping[str, Any],
    ) -> Mapping[str, Any]: ...

    def submit_work_package_contribution(
        self,
        observation: Mapping[str, Any],
    ) -> Mapping[str, Any]: ...

    def get_submission_receipt(
        self,
        *,
        project_id: str,
        message_id: str,
        payload_hash: str,
    ) -> Mapping[str, Any]: ...


class TeamBackgroundClient(Protocol):
    """Structural subset of HttpTeamBrokerClient; no foreground command API."""

    def fetch_public_project_work_background_snapshot(
        self,
        *,
        workspace_id: str,
        repo_fingerprint: str,
    ) -> dict[str, Any]: ...

    def submit_public_project_work_catalog_proposal(
        self,
        proposal: Mapping[str, Any],
    ) -> dict[str, Any]: ...

    def submit_public_project_work_package_contribution(
        self,
        observation: Mapping[str, Any],
    ) -> dict[str, Any]: ...

    def public_project_work_submission_receipt(
        self,
        *,
        project_id: str,
        submission_id: str,
        payload_hash: str,
    ) -> dict[str, Any]: ...


class TeamClientPublicProjectWorkBackgroundPort:
    def __init__(self, client: TeamBackgroundClient):
        self.client = client

    def fetch_background_snapshot(
        self,
        *,
        workspace: WorkspaceRecord,
    ) -> Mapping[str, Any]:
        return self.client.fetch_public_project_work_background_snapshot(
            workspace_id=workspace.workspace_id,
            repo_fingerprint=repo_fingerprint_for_path(
                Path(workspace.root_path)
            ),
        )

    def submit_catalog_proposal(
        self,
        proposal: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        return self.client.submit_public_project_work_catalog_proposal(proposal)

    def submit_work_package_contribution(
        self,
        observation: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        return self.client.submit_public_project_work_package_contribution(
            observation
        )

    def get_submission_receipt(
        self,
        *,
        project_id: str,
        message_id: str,
        payload_hash: str,
    ) -> Mapping[str, Any]:
        return self.client.public_project_work_submission_receipt(
            project_id=project_id,
            submission_id=message_id,
            payload_hash=payload_hash,
        )


__all__ = [
    "PublicProjectWorkBackgroundPort",
    "TeamClientPublicProjectWorkBackgroundPort",
]
