from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
)
from shared_context.contracts.selectors import (
    exact_resource_selector,
    exact_selector_matches_manifest,
)
from shared_context.plugin.recommendation import candidate_payload
from shared_context.plugin.sidecar import LocalSidecar


def _local_design_resource(
    sidecar: LocalSidecar,
    workspace_id: str,
) -> ResourceManifest:
    local_id = "local_design_read"
    content = (
        "# 战斗系统\n\n"
        "## 当前摘要\n\n使用事件驱动架构组织战斗流程。\n\n"
        "## 演进过程\n\n伤害结算模块改成流水线，原因是避免状态交叉写入。\n"
    )
    asset = sidecar.local_generated_assets.create_asset(
        "design_thinking",
        "design_evolution",
        "gz1001",
        local_resource_id=local_id,
    )
    revision = sidecar.local_generated_assets.append_local_revision(
        "design_thinking",
        local_id,
        content,
        processing_unit_id="design_read_unit",
        expected_parent_revision=0,
        expected_parent_content_hash="",
    )
    revision_ref = {
        "local_revision": revision.revision,
        "local_content_hash": revision.content_hash,
    }
    sidecar.local_generated_assets.update_manifest(
        "design_thinking",
        local_id,
        {
            "manifest_kind": "generated_route_asset",
            "identity_kind": "local_generated_asset",
            "route_scope": "design_thinking",
            "resource_ref": local_id,
            "revision_ref": revision_ref,
        },
        expected_control_revision=asset.control_revision,
    )
    return ResourceManifest(
        resource_id=local_id,
        resource_type="design_evolution",
        title="战斗系统",
        owner_user_id="gz1001",
        space="personal",
        visibility="private",
        workspace_id=workspace_id,
        source=ResourceSource(
            source_type="generated_route_asset",
            last_known_hash=revision.content_hash,
            metadata={
                "manifest_kind": "generated_route_asset",
                "identity_kind": "local_generated_asset",
                "route_scope": "design_thinking",
                "resource_ref": local_id,
                "revision_ref": revision_ref,
                "design_object_key": "battle-system",
                "canonical_name": "战斗系统",
                "object_aliases": ["战斗事件系统"],
                "governed_scope_ref": "project:workspace-a",
            },
        ),
        content_strategy=ContentStrategy(
            mode="reference_only",
            snapshot_policy="none",
            allowed_load_modes=[
                "summary",
                "search",
                "line_range",
                "full_text",
            ],
        ),
        access=AccessPolicy(
            discover=["user:gz1001"],
            read=["user:gz1001"],
            publish_state="private",
        ),
        content_index=ContentIndex(
            summary="使用事件驱动架构组织战斗流程。",
            tags=["战斗"],
            intents=["设计原因"],
        ),
        quality=ResourceQuality(confidence=0.9, review_state="auto"),
        status="private",
    )


def test_local_generated_progressive_read_and_pack_stay_local(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "project"
    workspace_root.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1001", team_id="team")
    workspace = sidecar.state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    resource = _local_design_resource(sidecar, workspace.workspace_id)
    sidecar.state.upsert_resource(resource)
    selector = candidate_payload(resource, 1.0, "战斗系统")[
        "exact_selector"
    ]

    access = sidecar.check_context_access(
        resource.resource_id,
        str(workspace_root),
        exact_selector=selector,
    )
    summary = sidecar.read_context_resource(
        resource.resource_id,
        operation="summary",
        workspace_path=str(workspace_root),
        exact_selector=selector,
    )
    searched = sidecar.read_context_resource(
        resource.resource_id,
        operation="search",
        query="战斗系统的伤害结算模块为什么改动",
        workspace_path=str(workspace_root),
        exact_selector=selector,
    )
    line_range = sidecar.read_context_resource(
        resource.resource_id,
        operation="line_range",
        start_line=1,
        line_count=3,
        workspace_path=str(workspace_root),
        exact_selector=selector,
    )
    packed = sidecar.get_context_pack(
        [resource.resource_id],
        task="解释伤害结算模块",
        load_mode="full_text",
        workspace_path=str(workspace_root),
        exact_selectors=[selector],
    )

    assert access["status"] == "readable_now"
    assert access["usage_guidance"]["read_path"] == (
        "shared_context_local_generated_exact_revision"
    )
    assert summary["content"] == resource.content_index.summary
    assert summary["source_boundary"] == "local_generated_exact_revision"
    assert "伤害结算模块改成流水线" in searched["content"]
    assert line_range["content"].startswith("# 战斗系统")
    for local_read in (summary, searched, line_range):
        assert "design_identity_projection" not in local_read
    assert packed["loaded_resources"] == [
        {
            "resource_id": resource.resource_id,
            "title": "战斗系统",
            "loaded_mode": "full_text",
            "content_hash": resource.source.last_known_hash,
                "source_boundary": "local_generated_exact_revision",
                "trimmed": False,
                "source_complete": True,
                "source_response_content_complete": True,
                "content_complete": True,
                "at_source_end": True,
                "start_line": 1,
                "end_line": 9,
                "total_lines": 9,
                "next_start_line": 0,
            }
        ]
    assert "伤害结算模块改成流水线" in packed["pack"]


def test_local_generated_read_rejects_manifest_revision_drift(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    resource = _local_design_resource(sidecar, "workspace-a")
    resource.source.metadata["revision_ref"] = {
        "local_revision": 2,
        "local_content_hash": resource.source.last_known_hash,
    }

    result = sidecar._read_resource_slice(
        resource,
        sidecar.state.register_identity("gz1001", team_id="team"),
        None,
        operation="full_text",
        query="",
        start_line=1,
        line_count=80,
        max_results=20,
        exact_selector=exact_resource_selector(resource),
    )

    assert result["status"] == "stale"
    assert result["reason"] == "local_generated_exact_manifest_mismatch"


def test_local_generated_recommendation_pins_revision_and_becomes_stale(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    resource = _local_design_resource(sidecar, "workspace-a")
    candidate = candidate_payload(resource, 1.0, "战斗系统")

    assert candidate["exact_selector"] == {
        "selector_version": "exact_resource_selector.v1",
        "plane": "local_generated",
        "resource_id": resource.resource_id,
        "local_revision": 1,
        "content_digest": resource.source.last_known_hash,
    }
    assert exact_selector_matches_manifest(
        candidate["exact_selector"], resource
    )

    revision = sidecar.local_generated_assets.append_local_revision(
        "design_thinking",
        resource.resource_id,
        "# 战斗系统 v2\n\n新的架构。\n",
        processing_unit_id="design_read_unit_v2",
        expected_parent_revision=1,
        expected_parent_content_hash=resource.source.last_known_hash,
    )
    advanced = deepcopy(resource)
    advanced.source.last_known_hash = revision.content_hash
    advanced.source.metadata["revision_ref"] = {
        "local_revision": revision.revision,
        "local_content_hash": revision.content_hash,
    }

    assert not exact_selector_matches_manifest(
        candidate["exact_selector"], advanced
    )
