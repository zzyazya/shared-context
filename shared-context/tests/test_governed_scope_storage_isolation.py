from __future__ import annotations

from pathlib import Path

import pytest

from shared_context.central.broker import TeamBroker
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernanceConflictError,
    GovernedScopeDirectory,
)
from shared_context.contracts.models import (
    Identity,
    ProjectMaintainer,
    ProjectRecord,
)
from shared_context.contracts.paths import ContextPaths


def test_local_scope_replica_cannot_overwrite_shared_central_authority(
    tmp_path: Path,
) -> None:
    team_home = tmp_path / "team"
    broker = TeamBroker(team_home)
    owner = Identity("gz1001", "owner-endpoint", team_id="team-a")
    member = AuthenticatedPrincipal(
        "gz1002",
        "member-endpoint",
        "team-a",
    )
    created = broker.upsert_project(
        ProjectRecord(
            project_id="project-a",
            display_name="Project A",
            workspace_ids=["workspace-a"],
            governance_state="private",
            maintainers=[ProjectMaintainer(user_id=owner.user_id)],
            member_user_ids=[owner.user_id],
            created_by=owner.user_id,
        ),
        owner,
    )
    assert created["status"] == "ok"
    assert broker.set_project_members(
        "project-a",
        [owner.user_id, member.user_id],
        owner,
    )["status"] == "ok"

    page = broker.scope_directory.list_authorized_governed_scopes(
        member,
        "read",
        limit=500,
    )
    central_catalog_before = broker.scope_directory.catalog_path.read_bytes()
    local_paths = ContextPaths(tmp_path / "member-home", team_home)
    replica = GovernedScopeDirectory(
        local_paths,
        storage_plane="local_replica",
    )
    replaced = replica.replace_central_authorized_snapshot(
        member,
        page["items"],
        source_catalog_revision=page["catalog_revision"],
    )

    assert replaced["status"] == "updated"
    assert broker.scope_directory.catalog_path.read_bytes() == (
        central_catalog_before
    )
    assert replica.catalog_path != broker.scope_directory.catalog_path
    assert replica.root.is_relative_to(local_paths.root)
    assert not replica.root.is_relative_to(team_home)
    assert replica.get_governed_scope(page["items"][0]["scope_ref"])

    with pytest.raises(
        GovernanceConflictError,
        match="central_scope_authority_snapshot_replace_forbidden",
    ):
        broker.scope_directory.replace_central_authorized_snapshot(
            member,
            page["items"],
            source_catalog_revision=page["catalog_revision"],
        )


def test_internal_scope_snapshot_paginates_or_fails_explicitly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = GovernedScopeDirectory(
        ContextPaths(tmp_path / "central-home", tmp_path / "team")
    )
    principal = AuthenticatedPrincipal("gz1001", "endpoint", "team-a")
    records = [
        {
            "scope_ref": f"scope-{index:04d}",
            "scope_type": "project",
            "subject_id": f"project-{index:04d}",
        }
        for index in range(501)
    ]

    def page(
        _principal,
        _operation,
        *,
        cursor=0,
        limit=200,
        expected_catalog_revision=None,
    ) -> dict:
        assert expected_catalog_revision in {None, 7}
        items = records[cursor : cursor + limit]
        next_cursor = cursor + len(items)
        return {
            "items": items,
            "cursor": cursor,
            "next_cursor": (
                next_cursor if next_cursor < len(records) else None
            ),
            "catalog_revision": 7,
        }

    monkeypatch.setattr(
        directory,
        "list_authorized_governed_scopes",
        page,
    )

    snapshot = directory.collect_authorized_governed_scopes(principal, "read")
    assert len(snapshot["items"]) == 501
    assert snapshot["catalog_revision"] == 7
    with pytest.raises(
        GovernanceConflictError,
        match="governed_scope_authorized_snapshot_limit_exceeded",
    ):
        directory.collect_authorized_governed_scopes(
            principal,
            "read",
            max_records=500,
        )
