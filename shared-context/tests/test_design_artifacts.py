from __future__ import annotations

import json
from pathlib import Path

from shared_context.central.broker import TeamBroker
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    ResourceManifest,
    ResourceSource,
    WorkspaceRecord,
)
from shared_context.contracts.utils import now_iso
from shared_context.plugin.artifact_inbox import ArtifactInbox
from shared_context.plugin.artifact_provenance import transcript_artifact_observations
from shared_context.plugin.design_thinking.artifacts import DesignArtifactIndexer
from shared_context.plugin.design_thinking.llm import DesignThinkingLLMError
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.state import LocalState


def test_artifact_inbox_captures_each_markdown_before_event_throttle(tmp_path: Path) -> None:
    project = tmp_path / "project"
    docs = project / "docs"
    docs.mkdir(parents=True)
    first = docs / "first-design.md"
    second = docs / "second-design.mdc"
    first.write_text("# 第一方案\n\n这是一个长期技术框架方案。", encoding="utf-8")
    second.write_text("# 第二方案\n\n这是另一个长期模块设计方案。", encoding="utf-8")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    first_result = sidecar.emit_agent_hook_events("cursor", "afterFileEdit", {"file_path": str(first)}, str(project))
    second_result = sidecar.emit_agent_hook_events("cursor", "afterFileEdit", {"file_path": str(second)}, str(project))

    index = json.loads((tmp_path / "home" / "runtime" / "artifact-inbox" / "index.json").read_text(encoding="utf-8"))
    paths = {item["relative_path"] for item in index["items"].values()}
    second_events = {item["event_name"]: item for item in second_result["results"]}
    assert first_result["artifact_inbox"]["captured_count"] == 1
    assert second_result["artifact_inbox"]["captured_count"] == 1
    assert second_events["agent_document_candidate_changed"]["reason"] == "min_interval_not_elapsed"
    assert paths == {"docs/first-design.md", "docs/second-design.mdc"}
    assert "长期技术框架方案" not in json.dumps(index, ensure_ascii=False)
    assert index["absolute_paths_stored"] is False


def test_unverified_workspace_file_change_does_not_enter_artifact_inbox(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = project / "notes.md"
    document.write_text("# 普通手工记录", encoding="utf-8")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = sidecar.emit_agent_hook_events("cursor", "FileChanged", {"file_path": str(document)}, str(project))

    assert result["artifact_inbox"]["captured_count"] == 0
    assert not (tmp_path / "home" / "runtime" / "artifact-inbox" / "index.json").exists()


def test_codex_transcript_extracts_only_apply_patch_document_headers(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    transcript = tmp_path / "session.jsonl"
    timestamp = now_iso()
    rows = [
        {"timestamp": timestamp, "type": "session_meta", "payload": {"cwd": str(project)}},
        {
            "timestamp": timestamp,
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "apply_patch",
                "arguments": "*** Begin Patch\n*** Add File: docs/new.md\n+SECRET_PATCH_BODY\n*** Update File: src/code.py\n+print('x')\n*** End Patch",
            },
        },
    ]
    transcript.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n", encoding="utf-8")

    observations = transcript_artifact_observations(transcript, "codex", workspace_root=project)

    assert observations == [
        {
            "file_path": "",
            "change_kind": "created",
            "provenance": "codex_transcript",
            "observed_at": timestamp,
            "agent_name": "codex",
            "coverage": "transcript_tool_headers_only",
            "patch_content_stored": False,
            "relative_path": "docs/new.md",
            "absolute_path_stored": False,
        }
    ]
    assert "SECRET_PATCH_BODY" not in json.dumps(observations, ensure_ascii=False)


def test_design_artifact_indexer_creates_manifest_without_copying_source(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    docs = project / "docs"
    docs.mkdir(parents=True)
    document = docs / "AIMC2-card-stall.md"
    source_text = "# AIMC2 卡滞介入方案\n\nSECRET_SOURCE_BODY\n\n## 卡滞路由\n\n根据节奏和线索状态决定介入。"
    document.write_text(source_text, encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270", team_id="weiguang")
    workspace = state.enable_workspace(project, workspace_id="weiguang")
    inbox = ArtifactInbox(state)
    captured = inbox.capture_path(
        workspace,
        str(document),
        agent_name="cursor",
        provenance="agent_after_file_edit_hook",
        change_kind="modified",
    )
    assert captured["status"] == "captured"

    def batch(payload):
        result = {
            "observation_id": payload["documents"][0]["observation_id"],
            "artifact_disposition": "standalone_resource",
            "reason": "长期 AIMC2 技术设计",
            "confidence": 0.94,
            "design_domain": "technology",
            "object_kind": "framework",
            "object_level": "framework",
            "standalone_value": "high",
            "design_object_key": "aimc2-card-stall-intervention",
            "canonical_name": "AIMC2 卡滞介入",
            "object_aliases": ["卡滞介入", "AIMC2"],
            "covered_object_keys": ["aimc2"],
            "summary": "AIMC2 根据节奏和线索状态路由卡滞介入能力。",
            "module_terms": ["AIMC2", "卡滞路由"],
            "tags": ["卡滞介入"],
            "intents": ["查询实际方案"],
            "examples": ["当前卡滞介入方案是什么？"],
            "document_role": "subsystem_spec",
            "lifecycle_state": "current",
            "scope_relation": "current_scope",
        }
        return {"results": [result]}

    monkeypatch.setattr("shared_context.plugin.design_thinking.artifacts.design_artifact_batch_json", batch)
    result = DesignArtifactIndexer(state, inbox).process_pending(identity, workspace, state.get_policies())
    manifest = state.find_resource(result["resource_ids"][0])

    assert manifest is not None
    assert manifest.resource_type == "design_artifact"
    assert manifest.source.relative_path == "docs/AIMC2-card-stall.md"
    assert manifest.source.metadata["design_object_key"] == "aimc2-card-stall-intervention"
    assert manifest.source.metadata["document_role"] == "subsystem_spec"
    assert manifest.content_index.summary == "AIMC2 根据节奏和线索状态路由卡滞介入能力。"
    local_manifest_text = (tmp_path / "home" / "resources.local.json").read_text(encoding="utf-8")
    assert "SECRET_SOURCE_BODY" not in local_manifest_text
    assert not (tmp_path / "team" / "resources" / "generated" / manifest.resource_id).exists()


def test_design_artifact_llm_failure_keeps_retryable_inbox_without_engineering_admission(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = project / "技术框架方案.md"
    document.write_text("# 技术框架方案\n\n这是足够长且具有明显方案关键词的设计内容，但不能由关键词直接入库。", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270", team_id="weiguang")
    workspace = state.enable_workspace(project, workspace_id="weiguang")
    inbox = ArtifactInbox(state)
    inbox.capture_path(
        workspace,
        str(document),
        agent_name="cursor",
        provenance="agent_after_file_edit_hook",
        change_kind="modified",
    )

    def unavailable(_payload):
        raise DesignThinkingLLMError("plugin_llm_unavailable")

    monkeypatch.setattr("shared_context.plugin.design_thinking.artifacts.design_artifact_batch_json", unavailable)
    result = DesignArtifactIndexer(state, inbox).process_pending(identity, workspace, state.get_policies())

    assert result["processed"][0]["status"] == "retryable"
    assert result["resource_ids"] == []
    assert inbox.pending_count(workspace.workspace_id) == 1
    assert not any(resource.resource_type == "design_artifact" for resource in state.list_resources())


def test_child_artifact_is_attached_to_parent_without_creating_resource(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    docs = project / "docs"
    docs.mkdir(parents=True)
    document = docs / "道具获得动画方案.md"
    document.write_text("# 道具获得动画方案\n\nItemMcFly 飞向槽位，结束后显示 ItemTemple 图标。", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270", team_id="weiguang")
    workspace = state.enable_workspace(project, workspace_id="weiguang")
    inbox = ArtifactInbox(state)
    inbox.capture_path(workspace, str(document), agent_name="codex", provenance="codex_transcript", change_kind="modified")

    def batch(payload):
        result = {
            "observation_id": payload["documents"][0]["observation_id"],
            "artifact_disposition": "parent_member",
            "reason": "这是小局道具体验内部的局部动画实现。",
            "confidence": 0.96,
            "design_domain": "art",
            "object_kind": "asset_system",
            "object_level": "child_detail",
            "standalone_value": "insufficient",
            "design_object_key": "ainpc-item-grant-animation",
            "canonical_name": "AINPC 道具获得动画",
            "parent_object_key": "ainpc-round-item-experience",
            "parent_canonical_name": "AINPC 小局道具体验",
            "summary": "ItemMcFly 播放飞行动画并回到槽位 ItemTemple。",
            "module_terms": ["ItemMcFly", "ItemTemple"],
            "document_role": "subsystem_spec",
            "lifecycle_state": "current",
            "scope_relation": "current_scope",
        }
        return {"results": [result]}

    monkeypatch.setattr("shared_context.plugin.design_thinking.artifacts.design_artifact_batch_json", batch)
    result = DesignArtifactIndexer(state, inbox).process_pending(identity, workspace, state.get_policies())
    members = state.store.read_json(
        state.paths.runtime_design_thinking / "artifact-members.json",
        {"members": {}},
    )["members"]

    assert result["resource_ids"] == []
    assert result["processed"][0]["artifact_member"] is True
    assert not any(resource.resource_type == "design_artifact" for resource in state.list_resources())
    member = next(iter(members.values()))
    assert member["parent_object_key"] == "ainpc-round-item-experience"
    assert member["relative_path"] == "docs/道具获得动画方案.md"
    assert member["raw_file_content_stored"] is False


def test_production_artifact_classifier_batches_and_groups_documents(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    docs = project / "docs"
    docs.mkdir(parents=True)
    framework = docs / "AIMC2框架方案.md"
    route = docs / "AIMC2路由11方案.md"
    framework.write_text("# AIMC2 框架方案\n\n定义局面态势、能力路由和 Effect 回写边界。", encoding="utf-8")
    route.write_text("# AIMC2 路由11方案\n\n定义还原指引的局部触发条件。", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270", team_id="weiguang")
    workspace = state.enable_workspace(project, workspace_id="weiguang")
    inbox = ArtifactInbox(state)
    for document in (framework, route):
        inbox.capture_path(workspace, str(document), agent_name="codex", provenance="codex_transcript", change_kind="modified")
    calls = []

    def batch(payload):
        calls.append(payload)
        results = []
        for document in payload["documents"]:
            child = "路由11" in document["title"]
            results.append(
                {
                    "observation_id": document["observation_id"],
                    "artifact_disposition": "parent_member" if child else "standalone_resource",
                    "reason": "局部路由属于 AIMC2 父框架。" if child else "AIMC2 是上层技术框架。",
                    "confidence": 0.95,
                    "design_domain": "technology",
                    "object_kind": "module" if child else "framework",
                    "object_level": "child_detail" if child else "framework",
                    "standalone_value": "insufficient" if child else "high",
                    "design_object_key": "aimc2-route11" if child else "aimc2-framework",
                    "canonical_name": "AIMC2 路由11" if child else "AIMC2 框架",
                    "parent_object_key": "aimc2-framework" if child else "",
                    "parent_canonical_name": "AIMC2 框架" if child else "",
                    "summary": "还原指引局部路由。" if child else "AIMC2 统一局面态势与能力路由。",
                    "module_terms": ["AIMC2", "路由11"] if child else ["AIMC2"],
                    "document_role": "subsystem_spec" if child else "current_spec",
                    "lifecycle_state": "current",
                    "scope_relation": "current_scope",
                }
            )
        return {"results": results}

    monkeypatch.setattr("shared_context.plugin.design_thinking.artifacts.design_artifact_batch_json", batch)
    result = DesignArtifactIndexer(state, inbox).process_pending(identity, workspace, state.get_policies())

    assert len(calls) == 1
    assert len(calls[0]["documents"]) == 2
    assert result["classification_mode"] == "batched_parent_grouping"
    assert len(result["resource_ids"]) == 1
    members = state.store.read_json(state.paths.runtime_design_thinking / "artifact-members.json", {"members": {}})["members"]
    assert next(iter(members.values()))["parent_object_key"] == "aimc2-framework"
    parent = state.find_resource(result["resource_ids"][0])
    assert parent.source.metadata["artifact_members"][0]["relative_path"] == "docs/AIMC2路由11方案.md"


def test_invalid_artifact_item_does_not_retry_valid_batch_sibling(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    docs = project / "docs"
    docs.mkdir(parents=True)
    framework = docs / "AIMC2框架方案.md"
    invalid = docs / "待修复方案.md"
    framework.write_text("# AIMC2 框架方案\n\n定义局面态势、能力路由和权威 Effect 边界。", encoding="utf-8")
    invalid.write_text("# 待修复方案\n\n该文档的模型分类会持续违反 schema。", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270", team_id="weiguang")
    workspace = state.enable_workspace(project, workspace_id="weiguang")
    inbox = ArtifactInbox(state)
    for document in (framework, invalid):
        inbox.capture_path(workspace, str(document), agent_name="codex", provenance="codex_transcript", change_kind="modified")

    def batch(payload):
        results = []
        for document in payload["documents"]:
            is_invalid = "待修复" in document["title"]
            results.append(
                {
                    "observation_id": document["observation_id"],
                    "artifact_disposition": "standalone_resource",
                    "reason": "测试单项 schema 隔离。",
                    "confidence": 0.95,
                    "design_domain": "technology",
                    "object_kind": "invalid_kind" if is_invalid else "framework",
                    "object_level": "framework",
                    "standalone_value": "high",
                    "design_object_key": "invalid-object" if is_invalid else "aimc2-framework",
                    "canonical_name": "待修复对象" if is_invalid else "AIMC2 框架",
                    "summary": "单项无效。" if is_invalid else "AIMC2 统一局面态势、能力路由和权威回写。",
                    "module_terms": ["AIMC2"],
                    "document_role": "current_spec",
                    "lifecycle_state": "current",
                    "scope_relation": "current_scope",
                }
            )
        return {"results": results}

    monkeypatch.setattr("shared_context.plugin.design_thinking.artifacts.design_artifact_batch_json", batch)
    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.artifacts.repair_design_artifact_json",
        lambda _payload: {"artifact_disposition": "still_invalid"},
    )

    result = DesignArtifactIndexer(state, inbox).process_pending(identity, workspace, state.get_policies())

    assert len(result["resource_ids"]) == 1
    assert state.find_resource(result["resource_ids"][0]).source.metadata["canonical_name"] == "AIMC2 框架"
    assert sum(item["status"] == "retryable" for item in result["processed"]) == 1
    assert inbox.pending_count(workspace.workspace_id) == 1


def test_central_current_solution_prefers_artifact_and_builds_object_index(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    broker = TeamBroker(tmp_path / "team")
    actor = Identity(user_id="gz1270", local_device_id="device-a", team_id="weiguang")
    workspace = WorkspaceRecord(workspace_id="weiguang", root_path=str(tmp_path / "checkout"), display_name="微光", enabled=True)
    common_metadata = {
        "design_domain": "technology",
        "object_kind": "framework",
        "design_object_key": "aimc2-card-stall-intervention",
        "canonical_name": "AIMC2 卡滞介入",
        "object_aliases": ["卡滞介入", "AIMC2"],
        "governed_scope_type": "project",
        "governed_scope_id": "weiguang",
        "binding_status": "bound",
        "module_terms": ["AIMC2", "卡滞路由"],
    }
    artifact = ResourceManifest(
        resource_id="res_aimc2_artifact",
        resource_type="design_artifact",
        title="AIMC2 卡滞介入落地方案",
        owner_user_id=actor.user_id,
        workspace_id="weiguang",
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="local_file",
            relative_path="docs/AIMC2-card-stall.md",
            path_display="docs/AIMC2-card-stall.md",
            last_known_hash="sha256:artifact",
            metadata={**common_metadata, "document_role": "current_spec", "lifecycle_state": "current"},
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(summary="当前通过 AIMC2 卡滞路由按节奏和线索状态选择介入能力。", tags=["AIMC2", "卡滞介入"], intents=["当前方案"]),
        status="shared",
    )
    note = ResourceManifest(
        resource_id="res_aimc2_note",
        resource_type="design_evolution",
        title="AIMC2 卡滞介入",
        owner_user_id=actor.user_id,
        workspace_id="weiguang",
        space="personal",
        visibility="private",
        source=ResourceSource(
            source_type="generated_route_asset",
            last_known_hash="sha256:note",
            metadata={**common_metadata, "revision": 2, "evolution_excerpt": "最初同步判断，后改为节奏路由。"},
        ),
        content_strategy=ContentStrategy(mode="snapshot_authorized", snapshot_policy="full_snapshot"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(summary="AIMC2 卡滞介入的形成原因和演进。", tags=["AIMC2"], intents=["设计原因"]),
        status="shared",
    )
    broker.registry.store.write_json(tmp_path / "team" / "resources" / "res_aimc2_artifact.json", artifact)
    broker.registry.store.write_json(tmp_path / "team" / "resources" / "res_aimc2_note.json", note)
    broker.registry.rebuild_indexes()

    def fail_full_catalog_read(*_args, **_kwargs):
        raise AssertionError("search_must_not_read_full_resource_catalog")

    monkeypatch.setattr(broker.registry, "list_resources", fail_full_catalog_read)

    result = broker.registry.search_resources(
        actor,
        workspace=workspace,
        query="当前卡滞介入的实际方案是什么？",
        rerank="off",
        limit=5,
    )

    assert result["resources"][0]["resource_id"] == "res_aimc2_artifact"
    assert result["resources"][0]["resource_type"] == "design_artifact"
    assert result["resources"][0]["relative_path_display"] == "docs/AIMC2-card-stall.md"
    assert result["candidate_first_hydration"] is True
    assert result["manifest_hydrated_count"] <= result["compact_candidate_pool_size"]
    assert list((tmp_path / "team" / "indexes" / "search" / "by_design_object").glob("*.json"))
    current = json.loads((tmp_path / "team" / "indexes" / "search" / "current.json").read_text(encoding="utf-8"))
    assert current["build_complete"] is True
    assert (tmp_path / "team" / "indexes" / "search" / "generations" / current["generation_dir"] / "version.json").is_file()
