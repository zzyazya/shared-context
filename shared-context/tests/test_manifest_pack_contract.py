from __future__ import annotations

import json
from pathlib import Path

import pytest

from helpers import make_project, resource_ids
from shared_context.central.broker import TeamBroker
from shared_context.contracts.models import AccessPolicy, ContentIndex, ContentStrategy, Identity, ReadResult, ResourceManifest, ResourceSource
from shared_context.plugin.pack import (
    build_context_pack,
    estimate_tokens,
)
from shared_context.plugin.artifact_registry import (
    ArtifactPrincipal,
    LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY,
    LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX,
    workspace_file_observation,
)
from shared_context.plugin.sidecar import LocalSidecar


def deliver_workspace_events(sidecar: LocalSidecar) -> None:
    sidecar.drain_context_event_outbox_once(
        limit=32,
        respect_background_admission=False,
    )


def test_manifest_registry_does_not_store_default_raw_text(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    deliver_workspace_events(sidecar)

    registry_text = (tmp_path / "home" / "resources.local.json").read_text(encoding="utf-8")
    data = json.loads(registry_text)

    assert data["resources"]
    assert not any("text" in item for item in data["resources"])
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in registry_text
    assert not (tmp_path / "home" / "cache" / "materials").exists()


def test_list_and_inspect_return_manifest_only(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    deliver_workspace_events(sidecar)

    listed = sidecar.recommend_context_resources(query="Chinese", workspace_path=str(project))
    ids = resource_ids(listed)
    inspected = sidecar.inspect_context_resource(
        ids[0],
        workspace_path=str(project),
    )

    assert listed["does_not_return_raw_text"] is True
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in json.dumps(listed, ensure_ascii=False)
    assert "locator" not in json.dumps(inspected, ensure_ascii=False)
    assert not has_key(inspected, "text")


def test_context_pack_delegates_current_workspace_files_to_agent_tools(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    deliver_workspace_events(sidecar)
    ids = resource_ids(sidecar.recommend_context_resources(query="Chinese", workspace_path=str(project)))

    packed = sidecar.get_context_pack(ids[:1], task="继续实现", workspace_path=str(project), activation="confirmed_by_user")

    assert packed["status"] == "ok"
    assert not packed["loaded_resources"]
    assert packed["local_file_references"]
    assert packed["local_file_references"][0]["local_relative_path"] == "AGENTS.md"
    assert not packed["skipped_resources"]
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in packed["pack"]
    assert "Agent 原生文件工具读取、搜索和编辑" in packed["pack"]
    assert packed["resource_boundaries"]
    assert packed["usage_instructions"]
    assert "本地文件工具读取 AGENTS.md" in packed["must_not_claim"][0]
    assert "must_not_claim" in packed


def test_read_context_resource_points_current_workspace_files_to_agent_tools(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    deliver_workspace_events(sidecar)
    ids = resource_ids(sidecar.recommend_context_resources(query="Chinese", workspace_path=str(project)))

    searched = sidecar.read_context_resource(ids[0], operation="search", query="UNIQUE_FULL_BODY", workspace_path=str(project))
    ranged = sidecar.read_context_resource(ids[0], operation="line_range", start_line=1, line_count=3, workspace_path=str(project))
    checked = sidecar.check_context_access(ids[0], workspace_path=str(project))
    inspected = sidecar.inspect_context_resource(ids[0], workspace_path=str(project))
    fingerprint_text = (tmp_path / "home" / "cache" / "hashes" / "source_fingerprints.json").read_text(encoding="utf-8")

    assert searched["status"] == "use_local_file_tools"
    assert searched["source_fingerprint_cache"]["status"] == "updated"
    assert searched["operation"] == "search"
    assert searched["local_relative_path"] == "AGENTS.md"
    assert searched["matches"] == []
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in searched["content"]
    assert ranged["status"] == "use_local_file_tools"
    assert ranged["loaded_mode"] == "local_file_reference"
    assert ranged["lines"] == []
    assert checked["allowed_operations"] == ["summary", "search", "line_range", "full_text"]
    assert inspected["usage_guidance"]["read_path"] == "local_agent_file_tools_preferred"
    assert inspected["usage_guidance"]["local_relative_path"] == "AGENTS.md"
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in fingerprint_text
    assert "does_not_cache_query" in fingerprint_text


def test_context_pack_applies_max_tokens_budget(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    deliver_workspace_events(sidecar)
    ids = resource_ids(sidecar.recommend_context_resources(query="Chinese", workspace_path=str(project)))
    resource = sidecar.state.find_resource(ids[0])
    assert resource is not None
    result = ReadResult(
        "readable_now",
        resource.resource_id,
        content=("long context line\n" * 200) + "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK",
        content_hash=resource.source.last_known_hash,
        loaded_mode="full_text",
        source_boundary="owner_side_read_through",
    )

    packed = build_context_pack("预算裁剪", [(resource, result)], [], max_tokens=80)

    assert packed["trimmed_resources"]
    assert packed["loaded_resources"][0]["trimmed"] is True
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in packed["pack"]
    assert "内容因 max_tokens 限制已裁剪" in packed["pack"]
    assert packed["estimated_tokens"] <= packed["max_tokens"]


def test_context_pack_cannot_present_one_remote_page_as_complete_source(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    deliver_workspace_events(sidecar)
    resource = sidecar.state.find_resource(
        resource_ids(
            sidecar.recommend_context_resources(
                query="Chinese",
                workspace_path=str(project),
            )
        )[0]
    )
    assert resource is not None
    page_content = "line one\nline two"
    result = ReadResult(
        "readable_now",
        resource.resource_id,
        content=page_content,
        content_hash=resource.source.last_known_hash,
        loaded_mode="full_text",
        source_boundary="owner_side_read_through",
        truncated=True,
        source_complete=True,
        content_complete=False,
        at_source_end=False,
        start_line=1,
        end_line=2,
        total_lines=100,
        next_start_line=3,
        returned_bytes=len(page_content.encode("utf-8")),
        source_total_bytes=1000,
    )

    packed = build_context_pack(
        "读取长文",
        [(resource, result)],
        [],
        max_tokens=2000,
    )

    assert packed["loaded_resources"][0]["content_complete"] is False
    assert packed["loaded_resources"][0]["next_start_line"] == 3
    assert any(
        "只包含第 1-2 行页面" in item
        for item in packed["must_not_claim"]
    )
    assert "本次仅为一页" in packed["pack"]


def test_compact_pack_downgrades_loaded_when_metadata_envelope_cannot_fit(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    deliver_workspace_events(sidecar)
    resource_id = resource_ids(
        sidecar.recommend_context_resources(
            query="Chinese",
            workspace_path=str(project),
        )
    )[0]
    resource = sidecar.state.find_resource(resource_id)
    assert resource is not None
    resource.resource_id = "res_" + "x" * 300
    resource.title = "title-" + "y" * 300
    result = ReadResult(
        "readable_now",
        resource.resource_id,
        content="short body",
        content_hash=resource.source.last_known_hash,
        loaded_mode="full_text",
        source_boundary="owner_side_read_through",
    )

    packed = build_context_pack(
        "metadata budget",
        [(resource, result)],
        [],
        max_tokens=50,
    )

    assert packed["loaded_resources"] == []
    assert packed["trimmed_resources"] == []
    assert packed["skipped_resources"] == [
        {
            "resource_id": resource.resource_id,
            "reason": "max_tokens_metadata_exceeded",
            "fallback": "authorized_but_not_included",
        }
    ]
    assert resource.resource_id not in packed["pack"]
    assert packed["estimated_tokens"] <= packed["max_tokens"]


def test_extreme_pack_budget_returns_parseable_empty_envelope() -> None:
    packed = build_context_pack(
        "t" * 200,
        [],
        [],
        max_tokens=1,
    )

    assert json.loads(packed["pack"]) == []
    assert packed["loaded_resources"] == []
    assert packed["skipped_resources"] == []
    assert packed["estimated_tokens"] == estimate_tokens("[]\n") == 1
    assert packed["estimated_tokens"] <= packed["max_tokens"]


@pytest.mark.parametrize("invalid_budget", [0, -1, True, 1.5])
def test_context_pack_rejects_non_positive_or_non_integer_budget(
    tmp_path: Path,
    invalid_budget,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    with pytest.raises(
        ValueError,
        match="context_pack_max_tokens_positive_integer_required",
    ):
        build_context_pack(
            "invalid budget",
            [],
            [],
            max_tokens=invalid_budget,
        )
    result = sidecar.get_context_pack(
        ["res-never-read"],
        max_tokens=invalid_budget,
    )
    assert result == {
        "status": "invalid_request",
        "reason": "context_pack_max_tokens_positive_integer_required",
        "resource_ids": ["res-never-read"],
    }


def test_local_only_route1_uses_aview_and_rejects_bare_artifact_base(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    deliver_workspace_events(sidecar)

    listed = sidecar.recommend_context_resources(
        query="Chinese",
        workspace_path=str(project),
    )
    candidate = listed["resources"][0]
    artifact_view_id = str(candidate["resource_id"])
    local_artifact_id = str(candidate["local_artifact_id"])
    inspected_base = sidecar.inspect_context_resource(
        local_artifact_id,
        workspace_path=str(project),
    )
    read_base = sidecar.read_context_resource(
        local_artifact_id,
        operation="summary",
        workspace_path=str(project),
    )
    packed_base = sidecar.get_context_pack(
        [local_artifact_id],
        task="不得读取裸 Artifact base",
        workspace_path=str(project),
    )

    assert artifact_view_id.startswith("aview_")
    assert not local_artifact_id.startswith("aview_")
    assert candidate["artifact_view_authority"] == (
        LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY
    )
    assert candidate["artifact_scope_ref"] == ""
    assert candidate["local_workspace_view_ref"].startswith(
        LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX
    )
    assert inspected_base == {
        "status": "invalid_request",
        "resource_id": local_artifact_id,
        "reason": "artifact_route_view_required",
    }
    assert read_base == inspected_base
    assert packed_base["loaded_resources"] == []
    assert packed_base["local_file_references"] == []
    assert packed_base["skipped_resources"][0]["reason"] == (
        "artifact_route_view_required"
    )
    assert sidecar.local_artifact_registry.list_commands() == []
    identity = sidecar.state.require_identity()
    workspace = sidecar.state.find_workspace(
        workspace_path=project,
        exact=True,
    )
    assert workspace is not None
    forged_identity = Identity(
        user_id=identity.user_id,
        local_device_id="device-forged",
        team_id=identity.team_id,
    )
    assert artifact_view_id not in {
        item.resource_id
        for item in sidecar.state.list_resources_for_access(
            forged_identity,
            workspace,
        )
    }
    resolved, resolution_error, _selector = (
        sidecar._resolve_selected_resource(
            artifact_view_id,
            identity=forged_identity,
            workspace=workspace,
            exact_selector=None,
        )
    )
    assert resolved is None
    assert resolution_error == {
        "status": "not_found",
        "resource_id": artifact_view_id,
        "reason": "local_workspace_view_workspace_mismatch",
    }


def test_local_workspace_aview_cannot_cross_enabled_workspaces(
    tmp_path: Path,
) -> None:
    project_a = make_project(tmp_path, "project_a")
    project_b = make_project(tmp_path, "project_b")
    (project_a / "AGENTS.md").write_text(
        "# Alpha rules\nalpha-exclusive-token",
        encoding="utf-8",
    )
    (project_b / "AGENTS.md").write_text(
        "# Beta rules\nbeta-exclusive-token",
        encoding="utf-8",
    )
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project_a),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    sidecar.setup_workspace(
        str(project_b),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    deliver_workspace_events(sidecar)
    listed_a = sidecar.recommend_context_resources(
        query="alpha-exclusive-token",
        workspace_path=str(project_a),
    )
    alpha_view_id = str(listed_a["resources"][0]["resource_id"])

    listed_b = sidecar.recommend_context_resources(
        query="alpha-exclusive-token",
        workspace_path=str(project_b),
    )
    inspected = sidecar.inspect_context_resource(
        alpha_view_id,
        workspace_path=str(project_b),
    )
    read = sidecar.read_context_resource(
        alpha_view_id,
        operation="summary",
        workspace_path=str(project_b),
    )
    packed = sidecar.get_context_pack(
        [alpha_view_id],
        task="不得跨工作区读取",
        workspace_path=str(project_b),
    )

    assert alpha_view_id.startswith("aview_")
    assert alpha_view_id not in resource_ids(listed_b)
    assert inspected == {
        "status": "not_found",
        "resource_id": alpha_view_id,
        "reason": "local_workspace_view_workspace_mismatch",
    }
    assert read == inspected
    assert packed["loaded_resources"] == []
    assert packed["local_file_references"] == []
    assert packed["skipped_resources"][0]["reason"] == (
        "local_workspace_view_workspace_mismatch"
    )


def test_workspace_id_cannot_be_rebound_to_another_root(
    tmp_path: Path,
) -> None:
    project_a = make_project(tmp_path, "project_a")
    project_b = make_project(tmp_path, "project_b")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    original = sidecar.state.enable_workspace(
        project_a,
        workspace_id="stable-workspace",
    )

    with pytest.raises(
        ValueError,
        match="workspace_id_root_is_immutable",
    ):
        sidecar.state.enable_workspace(
            project_b,
            workspace_id="stable-workspace",
        )

    current = sidecar.state.find_workspace(
        workspace_path=project_a,
        exact=True,
    )
    assert current is not None
    assert current.workspace_id == original.workspace_id
    assert Path(current.root_path) == project_a.resolve()


def test_sidecar_workspace_id_conflict_and_dismiss_reenable_are_structured(
    tmp_path: Path,
) -> None:
    project_a = make_project(tmp_path, "project_a")
    project_b = make_project(tmp_path, "project_b")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    first = sidecar.setup_workspace(
        str(project_a),
        user_id="gz1270",
        workspace_id="stable-workspace",
        confirmed_by_user=True,
    )
    conflict = sidecar.setup_workspace(
        str(project_b),
        user_id="gz1270",
        workspace_id="stable-workspace",
        confirmed_by_user=True,
    )
    dismissed = sidecar.dismiss_workspace_setup(str(project_a))
    reenabled = sidecar.setup_workspace(
        str(project_a),
        user_id="gz1270",
        confirmed_by_user=True,
    )

    assert first["workspace"]["workspace_id"] == "stable-workspace"
    assert conflict["status"] == "conflict"
    assert conflict["reason"] == "workspace_id_root_is_immutable"
    assert conflict["existing_workspace"]["root_path"] == str(
        project_a.resolve()
    )
    assert conflict["allowed_next_actions"] == [
        "choose_distinct_workspace_id",
    ]
    assert dismissed["status"] == "dismissed"
    assert dismissed["workspace"]["workspace_id"] == "stable-workspace"
    assert reenabled["status"] == "ready"
    assert reenabled["workspace"]["workspace_id"] == "stable-workspace"


def test_workspace_file_binding_display_cannot_escape_or_alias_root(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    source = project / "AGENTS.md"

    with pytest.raises(
        ValueError,
        match="workspace_file_binding_display_mismatch",
    ):
        workspace_file_observation(
            principal=ArtifactPrincipal("gz1270", "endpoint-a"),
            workspace_root=project,
            path=source,
            binding_display="../secret.md",
        )


def test_missing_resource_is_skipped_not_claimed(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    packed = sidecar.get_context_pack(["res_missing"], task="继续实现", workspace_path=str(project))

    assert not packed["loaded_resources"]
    assert packed["skipped_resources"][0]["reason"] == "not_found"
    assert "不要声称已读取 res_missing 的原文" in packed["must_not_claim"][0]


def test_hidden_team_resource_cannot_be_loaded_by_guessed_id(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    team = tmp_path / "team"
    broker = TeamBroker(team)
    owner = Identity(user_id="gz1001", local_device_id="owner-device", team_id="weiguang")
    hidden = ResourceManifest(
        resource_id="res_hidden_but_readable",
        resource_type="context_note",
        title="隐藏资源",
        owner_user_id=owner.user_id,
        space="team",
        visibility="team",
        source=ResourceSource(source_type="synthetic_catalog_resource", owner_endpoint_id=owner.local_device_id),
        content_strategy=ContentStrategy(mode="reference_only", snapshot_policy="none"),
        access=AccessPolicy(discover=["user:gz9999"], read=["user:gz1270"], publish_state="shared"),
        content_index=ContentIndex(summary="不应通过猜 ID 进入使用端。"),
        status="shared",
    )
    broker.publish_resource(hidden, owner)
    sidecar = LocalSidecar(tmp_path / "home", team)
    sidecar.setup_workspace(str(project), user_id="gz1270", team_id="weiguang", confirmed_by_user=True)
    sidecar.team = broker

    inspected = sidecar.inspect_context_resource(hidden.resource_id)
    access = sidecar.check_context_access(hidden.resource_id, workspace_path=str(project))
    sliced = sidecar.read_context_resource(hidden.resource_id, operation="search", query="不应", workspace_path=str(project))
    packed = sidecar.get_context_pack([hidden.resource_id], task="猜 ID 读取", workspace_path=str(project))

    assert inspected["status"] == "not_found"
    assert access["status"] == "not_found"
    assert sliced["status"] == "not_found"
    assert packed["skipped_resources"][0]["reason"] == "not_found"
    assert not packed["loaded_resources"]


def has_key(value, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(has_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(has_key(item, key) for item in value)
    return False
