from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from shared_context.contracts.governance import GovernedScopeDirectory
from shared_context.contracts.models import LocalPolicies
from shared_context.contracts.utils import now_iso
from shared_context.plugin.artifact_inbox import ArtifactInbox, safe_result
from shared_context.plugin.artifact_registry import LocalArtifactRegistry
from shared_context.plugin.artifact_provenance import transcript_artifact_observations
from shared_context.plugin.design_thinking.artifacts import (
    DesignArtifactInboxObserver,
    DesignArtifactIndexer,
    deactivate_artifact_member,
    stable_member_id,
)
from shared_context.plugin.design_thinking.llm import DesignThinkingLLMError
from shared_context.plugin.llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
)
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.state import LocalState


def test_artifact_member_rmw_is_serialized_across_state_instances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    first_state = LocalState(home, team)
    second_state = LocalState(home, team)
    target = first_state.paths.runtime_design_thinking / "artifact-members.json"
    member_a = stable_member_id("lart-a")
    member_b = stable_member_id("lart-b")
    first_state.store.write_json(
        target,
        {
            "schema_version": "design_artifact_members.v2",
            "members": {
                member_a: {"member_id": member_a, "status": "active"},
                member_b: {"member_id": member_b, "status": "active"},
            },
        },
    )
    first_write_reached = threading.Event()
    release_first_write = threading.Event()
    original_write = first_state.store.write_json

    def stalled_first_write(path: Path, value) -> None:
        if path == target and not first_write_reached.is_set():
            first_write_reached.set()
            if not release_first_write.wait(5):
                raise TimeoutError("artifact_member_test_write_release_timeout")
        original_write(path, value)

    monkeypatch.setattr(first_state.store, "write_json", stalled_first_write)
    failures: list[BaseException] = []

    def deactivate(state: LocalState, local_artifact_id: str) -> None:
        try:
            deactivate_artifact_member(state, local_artifact_id)
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    first = threading.Thread(target=deactivate, args=(first_state, "lart-a"))
    second = threading.Thread(target=deactivate, args=(second_state, "lart-b"))
    first.start()
    assert first_write_reached.wait(5)
    second.start()
    second.join(0.2)
    release_first_write.set()
    first.join(5)
    second.join(5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert failures == []
    stored = first_state.store.read_json(target, {"members": {}})["members"]
    assert stored[member_a]["status"] == "deleted"
    assert stored[member_b]["status"] == "deleted"


def test_artifact_member_v1_requires_clean_schema_reset(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    state.store.write_json(
        state.paths.runtime_design_thinking / "artifact-members.json",
        {
            "schema_version": "design_artifact_members.v1",
            "members": {},
        },
    )
    indexer = DesignArtifactIndexer(
        state,
        artifact_registry=LocalArtifactRegistry(state.paths.root),
        scope_directory=GovernedScopeDirectory(state.paths),
    )

    with pytest.raises(
        RuntimeError,
        match="design_artifact_members_schema_reset_required",
    ):
        indexer._members_for_parent("workspace-a", "system-a")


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


def test_artifact_inbox_result_keeps_exact_artifact_command_reference_only() -> None:
    result = safe_result(
        {
            "status": "ok",
            "local_artifact_id": "lart-current",
            "artifact_command_id": "acmd-current",
            "artifact_command_payload_hash": "sha256:" + "a" * 64,
            "artifact_command_status": "queued",
            "resource_type": "design_artifact",
            "content_hash": "sha256:" + "b" * 64,
            "classification": {"design_object_key": "combat"},
            "resource_id": "res-generic",
            "published": True,
            "revoked": False,
        }
    )

    assert result == {
        "status": "ok",
        "local_artifact_id": "lart-current",
        "artifact_command_id": "acmd-current",
        "artifact_command_payload_hash": "sha256:" + "a" * 64,
        "artifact_command_status": "queued",
        "resource_type": "design_artifact",
        "content_hash": "sha256:" + "b" * 64,
        "classification": {"design_object_key": "combat"},
    }


def test_artifact_inbox_dedupes_current_content_across_history_operations(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = project / "方案.md"
    document.write_text("# 当前方案\n\n正文没有变化。", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    state.register_identity("gz1270", team_id="weiguang")
    workspace = state.enable_workspace(project, workspace_id="weiguang")
    inbox = ArtifactInbox(state)

    first = inbox.capture_path(
        workspace,
        str(document),
        agent_name="codex",
        provenance="history_reconcile",
        change_kind="deleted",
    )
    claimed = inbox.claim(workspace.workspace_id)[0]
    inbox.fail(claimed, "design_artifact_domain_or_kind_invalid")
    with state.store.lock():
        data = state.store.read_json(inbox.index_path, {"items": {}})
        item = next(iter(data["items"].values()))
        item["source_fingerprint"] = "artifact_legacy_fingerprint"
        state.store.write_json(inbox.index_path, data)
    document.touch()
    duplicate = inbox.capture_path(
        workspace,
        str(document),
        agent_name="cursor",
        provenance="history_reconcile",
        change_kind="created",
    )

    assert first["change_kind"] == "modified"
    assert duplicate["status"] == "duplicate"
    assert duplicate["sequence"] == 1
    assert inbox.failed_count(workspace.workspace_id) == 1

    document.write_text("# 当前方案\n\n正文已经变化。", encoding="utf-8")
    changed = inbox.capture_path(
        workspace,
        str(document),
        agent_name="codex",
        provenance="direct_hook",
        change_kind="modified",
    )
    stored = next(
        iter(state.store.read_json(inbox.index_path, {"items": {}})["items"].values())
    )

    assert changed["status"] == "captured"
    assert changed["sequence"] == 2
    assert stored["attempts"] == 0
    assert stored["status"] == "pending"


def test_artifact_contract_failure_stops_after_three_attempts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = project / "方案.md"
    document.write_text("# 方案\n\n等待模型分类。", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    state.register_identity("gz1270", team_id="weiguang")
    workspace = state.enable_workspace(project, workspace_id="weiguang")
    inbox = ArtifactInbox(state)
    inbox.capture_path(
        workspace,
        str(document),
        agent_name="codex",
        provenance="direct_hook",
        change_kind="modified",
    )
    now = [1_000]
    monkeypatch.setattr(
        "shared_context.plugin.artifact_inbox.time.time",
        lambda: now[0],
    )

    outcomes = []
    for _ in range(3):
        observation = inbox.claim(workspace.workspace_id)[0]
        outcomes.append(
            inbox.retry_contract_or_fail(
                observation,
                "design_artifact_domain_or_kind_invalid",
            )
        )
        now[0] += 4_000

    assert outcomes == ["retryable", "retryable", "failed"]
    assert inbox.pending_count(workspace.workspace_id) == 0
    assert inbox.runnable_count(workspace.workspace_id) == 0
    assert inbox.failed_count(workspace.workspace_id) == 1
    assert inbox.capture_path(
        workspace,
        str(document),
        agent_name="cursor",
        provenance="history_reconcile",
        change_kind="created",
    )["status"] == "duplicate"


def test_exhausted_persisted_artifact_contract_failure_skips_llm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = project / "方案.md"
    document.write_text("# 方案\n\n旧任务已经耗尽重试。", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270", team_id="weiguang")
    workspace = state.enable_workspace(project, workspace_id="weiguang")
    inbox = ArtifactInbox(state)
    inbox.capture_path(
        workspace,
        str(document),
        agent_name="codex",
        provenance="direct_hook",
        change_kind="modified",
    )
    now = [1_000]
    monkeypatch.setattr(
        "shared_context.plugin.artifact_inbox.time.time",
        lambda: now[0],
    )
    for _ in range(3):
        observation = inbox.claim(workspace.workspace_id)[0]
        inbox.retry(
            observation,
            "design_artifact_domain_or_kind_invalid",
        )
        now[0] += 4_000

    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.artifacts.design_artifact_batch_json",
        lambda _payload: (_ for _ in ()).throw(
            AssertionError("exhausted_contract_must_not_call_llm")
        ),
    )
    result = DesignArtifactIndexer(
        state,
        artifact_registry=LocalArtifactRegistry(state.paths.root),
        scope_directory=GovernedScopeDirectory(state.paths),
        inbox=inbox,
    ).process_pending(identity, workspace, state.get_policies())

    assert result["processed"] == []
    assert result["exhausted_failed_count"] == 1
    assert result["failed_count"] == 1
    assert inbox.pending_count(workspace.workspace_id) == 0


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


def test_local_sidecar_backfills_codex_design_documents_into_route2_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    document = project / "docs" / "current.md"
    document.parent.mkdir(parents=True)
    document.write_text(
        "# 当前战斗框架\n\n本文定义当前系统边界和模块协作方式。",
        encoding="utf-8",
    )
    codex_root = tmp_path / "codex-sessions"
    transcript = codex_root / "2026" / "07" / "session.jsonl"
    transcript.parent.mkdir(parents=True)
    timestamp = now_iso()
    rows = [
        {
            "timestamp": timestamp,
            "type": "session_meta",
            "payload": {"cwd": str(project)},
        },
        {
            "timestamp": timestamp,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": "整理当前战斗框架方案。",
                    }
                ],
            },
        },
        {
            "timestamp": timestamp,
            "type": "event_msg",
            "payload": {
                "type": "task_started",
                "started_at": timestamp,
                "turn_id": "turn-1",
            },
        },
        {
            "timestamp": timestamp,
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "apply_patch",
                "input": (
                    "*** Begin Patch\n"
                    f"*** Add File: {document}\n"
                    "+SECRET_PATCH_BODY\n"
                    "*** End Patch"
                ),
            },
        },
        {
            "timestamp": timestamp,
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "completed_at": timestamp,
                "turn_id": "turn-1",
                "last_agent_message": "当前战斗框架方案已经整理完成。",
            },
        },
    ]
    transcript.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SHARED_CONTEXT_CODEX_SESSIONS_ROOT", str(codex_root))
    monkeypatch.setenv(
        "SHARED_CONTEXT_CLAUDE_PROJECTS_ROOT",
        str(tmp_path / "claude-missing"),
    )
    monkeypatch.setenv(
        "SHARED_CONTEXT_CURSOR_STORAGE_ROOT",
        str(tmp_path / "cursor-missing"),
    )

    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270", team_id="weiguang")
    workspace = sidecar.state.enable_workspace(project, workspace_id="weiguang")
    sidecar.state.save_policies(
        LocalPolicies(
            route_enabled=True,
            workspace_index_enabled=True,
            artifact_index_enabled=True,
            upload_enabled=False,
            team_broker_enabled=False,
        )
    )

    observers = sidecar.conversation_runtime.artifact_observers
    assert set(observers) == {"design_thinking", "user_distillation"}
    design_observer = observers["design_thinking"].__self__
    assert isinstance(design_observer, DesignArtifactInboxObserver)
    assert design_observer.inbox is sidecar.artifact_inbox
    route = next(
        item
        for item in sidecar.route_registry.all_routes()
        if item.route_scope == "design_thinking"
    )
    assert route.artifact_indexer.inbox is sidecar.artifact_inbox

    sidecar.conversation_runtime.ensure_adoption(
        route_scope="design_thinking",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch="route2-history-artifact-regression",
        boundary_at=workspace.enabled_at,
    )
    first = sidecar.conversation_runtime.reconcile(
        route_scope="design_thinking",
        identity=identity,
        workspace=workspace,
    )
    inbox_data = sidecar.state.store.read_json(
        sidecar.state.paths.artifact_inbox_index,
        {"items": {}},
    )
    assert first["status"] == "ok"
    assert len(inbox_data["items"]) == 1
    observation = next(iter(inbox_data["items"].values()))
    assert observation["relative_path"] == "docs/current.md"
    assert observation["status"] == "pending"
    assert observation["absolute_path_stored"] is False
    assert observation["patch_content_stored"] is False

    route.llm.analyzer = lambda payload: {
        "results": [
            {
                "binding_id": item["binding_id"],
                "preview_digest": item["preview_digest"],
                "decision": "relevant",
                "reason": "regression fixture keeps the design window",
            }
            for item in payload.get("windows", [])
        ]
    }
    triage = route._drain_history_triage_batch(
        identity,
        workspace,
        execution_guard=lambda: None,
    )
    assert triage["status"] == "ok"

    projections = sidecar.conversation_runtime.claim_projection_batch(
        route_scope="design_thinking",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert len(projections) == 1
    projection_text = json.dumps(projections[0], ensure_ascii=False)
    assert projections[0]["artifact_candidate_refs"] == [
        {
            "artifact_candidate_ref": observation["observation_id"],
            "authorship_basis": "",
            "display_role": "design_document_candidate",
            "observed_change_kind": "",
            "provenance": "",
            "safe_excerpt": "",
        }
    ]
    assert str(project) not in projection_text
    assert "SECRET_PATCH_BODY" not in projection_text

    def classify(payload):
        return {
            "results": [
                {
                    "observation_id": payload["documents"][0][
                        "observation_id"
                    ],
                    "artifact_disposition": "standalone_resource",
                    "reason": "长期系统框架当前方案",
                    "confidence": 0.96,
                    "design_domain": "technology",
                    "object_kind": "framework",
                    "object_level": "framework",
                    "standalone_value": "high",
                    "parent_object_key": "",
                    "parent_canonical_name": "",
                    "design_object_key": "combat-framework",
                    "canonical_name": "战斗框架",
                    "object_aliases": ["当前战斗框架"],
                    "covered_object_keys": [],
                    "summary": "当前战斗框架定义系统边界和模块协作方式。",
                    "module_terms": ["战斗框架"],
                    "tags": ["系统框架"],
                    "intents": ["当前方案"],
                    "examples": [],
                    "document_role": "current_spec",
                    "lifecycle_state": "current",
                    "scope_relation": "current_scope",
                }
            ]
        }

    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.artifacts.design_artifact_batch_json",
        classify,
    )
    indexed = route.artifact_indexer.process_pending(
        identity,
        workspace,
        sidecar.state.get_policies(),
    )
    assert indexed["status"] == "ok"
    assert len(indexed["local_artifact_ids"]) == 1
    views = sidecar.state.list_artifact_views()
    assert [item.source.metadata["route_scope"] for item in views] == [
        "design_thinking"
    ]
    assert views[0].source.relative_path == "docs/current.md"

    repeated = sidecar.conversation_runtime.reconcile(
        route_scope="design_thinking",
        identity=identity,
        workspace=workspace,
    )
    repeated_inbox = sidecar.state.store.read_json(
        sidecar.state.paths.artifact_inbox_index,
        {"items": {}},
    )
    assert repeated["status"] == "ok"
    assert len(repeated_inbox["items"]) == 1
    assert next(iter(repeated_inbox["items"].values()))["sequence"] == 1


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
    result = DesignArtifactIndexer(
        state,
        artifact_registry=LocalArtifactRegistry(state.paths.root),
        scope_directory=GovernedScopeDirectory(state.paths),
        inbox=inbox,
    ).process_pending(identity, workspace, state.get_policies())
    manifest = next(
        item
        for item in state.list_artifact_views(
            route_scope="design_thinking"
        )
        if item.resource_id == result["local_artifact_ids"][0]
    )

    assert manifest is not None
    assert manifest.resource_type == "design_artifact"
    assert manifest.source.relative_path == "docs/AIMC2-card-stall.md"
    assert manifest.source.metadata["design_object_key"] == "aimc2-card-stall-intervention"
    assert manifest.source.metadata["document_role"] == "subsystem_spec"
    assert "manifest_only_publish" not in manifest.source.metadata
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
    result = DesignArtifactIndexer(
        state,
        artifact_registry=LocalArtifactRegistry(state.paths.root),
        scope_directory=GovernedScopeDirectory(state.paths),
        inbox=inbox,
    ).process_pending(identity, workspace, state.get_policies())

    assert result["processed"][0]["status"] == "retryable"
    assert result["local_artifact_ids"] == []
    assert inbox.pending_count(workspace.workspace_id) == 1
    assert not any(resource.resource_type == "design_artifact" for resource in state.list_resources())


@pytest.mark.parametrize(
    ("error_type", "source_reason", "expected_reason"),
    [
        (
            LLMQuotaExceeded,
            "workspace_background_llm_call_quota_exhausted",
            "llm_quota_exceeded",
        ),
        (
            LLMDeadlineExceeded,
            "maintenance_llm_deadline_exceeded",
            "llm_deadline_exceeded",
        ),
    ],
)
def test_design_artifact_budget_failure_uses_stable_retry_reason(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error_type,
    source_reason: str,
    expected_reason: str,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = project / "技术框架方案.md"
    document.write_text(
        "# 技术框架方案\n\n这是足够长且具有明显方案关键词的设计内容。",
        encoding="utf-8",
    )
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
        raise error_type(source_reason)

    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.artifacts.design_artifact_batch_json",
        unavailable,
    )
    result = DesignArtifactIndexer(
        state,
        artifact_registry=LocalArtifactRegistry(state.paths.root),
        scope_directory=GovernedScopeDirectory(state.paths),
        inbox=inbox,
    ).process_pending(identity, workspace, state.get_policies())

    assert result["processed"][0]["status"] == "retryable"
    assert result["processed"][0]["reason"] == expected_reason
    assert inbox.pending_count(workspace.workspace_id) == 1


def test_design_artifact_short_start_window_continues_without_retry_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    document = project / "技术框架方案.md"
    document.write_text(
        "# 技术框架方案\n\n这是足够长且具有明显方案关键词的设计内容。",
        encoding="utf-8",
    )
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

    def insufficient(_payload):
        raise LLMStartWindowInsufficient(
            "maintenance_llm_start_window_insufficient"
        )

    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.artifacts.design_artifact_batch_json",
        insufficient,
    )
    result = DesignArtifactIndexer(
        state,
        artifact_registry=LocalArtifactRegistry(state.paths.root),
        scope_directory=GovernedScopeDirectory(state.paths),
        inbox=inbox,
    ).process_pending(identity, workspace, state.get_policies())

    assert result["processed"][0]["status"] == "continued"
    assert result["processed"][0]["reason"] == (
        "llm_start_window_insufficient"
    )
    stored = next(
        iter(
            state.store.read_json(
                inbox.index_path,
                {"items": {}},
            )["items"].values()
        )
    )
    assert stored["status"] == "pending"
    assert stored["last_error"] == ""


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
    result = DesignArtifactIndexer(
        state,
        artifact_registry=LocalArtifactRegistry(state.paths.root),
        scope_directory=GovernedScopeDirectory(state.paths),
        inbox=inbox,
    ).process_pending(identity, workspace, state.get_policies())
    members = state.store.read_json(
        state.paths.runtime_design_thinking / "artifact-members.json",
        {"members": {}},
    )["members"]

    assert len(result["local_artifact_ids"]) == 1
    assert result["processed"][0]["artifact_member"] is True
    assert not any(resource.resource_type == "design_artifact" for resource in state.list_resources())
    member = next(iter(members.values()))
    assert member["parent_object_key"] == "ainpc-round-item-experience"
    assert member["binding_display"] == "docs/道具获得动画方案.md"
    assert member["artifact_ref"]["artifact_id"] == result["local_artifact_ids"][0]
    assert member["full_version_digest"].startswith("sha256:")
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
    result = DesignArtifactIndexer(
        state,
        artifact_registry=LocalArtifactRegistry(state.paths.root),
        scope_directory=GovernedScopeDirectory(state.paths),
        inbox=inbox,
    ).process_pending(identity, workspace, state.get_policies())

    assert len(calls) == 1
    assert len(calls[0]["documents"]) == 2
    assert result["classification_mode"] == "batched_parent_grouping"
    assert len(result["local_artifact_ids"]) == 2
    members = state.store.read_json(state.paths.runtime_design_thinking / "artifact-members.json", {"members": {}})["members"]
    assert next(iter(members.values()))["parent_object_key"] == "aimc2-framework"
    parent = next(
        resource
        for resource in state.list_artifact_views(
            route_scope="design_thinking"
        )
        if resource.resource_type == "design_artifact"
    )
    assert parent.source.metadata["artifact_members"] == []
    parent_record = LocalArtifactRegistry(state.paths.root).get_route_view(
        str(parent.source.metadata["artifact_view_id"])
    )
    assert parent_record is not None
    assert parent_record["view_revision"] == 1
    member = next(iter(members.values()))
    assert member["binding_display"] == "docs/AIMC2路由11方案.md"
    assert member["artifact_ref"]["artifact_id"] in result["local_artifact_ids"]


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
    result = DesignArtifactIndexer(
        state,
        artifact_registry=LocalArtifactRegistry(state.paths.root),
        scope_directory=GovernedScopeDirectory(state.paths),
        inbox=inbox,
    ).process_pending(identity, workspace, state.get_policies())

    assert len(result["local_artifact_ids"]) == 1
    view = next(
        item
        for item in state.list_artifact_views(
            route_scope="design_thinking"
        )
        if item.resource_id == result["local_artifact_ids"][0]
    )
    assert view.source.metadata["canonical_name"] == "AIMC2 框架"
    assert sum(item["status"] == "retryable" for item in result["processed"]) == 1
    assert inbox.pending_count(workspace.workspace_id) == 1
