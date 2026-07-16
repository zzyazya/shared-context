from __future__ import annotations

from pathlib import Path

from shared_context.central.registry import (
    CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT,
    CentralRegistry,
    resource_path,
)
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
    WorkspaceRecord,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.policy import GovernedWorkspaceContext
from shared_context.contracts.storage import JsonStore
from shared_context.contracts.utils import sha256_text


def _resource(
    resource_id: str,
    *,
    owner_user_id: str,
    discover: list[str],
    quality: float,
    workspace_id: str = "",
) -> ResourceManifest:
    return ResourceManifest(
        resource_id=resource_id,
        resource_type="workflow",
        title=f"Needle workflow {resource_id}",
        owner_user_id=owner_user_id,
        workspace_id=workspace_id,
        space="project" if workspace_id else "team",
        visibility="project" if workspace_id else "team",
        source=ResourceSource(
            source_type="synthetic_catalog_resource",
            owner_endpoint_id=f"endpoint-{owner_user_id}",
            last_known_hash=sha256_text(resource_id),
        ),
        content_strategy=ContentStrategy(
            mode="reference_only",
            snapshot_policy="summary_only",
        ),
        access=AccessPolicy(
            discover=discover,
            read=list(discover),
            publish_state="shared",
        ),
        content_index=ContentIndex(
            summary="needle reusable workflow",
            tags=["needle"],
            intents=["needle"],
        ),
        quality=ResourceQuality(confidence=quality),
        status="shared",
    )


def test_acl_partition_prevents_hidden_candidates_from_spending_budget(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    registry = CentralRegistry(JsonStore(paths))
    requester = Identity("requester", "endpoint-requester", team_id="team-a")

    for index in range(CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT + 1):
        hidden = _resource(
            f"hidden-{index:04d}",
            owner_user_id="hidden-owner",
            discover=["project:secret-project"],
            quality=1.0,
            workspace_id="secret-project",
        )
        registry.store.write_json(
            resource_path(paths.team_resources, hidden.resource_id),
            hidden,
        )
    visible = _resource(
        "visible-needle",
        owner_user_id="visible-owner",
        discover=["team:team-a"],
        quality=0.1,
    )
    registry.store.write_json(
        resource_path(paths.team_resources, visible.resource_id),
        visible,
    )
    registry.rebuild_indexes()

    result = registry.search_resources(
        requester,
        query="needle",
        limit=10,
        rerank="off",
    )

    assert result["status"] == "ok"
    assert [item["resource_id"] for item in result["resources"]] == [
        visible.resource_id
    ]
    assert result["candidate_scanned"] == 1
    assert result["candidate_scanned"] <= CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT
    assert result["truncated"] is False
    assert result["index_hit_counts"]
    assert max(result["index_hit_counts"].values()) == 1


def test_workspace_ranking_hint_cannot_enter_an_unauthorized_project_partition(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    registry = CentralRegistry(JsonStore(paths))
    requester = Identity("requester", "endpoint-requester", team_id="team-a")
    hidden = _resource(
        "hidden-project-resource",
        owner_user_id="hidden-owner",
        discover=["project:secret-project"],
        quality=1.0,
        workspace_id="secret-project",
    )
    registry.store.write_json(
        resource_path(paths.team_resources, hidden.resource_id),
        hidden,
    )
    registry.rebuild_indexes()
    forged = GovernedWorkspaceContext(
        ranking_hint=WorkspaceRecord(
            workspace_id="secret-project",
            root_path="",
            display_name="Secret Project",
        ),
        authorized_workspace_ids=frozenset(),
        authorized_project_ids=frozenset(),
    )

    result = registry.search_resources(
        requester,
        workspace=forged,
        query="needle",
        scope="project",
        limit=10,
        rerank="off",
    )

    assert result["status"] == "ok"
    assert result["resources"] == []
    assert result["candidate_scanned"] == 0
    assert result["index_hit_counts"] == {}


def test_stale_posting_cannot_leak_hit_count_after_manifest_acl_withdrawal(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    registry = CentralRegistry(JsonStore(paths))
    requester = Identity("requester", "endpoint-requester", team_id="team-a")
    withdrawn: list[ResourceManifest] = []
    for index in range(CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT + 1):
        resource = _resource(
            f"withdrawn-{index:04d}",
            owner_user_id="visible-owner",
            discover=["team:team-a"],
            quality=1.0,
        )
        withdrawn.append(resource)
        registry.store.write_json(
            resource_path(paths.team_resources, resource.resource_id),
            resource,
        )
    still_visible = _resource(
        "still-visible",
        owner_user_id="visible-owner",
        discover=["team:team-a"],
        quality=0.1,
    )
    registry.store.write_json(
        resource_path(paths.team_resources, still_visible.resource_id),
        still_visible,
    )
    registry.rebuild_indexes()

    # Model the short race in which authority is already withdrawn while a
    # reader still holds the previous immutable generation.
    for resource in withdrawn:
        resource.access.discover = ["user:visible-owner"]
        resource.access.read = ["user:visible-owner"]
        registry.store.write_json(
            resource_path(paths.team_resources, resource.resource_id),
            resource,
        )

    result = registry.search_resources(
        requester,
        query="needle",
        limit=10,
        rerank="off",
    )

    assert result["status"] == "index_unavailable"
    assert result["reason"] == "central_search_generation_authority_stale"
    assert result["resources"] == []
    assert result["candidate_scanned"] == 0
    assert result["index_hit_counts"] == {}


def test_search_fails_closed_while_authority_mutation_lock_is_held(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    registry = CentralRegistry(JsonStore(paths))
    requester = Identity("requester", "endpoint-requester", team_id="team-a")
    visible = _resource(
        "visible-during-mutation",
        owner_user_id="visible-owner",
        discover=["team:team-a"],
        quality=1.0,
    )
    registry.store.write_json(
        resource_path(paths.team_resources, visible.resource_id),
        visible,
    )
    registry.rebuild_indexes()

    with registry.store.lock():
        result = registry.search_resources(
            requester,
            query="needle",
            limit=10,
            rerank="off",
        )

    assert result["status"] == "index_unavailable"
    assert result["reason"] == "central_search_authority_update_in_progress"
    assert result["resources"] == []
    assert result["candidate_scanned"] == 0
