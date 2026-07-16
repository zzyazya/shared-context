from pathlib import Path

from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
)
from shared_context.central.registry import CentralRegistry
from shared_context.contracts.models import Identity
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.storage import JsonStore


def test_central_business_directories_are_created_only_on_real_write(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    paths.ensure()
    registry = CentralRegistry(JsonStore(paths))

    for directory in (
        paths.team_overview_root,
        paths.team_resources,
        paths.team_projects,
        paths.team_users,
        paths.team_capabilities,
        paths.team_timeline_root,
        paths.team_indexes_root,
    ):
        assert not directory.exists()
    identity = Identity("gz1001", "Owner", "team-a", "endpoint-a")
    assert registry.search_resources(identity, query="anything")["resources"] == []
    empty_meta = registry.search_meta(identity)
    assert empty_meta["resource_count"] == 0
    assert empty_meta["index_state"] == "empty_unmaterialized"
    assert empty_meta["uses_loaded_compact_index"] is False
    assert not paths.team_search_current.exists()
    assert not paths.team_indexes_root.exists()

    repository = CentralGeneratedAssetRepository(paths)
    assert repository.coordinator.control_db_path.is_file()
    assert not repository.coordinator.staging_root.exists()
    assert not repository.coordinator.committed_object_root.exists()
    assert not repository.catalog_snapshot_root.exists()

    status = repository.storage_status()
    assert status["routes"]["design_thinking"][
        "canonical_resources"
    ] == 0
    assert status["routes"]["user_distillation"][
        "pending_proposals"
    ] == 0
