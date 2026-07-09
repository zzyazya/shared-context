from __future__ import annotations

import json
from pathlib import Path

from helpers import make_project, resource_ids
from shared_context.central.broker import TeamBroker
from shared_context.contracts.models import AccessPolicy, ContentIndex, ContentStrategy, Identity, ReadResult, ResourceManifest, ResourceSource
from shared_context.plugin.pack import build_context_pack
from shared_context.plugin.sidecar import LocalSidecar


def test_manifest_registry_does_not_store_default_raw_text(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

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

    listed = sidecar.recommend_context_resources(query="Chinese", workspace_path=str(project))
    ids = resource_ids(listed)
    inspected = sidecar.inspect_context_resource(ids[0])

    assert listed["does_not_return_raw_text"] is True
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in json.dumps(listed, ensure_ascii=False)
    assert "locator" not in json.dumps(inspected, ensure_ascii=False)
    assert not has_key(inspected, "text")


def test_context_pack_delegates_current_workspace_files_to_agent_tools(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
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


def test_same_device_resource_uses_local_locator_reference(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    identity = sidecar.state.require_identity()
    resource = ResourceManifest(
        resource_id="res_same_device_rule",
        resource_type="project_rule",
        title="同设备规则",
        owner_user_id=identity.user_id,
        space="team",
        visibility="team",
        workspace_id="other_workspace",
        source=ResourceSource(
            source_type="owner_local_file",
            locator=str(project / "AGENTS.md"),
            owner_endpoint_id=identity.local_device_id,
            path_display="AGENTS.md",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=[f"user:{identity.user_id}"], read=[f"user:{identity.user_id}"], publish_state="shared"),
        content_index=ContentIndex(summary="同设备资源摘要。"),
        status="shared",
    )
    sidecar.state.upsert_resource(resource)

    packed = sidecar.get_context_pack([resource.resource_id], task="同设备资源", workspace_path=str(project))
    searched = sidecar.read_context_resource(resource.resource_id, operation="search", query="UNIQUE_FULL_BODY", workspace_path=str(project))

    assert not packed["loaded_resources"]
    assert packed["local_file_references"][0]["reason"] == "same_device"
    assert packed["local_file_references"][0]["local_relative_path"] == "AGENTS.md"
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in packed["pack"]
    assert searched["status"] == "use_local_file_tools"
    assert searched["local_relative_path"] == "AGENTS.md"


def test_context_pack_applies_max_tokens_budget(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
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
        source=ResourceSource(source_type="owner_local_file", locator="hidden.md", owner_endpoint_id=owner.local_device_id),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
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
