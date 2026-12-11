from __future__ import annotations

from pathlib import Path

import pytest

from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    ResourceManifest,
    ResourceSource,
)
from shared_context.contracts.utils import to_plain
from shared_context.plugin.artifact_registry import (
    ArtifactObservation,
    ArtifactPrincipal,
    ArtifactRouteClaim,
    ArtifactRouteView,
    LocalArtifactRegistry,
    stable_full_file_version,
)
from shared_context.plugin.state import LocalState, resource_projection


@pytest.mark.parametrize("count", [1, 48])
def test_local_discovery_reads_sources_in_bulk_without_hydrating_artifact_bases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    project = tmp_path / "project"
    project.mkdir()
    workspace = state.enable_workspace(project, workspace_id="workspace-a")
    registry = LocalArtifactRegistry(state.paths.root)
    projections = []
    expected = {}
    for index in range(count):
        source = project / f"rule-{index}.md"
        source.write_text(f"# Rule {index}\n", encoding="utf-8")
        handle = registry.resolve_or_register(
            ArtifactObservation(
                principal=ArtifactPrincipal(identity.user_id, identity.local_device_id),
                resolver_kind="workspace_file",
                source_namespace_id="workspace-a",
                locator=str(source),
                binding_display=source.name,
            ),
            stable_full_file_version(source),
            ArtifactRouteClaim("project_context_assets", "project_rule", {}),
        )
        resource = ResourceManifest(
            resource_id=handle.local_artifact_id,
            resource_type="project_rule",
            title=f"Rule {index}",
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            space="workspace",
            visibility="workspace",
            content_strategy=ContentStrategy(),
            source=ResourceSource(
                source_type="local_file",
                metadata={
                    "identity_kind": "local_artifact",
                    "local_artifact_id": handle.local_artifact_id,
                    "binding_id": handle.binding_id,
                },
            ),
            access=AccessPolicy(
                discover=[f"user:{identity.user_id}"],
                read=[f"user:{identity.user_id}"],
            ),
            content_index=ContentIndex(summary=f"Rule {index}"),
        )
        view = registry.upsert_route_view(
            handle, ArtifactRouteView("project_context_assets", "project:workspace-a", to_plain(resource)),
        )
        projections.append(resource_projection(resource))
        expected[view["artifact_view_id"]] = (str(source.resolve()), handle.full_content_digest)
    state.store.write_json(state.paths.resources, {"resources": projections})
    connection_count = 0
    original_connect = LocalArtifactRegistry._connect

    def counted_connect(self):
        nonlocal connection_count
        connection_count += 1
        return original_connect(self)

    def reject_individual_read(*_args, **_kwargs):
        pytest.fail("discovery must not hydrate individual Artifact records or locators")

    monkeypatch.setattr(LocalArtifactRegistry, "_connect", counted_connect)
    monkeypatch.setattr(LocalArtifactRegistry, "get_record", reject_individual_read)
    monkeypatch.setattr(LocalArtifactRegistry, "resolve_locator", reject_individual_read)
    resources = state.list_resources_for_access(identity, workspace)

    assert len(resources) == count
    assert connection_count == 2
    assert {
        resource.resource_id: (resource.source.locator, resource.source.last_known_hash)
        for resource in resources
    } == expected
    assert all(resource.resource_id.startswith("aview_") for resource in resources)
    assert all("locator" not in raw["source"] for raw in state.store.read_json(
        state.paths.resources, {},
    )["resources"])


def test_materialized_view_never_falls_back_from_an_inactive_explicit_binding() -> None:
    source_snapshot = {
        "record_revision": 2,
        "lifecycle_status": "active",
        "full_content_digest": "sha256:latest",
        "default_locator": "C:/other-current-binding.md",
        "binding_locators": {"current-binding": "C:/other-current-binding.md"},
    }
    resource = ResourceManifest(
        resource_id="lart_test",
        resource_type="project_rule",
        title="Rule",
        owner_user_id="gz1270",
        space="workspace",
        visibility="workspace",
        content_strategy=ContentStrategy(),
        access=AccessPolicy(),
        content_index=ContentIndex(),
        source=ResourceSource(
            source_type="local_file",
            metadata={"binding_id": "inactive-binding"},
        ),
    )
    view = {
        "projection": to_plain(resource),
        "local_artifact_id": "lart_test",
        "scope_ref": "project:workspace-a",
        "artifact_view_id": "aview_test",
        "route_scope": "project_context_assets",
        "view_revision": 1,
    }

    materialized = LocalState._materialize_artifact_view(
        None, view, source_snapshot=source_snapshot,
    )

    assert materialized.source.locator == ""
    assert materialized.source.last_known_hash == "sha256:latest"
    assert materialized.source.metadata["artifact_record_revision"] == 2


def test_source_snapshots_have_one_consistent_version_across_query_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "rule.md"
    source.write_text("initial", encoding="utf-8")
    handle = registry.resolve_or_register(
        ArtifactObservation(
            principal=ArtifactPrincipal("gz1270", "endpoint-a"),
            resolver_kind="workspace_file",
            source_namespace_id="workspace-a",
            locator=str(source),
            binding_display=source.name,
        ),
        stable_full_file_version(source),
        ArtifactRouteClaim("project_context_assets", "project_rule", {}),
    )
    reads = []
    original_connect = registry._connect

    def connect():
        connection = original_connect()
        connection.set_trace_callback(reads.append)
        return connection

    monkeypatch.setattr(registry, "_connect", connect)
    snapshots = registry.get_source_snapshots(
        [handle.local_artifact_id] + [f"lart_missing_{index}" for index in range(450)],
    )
    snapshot = snapshots[handle.local_artifact_id]

    assert set(snapshots) == {handle.local_artifact_id}
    assert snapshot["full_content_digest"] == handle.full_content_digest
    assert snapshot["binding_locators"][handle.binding_id] == str(source.resolve())
    assert sum(statement == "BEGIN" for statement in reads) == 1
    assert sum("SELECT record.local_artifact_id" in statement for statement in reads) == 2


def test_source_snapshots_refresh_versions_and_locators_after_move(tmp_path: Path) -> None:
    registry = LocalArtifactRegistry(tmp_path / "home")
    source = tmp_path / "rule.md"
    source.write_text("initial", encoding="utf-8")
    principal = ArtifactPrincipal("gz1270", "endpoint-a")

    def observe(path: Path) -> ArtifactObservation:
        return ArtifactObservation(
            principal=principal,
            resolver_kind="workspace_file",
            source_namespace_id="workspace-a",
            locator=str(path),
            binding_display=path.name,
        )

    handle = registry.resolve_or_register(
        observe(source),
        stable_full_file_version(source),
        ArtifactRouteClaim("project_context_assets", "project_rule", {}),
    )
    first = registry.get_source_snapshots([handle.local_artifact_id])[handle.local_artifact_id]
    source.write_text("updated", encoding="utf-8")
    updated = registry.observe_version(handle, stable_full_file_version(source))
    moved_source = tmp_path / "renamed.md"
    source.rename(moved_source)
    moved = registry.move_binding(updated, observe(moved_source), "move_event")
    latest = registry.get_source_snapshots([moved.local_artifact_id])[moved.local_artifact_id]

    assert latest["record_revision"] == moved.record_revision
    assert latest["record_revision"] > first["record_revision"]
    assert latest["full_content_digest"] == moved.full_content_digest
    assert latest["full_content_digest"] != first["full_content_digest"]
    assert latest["binding_locators"][moved.binding_id] == str(moved_source.resolve())
    assert latest["default_locator"] == str(moved_source.resolve())
