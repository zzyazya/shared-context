from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import pytest

from shared_context.contracts.governance import GovernedScopeDirectory
from shared_context.plugin.artifact_registry import (
    ArtifactObservation,
    ArtifactPrincipal,
    ArtifactRecordConflict,
    ArtifactRouteClaim,
    LocalArtifactRegistry,
    stable_full_file_version,
)
from shared_context.plugin.design_thinking.artifacts import DesignArtifactIndexer
from shared_context.plugin.state import repo_fingerprint_for_path
from shared_context.plugin.state import LocalState


def standalone_classification() -> dict:
    return {
        "is_design_artifact": True,
        "artifact_disposition": "standalone_resource",
        "reason": "persistent design source",
        "confidence": 0.95,
        "design_domain": "gameplay",
        "object_kind": "system",
        "object_level": "system",
        "standalone_value": "high",
        "parent_object_key": "",
        "parent_canonical_name": "",
        "design_object_key": "combat",
        "canonical_name": "Combat",
        "object_aliases": [],
        "covered_object_keys": [],
        "summary": "Combat architecture",
        "module_terms": ["combat"],
        "tags": ["design"],
        "intents": ["current design"],
        "examples": [],
        "document_role": "current_spec",
        "lifecycle_state": "current",
        "scope_relation": "current_scope",
        "classification_status": "llm_classified",
    }


def member_classification() -> dict:
    value = standalone_classification()
    value.update(
        {
            "is_design_artifact": False,
            "artifact_disposition": "parent_member",
            "object_kind": "feature",
            "object_level": "child_detail",
            "standalone_value": "insufficient",
            "parent_object_key": "combat",
            "parent_canonical_name": "Combat",
            "design_object_key": "combat.damage",
            "canonical_name": "Damage Detail",
            "document_role": "subsystem_spec",
        }
    )
    return value


def setup_indexer(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    registry = LocalArtifactRegistry(state.paths.root)
    return project, state, identity, workspace, DesignArtifactIndexer(
        state,
        artifact_registry=registry,
        scope_directory=GovernedScopeDirectory(state.paths),
    )


def test_design_artifact_uses_same_registry_identity_as_route1(tmp_path: Path) -> None:
    project, state, identity, workspace, indexer = setup_indexer(tmp_path)
    source = project / "design.md"
    source.write_text("# Combat Design\nState machine", encoding="utf-8")
    observation = {
        "relative_path": "design.md",
        "file_exists": True,
        "change_kind": "modified",
        "observed_at": "now",
        "agent_name": "codex",
        "provenance": "test",
        "coverage": "full",
    }

    result = indexer._process_one(
        observation,
        identity,
        workspace,
        state.get_policies(),
        standalone_classification(),
    )
    artifact_id = result["local_artifact_id"]
    registry = LocalArtifactRegistry(tmp_path / "home")
    record = registry.get_record(artifact_id)
    route1_handle = registry.resolve_or_register(
        ArtifactObservation(
            ArtifactPrincipal(identity.user_id, identity.local_device_id),
            "workspace_file",
            repo_fingerprint_for_path(project) or workspace.workspace_id,
            str(source),
            "design.md",
        ),
        stable_full_file_version(source),
        ArtifactRouteClaim("project_context_assets", "project_specific_adaptation", {}),
    )
    resource = state.find_resource(artifact_id)

    assert record is not None
    assert record["route_claims"]["design_thinking"]["claim_type"] == "design_artifact"
    assert route1_handle.local_artifact_id == artifact_id
    assert set(registry.get_record(artifact_id)["route_claims"]) == {"design_thinking", "project_context_assets"}
    with sqlite3.connect(registry.db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM artifact_scope_grants").fetchone()[0] == 0
    assert resource is not None
    assert resource.source.locator == str(source.resolve())
    assert resource.source.metadata["identity_kind"] == "local_artifact"
    projection_text = (tmp_path / "home" / "resources.local.json").read_text(encoding="utf-8")
    assert str(source.resolve()) not in projection_text
    assert "locator" not in json.loads(projection_text)["resources"][0]["source"]
    command = registry.get_command(result["artifact_command_id"])
    assert command is not None
    assert command["operation"] == "publish_manifest"
    assert result["artifact_command_payload_hash"] == command["command_payload_hash"]
    assert result["artifact_command_status"] == command["status"] == "queued"
    assert "locator" not in json.dumps(command["payload"]["manifest"], ensure_ascii=False)


def test_artifact_member_persists_stable_ref_and_full_digest(tmp_path: Path) -> None:
    project, state, identity, workspace, indexer = setup_indexer(tmp_path)
    source = project / "damage.md"
    source.write_text("# Damage Detail", encoding="utf-8")

    result = indexer._process_one(
        {"relative_path": "damage.md", "file_exists": True, "change_kind": "modified"},
        identity,
        workspace,
        state.get_policies(),
        member_classification(),
    )
    member_data = json.loads(
        (tmp_path / "home" / "runtime" / "design-thinking" / "artifact-members.json").read_text(encoding="utf-8")
    )
    member = next(iter(member_data["members"].values()))
    record = LocalArtifactRegistry(tmp_path / "home").get_record(result["local_artifact_id"])

    assert member["artifact_ref"] == {
        "identity_kind": "local_artifact",
        "artifact_id": result["local_artifact_id"],
        "artifact_view_id": member["artifact_ref"]["artifact_view_id"],
    }
    assert member["artifact_ref"]["artifact_view_id"].startswith("aview_")
    assert member["governed_scope_ref"]
    assert member["full_version_digest"].startswith("sha256:")
    assert member["binding_display"] == "damage.md"
    assert "relative_path" not in member
    assert "content_hash" not in member
    assert record["route_claims"]["design_thinking"]["claim_type"] == "artifact_member"
    assert result["artifact_command_id"]
    command = LocalArtifactRegistry(tmp_path / "home").get_command(
        result["artifact_command_id"]
    )
    assert command is not None
    assert command["payload"]["artifact_view_id"] == member[
        "artifact_ref"
    ]["artifact_view_id"]
    assert command["payload"]["view_scope_ref"] == member[
        "governed_scope_ref"
    ]
    assert command["payload"]["manifest"]["resource_type"] == (
        "design_artifact_member"
    )


def test_design_view_persistence_requires_exact_scope_ref(
    tmp_path: Path,
) -> None:
    project, state, identity, workspace, indexer = setup_indexer(tmp_path)
    source = project / "design.md"
    source.write_text("# Combat", encoding="utf-8")
    result = indexer._process_one(
        {"relative_path": "design.md", "file_exists": True, "change_kind": "modified"},
        identity,
        workspace,
        state.get_policies(),
        standalone_classification(),
    )
    resource = state.list_artifact_views(route_scope="design_thinking")[0]

    assert resource.source.metadata["governed_view_scope_ref"]
    assert resource.source.metadata["grant_scope_ref"]
    handle = indexer.artifacts.find_by_observation(
        indexer._artifact_observation(
            identity,
            workspace,
            source,
            "design.md",
        )
    )
    assert handle is not None
    assert handle.local_artifact_id == result["local_artifact_id"]

    with pytest.raises(
        ArtifactRecordConflict,
        match="artifact_route_view_identity_required",
    ):
        state.upsert_artifact_view(
            handle,
            route_scope="design_thinking",
            scope_ref="",
            resource=resource,
        )


def test_delete_only_marks_missing_and_enqueues_unregister(tmp_path: Path) -> None:
    project, state, identity, workspace, indexer = setup_indexer(tmp_path)
    source = project / "design.md"
    source.write_text("# Combat", encoding="utf-8")
    observation = {"relative_path": "design.md", "file_exists": True, "change_kind": "modified"}
    created = indexer._process_one(
        observation,
        identity,
        workspace,
        state.get_policies(),
        standalone_classification(),
    )
    source.unlink()
    deleted = indexer._process_one(
        {**observation, "file_exists": False, "change_kind": "deleted"},
        identity,
        workspace,
        state.get_policies(),
        None,
    )
    registry = LocalArtifactRegistry(tmp_path / "home")
    operations = [item["operation"] for item in registry.list_commands()]

    assert deleted["local_artifact_id"] == created["local_artifact_id"]
    assert deleted["canonical_revoke_requested"] is False
    assert registry.get_record(created["local_artifact_id"])["lifecycle_status"] == "missing"
    assert operations == ["publish_manifest", "unregister_binding"]
    assert "revoke_canonical" not in operations
