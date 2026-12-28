from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from shared_context.contracts.governance import AuthenticatedPrincipal, GovernedScopeDirectory, GovernedScopeProjector
from shared_context.contracts.models import ContextEvent, LocalPolicies, ProjectMaintainer, ProjectRecord
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import to_plain
from shared_context.central.control_plane import CentralGovernanceControlPlane
from shared_context.plugin.design_thinking import AgentHistoryResolverRegistry, DesignThinkingLLM, DesignThinkingLLMError, DesignThinkingRouteEngine
from shared_context.plugin.design_thinking.engine import (
    DesignEffectApplier,
    disjoint_design_projection_waves,
)
from shared_context.plugin.design_thinking.models import DesignMaterialBundle
from shared_context.plugin.llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
)
from shared_context.plugin.artifact_inbox import ArtifactInbox
from shared_context.plugin.artifact_registry import LocalArtifactRegistry
from shared_context.plugin.conversation_inbox import ConversationInbox
from shared_context.plugin.conversation_runtime import (
    ConversationGovernanceRuntime,
    ConversationProcessingConflict,
    DESIGN_OWNER_DIALOGUE_PROFILE,
)
from shared_context.plugin.design_thinking.llm import (
    design_llm_timeout_seconds,
    material_payload,
    rank_existing_design_notes,
    request_design_json,
    validate_design_admission,
)
from shared_context.plugin.conversation_models import (
    TranscriptChunk,
    TranscriptMessage,
    TranscriptSource,
)
from shared_context.plugin.design_thinking.artifacts import (
    DesignArtifactInboxObserver,
    DesignArtifactIndexer,
    rank_evolution_identity_candidates,
)
from shared_context.plugin.conversation_sources import HookInboxResolver
from shared_context.plugin.generated_assets import (
    GeneratedProposalOutbox,
    GeneratedProposalReceipt,
    LocalGeneratedAssetRepository,
)
from shared_context.plugin.lease_heartbeat import LeaseLostError
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.state import LocalState
from shared_context.contracts.utils import now_iso


def test_design_existing_notes_are_selected_by_semantics_not_first_twelve() -> None:
    notes = [
        {
            "resource_id": f"note-{index}",
            "object_key": f"unrelated-{index}",
            "canonical_name": f"Unrelated object {index}",
            "subject": f"Unrelated {index}",
            "revision": 100 - index,
        }
        for index in range(20)
    ]
    notes.append(
        {
            "resource_id": "note-aimc2",
            "object_key": "aimc2-ability-routing",
            "canonical_name": "AIMC2 局面态势与能力路由框架",
            "subject": "AIMC2 能力路由",
            "aliases": ["AIMC2 Framework"],
            "revision": 1,
        }
    )
    source = TranscriptSource(
        source_id="source-a",
        agent_name="codex",
        locator="opaque",
        workspace_id="workspace-a",
        end_cursor=1,
    )
    chunk = TranscriptChunk(
        source=source,
        cursor_from=1,
        cursor_to=1,
        messages=[
            TranscriptMessage(
                cursor=1,
                role="user",
                text="继续优化 AIMC2 局面态势与能力路由框架",
                content_hash="message-hash",
            )
        ],
        content_hash="chunk-hash",
    )
    materials = DesignMaterialBundle(
        workspace_id="workspace-a",
        chunks=[chunk],
        existing_notes=notes,
        artifact_hints=[],
        coverage={},
    )

    ranked = rank_existing_design_notes(materials, limit=12)

    assert ranked[0]["resource_id"] == "note-aimc2"
    assert "note-aimc2" in {
        item["resource_id"] for item in ranked
    }


def test_artifact_evolution_candidates_are_bounded_by_document_semantics() -> None:
    candidates = [
        {
            "resource_id": f"local_unrelated_{index:02d}",
            "design_object_key": f"unrelated-{index}",
            "canonical_name": f"Unrelated framework {index}",
            "title": f"Unrelated framework {index}",
            "summary": "An unrelated design object.",
            "aliases": [],
        }
        for index in range(35)
    ]
    candidates.append(
        {
            "resource_id": "local_aimc2_evolution",
            "design_object_key": "aimc2-ability-routing",
            "canonical_name": "AIMC2 局面态势与能力路由框架",
            "title": "AIMC2 能力路由演进",
            "summary": "Round 权威状态与能力规划链路。",
            "aliases": ["AIMC2 Framework"],
        }
    )

    selected = rank_evolution_identity_candidates(
        [
            {
                "relative_path": "docs/AIMC2方案V2.md",
                "title": "AIMC2 局面态势与能力路由框架",
                "text_excerpt": "以 Round 作为权威状态和 Effect 应用入口。",
            }
        ],
        candidates,
        limit=30,
    )

    assert len(selected) == 30
    assert selected[0]["resource_id"] == "local_aimc2_evolution"


def test_design_evolution_reuses_authoritative_current_artifact_identity() -> None:
    source = TranscriptSource(
        source_id="source-event-routing",
        agent_name="codex",
        locator="opaque",
        workspace_id="workspace-a",
        end_cursor=1,
    )
    chunk = TranscriptChunk(
        source=source,
        cursor_from=1,
        cursor_to=1,
        messages=[
            TranscriptMessage(
                cursor=1,
                role="user",
                text=(
                    "事件来源与 Route 已解耦，idle_tick 改为窗口长时静默事件。"
                ),
                content_hash="message-event-routing",
            )
        ],
        content_hash="chunk-event-routing",
    )
    artifact_path = "确定性上下文加载MVP技术方案拆分/07-通用触发时机与路由调度.md"
    artifact = {
        "relative_path": artifact_path,
        "design_domain": "technology",
        "object_kind": "protocol",
        "object_level": "cross_cutting_contract",
        "standalone_value": "high",
        "parent_object_key": "shared-context-architecture",
        "design_object_key": "shared-context-event-routing-contract",
        "canonical_name": "共享上下文通用事件与路由调度契约",
        "object_aliases": ["事件驱动多 Route 治理架构"],
        "document_role": "current_spec",
        "lifecycle_state": "current",
        "governed_artifact": True,
    }
    materials = DesignMaterialBundle(
        workspace_id="workspace-a",
        chunks=[chunk],
        existing_notes=[],
        artifact_hints=[artifact],
        coverage={},
        governed_scope_candidates=[
            {
                "scope_type": "project",
                "scope_id": "project-a",
                "scope_ref": "project:project-a",
                "acl_version": 1,
                "lifecycle_epoch": 1,
                "current_workspace": True,
                "binding_evidence_refs": [f"artifact:{artifact_path}"],
            }
        ],
    )
    payload = material_payload(materials)
    assert payload["artifact_identity_candidates"][0][
        "design_object_key"
    ] == "shared-context-event-routing-contract"

    admission = validate_design_admission(
        {
            "confidence": 0.91,
            "reason": "事件与 Route 解耦是长期架构演进。",
            "objects": [
                {
                    "binding_status": "bound",
                    "design_domain": "technology",
                    "object_kind": "framework",
                    "object_level": "framework",
                    "standalone_value": "high",
                    "parent_object_key": "shared-context-architecture",
                    "object_key": "shared-context-route-architecture",
                    "canonical_name": "Shared Context 事件驱动多 Route 治理架构",
                    "aliases": [],
                    "persistence_reason": "决定所有 Route 的触发边界。",
                    "design_value_summary": "通用事件事实由 Route 独立监听。",
                    "governed_scope_type": "project",
                    "governed_scope_id": "project-a",
                    "scope_relation": "current_scope",
                    "binding_basis": ["governed_artifact"],
                    "matched_resource_id": "",
                    "matched_candidate_id": "",
                    "binding_evidence_refs": [f"artifact:{artifact_path}"],
                    "artifact_refs": [artifact_path],
                    "evidence_ranges": [
                        {
                            "source_id": "source-event-routing",
                            "cursor_from": 1,
                            "cursor_to": 1,
                        }
                    ],
                    "missing_binding_evidence": "",
                    "rejection_reason": "",
                    "confidence": 0.91,
                }
            ],
        },
        materials,
    )

    assert len(admission.objects) == 1
    result = admission.objects[0]
    assert result.object_key == (
        "shared-context-event-routing-contract"
    )
    assert result.canonical_name == (
        "共享上下文通用事件与路由调度契约"
    )
    assert result.object_kind == "protocol"
    assert "Shared Context 事件驱动多 Route 治理架构" in result.aliases


def test_late_current_spec_rebinds_existing_evolution_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        note_output,
    )
    write_codex_transcript(
        codex_root / "late-artifact.jsonl",
        Path(workspace.root_path),
        [
            ("user", "设计事件治理框架"),
            ("assistant", "先形成事件与路由演进说明。"),
        ],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )
    run_reconcile(route, identity, workspace, 2)
    original = next(
        item
        for item in state.list_resources()
        if item.resource_type == "design_evolution"
    )
    original_head = route.generated_assets.read_local_head(
        "design_thinking",
        original.resource_id,
    )
    assert original_head is not None

    relative = "docs/current-event-routing.md"
    source = Path(workspace.root_path) / relative
    source.parent.mkdir(parents=True)
    source.write_text(
        "# 通用事件与路由调度框架\n\n事件只提供事实，Route 独立监听。",
        encoding="utf-8",
    )
    captured = route.artifact_indexer.inbox.capture_relative(
        workspace,
        relative,
        agent_name="codex",
        provenance="test",
        change_kind="modified",
    )
    assert captured["status"] == "captured"

    def artifact_classifier(payload: dict) -> dict:
        assert {
            item["resource_id"]
            for item in payload["known_evolution_objects"]
        } == {original.resource_id}
        document = payload["documents"][0]
        return {
            "results": [
                {
                    "observation_id": document["observation_id"],
                    "artifact_disposition": "standalone_resource",
                    "reason": "formal current spec for the same object",
                    "confidence": 0.96,
                    "design_domain": "technology",
                    "object_kind": "framework",
                    "object_level": "framework",
                    "standalone_value": "high",
                    "parent_object_key": "shared-context-architecture",
                    "parent_canonical_name": "Shared Context",
                    "design_object_key": (
                        "shared-context-event-routing-framework"
                    ),
                    "canonical_name": "共享上下文通用事件与路由调度框架",
                    "object_aliases": ["事件治理框架"],
                    "covered_object_keys": [],
                    "summary": "事件事实与 Route 消费解耦。",
                    "module_terms": ["事件目录", "Route 调度"],
                    "tags": ["事件治理"],
                    "intents": ["当前方案"],
                    "examples": [],
                    "document_role": "current_spec",
                    "lifecycle_state": "current",
                    "scope_relation": "current_scope",
                    "matched_evolution_resource_id": original.resource_id,
                }
            ]
        }

    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.artifacts.design_artifact_batch_json",
        artifact_classifier,
    )
    processed = route._process_artifacts(
        identity,
        workspace,
        state.get_policies(),
    )

    rebound = state.find_resource(original.resource_id)
    assert rebound is not None
    assert rebound.source.metadata["design_object_key"] == (
        "shared-context-event-routing-framework"
    )
    assert relative in rebound.source.metadata["artifact_refs"]
    rebound_head = route.generated_assets.read_local_head(
        "design_thinking",
        original.resource_id,
    )
    assert rebound_head is not None
    assert "## 当前摘要" in rebound_head.content
    assert "## 演进过程" in rebound_head.content
    assert processed["evolution_identity_rebindings"][0][
        "matched_evolution_resource_id"
    ] == original.resource_id
    # Without an existing Central canonical binding, emitting artifact_identity_rebind
    # would violate Central's contract (HTTP 400); verify it emits "create" with the rebound identity.
    assert any(
        item.route_payload.get("change_kind") == "create"
        and item.local_resource_id == original.resource_id
        and item.route_payload.get("design_object", {}).get("design_object_key")
        == "shared-context-event-routing-framework"
        for item in route.generated_proposals.list_pending()
    )
    assert not any(
        item.route_payload.get("change_kind") == "artifact_identity_rebind"
        and not item.canonical_resource_id
        for item in route.generated_proposals.list_pending()
    )


def test_late_current_spec_rebinds_bound_evolution_with_artifact_identity_rebind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        note_output,
    )
    write_codex_transcript(
        codex_root / "late-artifact-bound.jsonl",
        Path(workspace.root_path),
        [
            ("user", "设计事件治理框架"),
            ("assistant", "先形成事件与路由演进说明。"),
        ],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )
    run_reconcile(route, identity, workspace, 2)
    original = next(
        item
        for item in state.list_resources()
        if item.resource_type == "design_evolution"
    )
    initial_proposal = next(
        p for p in route.generated_proposals.list_pending()
        if p.local_resource_id == original.resource_id
    )
    route.generated_proposals.record_receipt(
        GeneratedProposalReceipt(
            proposal_id=initial_proposal.proposal_id,
            proposal_payload_hash=initial_proposal.proposal_payload_hash,
            route_scope="design_thinking",
            outcome="completed",
            engine_action="create_revision",
            route_decision_code="new",
            binding_action="created",
            owner_user_id=initial_proposal.owner_user_id,
            origin_endpoint_id=initial_proposal.origin_endpoint_id,
            local_resource_id=initial_proposal.local_resource_id,
            local_revision=initial_proposal.local_revision,
            local_content_hash=initial_proposal.local_content_hash,
            canonical_resource_id="canonical-event-routing",
            accepted_canonical_revision=1,
            accepted_canonical_content_hash=initial_proposal.local_content_hash,
            reason="bound on central",
            receipt_cursor=1,
        )
    )

    relative = "docs/current-event-routing.md"
    source = Path(workspace.root_path) / relative
    source.parent.mkdir(parents=True)
    source.write_text(
        "# 通用事件与路由调度框架\n\n事件只提供事实，Route 独立监听。",
        encoding="utf-8",
    )
    assert route.artifact_indexer.inbox.capture_relative(
        workspace,
        relative,
        agent_name="codex",
        provenance="test",
        change_kind="modified",
    )["status"] == "captured"

    def artifact_classifier(payload: dict) -> dict:
        document = payload["documents"][0]
        return {
            "results": [
                {
                    "observation_id": document["observation_id"],
                    "artifact_disposition": "standalone_resource",
                    "reason": "formal current spec for the same object",
                    "confidence": 0.96,
                    "design_domain": "technology",
                    "object_kind": "framework",
                    "object_level": "framework",
                    "standalone_value": "high",
                    "parent_object_key": "shared-context-architecture",
                    "parent_canonical_name": "Shared Context",
                    "design_object_key": "shared-context-event-routing-framework",
                    "canonical_name": "共享上下文通用事件与路由调度框架",
                    "object_aliases": ["事件治理框架"],
                    "covered_object_keys": [],
                    "summary": "事件事实与 Route 消费解耦。",
                    "module_terms": ["事件目录", "Route 调度"],
                    "tags": ["事件治理"],
                    "intents": ["当前方案"],
                    "examples": [],
                    "document_role": "current_spec",
                    "lifecycle_state": "current",
                    "scope_relation": "current_scope",
                    "matched_evolution_resource_id": original.resource_id,
                }
            ]
        }

    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.artifacts.design_artifact_batch_json",
        artifact_classifier,
    )
    route._process_artifacts(identity, workspace, state.get_policies())

    assert any(
        item.route_payload.get("change_kind") == "artifact_identity_rebind"
        and item.local_resource_id == original.resource_id
        and item.canonical_resource_id == "canonical-event-routing"
        and item.base_canonical_revision == 1
        for item in route.generated_proposals.list_pending()
    )


def write_codex_transcript(path: Path, workspace: Path, messages: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    timestamp = now_iso()
    epoch = int(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp())
    rows = [{"timestamp": timestamp, "type": "session_meta", "payload": {"cwd": str(workspace)}}]
    turn = 0
    for role, content in messages:
        if role == "user":
            turn += 1
            rows.extend(
                [
                    {
                        "timestamp": timestamp,
                        "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": content}]},
                    },
                    {
                        "timestamp": timestamp,
                        "type": "event_msg",
                        "payload": {"type": "task_started", "started_at": epoch, "turn_id": f"turn-{turn}"},
                    },
                ]
            )
        elif role == "assistant":
            rows.append(
                {
                    "timestamp": timestamp,
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "completed_at": epoch,
                        "turn_id": f"turn-{turn}",
                        "last_agent_message": content,
                    },
                }
            )
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n", encoding="utf-8")


def write_claude_transcript(path: Path, workspace: Path, messages: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    timestamp = now_iso()
    rows = [
        {"timestamp": timestamp, "type": role, "cwd": str(workspace), "message": {"role": role, "content": text}}
        for role, text in messages
    ]
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n", encoding="utf-8")


def write_native_codex_turn(
    path: Path,
    workspace: Path,
    user_text: str,
    final_text: str,
    timestamp: str,
    summary: str = "",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    epoch = int(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp())
    rows = [{"timestamp": timestamp, "type": "session_meta", "payload": {"cwd": str(workspace)}}]
    if summary:
        rows.append(
            {
                "timestamp": timestamp,
                "type": "compacted",
                "payload": {"message": summary, "replacement_history": []},
            }
        )
    rows.extend(
        [
            {
                "timestamp": timestamp,
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": user_text}]},
            },
            {"timestamp": timestamp, "type": "event_msg", "payload": {"type": "user_message", "message": user_text}},
            {
                "timestamp": timestamp,
                "type": "event_msg",
                "payload": {"type": "task_started", "started_at": epoch, "turn_id": "turn-1"},
            },
            {"timestamp": timestamp, "type": "event_msg", "payload": {"type": "agent_message", "message": "正在执行代码和测试"}},
            {
                "timestamp": timestamp,
                "type": "response_item",
                "payload": {"type": "function_call", "name": "shell_command", "arguments": "{}"},
            },
            {
                "timestamp": timestamp,
                "type": "response_item",
                "payload": {"type": "function_call_output", "output": "大量执行信息"},
            },
            {
                "timestamp": timestamp,
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "completed_at": epoch,
                    "turn_id": "turn-1",
                    "last_agent_message": final_text,
                },
            },
        ]
    )
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n", encoding="utf-8")


def append_hook_inbox_messages(state, workspace, messages: list[tuple[str, str]], agent: str = "cursor") -> None:
    inbox = ConversationInbox(state)
    refs = {"window_id_hash": "window-current", "session_id_hash": "session-current"}
    for index, (role, message) in enumerate(messages, start=1):
        event = "beforeSubmitPrompt" if role == "user" else "afterAgentResponse"
        key = "prompt" if role == "user" else "text"
        result = inbox.capture(
            agent,
            event,
            {key: message, "turn_id": f"turn-{(index + 1) // 2}"},
            workspace,
            refs,
            state.require_identity(),
        )
        assert result["status"] == "captured"


def route_fixture(tmp_path: Path, analyzer, include_claude: bool = False):
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270", team_id="team-a")
    workspace = state.enable_workspace(workspace_path, workspace_id="workspace-a")
    codex_root = tmp_path / "codex-sessions"
    claude_root = tmp_path / "claude-projects"
    cursor_root = tmp_path / "cursor-storage-missing"
    resolvers = AgentHistoryResolverRegistry(codex_root=codex_root, claude_root=claude_root, cursor_root=cursor_root)
    def analyzer_with_history_triage(payload):
        if payload.get("task") == "triage_design_history_windows":
            return {
                "results": [
                    {
                        "binding_id": item["binding_id"],
                        "preview_digest": item["preview_digest"],
                        "decision": "relevant",
                        "reason": "test fixture admits the window to Route 2",
                    }
                    for item in payload.get("windows", [])
                ]
            }
        return analyzer(payload)

    route = build_design_route(
        state,
        resolvers=resolvers,
        llm=DesignThinkingLLM(analyzer=analyzer_with_history_triage),
        task_batch_size=8,
    )
    return state, identity, workspace, route, codex_root, claude_root


def build_design_route(
    state: LocalState,
    *,
    resolvers=None,
    llm: DesignThinkingLLM | None = None,
    task_batch_size: int = 8,
    project_scopes: bool = True,
) -> DesignThinkingRouteEngine:
    if llm is not None and llm.analyzer is not None:
        original_analyzer = llm.analyzer

        def analyzer_with_default_triage(payload):
            if payload.get("task") == "triage_design_history_windows":
                return {
                    "results": [
                        {
                            "binding_id": item["binding_id"],
                            "preview_digest": item["preview_digest"],
                            "decision": "relevant",
                            "reason": "test fixture admits the window to Route 2",
                        }
                        for item in payload.get("windows", [])
                    ]
                }
            return original_analyzer(payload)

        llm = DesignThinkingLLM(analyzer=analyzer_with_default_triage)
    repository = LocalGeneratedAssetRepository(state.paths, store=state.store)
    outbox = GeneratedProposalOutbox(
        state.paths,
        "design_thinking",
        store=state.store,
        repository=repository,
    )
    artifact_inbox = ArtifactInbox(state)
    artifact_observer = DesignArtifactInboxObserver(state, artifact_inbox)
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=resolvers,
        projection_profiles={"design_thinking": DESIGN_OWNER_DIALOGUE_PROFILE},
        artifact_observers={
            "design_thinking": artifact_observer.observe_document_changes,
        },
        chunk_messages=20,
    )
    scope_directory = GovernedScopeDirectory(state.paths)
    artifact_registry = LocalArtifactRegistry(state.paths.root)
    if project_scopes:
        identity = state.require_identity()
        projector = GovernedScopeProjector(scope_directory)
        for workspace in state.list_workspaces():
            projector.project_project_record(
                ProjectRecord(
                    project_id=workspace.workspace_id,
                    display_name=workspace.display_name,
                    workspace_ids=[workspace.workspace_id],
                    created_by=identity.user_id,
                    maintainers=[ProjectMaintainer(user_id=identity.user_id)],
                    access_principals=[f"team:{identity.team_id}"],
                )
            )
    return DesignThinkingRouteEngine(
        state,
        conversation_runtime=runtime,
        generated_assets=repository,
        generated_proposals=outbox,
        artifact_registry=artifact_registry,
        scope_directory=scope_directory,
        llm=llm,
        task_batch_size=task_batch_size,
        artifact_indexer=DesignArtifactIndexer(
            state,
            artifact_registry=artifact_registry,
            scope_directory=scope_directory,
            inbox=artifact_inbox,
        ),
    )


def workspace_event(identity, workspace) -> ContextEvent:
    return ContextEvent(identity.user_id, "workspace_enabled", "test", workspace_path=workspace.root_path, payload={"schema_version": "workspace_enabled.v1", "raw_text_included": False})


def service_event(identity, workspace) -> ContextEvent:
    return ContextEvent(identity.user_id, "service_reconcile", "test", workspace_path=workspace.root_path, payload={"schema_version": "service_reconcile.v1", "raw_text_included": False})


def explicit_event(identity, workspace) -> ContextEvent:
    return ContextEvent(identity.user_id, "explicit_refresh", "test", workspace_path=workspace.root_path, payload={"schema_version": "explicit_refresh.v1", "raw_text_included": False})


def run_reconcile(route, identity, workspace, count: int = 1):
    return [route.run_event(explicit_event(identity, workspace), identity, workspace, route.state.get_policies()) for _ in range(count)]


def test_hook_policy_does_not_disable_window_runtime_silence_event(
    tmp_path: Path,
) -> None:
    def analyzer(_payload):
        raise AssertionError("empty maintenance cycle must not call the LLM")

    state, identity, workspace, route, _codex_root, _claude_root = route_fixture(
        tmp_path,
        analyzer,
    )
    policies = LocalPolicies(hook_observation_enabled=False)
    state.save_policies(policies)

    hook_result = route.run_event(
        ContextEvent(
            identity.user_id,
            "agent_user_input_observed",
            "test",
            workspace_path=workspace.root_path,
        ),
        identity,
        workspace,
        policies,
    )
    silence_result = route.run_event(
        ContextEvent(
            identity.user_id,
            "agent_window_long_silence_observed",
            "sidecar_window_activity_tracker",
            workspace_path=workspace.root_path,
            payload={
                "workspace_id": workspace.workspace_id,
                "window_episode_id": "window-episode-current",
                "window_id_hash": "window-current",
                "window_identity_reliable": True,
                "inbox_ref_id": "",
                "inbox_high_watermark": 0,
                "conversation_slice_available": False,
                "silence_seconds": 600,
                "threshold_seconds": 600,
                "repeat_interval_seconds": 600,
                "silence_period_id_hash": "silence-period-current",
                "repeat_index": 0,
                "active_operation_count": 0,
                "activity_generation": 1,
            },
        ),
        identity,
        workspace,
        policies,
    )

    assert hook_result["reason"] == "hook_observation_disabled"
    assert silence_result["status"] == "ok"
    assert silence_result["route_action"] == "mark_design_governance_candidate"


def test_candidate_pool_rmw_is_serialized_across_route_instances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    first_state = LocalState(home, team)
    second_state = LocalState(home, team)
    first_applier = object.__new__(DesignEffectApplier)
    second_applier = object.__new__(DesignEffectApplier)
    first_applier.state = first_state
    second_applier.state = second_state
    target = first_state.paths.runtime_design_thinking / "candidates.json"
    first_write_reached = threading.Event()
    release_first_write = threading.Event()
    original_write = first_state.store.write_json

    def stalled_first_write(path: Path, value) -> None:
        if path == target and not first_write_reached.is_set():
            first_write_reached.set()
            if not release_first_write.wait(5):
                raise TimeoutError("candidate_test_write_release_timeout")
        original_write(path, value)

    monkeypatch.setattr(first_state.store, "write_json", stalled_first_write)
    failures: list[BaseException] = []

    def retain(applier: DesignEffectApplier, candidate_id: str) -> None:
        try:
            applier._retain_candidate(
                {
                    "candidate_id": candidate_id,
                    "object_key": candidate_id,
                    "input_hash": f"hash-{candidate_id}",
                }
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    first = threading.Thread(target=retain, args=(first_applier, "candidate-a"))
    second = threading.Thread(target=retain, args=(second_applier, "candidate-b"))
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
    stored = first_state.store.read_json(target, {"candidates": {}})["candidates"]
    assert set(stored) == {"candidate-a", "candidate-b"}


def note_output(payload, subject: str = "AAA 方案", matched: str = "", module: str = "BBB"):
    if payload["task"] == "admit_persistent_design_objects":
        object_key = "ccc-system" if subject.startswith("CCC") else "aaa-system"
        admitted = admission_object(
            payload,
            object_key=object_key,
            canonical_name=subject,
            matched_resource_id=matched,
        )
        return admission_output(payload, [admitted])
    return maintenance_output(payload, subject=subject, module=module)


def admission_object(
    payload,
    *,
    binding_status: str = "bound",
    design_domain: str = "technology",
    object_kind: str = "system",
    object_key: str = "aaa-system",
    canonical_name: str = "AAA 系统",
    governed_scope_id: str = "",
    matched_resource_id: str = "",
    matched_candidate_id: str = "",
    object_level: str = "",
    standalone_value: str = "high",
    parent_object_key: str = "",
):
    source = payload["input_chunks"][0]
    scope = next(
        (
            item
            for item in payload["allowed_governed_scopes"]
            if not governed_scope_id or item["scope_id"] == governed_scope_id
        ),
        payload["allowed_governed_scopes"][0],
    )
    source_ref = f"source:{source['source_id']}:{source['cursor_from']}:{source['cursor_to']}"
    result = {
        "binding_status": binding_status,
        "design_domain": design_domain,
        "object_kind": object_kind,
        "object_level": object_level or (
            "product"
            if object_kind == "product"
            else "capability"
            if object_kind == "feature"
            else "framework"
            if object_kind == "framework"
            else "visual_system"
            if design_domain == "art"
            else "system"
        ),
        "standalone_value": standalone_value,
        "parent_object_key": parent_object_key,
        "object_key": object_key,
        "canonical_name": canonical_name,
        "aliases": [canonical_name.replace(" 系统", "")],
        "persistence_reason": "该对象会持续影响后续产品、代码或接口维护。",
        "design_value_summary": "材料包含当前设计、真实约束和有原因的边界变化。",
        "governed_scope_type": scope["scope_type"] if binding_status == "bound" else "",
        "governed_scope_id": scope["scope_id"] if binding_status == "bound" else "",
        "scope_relation": (
            "existing_scope"
            if binding_status == "bound" and matched_resource_id
            else "current_scope"
            if binding_status == "bound"
            else "cross_scope"
            if binding_status == "unbound"
            else ""
        ),
        "binding_basis": (
            ["existing_note"]
            if binding_status == "bound" and matched_resource_id
            else ["explicit_scope_statement"]
            if binding_status == "bound"
            else []
        ),
        "matched_resource_id": matched_resource_id,
        "matched_candidate_id": matched_candidate_id,
        "binding_evidence_refs": (
            ([f"existing_note:{matched_resource_id}", source_ref] if matched_resource_id else [source_ref])
            if binding_status == "bound"
            else []
        ),
        "artifact_refs": [],
        "evidence_ranges": [
            {
                "source_id": source["source_id"],
                "cursor_from": source["cursor_from"],
                "cursor_to": source["cursor_to"],
            }
        ],
        "missing_binding_evidence": "缺少目标产品或项目 identity。" if binding_status == "unbound" else "",
        "rejection_reason": "对象只是一次性分享稿，不是持久设计对象。" if binding_status == "rejected" else "",
        "confidence": 0.93,
    }
    if binding_status == "rejected":
        result["governed_scope_type"] = ""
        result["governed_scope_id"] = ""
        result["matched_resource_id"] = ""
        result["binding_evidence_refs"] = []
    return result


def admission_output(payload, objects):
    return {"confidence": 0.93, "reason": "持久对象准入判断", "objects": objects}


def maintenance_output(payload, subject: str = "AAA 系统设计", module: str = "BBB"):
    notes = []
    for admitted in payload["admitted_objects"]:
        source = payload["input_chunks"][0]
        notes.append(
            {
                "object_key": admitted["object_key"],
                "subject": subject,
                "matched_resource_id": admitted["matched_resource_id"],
                "summary": "当前采用后台异步治理，使用端读取最近一次正式 revision。",
                "evolution_text": f"{module} 模块最初同步执行；由于阻塞发布，后续拆为快速发布与后台治理。",
                "artifact_refs": [],
                "evidence_ranges": [
                    {
                        "source_id": source["source_id"],
                        "cursor_from": source["cursor_from"],
                        "cursor_to": source["cursor_to"],
                    }
                ],
                "tags": [admitted["canonical_name"]],
                "intents": ["设计原因"],
                "module_terms": [module],
                "confidence": 0.92,
            }
        )
    return {"notes": notes}


def test_two_pass_rejects_one_off_vibecoding_share_without_generating_note(tmp_path: Path) -> None:
    calls = []

    def analyzer(payload):
        calls.append(payload["task"])
        assert payload["task"] == "admit_persistent_design_objects"
        rejected = admission_object(
            payload,
            binding_status="rejected",
            design_domain="product",
            object_kind="feature",
            object_key="vibecoding-share-story",
            canonical_name="Vibecoding 技术分享的叙事框架与案例组织",
        )
        return admission_output(payload, [rejected])

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    write_codex_transcript(
        codex_root / "share.jsonl",
        Path(workspace.root_path),
        [("user", "调整 Vibecoding 分享稿案例顺序"), ("assistant", "把案例移到开头并修改叙事")],
    )
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)

    negative = state.store.read_json(state.paths.cache / "design-thinking" / "negative-cache.json", {"items": {}})
    assert calls == ["admit_persistent_design_objects"]
    assert not [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    assert any("一次性分享稿" in item["reason"] for item in negative["items"].values())


@pytest.mark.parametrize("target", ["", "existing-design"])
def test_note_target_is_owned_by_admission(target):
    from shared_context.plugin.design_thinking.llm import design_note_response_schema, validate_note_maintenance
    from shared_context.plugin.design_thinking.models import DesignObjectCandidate

    admitted = DesignObjectCandidate(
        "bound", "product", "feature", "garden", "花园", "持久设计", "花坛恢复",
        matched_resource_id=target,
    )
    bundle = DesignMaterialBundle("garden", [], [], [], {})
    raw = {"notes": [{
        "object_key": "garden", "subject": "花园", "summary": "保留花坛", "evolution_text": "保留七天",
        "matched_resource_id": "unrelated-resource", "evidence_ranges": [],
    }]}
    assert "matched_resource_id" not in design_note_response_schema()["properties"]["notes"]["items"]["properties"]
    notes, _ = validate_note_maintenance(raw, bundle, [admitted])
    assert notes[0].matched_resource_id == target
    raw["notes"][0]["object_key"] = "outside"
    with pytest.raises(DesignThinkingLLMError, match="not_admitted"):
        validate_note_maintenance(raw, bundle, [admitted])


def test_two_pass_bound_product_design_creates_note_with_object_identity(tmp_path: Path) -> None:
    calls = []

    def analyzer(payload):
        calls.append(payload["task"])
        if payload["task"] == "admit_persistent_design_objects":
            admitted = admission_object(
                payload,
                design_domain="product",
                object_kind="feature",
                object_key="team-skill-distillation",
                canonical_name="团队技能无感蒸馏与主动调用系统",
            )
            return admission_output(payload, [admitted])
        return maintenance_output(payload, subject="团队技能无感蒸馏与主动调用系统", module="隐私边界")

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    write_codex_transcript(
        codex_root / "product.jsonl",
        Path(workspace.root_path),
        [("user", "设计团队技能蒸馏产品并限制监控边界"), ("assistant", "采用无感提取、主动调用且默认不做人效监控")],
    )
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)

    resource = next(item for item in state.list_resources() if item.resource_type == "design_evolution")
    metadata = resource.source.metadata
    assert calls == ["admit_persistent_design_objects", "maintain_bound_design_notes"]
    assert metadata["binding_status"] == "bound"
    assert metadata["design_domain"] == "product"
    assert metadata["object_kind"] == "feature"
    assert metadata["design_object_key"] == "team-skill-distillation"
    assert metadata["governed_scope_id"] == workspace.workspace_id
    assert metadata["governed_scope_ref"]
    assert metadata["scope_acl_version"] > 0
    assert metadata["scope_lifecycle_epoch"] > 0
    assert metadata["source_workspace_ids"] == [workspace.workspace_id]
    assert metadata["binding_evidence_hashes"]
    proposal = route.generated_proposals.list_pending()[0]
    assert proposal.governed_scope_ref == metadata["governed_scope_ref"]
    assert proposal.expected_acl_version == metadata["scope_acl_version"]
    assert proposal.observed_scope_lifecycle_epoch == metadata["scope_lifecycle_epoch"]
    central = CentralGovernanceControlPlane(
        ContextPaths(tmp_path / "central-local", tmp_path / "central-team"),
        project_records=[
            ProjectRecord(
                project_id=workspace.workspace_id,
                display_name=workspace.display_name,
                workspace_ids=[workspace.workspace_id],
                created_by=identity.user_id,
                maintainers=[ProjectMaintainer(user_id=identity.user_id)],
                access_principals=[f"team:{identity.team_id}"],
            )
        ],
    )
    assert central.proposal_engine.submit(
        AuthenticatedPrincipal.from_identity(identity),
        to_plain(proposal),
    )["status"] == "proposal_submitted"


def test_unprojected_workspace_design_proposal_is_owner_private(tmp_path: Path) -> None:
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270", team_id="team-a")
    workspace = state.enable_workspace(workspace_path, workspace_id="workspace-a")
    codex_root = tmp_path / "codex-sessions"
    route = build_design_route(
        state,
        resolvers=AgentHistoryResolverRegistry(
            codex_root=codex_root,
            claude_root=tmp_path / "missing-claude",
            cursor_root=tmp_path / "missing-cursor",
        ),
        llm=DesignThinkingLLM(analyzer=note_output),
        project_scopes=False,
    )
    write_codex_transcript(
        codex_root / "owner-private.jsonl",
        workspace_path,
        [("user", "先在个人范围设计 AAA"), ("assistant", "BBB 改为异步")],
    )
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)

    resource = next(item for item in state.list_resources() if item.resource_type == "design_evolution")
    metadata = resource.source.metadata
    proposal = route.generated_proposals.list_pending()[0]
    assert metadata["governed_scope_type"] == "owner_private_professional"
    assert metadata["governed_scope_ref"]
    assert metadata["scope_acl_version"] > 0
    assert metadata["scope_lifecycle_epoch"] > 0
    assert resource.space == "personal"
    assert resource.visibility == "private"
    assert resource.access.discover == [f"user:{identity.user_id}"]
    assert proposal.governed_scope_ref == metadata["governed_scope_ref"]
    assert proposal.expected_acl_version == metadata["scope_acl_version"]
    assert proposal.observed_scope_lifecycle_epoch == metadata["scope_lifecycle_epoch"]
    assert proposal.route_payload["manifest"]["discover_principals"] == [f"user:{identity.user_id}"]
    assert "project:workspace" not in proposal.governed_scope_ref
    central = CentralGovernanceControlPlane(
        ContextPaths(tmp_path / "central-local", tmp_path / "central-team"),
    )
    assert central.proposal_engine.submit(
        AuthenticatedPrincipal.from_identity(identity),
        to_plain(proposal),
    )["status"] == "proposal_submitted"


def test_service_reconcile_schedules_design_work_without_running_llm(
    tmp_path: Path,
) -> None:
    calls: list[dict] = []

    def analyzer(payload):
        calls.append(payload)
        raise AssertionError("service_reconcile_must_not_run_design_llm")

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    write_codex_transcript(
        codex_root / "scheduled-only.jsonl",
        Path(workspace.root_path),
        [
            ("user", "AAA 是当前项目明确维护的技术系统"),
            ("assistant", "AAA 的 BBB 模块改为异步"),
        ],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    result = route.run_event(
        service_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    assert calls == []
    assert result["processed_projections"] == []
    assert result["deferred_projections"] == []
    assert result["pending_projections"] == 1
    assert result["processing_deferred_to_durable_dispatcher"] is True


def test_design_discussion_without_a_decision_closes_without_a_note(
    tmp_path: Path,
) -> None:
    def analyzer(payload):
        if payload["task"] == "admit_persistent_design_objects":
            return admission_output(payload, [admission_object(payload)])
        return {
            "notes": [],
            "unchanged_object_keys": [payload["admitted_objects"][0]["object_key"]],
        }

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    write_codex_transcript(
        codex_root / "discussion.jsonl",
        Path(workspace.root_path),
        [
            ("user", "比较当前项目 AAA 系统的调度选项，暂不改变方案。"),
            ("assistant", "可以考虑将 BBB 模块改为异步。"),
        ],
    )
    policies = state.get_policies()
    route.run_event(workspace_event(identity, workspace), identity, workspace, policies)
    result = route.run_event(explicit_event(identity, workspace), identity, workspace, policies)

    processed, = result["processed_projections"]
    assert processed["receipt"]["unchanged_object_keys"] == ["aaa-system"]
    assert not route.generated_proposals.list_pending()
    assert not [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    replay = route.run_event(explicit_event(identity, workspace), identity, workspace, policies)
    assert replay["processed_projections"] == []


def test_explicit_refresh_consumes_first_backfill_in_same_pass(tmp_path: Path) -> None:
    calls = []

    def analyzer(payload):
        calls.append(payload["task"])
        if payload["task"] == "admit_persistent_design_objects":
            return admission_output(payload, [admission_object(payload)])
        return maintenance_output(payload)

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    write_codex_transcript(
        codex_root / "same-pass.jsonl",
        Path(workspace.root_path),
        [("user", "AAA 是当前项目明确维护的技术系统"), ("assistant", "AAA 的 BBB 模块改为异步")],
    )
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())

    result = route.run_event(explicit_event(identity, workspace), identity, workspace, state.get_policies())

    assert len(result["processed_projections"]) == 1
    assert result["processed_projections"][0]["status"] == "ok"
    assert calls == ["admit_persistent_design_objects", "maintain_bound_design_notes"]
    assert len([item for item in state.list_resources() if item.resource_type == "design_evolution"]) == 1
    for retired_name in (
        "windows.json",
        "adoptions.json",
        "pending-tasks.json",
        "pending-tasks.jsonl",
        "checkpoints.jsonl",
        "processed-hashes.json",
    ):
        assert not (state.paths.runtime_design_thinking / retired_name).exists()
    assert not (state.paths.queue / "routes" / "design_thinking").exists()


def test_first_backfill_classifies_document_before_building_matching_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_path = "docs/current-framework.md"
    calls: list[dict] = []

    def analyzer(payload):
        calls.append(payload)
        assert payload["allowed_artifact_refs"] == [artifact_path]
        if payload["task"] == "admit_persistent_design_objects":
            admitted = admission_object(
                payload,
                object_kind="framework",
                object_key="aaa-framework",
                canonical_name="AAA 框架",
            )
            admitted["binding_basis"] = ["governed_artifact"]
            admitted["binding_evidence_refs"] = [
                f"artifact:{artifact_path}"
            ]
            admitted["artifact_refs"] = [artifact_path]
            return admission_output(payload, [admitted])
        maintained = maintenance_output(
            payload,
            subject="AAA 框架设计",
            module="调度",
        )
        maintained["notes"][0]["artifact_refs"] = [artifact_path]
        return maintained

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    document = Path(workspace.root_path) / artifact_path
    document.parent.mkdir(parents=True)
    document.write_text(
        "# AAA 当前框架\n\n当前采用异步调度并明确模块边界。",
        encoding="utf-8",
    )
    transcript = codex_root / "same-pass-artifact.jsonl"
    write_codex_transcript(
        transcript,
        Path(workspace.root_path),
        [
            ("user", "AAA 是当前项目持续维护的技术框架"),
            ("assistant", "AAA 当前改为异步调度并明确模块边界"),
        ],
    )
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "timestamp": now_iso(),
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call",
                        "name": "apply_patch",
                        "input": (
                            "*** Begin Patch\n"
                            f"*** Add File: {artifact_path}\n"
                            "+PATCH_BODY_MUST_NOT_BE_PROJECTED\n"
                            "*** End Patch"
                        ),
                    },
                },
                ensure_ascii=False,
            )
            + "\n"
        )

    def classify(payload):
        return {
            "results": [
                {
                    "observation_id": payload["documents"][0][
                        "observation_id"
                    ],
                    "artifact_disposition": "standalone_resource",
                    "reason": "长期技术框架当前方案",
                    "confidence": 0.96,
                    "design_domain": "technology",
                    "object_kind": "framework",
                    "object_level": "framework",
                    "standalone_value": "high",
                    "parent_object_key": "",
                    "parent_canonical_name": "",
                    "design_object_key": "aaa-framework",
                    "canonical_name": "AAA 框架",
                    "object_aliases": ["AAA 当前框架"],
                    "covered_object_keys": [],
                    "summary": "AAA 当前采用异步调度并明确模块边界。",
                    "module_terms": ["调度", "模块边界"],
                    "tags": ["技术框架"],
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
    result = route.run_event(
        explicit_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    assert len(result["processed_projections"]) == 1
    assert len(result["artifact_processing"]["artifact_command_ids"]) == 1
    assert [payload["task"] for payload in calls] == [
        "admit_persistent_design_objects",
        "maintain_bound_design_notes",
    ]
    artifact = next(
        item
        for item in state.list_artifact_views(route_scope="design_thinking")
        if item.resource_type == "design_artifact"
    )
    note = next(
        item
        for item in state.list_resources()
        if item.resource_type == "design_evolution"
    )
    assert artifact.source.relative_path == artifact_path
    assert note.source.metadata["artifact_refs"] == [artifact_path]
    assert len(note.source.metadata["artifact_members"]) == 1
    assert note.source.metadata["artifact_members"][0]["binding_display"] == (
        artifact_path
    )


def test_source_workspace_and_repo_only_bound_output_is_downgraded_to_unbound(tmp_path: Path) -> None:
    calls = []

    def analyzer(payload):
        calls.append(payload)
        admitted = admission_object(
            payload,
            design_domain="product",
            object_kind="product",
            object_key="ambient-skill-platform",
            canonical_name="团队技能无感蒸馏平台",
        )
        admitted["scope_relation"] = "current_scope"
        admitted["binding_basis"] = []
        admitted["binding_evidence_refs"].append("repo:source-workspace-fingerprint")
        return admission_output(payload, [admitted])

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    write_codex_transcript(
        codex_root / "incubated-cross-scope.jsonl",
        Path(workspace.root_path),
        [
            ("user", "在当前项目选题，但它是任何产品都能使用的通用平台，不属于当前项目"),
            ("assistant", "先在 plan 下形成讨论稿，后续建立独立产品身份"),
        ],
    )
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    route.run_event(explicit_event(identity, workspace), identity, workspace, state.get_policies())

    payload = calls[0]
    candidates = state.store.read_json(
        state.paths.runtime_design_thinking / "unbound-candidates.json",
        {"candidates": {}},
    )["candidates"]
    candidate = next(iter(candidates.values()))
    assert payload["binding_policy"]["explicit_cross_scope_statement_forces_unbound"] is True
    assert not any(item.startswith("repo:") for item in payload["allowed_binding_evidence_refs"])
    assert candidate["binding_status"] == "unbound"
    assert candidate.get("governed_scope_id", "") == ""
    assert candidate.get("binding_evidence_refs", []) == []
    assert not [item for item in state.list_resources() if item.resource_type == "design_evolution"]


def test_new_object_bound_to_unobserved_project_is_downgraded_without_retry(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270", team_id="team-a")
    path_a = tmp_path / "workspace-a"
    path_b = tmp_path / "workspace-b"
    path_a.mkdir()
    path_b.mkdir()
    workspace_a = state.enable_workspace(path_a, workspace_id="workspace-a")
    state.enable_workspace(path_b, workspace_id="workspace-b")
    codex_root = tmp_path / "codex-sessions"
    calls: list[str] = []

    def analyzer(payload):
        calls.append(payload["task"])
        if payload["task"] != "admit_persistent_design_objects":
            raise AssertionError("unbound downgrade must not run Note maintenance")
        candidate = admission_object(
            payload,
            design_domain="technology",
            object_kind="system",
            object_key="new-system-b",
            canonical_name="尚未登记归属的新系统 B",
            governed_scope_id="workspace-b",
        )
        return admission_output(payload, [candidate])

    route = build_design_route(
        state,
        resolvers=AgentHistoryResolverRegistry(
            codex_root=codex_root,
            claude_root=tmp_path / "missing-claude",
            cursor_root=tmp_path / "missing-cursor",
        ),
        llm=DesignThinkingLLM(analyzer=analyzer),
    )
    write_codex_transcript(
        codex_root / "new-system-b.jsonl",
        path_a,
        [
            ("user", "在 A 中讨论一个尚未建立归属的新系统 B"),
            ("assistant", "系统边界已经形成，但没有 B 的既有设计记录"),
        ],
    )

    route.run_event(
        workspace_event(identity, workspace_a),
        identity,
        workspace_a,
        state.get_policies(),
    )
    run_reconcile(route, identity, workspace_a, 2)

    candidates = state.store.read_json(
        state.paths.runtime_design_thinking / "unbound-candidates.json",
        {"candidates": {}},
    )["candidates"]
    candidate = next(iter(candidates.values()))
    assert candidate["binding_status"] == "unbound"
    assert candidate.get("governed_scope_id", "") == ""
    assert candidate["missing_binding_evidence"]
    assert calls == ["admit_persistent_design_objects"]
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM projection_tasks "
            "WHERE route_scope='design_thinking' AND status='retryable'"
        ).fetchone()[0] == 0


def test_domain_kind_mismatch_is_rejected_without_retry(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def analyzer(payload):
        calls.append(payload["task"])
        if payload["task"] != "admit_persistent_design_objects":
            raise AssertionError("rejected mismatch must not run Note maintenance")
        mismatched = admission_object(
            payload,
            design_domain="product",
            object_kind="system",
            object_key="mismatched-system",
            canonical_name="领域类型不一致的系统",
        )
        return admission_output(payload, [mismatched])

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    write_codex_transcript(
        codex_root / "domain-kind-mismatch.jsonl",
        Path(workspace.root_path),
        [
            ("user", "设计一个长期维护的技术系统"),
            ("assistant", "给出系统边界与演进方向"),
        ],
    )

    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )
    run_reconcile(route, identity, workspace, 2)

    assert calls == ["admit_persistent_design_objects"]
    assert not [
        item
        for item in state.list_resources()
        if item.resource_type == "design_evolution"
    ]
    assert route.generated_proposals.list_pending() == []
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM projection_tasks "
            "WHERE route_scope='design_thinking' AND status='retryable'"
        ).fetchone()[0] == 0


def test_mixed_design_object_outcomes_do_not_require_summary_decision(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def analyzer(payload):
        calls.append(payload["task"])
        if payload["task"] != "admit_persistent_design_objects":
            raise AssertionError("mixed non-bound outcomes must not run Note maintenance")
        return admission_output(
            payload,
            [
                admission_object(
                    payload,
                    binding_status="unbound",
                    object_key="unbound-system",
                    canonical_name="待归属系统",
                ),
                admission_object(
                    payload,
                    binding_status="rejected",
                    object_key="one-off-document",
                    canonical_name="一次性说明文档",
                ),
            ],
        )

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    write_codex_transcript(
        codex_root / "mixed-outcomes.jsonl",
        Path(workspace.root_path),
        [
            ("user", "讨论一个归属未定的系统，同时整理一次性说明文档"),
            ("assistant", "系统有长期价值，说明文档仅服务本次交付"),
        ],
    )

    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )
    run_reconcile(route, identity, workspace, 2)

    candidates = state.store.read_json(
        state.paths.runtime_design_thinking / "unbound-candidates.json",
        {"candidates": {}},
    )["candidates"]
    assert len(candidates) == 1
    assert next(iter(candidates.values()))["object_key"] == "unbound-system"
    assert calls == ["admit_persistent_design_objects"]
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM projection_tasks "
            "WHERE route_scope='design_thinking' AND status='retryable'"
        ).fetchone()[0] == 0


def test_unbound_cross_project_design_stays_local_and_never_runs_note_maintenance(tmp_path: Path) -> None:
    calls = []

    def analyzer(payload):
        calls.append(payload["task"])
        unbound = admission_object(
            payload,
            binding_status="unbound",
            design_domain="product",
            object_kind="product",
            object_key="new-product-b",
            canonical_name="尚未建立项目身份的新产品 B",
        )
        return admission_output(payload, [unbound])

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    write_codex_transcript(
        codex_root / "cross-project.jsonl",
        Path(workspace.root_path),
        [("user", "虽然当前在 A 工作区，但我们聊一个全新的产品 B"), ("assistant", "产品 B 的定位和边界已经形成")],
    )
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)

    saved = state.store.read_json(
        state.paths.runtime_design_thinking / "unbound-candidates.json",
        {"candidates": {}},
    )["candidates"]
    candidate = next(iter(saved.values()))
    assert calls == ["admit_persistent_design_objects"]
    assert candidate["binding_status"] == "unbound"
    assert candidate["source_workspace_ids"] == [workspace.workspace_id]
    assert candidate["central_publish_allowed"] is False
    assert "summary" not in candidate and "evolution_text" not in candidate
    assert not [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    assert route.generated_proposals.list_pending() == []


def test_unbound_candidate_is_promoted_only_after_later_binding_evidence(tmp_path: Path) -> None:
    admission_count = 0
    tasks = []

    def analyzer(payload):
        nonlocal admission_count
        tasks.append(payload["task"])
        if payload["task"] == "admit_persistent_design_objects":
            admission_count += 1
            if admission_count == 1:
                return admission_output(
                    payload,
                    [
                        admission_object(
                            payload,
                            binding_status="unbound",
                            object_key="aaa-system",
                            canonical_name="AAA 系统",
                        )
                    ],
                )
            pending = next(item for item in payload["pending_candidates"] if item["object_key"] == "aaa-system")
            return admission_output(
                payload,
                [
                    admission_object(
                        payload,
                        object_key="aaa-system",
                        canonical_name="AAA 系统",
                        matched_candidate_id=pending["candidate_id"],
                    )
                ],
            )
        return maintenance_output(payload)

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    write_codex_transcript(
        codex_root / "unbound.jsonl",
        Path(workspace.root_path),
        [("user", "讨论 AAA，但还不知道属于哪个项目"), ("assistant", "有长期技术设计价值")],
    )
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)
    append_hook_inbox_messages(
        state,
        workspace,
        [("user", "确认 AAA 就是当前项目的核心系统"), ("assistant", "repo 与模块路径已经完成绑定")],
    )
    run_reconcile(route, identity, workspace, 2)

    unbound = state.store.read_json(
        state.paths.runtime_design_thinking / "unbound-candidates.json",
        {"candidates": {}},
    )
    assert tasks == [
        "admit_persistent_design_objects",
        "admit_persistent_design_objects",
        "maintain_bound_design_notes",
    ]
    assert unbound["candidates"] == {}
    assert len([item for item in state.list_resources() if item.resource_type == "design_evolution"]) == 1


def test_matched_unbound_candidate_keeps_durable_identity_when_model_reclassifies(
    tmp_path: Path,
) -> None:
    admission_count = 0
    tasks: list[str] = []

    def analyzer(payload):
        nonlocal admission_count
        tasks.append(payload["task"])
        if payload["task"] == "admit_persistent_design_objects":
            admission_count += 1
            if admission_count == 1:
                return admission_output(
                    payload,
                    [
                        admission_object(
                            payload,
                            binding_status="unbound",
                            design_domain="technology",
                            object_kind="system",
                            object_key="aaa-system",
                            canonical_name="AAA 系统",
                        )
                    ],
                )
            pending = payload["pending_candidates"][0]
            return admission_output(
                payload,
                [
                    admission_object(
                        payload,
                        design_domain="product",
                        object_kind="feature",
                        object_key="aaa-capability-renamed",
                        canonical_name="AAA 能力",
                        matched_candidate_id=pending["candidate_id"],
                    )
                ],
            )
        return maintenance_output(payload, subject="AAA 系统")

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    write_codex_transcript(
        codex_root / "identity.jsonl",
        Path(workspace.root_path),
        [
            ("user", "AAA 是跨项目方案，归属还没有明确。"),
            ("assistant", "先保留为有长期价值的未绑定技术系统。"),
        ],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )
    run_reconcile(route, identity, workspace, 2)
    append_hook_inbox_messages(
        state,
        workspace,
        [
            ("user", "确认 AAA 是当前项目的核心系统。"),
            ("assistant", "已经补齐项目和模块归属证据。"),
        ],
    )
    run_reconcile(route, identity, workspace, 2)

    resource = next(
        item
        for item in state.list_resources()
        if item.resource_type == "design_evolution"
    )
    metadata = resource.source.metadata
    assert tasks == [
        "admit_persistent_design_objects",
        "admit_persistent_design_objects",
        "maintain_bound_design_notes",
    ]
    assert metadata["design_domain"] == "technology"
    assert metadata["object_kind"] == "system"
    assert metadata["design_object_key"] == "aaa-system"
    assert metadata["canonical_name"] == "AAA 系统"
    assert state.store.read_json(
        state.paths.runtime_design_thinking / "unbound-candidates.json",
        {"candidates": {}},
    )["candidates"] == {}


def test_unbound_and_low_confidence_candidates_expire_without_touching_formal_notes(tmp_path: Path) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    route = build_design_route(state, project_scopes=False)
    old = {
        "candidate_id": "old",
        "owner_user_id": "gz1270",
        "object_key": "old-object",
        "last_seen_at": "2000-01-01T00:00:00+00:00",
        "raw_transcript_persisted": False,
    }
    state.store.write_json(
        state.paths.runtime_design_thinking / "unbound-candidates.json",
        {"candidates": {"old": old}},
    )
    state.store.write_json(
        state.paths.runtime_design_thinking / "candidates.json",
        {"candidates": {"old": old}},
    )

    result = route._prune_candidates(retention_days=30)

    assert result["removed"] == 2
    assert state.store.read_json(
        state.paths.runtime_design_thinking / "unbound-candidates.json",
        {"candidates": {}},
    )["candidates"] == {}
    assert not [item for item in state.list_resources() if item.resource_type == "design_evolution"]


def test_candidate_prune_guard_loss_before_json_commit_preserves_candidates(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    route = build_design_route(state, project_scopes=False)
    old = {
        "candidate_id": "old",
        "last_seen_at": "2000-01-01T00:00:00+00:00",
    }
    for name in ("candidates.json", "unbound-candidates.json"):
        state.store.write_json(
            state.paths.runtime_design_thinking / name,
            {"candidates": {"old": old}},
        )
    guard_calls = 0

    def lose_before_write() -> None:
        nonlocal guard_calls
        guard_calls += 1
        if guard_calls == 3:
            raise LeaseLostError("candidate_prune_authority_lost")

    with pytest.raises(LeaseLostError, match="candidate_prune_authority_lost"):
        route._prune_candidates(
            retention_days=30,
            execution_guard=lose_before_write,
        )

    for name in ("candidates.json", "unbound-candidates.json"):
        assert state.store.read_json(
            state.paths.runtime_design_thinking / name,
            {"candidates": {}},
        )["candidates"] == {"old": old}


def test_chat_in_workspace_a_updates_existing_object_in_workspace_b_without_rebinding(tmp_path: Path) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270", team_id="team-a")
    path_a = tmp_path / "project-a"
    path_b = tmp_path / "project-b"
    path_a.mkdir()
    path_b.mkdir()
    workspace_a = state.enable_workspace(path_a, workspace_id="workspace-a")
    workspace_b = state.enable_workspace(path_b, workspace_id="workspace-b")
    codex_root = tmp_path / "codex-sessions"
    resolvers = AgentHistoryResolverRegistry(
        codex_root=codex_root,
        claude_root=tmp_path / "missing-claude",
        cursor_root=tmp_path / "missing-cursor",
    )

    def analyzer(payload):
        if payload["task"] == "admit_persistent_design_objects":
            if payload["source_workspace_id"] == "workspace-b":
                admitted = admission_object(payload, object_key="shared-system", canonical_name="共享系统")
            else:
                existing = next(item for item in payload["existing_notes"] if item["object_key"] == "shared-system")
                admitted = admission_object(
                    payload,
                    object_key="shared-system",
                    canonical_name="共享系统",
                    governed_scope_id="workspace-b",
                    matched_resource_id=existing["resource_id"],
                )
            return admission_output(payload, [admitted])
        module = "跨项目边界" if payload["source_workspace_id"] == "workspace-a" else "初始边界"
        return maintenance_output(payload, subject="共享系统", module=module)

    route = build_design_route(
        state,
        resolvers=resolvers,
        llm=DesignThinkingLLM(analyzer=analyzer),
        task_batch_size=8,
    )
    write_codex_transcript(
        codex_root / "workspace-b.jsonl",
        path_b,
        [("user", "设计共享系统"), ("assistant", "先确定初始边界")],
    )
    route.run_event(workspace_event(identity, workspace_b), identity, workspace_b, state.get_policies())
    run_reconcile(route, identity, workspace_b, 2)
    write_codex_transcript(
        codex_root / "workspace-a.jsonl",
        path_a,
        [("user", "在 A 中继续讨论属于 B 的共享系统"), ("assistant", "调整跨项目边界，但对象仍属于 B")],
    )
    route.run_event(workspace_event(identity, workspace_a), identity, workspace_a, state.get_policies())
    run_reconcile(route, identity, workspace_a, 2)

    resources = [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    assert len(resources) == 1
    resource = resources[0]
    assert resource.workspace_id == "workspace-b"
    assert resource.source.metadata["governed_scope_id"] == "workspace-b"
    assert set(resource.source.metadata["source_workspace_ids"]) == {"workspace-a", "workspace-b"}
    assert f"scope:{resource.source.metadata['governed_scope_ref']}" in resource.access.read
    assert resource.source.metadata["scope_acl_version"] > 0
    assert resource.source.metadata["scope_lifecycle_epoch"] > 0
    assert "workspace:workspace-a" not in resource.access.read
    assert route.generated_assets.read_local_head("design_thinking", resource.resource_id).revision == 2


def test_non_empty_workspace_backfill_creates_durable_note_without_raw_transcript(tmp_path: Path) -> None:
    calls = []

    def analyzer(payload):
        calls.append(payload)
        return note_output(payload)

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    raw_secret = "RAW_SECRET_TRANSCRIPT_DO_NOT_STORE"
    write_codex_transcript(
        codex_root / "2026" / "session.jsonl",
        Path(workspace.root_path),
        [("user", f"先做同步方案 {raw_secret}"), ("assistant", "因为同步阻塞，改成后台异步治理。")],
    )

    adopted = route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)

    resources = [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    assert adopted["route_action"] == "mark_design_governance_candidate"
    assert [item["task"] for item in calls] == ["admit_persistent_design_objects", "maintain_bound_design_notes"]
    assert len(resources) == 1
    saved = route.generated_assets.read_local_head("design_thinking", resources[0].resource_id)
    assert saved is not None
    assert saved.revision == 1
    assert "后台异步治理" in saved.content
    counts = route.conversation_runtime.design_extraction_counts(identity.user_id)
    assert counts["discovered"] == 1
    assert counts["projections"]["completed"] == counts["projections"]["notes"] == 1
    assert counts["projections"]["proposals"] == 1
    assert raw_secret not in json.dumps(counts)
    assert route.conversation_runtime.design_extraction_counts("other")["discovered"] == 0
    generated_root = route.generated_assets.root / "design_thinking" / resources[0].resource_id
    assert {path.name for path in generated_root.iterdir()} == {
        "asset.json",
        "canonical-link.json",
        "heads.json",
        "revisions",
    }

    runtime_text = ""
    for path in [state.paths.runtime_design_thinking, state.paths.queue, state.paths.logs, state.paths.cache]:
        if path.exists():
            runtime_text += "\n".join(item.read_text(encoding="utf-8", errors="replace") for item in path.rglob("*") if item.is_file())
    assert raw_secret not in runtime_text
    assert '"reasoning"' not in runtime_text


def test_llm_failure_is_retryable_and_does_not_advance_cursor(tmp_path: Path) -> None:
    def analyzer(_payload):
        raise DesignThinkingLLMError("temporary_llm_failure")

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    write_codex_transcript(codex_root / "session.jsonl", Path(workspace.root_path), [("user", "设计 AAA"), ("assistant", "采用 B")])
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    results = run_reconcile(route, identity, workspace, 2)

    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        committed = connection.execute(
            "SELECT committed_cursor FROM consumer_bindings WHERE route_scope='design_thinking'"
        ).fetchone()[0]
        tasks = connection.execute(
            "SELECT status, last_error FROM projection_tasks WHERE route_scope='design_thinking'"
        ).fetchall()
    assert committed == 0
    assert any(item[0] == "retryable" and "temporary_llm_failure" in item[1] for item in tasks)
    assert any(
        "temporary_llm_failure" in item["reason"]
        for result in results
        for item in result["deferred_projections"]
    )


def test_design_durable_work_claims_one_projection_and_leaves_tail_pending(
    tmp_path: Path,
) -> None:
    def analyzer(_payload):
        raise DesignThinkingLLMError("slow_design_failure")

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    assert route.durable_time_slice_seconds == 240.0
    assert route.durable_minimum_start_seconds == 125.0
    write_codex_transcript(
        codex_root / "first.jsonl",
        Path(workspace.root_path),
        [("user", "设计第一个独立系统"), ("assistant", "采用事件驱动方案")],
    )
    write_codex_transcript(
        codex_root / "second.jsonl",
        Path(workspace.root_path),
        [("user", "设计第二个独立系统"), ("assistant", "采用分层状态机")],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    run_reconcile(route, identity, workspace, 1)

    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        statuses = [
            row[0]
            for row in connection.execute(
                "SELECT status FROM projection_tasks "
                "WHERE route_scope='design_thinking' ORDER BY created_at"
            ).fetchall()
        ]
    assert statuses.count("retryable") == 1
    assert statuses.count("pending") == 1
    assert "running" not in statuses


def test_design_history_triage_rejects_window_without_admission_llm(
    tmp_path: Path,
) -> None:
    def analyzer(_payload):
        raise AssertionError("rejected window must not enter Admission")

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    write_native_codex_turn(
        codex_root / "irrelevant.jsonl",
        Path(workspace.root_path),
        "把临时测试输出换个顺序",
        "已调整测试输出顺序",
        now_iso(),
        summary="本窗口只处理一次性测试输出整理。",
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    batch = route.conversation_runtime.claim_history_triage_batch(
        route_scope="design_thinking",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=8,
    )
    assert len(batch) == 1
    assert batch[0]["preview"]["native_summaries"]
    result = route.conversation_runtime.commit_history_triage(
        route_scope="design_thinking",
        binding_id=batch[0]["binding_id"],
        lease_token=batch[0]["lease_token"],
        preview_digest=batch[0]["preview_digest"],
        decision="rejected",
        reason="one-off test output",
    )
    assert result["status"] == "rejected"
    counts = route.conversation_runtime.design_extraction_counts(identity.user_id)
    assert counts["triage"]["rejected"] == 1
    assert counts["projections"]["completed"] == 0
    assert route.conversation_runtime.claim_projection_batch(
        route_scope="design_thinking",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    ) == []
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        binding = connection.execute(
            "SELECT triage_status, committed_cursor, discovered_high_watermark "
            "FROM consumer_bindings WHERE route_scope='design_thinking'"
        ).fetchone()
    assert binding == ("rejected", binding[2], binding[2])


@pytest.mark.parametrize("unified", [True, False])
def test_design_triage_cli_failure_visible_during_backoff(tmp_path, monkeypatch, unified):
    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, None)
    write_native_codex_turn(
        codex_root / "retry.jsonl", Path(workspace.root_path),
        "比较两种登录架构的维护成本", "评审设计", now_iso(), summary="讨论架构设计。",
    )
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    route.llm = DesignThinkingLLM()
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL", "codex_cli")
    monkeypatch.setenv("SHARED_CONTEXT_UNIFIED_HISTORY_TRIAGE", "1" if unified else "0")

    def missing(**kwargs):
        expected = "triage_multi_route_history_windows.v1" if unified else "triage_design_history_windows"
        assert kwargs["task"] == expected
        assert kwargs["timeout_seconds"] == 180
        raise RuntimeError("codex_cli_missing")

    for module in ("design_thinking.llm", "unified_history_triage"):
        monkeypatch.setattr(f"shared_context.plugin.{module}.invoke_codex_cli_structured_json", missing)
    result = route.drain_due_work(identity, workspace, state.get_policies())
    assert result["deferred"]["history_triage"][0]["reason"] == "codex_cli_missing"
    assert result["processed_count"] == 0
    idle = route.drain_due_work(identity, workspace, state.get_policies())
    summary = idle["due"]["history_triage"]
    assert summary["due_count"] == 0
    assert summary["max_attempts"] == summary["retryable_count"] == 1
    assert summary["retry_reasons"] == {"codex_cli_missing": 1}
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        connection.execute("UPDATE consumer_bindings SET triage_last_error='private provider output'")
    retry = route.drain_due_work(identity, workspace, state.get_policies())
    assert retry["due"]["history_triage"]["retry_reasons"] == {"other": 1}
    assert "private provider output" not in json.dumps(retry)


def test_cli_triage_limits_batch_and_slows_repeated_failures(tmp_path, monkeypatch):
    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, None)
    for index in range(3):
        write_native_codex_turn(
            codex_root / f"retry-{index}.jsonl", Path(workspace.root_path),
            f"比较登录方案 {index} 的维护成本", "评审设计", now_iso(), summary="讨论架构设计。",
        )
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    route.llm = DesignThinkingLLM()
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL", "codex_cli")
    monkeypatch.setenv("SHARED_CONTEXT_UNIFIED_HISTORY_TRIAGE", "0")
    calls = []

    def timeout(**kwargs):
        windows = json.loads(kwargs["messages"][1]["content"])["payload"]["windows"]
        calls.append(len(windows))
        raise TimeoutError("codex_cli_timeout")

    monkeypatch.setattr("shared_context.plugin.design_thinking.llm.invoke_codex_cli_structured_json", timeout)
    route.drain_due_work(identity, workspace, state.get_policies())
    assert calls == [3]
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        connection.execute("UPDATE consumer_bindings SET triage_retry_at_epoch=0, triage_attempts=19")
    result = route.drain_due_work(identity, workspace, state.get_policies())
    assert calls == [3, 1]
    assert result["remaining_due"]["history_triage"]["max_attempts"] == 20
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        delay = connection.execute("SELECT MAX(triage_retry_at_epoch) - unixepoch() FROM consumer_bindings").fetchone()[0]
    assert 21590 <= delay <= 21600


def test_design_triage_splits_timed_out_batch_on_next_due_pass(tmp_path):
    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, None)
    for index in range(8):
        write_native_codex_turn(
            codex_root / f"history-{index}.jsonl", Path(workspace.root_path),
            f"整理第 {index} 个临时测试输出", "已整理", now_iso(), summary="临时输出。",
        )
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    calls = []

    def analyzer(payload):
        windows = payload["windows"]
        calls.append(len(windows))
        if len(windows) > 3:
            raise DesignThinkingLLMError("design_llm_request_failed:codex_cli_timeout")
        return {"results": [
            {"binding_id": item["binding_id"], "preview_digest": item["preview_digest"],
             "decision": "rejected", "reason": "test only"} for item in windows
        ]}

    route.llm = DesignThinkingLLM(analyzer=analyzer)
    first = route.drain_due_work(identity, workspace, state.get_policies())
    assert calls == [8]
    assert first["remaining_due"]["history_triage"]["retry_reasons"] == {"codex_cli_timeout": 8}
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        connection.execute("UPDATE consumer_bindings SET triage_retry_at_epoch=0")
    retry = route.drain_due_work(identity, workspace, state.get_policies())
    assert calls == [8, 3, 3]
    assert retry["processed_count"] == 6
    assert retry["remaining_due"]["history_triage"]["pending_count"] == 2
    tail = route.drain_due_work(identity, workspace, state.get_policies())
    assert tail["processed_count"] == 2
    assert tail["remaining_due"]["history_triage"]["pending_count"] == 0


def test_design_history_triage_runs_two_bounded_batches_concurrently(
    tmp_path: Path,
) -> None:
    barrier = threading.Barrier(2, timeout=5)
    lock = threading.Lock()
    active = 0
    maximum_active = 0

    def triage_analyzer(payload):
        nonlocal active, maximum_active
        assert payload["task"] == "triage_design_history_windows"
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
        try:
            barrier.wait()
            return {
                "results": [
                    {
                        "binding_id": item["binding_id"],
                        "preview_digest": item["preview_digest"],
                        "decision": "rejected",
                        "reason": "bounded concurrency test",
                    }
                    for item in payload["windows"]
                ]
            }
        finally:
            with lock:
                active -= 1

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        lambda _payload: (_ for _ in ()).throw(
            AssertionError("projection LLM must not run")
        ),
    )
    route.llm = DesignThinkingLLM(analyzer=triage_analyzer)
    for index in range(13):
        write_native_codex_turn(
            codex_root / f"history-{index:02d}.jsonl",
            Path(workspace.root_path),
            f"整理第 {index} 个一次性测试输出",
            "已完成",
            now_iso(),
            summary="只处理一次性测试输出。",
        )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    result = route._drain_history_triage_batch(
        identity,
        workspace,
        execution_guard=lambda: None,
    )

    assert result["status"] == "ok"
    assert result["llm_concurrency"] == 2
    assert maximum_active == 2
    assert len(result["processed"]) == 13


def test_design_history_triage_releases_claims_when_foreground_preempts(
    tmp_path: Path,
) -> None:
    def analyzer(payload):
        assert payload["task"] == "triage_design_history_windows"
        return {
            "results": [
                {
                    "binding_id": item["binding_id"],
                    "preview_digest": item["preview_digest"],
                    "decision": "relevant",
                    "reason": "persistent design object",
                }
                for item in payload["windows"]
            ]
        }

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    write_native_codex_turn(
        codex_root / "preempted-history.jsonl",
        Path(workspace.root_path),
        "设计持久系统",
        "采用事件驱动方案",
        now_iso(),
        summary="讨论持久系统的设计取舍。",
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    with pytest.raises(LeaseLostError, match="window_operation_active"):
        route._drain_history_triage_batch(
            identity,
            workspace,
            execution_guard=lambda: (_ for _ in ()).throw(
                LeaseLostError("window_operation_active")
            ),
        )

    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        triage_status, lease_owner, lease_token, lease_expires = (
            connection.execute(
                "SELECT triage_status, triage_lease_owner, "
                "triage_lease_token, triage_lease_expires_at_epoch "
                "FROM consumer_bindings "
                "WHERE route_scope='design_thinking'"
            ).fetchone()
        )
    assert triage_status == "pending"
    assert (lease_owner, lease_token, lease_expires) == ("", "", 0)


def test_design_admission_stage_survives_note_start_window_shortage(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def analyzer(payload):
        calls.append(payload["task"])
        if payload["task"] == "admit_persistent_design_objects":
            return admission_output(payload, [admission_object(payload)])
        if calls.count("maintain_bound_design_notes") == 1:
            raise LLMStartWindowInsufficient(
                "maintenance_llm_start_window_insufficient"
            )
        return maintenance_output(payload)

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    write_codex_transcript(
        codex_root / "staged.jsonl",
        Path(workspace.root_path),
        [("user", "设计 AAA 系统"), ("assistant", "采用事件驱动架构")],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )
    run_reconcile(route, identity, workspace, 1)
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        stage_name, status = connection.execute(
            "SELECT route_stage_name, status FROM projection_tasks "
            "WHERE route_scope='design_thinking'"
        ).fetchone()
        connection.execute(
            "UPDATE projection_tasks SET retry_at_epoch=0 "
            "WHERE route_scope='design_thinking'"
        )
        connection.commit()
    assert (stage_name, status) == ("design-admission.v1", "pending")

    run_reconcile(route, identity, workspace, 1)

    assert calls == [
        "admit_persistent_design_objects",
        "maintain_bound_design_notes",
        "maintain_bound_design_notes",
    ]
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        stage_name, stage_json, status = connection.execute(
            "SELECT route_stage_name, route_stage_json, status "
            "FROM projection_tasks WHERE route_scope='design_thinking'"
        ).fetchone()
    assert (stage_name, stage_json, status) == ("", "{}", "completed")


def test_design_due_drain_prepares_multiple_admissions_concurrently(
    tmp_path: Path,
) -> None:
    barrier = threading.Barrier(2, timeout=5)
    lock = threading.Lock()
    active = 0
    maximum_active = 0

    def analyzer(payload):
        nonlocal active, maximum_active
        assert payload["task"] == "admit_persistent_design_objects"
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
        try:
            barrier.wait()
            rejected = admission_object(
                payload,
                binding_status="rejected",
                object_key="one-off-window",
                canonical_name="一次性窗口",
            )
            return admission_output(payload, [rejected])
        finally:
            with lock:
                active -= 1

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    for name in ("first", "second"):
        write_codex_transcript(
            codex_root / f"{name}.jsonl",
            Path(workspace.root_path),
            [("user", f"整理{name}测试输出"), ("assistant", "已完成")],
        )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    result = route.drain_due_work(
        identity,
        workspace,
        state.get_policies(),
    )

    assert maximum_active == 2
    assert len(result["processed"]["projections"]) == 2
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        statuses = connection.execute(
            "SELECT status FROM projection_tasks "
            "WHERE route_scope='design_thinking'"
        ).fetchall()
    assert statuses == [("completed",), ("completed",)]


def test_disjoint_design_notes_are_maintained_concurrently_but_committed(
    tmp_path: Path,
) -> None:
    barrier = threading.Barrier(3, timeout=5)
    lock = threading.Lock()
    admission_index = 0
    active_notes = 0
    maximum_active_notes = 0

    def analyzer(payload):
        nonlocal admission_index, active_notes, maximum_active_notes
        if payload["task"] == "admit_persistent_design_objects":
            with lock:
                admission_index += 1
                current = admission_index
            admitted = admission_object(
                payload,
                object_key=f"independent-system-{current}",
                canonical_name=f"独立系统 {current}",
            )
            return admission_output(payload, [admitted])
        assert payload["task"] == "maintain_bound_design_notes"
        with lock:
            active_notes += 1
            maximum_active_notes = max(
                maximum_active_notes,
                active_notes,
            )
        try:
            barrier.wait()
            return maintenance_output(payload)
        finally:
            with lock:
                active_notes -= 1

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    for name in ("first", "second", "third"):
        write_codex_transcript(
            codex_root / f"{name}.jsonl",
            Path(workspace.root_path),
            [("user", f"设计{name}独立系统"), ("assistant", "采用独立架构")],
        )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    result = route.drain_due_work(
        identity,
        workspace,
        state.get_policies(),
    )

    assert maximum_active_notes == 3
    assert len(result["processed"]["projections"]) == 3
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        statuses = connection.execute(
            "SELECT status FROM projection_tasks "
            "WHERE route_scope='design_thinking'"
        ).fetchall()
    assert statuses == [("completed",), ("completed",), ("completed",)]


def test_design_note_waves_preserve_conflicting_object_order() -> None:
    projections = [
        {"processing_unit_id": "a"},
        {"processing_unit_id": "b"},
        {"processing_unit_id": "c"},
        {"processing_unit_id": "d"},
    ]
    waves = disjoint_design_projection_waves(
        projections,
        {
            "a": {"shared"},
            "b": {"independent-b"},
            "c": {"shared"},
            "d": {"independent-d"},
        },
        concurrency=3,
    )

    assert [
        [item["processing_unit_id"] for item in wave]
        for wave in waves
    ] == [["a", "b", "d"], ["c"]]


def test_design_wave_cannot_overtake_an_earlier_multi_topic_change():
    topics = {"first": {"system"}, "bridge": {"system", "gameplay"},
              "last": {"gameplay"}, "independent": {"other"}}
    waves = disjoint_design_projection_waves(
        [{"processing_unit_id": identifier} for identifier in topics],
        topics, concurrency=3,
    )
    assert [[row["processing_unit_id"] for row in wave] for wave in waves] == [
        ["first", "independent"], ["bridge"], ["last"],
    ]


def test_design_note_waves_use_near_complete_identity_not_common_tokens() -> None:
    semantic_prefix = "semantic:project:p:technology:system:"
    projections = [
        {"processing_unit_id": "architecture-a"},
        {"processing_unit_id": "architecture-b"},
        {"processing_unit_id": "system-1"},
        {"processing_unit_id": "system-2"},
    ]

    waves = disjoint_design_projection_waves(
        projections,
        {
            "architecture-a": {
                semantic_prefix + "sharedcontextarchitecture"
            },
            "architecture-b": {
                semantic_prefix + "sharedcontextarchitectur"
            },
            "system-1": {semantic_prefix + "independentsystem1"},
            "system-2": {semantic_prefix + "independentsystem2"},
        },
        concurrency=4,
    )

    assert [
        [item["processing_unit_id"] for item in wave]
        for wave in waves
    ] == [
        ["architecture-a", "system-1", "system-2"],
        ["architecture-b"],
    ]


@pytest.mark.parametrize(
    "invalid_field",
    [
        "workspace_id",
        "authenticated_endpoint_id",
        "cursor_range",
        "source_generation",
        "projection_version",
    ],
)
def test_design_projection_envelope_fails_before_any_semantic_side_effect(
    tmp_path: Path,
    invalid_field: str,
) -> None:
    analyzer_calls: list[dict] = []

    def analyzer(payload):
        analyzer_calls.append(payload)
        return note_output(payload)

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    write_codex_transcript(
        codex_root / "invalid-envelope.jsonl",
        Path(workspace.root_path),
        [("user", "设计战斗系统"), ("assistant", "采用事件驱动架构")],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )
    route._drain_history_triage_batch(
        identity,
        workspace,
        execution_guard=lambda: None,
    )
    claimed = route.conversation_runtime.claim_projection_batch(
        route_scope="design_thinking",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert len(claimed) == 1
    value = claimed[0]
    if invalid_field == "workspace_id":
        value["coverage"] = {
            **value["coverage"],
            "workspace_id": "workspace-other",
        }
    elif invalid_field == "authenticated_endpoint_id":
        value[invalid_field] = "device-other"
    elif invalid_field == "cursor_range":
        value[invalid_field] = "missing-range"
    elif invalid_field == "source_generation":
        value[invalid_field] = int(value[invalid_field]) + 1
    else:
        value[invalid_field] = "design-owner-dialogue.invalid"

    with pytest.raises((ValueError, ConversationProcessingConflict)):
        route.process_projection(
            value,
            identity=identity,
            workspace=workspace,
            policies=state.get_policies(),
        )

    assert analyzer_calls == []
    assert [
        item for item in state.list_resources()
        if item.resource_type == "design_evolution"
    ] == []
    assert route.generated_assets.list_assets("design_thinking") == []
    assert route.generated_proposals.list_pending() == []
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        committed = connection.execute(
            "SELECT committed_cursor FROM consumer_bindings "
            "WHERE route_scope='design_thinking'"
        ).fetchone()[0]
        receipts = connection.execute(
            "SELECT COUNT(*) FROM effect_receipts"
        ).fetchone()[0]
    assert committed == 0
    assert receipts == 0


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
def test_design_budget_failures_use_stable_projection_defer_reason(
    tmp_path: Path,
    error_type,
    source_reason: str,
    expected_reason: str,
) -> None:
    def analyzer(_payload):
        raise error_type(source_reason)

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    write_codex_transcript(
        codex_root / "session.jsonl",
        Path(workspace.root_path),
        [("user", "设计战斗系统"), ("assistant", "采用事件驱动架构")],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    result = run_reconcile(route, identity, workspace, 1)[0]

    assert [
        item["reason"] for item in result["deferred_projections"]
    ] == [expected_reason]
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        task = connection.execute(
            "SELECT status, last_error FROM projection_tasks "
            "WHERE route_scope='design_thinking'"
        ).fetchone()
    assert task == ("retryable", expected_reason)


@pytest.mark.parametrize(
    ("error_type", "source_reason"),
    [
        (
            LLMQuotaExceeded,
            "workspace_background_llm_call_quota_exhausted",
        ),
        (
            LLMDeadlineExceeded,
            "maintenance_llm_deadline_exceeded",
        ),
    ],
)
def test_request_design_json_preserves_budget_exception_type(
    monkeypatch: pytest.MonkeyPatch,
    error_type,
    source_reason: str,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "test-key")

    def reject_charge(*_args, **_kwargs):
        raise error_type(source_reason)

    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.llm.charge_active_llm_call",
        reject_charge,
    )

    with pytest.raises(error_type, match=source_reason):
        request_design_json(
            system="system",
            task="design-test",
            schema={
                "type": "object",
                "properties": {"status": {"type": "string"}},
                "required": ["status"],
                "additionalProperties": False,
            },
            rules={},
            payload={"operation_id": "operation-test"},
        )


def test_due_work_drain_resumes_projection_without_discovery_or_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fail = True

    def analyzer(payload):
        if fail:
            raise DesignThinkingLLMError("temporary_llm_failure")
        return note_output(payload)

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path, analyzer
    )
    write_codex_transcript(
        codex_root / "session.jsonl",
        Path(workspace.root_path),
        [
            ("user", "设计战斗系统"),
            ("assistant", "采用事件驱动架构以隔离状态写入"),
        ],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )
    run_reconcile(route, identity, workspace, 1)
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        connection.execute(
            "UPDATE projection_tasks SET retry_at_epoch=0 "
            "WHERE route_scope='design_thinking' "
            "AND status='retryable'"
        )
        connection.commit()

    fail = False
    monkeypatch.setattr(
        route.conversation_runtime,
        "ensure_adoption",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("due drain adopted history")
        ),
    )
    monkeypatch.setattr(
        route.conversation_runtime,
        "reconcile",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("due drain reconciled sources")
        ),
    )
    monkeypatch.setattr(
        route.conversation_runtime,
        "capture_event_marker",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("due drain wrote event marker")
        ),
    )

    result = route.drain_due_work(
        identity,
        workspace,
        state.get_policies(),
    )

    assert result["status"] == "ok"
    assert result["due_count"] == 1
    assert result["processed_count"] == 1
    assert result["deferred_count"] == 0
    assert result["failed_count"] == 0
    assert result["discovery_ran"] is False
    assert result["event_marker_written"] is False


def test_due_work_start_window_shortage_is_a_pending_continuation(
    tmp_path: Path,
) -> None:
    def analyzer(_payload):
        raise LLMStartWindowInsufficient(
            "maintenance_llm_start_window_insufficient"
        )

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    write_codex_transcript(
        codex_root / "session.jsonl",
        Path(workspace.root_path),
        [
            ("user", "设计战斗系统"),
            ("assistant", "采用事件驱动架构以隔离状态写入"),
        ],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )
    route.run_event(
        service_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    result = route.drain_due_work(
        identity,
        workspace,
        state.get_policies(),
    )

    assert result["status"] == "ok"
    assert result["processed_count"] == 1  # history triage completed
    assert result["deferred_count"] == 0
    assert result["failed_count"] == 0
    assert [
        item["continuation_reason"]
        for item in result["continuations"]["projections"]
    ] == ["admission_llm_start_window_insufficient"]
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        status, last_error, retry_at_epoch, lease_token = connection.execute(
            "SELECT status, last_error, retry_at_epoch, lease_token "
            "FROM projection_tasks WHERE route_scope='design_thinking'"
        ).fetchone()
    assert status == "pending"
    assert last_error == ""
    assert retry_at_epoch > 0
    assert lease_token == ""


def test_due_design_projection_skips_new_triage_and_artifact_stage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    state, identity, workspace, route, _codex_root, _ = route_fixture(
        tmp_path,
        lambda _payload: (_ for _ in ()).throw(
            AssertionError("provider should not run")
        ),
    )
    monkeypatch.setattr(
        route.conversation_runtime,
        "due_history_triage_work",
        lambda **_value: {
            "status": "due",
            "due_count": 1,
            "pending_count": 1,
        },
    )
    monkeypatch.setattr(
        route.conversation_runtime,
        "due_projection_work",
        lambda **_value: {
            "status": "due",
            "due_count": 1,
            "pending_count": 1,
        },
    )
    monkeypatch.setattr(
        route.conversation_runtime,
        "claim_projection_batch",
        lambda **_value: [],
    )
    monkeypatch.setattr(
        route.artifact_indexer.inbox,
        "runnable_count",
        lambda _workspace_id: 1,
    )
    monkeypatch.setattr(
        route,
        "_drain_history_triage_batch",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("triage must wait behind due projection")
        ),
    )
    monkeypatch.setattr(
        route,
        "_process_artifacts",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("artifact stage must wait behind due projection")
        ),
    )

    result = route.drain_due_work(
        identity,
        workspace,
        state.get_policies(),
    )

    assert result["processed_count"] == 0
    assert result["runnable_backlog"] is True


def test_explicit_refresh_start_window_shortage_is_a_pending_continuation(
    tmp_path: Path,
) -> None:
    def analyzer(_payload):
        raise LLMStartWindowInsufficient(
            "explicit_llm_start_window_insufficient"
        )

    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        analyzer,
    )
    write_codex_transcript(
        codex_root / "session.jsonl",
        Path(workspace.root_path),
        [
            ("user", "设计战斗系统"),
            ("assistant", "采用事件驱动架构以隔离状态写入"),
        ],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    result = route.run_event(
        explicit_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )

    assert result["processed_projections"] == []
    assert result["deferred_projections"] == []
    assert [
        item["continuation_reason"]
        for item in result["continued_projections"]
    ] == ["llm_start_window_insufficient"]
    assert result["runtime_summary"]["projections_continued"] == 1
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        status, last_error, retry_at_epoch, lease_token = connection.execute(
            "SELECT status, last_error, retry_at_epoch, lease_token "
            "FROM projection_tasks WHERE route_scope='design_thinking'"
        ).fetchone()
    assert status == "pending"
    assert last_error == ""
    assert retry_at_epoch > 0
    assert lease_token == ""


def test_backfill_catches_messages_appended_during_governance_and_updates_same_note(tmp_path: Path) -> None:
    calls = []
    runtime_holder = {}

    def analyzer(payload):
        calls.append(payload)
        if len(calls) == 1:
            append_hook_inbox_messages(
                runtime_holder["state"],
                runtime_holder["workspace"],
                [("user", "继续调整 BBB"), ("assistant", "将 BBB 拆分以降低延迟")],
            )
        existing = payload["existing_notes"]
        matched = existing[0]["resource_id"] if existing else ""
        result = note_output(payload, matched=matched)
        if payload["task"] == "maintain_bound_design_notes" and matched:
            result["notes"][0]["summary"] = "当前采用快速发布与后台异步治理两段式方案。"
        return result

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    transcript = codex_root / "session.jsonl"
    runtime_holder.update({"state": state, "workspace": workspace})
    write_codex_transcript(transcript, Path(workspace.root_path), [("user", "设计 AAA"), ("assistant", "先同步处理")])
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 4)

    resources = [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    latest = route.generated_assets.read_local_head("design_thinking", resources[0].resource_id)
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        connection.row_factory = sqlite3.Row
        sources = connection.execute(
            """SELECT catalog.metadata_json, catalog.last_high_watermark, binding.committed_cursor
               FROM consumer_bindings binding
               JOIN source_catalog catalog ON catalog.source_ref_id=binding.source_ref_id
               WHERE binding.route_scope='design_thinking'"""
        ).fetchall()
    source_states = [
        {**json.loads(item["metadata_json"]), "high": item["last_high_watermark"], "committed": item["committed_cursor"]}
        for item in sources
    ]
    history_source = next(item for item in source_states if item.get("source_kind") != "hook_inbox")
    inbox_source = next(item for item in source_states if item.get("source_kind") == "hook_inbox")
    assert [item["task"] for item in calls] == [
        "admit_persistent_design_objects",
        "maintain_bound_design_notes",
        "admit_persistent_design_objects",
        "maintain_bound_design_notes",
    ]
    assert len(resources) == 1
    assert latest.revision == 2
    assert history_source["committed"] == history_source["high"] == 2
    assert inbox_source["committed"] == inbox_source["high"] == 2


def test_multiple_topics_create_multiple_notes(tmp_path: Path) -> None:
    def analyzer(payload):
        if payload["task"] == "admit_persistent_design_objects":
            return admission_output(
                payload,
                [
                    admission_object(payload, object_key="aaa-system", canonical_name="AAA 方案"),
                    admission_object(payload, object_key="ccc-system", canonical_name="CCC 方案"),
                ],
            )
        result = maintenance_output(payload)
        for note in result["notes"]:
            if note["object_key"] == "aaa-system":
                note["subject"] = "AAA 方案"
                note["module_terms"] = ["BBB"]
            else:
                note["subject"] = "CCC 方案"
                note["module_terms"] = ["DDD"]
        return result

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    write_codex_transcript(codex_root / "session.jsonl", Path(workspace.root_path), [("user", "讨论 AAA 和 CCC"), ("assistant", "分别调整 BBB 与 DDD")])
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)

    resources = [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    assert {item.title for item in resources} == {"AAA 方案", "CCC 方案"}
    assert all(
        route.generated_assets.read_local_head("design_thinking", item.resource_id).revision == 1
        for item in resources
    )


def test_cross_agent_same_content_is_deduplicated_after_workspace_binding(tmp_path: Path) -> None:
    calls = []

    def analyzer(payload):
        calls.append(payload)
        return note_output(payload)

    state, identity, workspace, route, codex_root, claude_root = route_fixture(tmp_path, analyzer, include_claude=True)
    messages = [("user", "设计 AAA"), ("assistant", "BBB 因阻塞改为异步")]
    write_codex_transcript(codex_root / "session.jsonl", Path(workspace.root_path), messages)
    write_claude_transcript(claude_root / "bound" / "session.jsonl", Path(workspace.root_path), messages)
    write_codex_transcript(codex_root / "unrelated.jsonl", tmp_path / "other-project", messages)
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)

    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        source_count = connection.execute(
            "SELECT COUNT(*) FROM consumer_bindings WHERE route_scope='design_thinking'"
        ).fetchone()[0]
    resources = [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    assert source_count == 2
    assert [item["task"] for item in calls] == ["admit_persistent_design_objects", "maintain_bound_design_notes"]
    assert len(resources) == 1
    assert route.generated_assets.read_local_head("design_thinking", resources[0].resource_id).revision == 1


def test_cursor_bound_but_unsupported_storage_reports_unavailable_coverage(tmp_path: Path) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    record = state.enable_workspace(workspace, workspace_id="workspace-a")
    cursor_root = tmp_path / "cursor"
    storage = cursor_root / "abc"
    storage.mkdir(parents=True)
    (storage / "workspace.json").write_text(json.dumps({"folder": workspace.as_uri()}), encoding="utf-8")
    sqlite3.connect(storage / "state.vscdb").close()
    registry = AgentHistoryResolverRegistry(
        codex_root=tmp_path / "missing-codex",
        claude_root=tmp_path / "missing-claude",
        cursor_root=cursor_root,
    )

    inventory = registry.inventory(record)
    cursor_coverage = next(item for item in inventory.coverage if item.agent_name == "cursor")
    assert cursor_coverage.status == "unavailable"
    assert cursor_coverage.unavailable_reason == "cursor_workspace_bound_but_chat_storage_not_safely_decodable"
    assert inventory.sources == []


def test_codex_native_projection_uses_compaction_and_turn_final_without_execution_noise(tmp_path: Path) -> None:
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    workspace = state.enable_workspace(workspace_path, workspace_id="workspace-a")
    codex_root = tmp_path / "codex"
    transcript = codex_root / "session.jsonl"
    timestamp = now_iso()
    write_native_codex_turn(
        transcript,
        workspace_path,
        "用户要求调整 AAA 方案",
        "最终将 BBB 改为后台异步。",
        timestamp,
        summary="Handoff Summary：此前已经否定同步方案。",
    )
    registry = AgentHistoryResolverRegistry(
        codex_root=codex_root,
        claude_root=tmp_path / "missing-claude",
        cursor_root=tmp_path / "missing-cursor",
    )

    inventory = registry.inventory(workspace, history_since_at="2000-01-01T00:00:00+00:00")
    source = inventory.sources[0]
    chunk = registry.read_chunk(source, 0, source.end_cursor, max_messages=20, max_chars=24000)

    assert source.metadata["projection_version"] == "codex_native_window.v4"
    assert [item.role for item in chunk.messages] == ["summary", "user", "assistant"]
    assert chunk.messages[1].text == "用户要求调整 AAA 方案"
    assert chunk.messages[2].text == "最终将 BBB 改为后台异步。"
    assert "正在执行" not in chunk.text
    assert "大量执行信息" not in chunk.text


def test_codex_history_without_native_turn_boundaries_is_not_loaded(tmp_path: Path) -> None:
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    workspace = state.enable_workspace(workspace_path, workspace_id="workspace-a")
    codex_root = tmp_path / "codex"
    transcript = codex_root / "missing-turn-boundaries.jsonl"
    transcript.parent.mkdir(parents=True)
    timestamp = now_iso()
    transcript.write_text(
        "\n".join(
            json.dumps(item, ensure_ascii=False)
            for item in [
                {"timestamp": timestamp, "type": "session_meta", "payload": {"cwd": str(workspace_path)}},
                {"timestamp": timestamp, "type": "event_msg", "payload": {"type": "user_message", "message": "旧用户消息"}},
                {"timestamp": timestamp, "type": "event_msg", "payload": {"type": "agent_message", "message": "旧助手消息"}},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    registry = AgentHistoryResolverRegistry(
        codex_root=codex_root,
        claude_root=tmp_path / "missing-claude",
        cursor_root=tmp_path / "missing-cursor",
    )

    inventory = registry.inventory(workspace, history_since_at="2000-01-01T00:00:00+00:00")
    codex_coverage = next(item for item in inventory.coverage if item.agent_name == "codex")

    assert inventory.sources == []
    assert codex_coverage.source_count == 0
    assert codex_coverage.details["excluded_outside_lookback"] == 1


def test_codex_native_projection_excludes_runtime_injected_user_messages(tmp_path: Path) -> None:
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    workspace = state.enable_workspace(workspace_path, workspace_id="workspace-a")
    codex_root = tmp_path / "codex"
    transcript = codex_root / "session.jsonl"
    timestamp = now_iso()
    rows = [
        {"timestamp": timestamp, "type": "session_meta", "payload": {"cwd": str(workspace_path)}},
        {
            "timestamp": timestamp,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": f"# AGENTS.md instructions for {workspace_path}\n\n<INSTRUCTIONS>\n运行时规则\n</INSTRUCTIONS>"}],
            },
        },
        {
            "timestamp": timestamp,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "<environment_context>\n  <timezone>Asia/Shanghai</timezone>\n</environment_context>"}],
            },
        },
        {"timestamp": timestamp, "type": "event_msg", "payload": {"type": "user_message", "message": "讨论共享蒸馏平台的权限边界"}},
        {"timestamp": timestamp, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-1"}},
        {
            "timestamp": timestamp,
            "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": "turn-1", "last_agent_message": "最终采用无感提取、主动使用。"},
        },
    ]
    transcript.parent.mkdir(parents=True)
    transcript.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n", encoding="utf-8")
    registry = AgentHistoryResolverRegistry(
        codex_root=codex_root,
        claude_root=tmp_path / "missing-claude",
        cursor_root=tmp_path / "missing-cursor",
    )

    inventory = registry.inventory(workspace, history_since_at="2000-01-01T00:00:00+00:00")
    source = inventory.sources[0]
    chunk = registry.read_chunk(source, 0, source.end_cursor, 20, 24000)

    assert [item.role for item in chunk.messages] == ["user", "assistant"]
    assert [item.text for item in chunk.messages] == ["讨论共享蒸馏平台的权限边界", "最终采用无感提取、主动使用。"]
    assert "AGENTS.md instructions" not in chunk.text
    assert "environment_context" not in chunk.text


def test_design_llm_uses_independent_background_timeout(monkeypatch) -> None:
    monkeypatch.delenv("SHARED_CONTEXT_DESIGN_LLM_TIMEOUT_SECONDS", raising=False)
    assert design_llm_timeout_seconds(8) == 120.0
    assert design_llm_timeout_seconds(180) == 180.0

    monkeypatch.setenv("SHARED_CONTEXT_DESIGN_LLM_TIMEOUT_SECONDS", "45")
    assert design_llm_timeout_seconds(8) == 45.0
    monkeypatch.setenv("SHARED_CONTEXT_DESIGN_LLM_TIMEOUT_SECONDS", "invalid")
    assert design_llm_timeout_seconds(8) == 120.0


def test_design_adoption_only_inventories_recent_thirty_day_history(tmp_path: Path) -> None:
    calls = []

    def analyzer(payload):
        calls.append(payload)
        return note_output(payload)

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    current = datetime.now(timezone.utc)
    write_native_codex_turn(
        codex_root / "outside-month.jsonl",
        Path(workspace.root_path),
        "一个月以前的旧方案",
        "旧结论",
        (current - timedelta(days=31)).isoformat(timespec="seconds"),
    )
    write_native_codex_turn(
        codex_root / "three-weeks.jsonl",
        Path(workspace.root_path),
        "三周前调整 AAA",
        "三周前将 BBB 改为异步",
        (current - timedelta(days=21)).isoformat(timespec="seconds"),
    )
    write_native_codex_turn(
        codex_root / "recent.jsonl",
        Path(workspace.root_path),
        "最近调整 AAA",
        "BBB 改为异步",
        now_iso(),
    )

    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)

    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        connection.row_factory = sqlite3.Row
        adoption = connection.execute(
            "SELECT lookback_days, history_since_at, coverage_json FROM adoptions WHERE route_scope='design_thinking' AND is_current=1"
        ).fetchone()
        source_count = connection.execute(
            "SELECT COUNT(*) FROM consumer_bindings WHERE route_scope='design_thinking'"
        ).fetchone()[0]
    coverage = next(item for item in json.loads(adoption["coverage_json"]) if item["agent_name"] == "codex")
    assert adoption["lookback_days"] == 30
    assert adoption["history_since_at"]
    assert source_count == 2
    assert coverage["details"]["excluded_outside_lookback"] == 1
    assert [item["task"] for item in calls] == [
        "admit_persistent_design_objects",
        "maintain_bound_design_notes",
        "admit_persistent_design_objects",
        "maintain_bound_design_notes",
    ]
    serialized = json.dumps(calls, ensure_ascii=False)
    assert "三周前调整 AAA" in serialized
    assert "一个月以前的旧方案" not in serialized


def test_steady_state_uses_only_new_hook_inbox_delta_without_reopening_history(tmp_path: Path) -> None:
    calls = []

    def analyzer(payload):
        calls.append(payload)
        existing = payload["existing_notes"]
        return note_output(payload, matched=existing[0]["resource_id"] if existing else "")

    state, identity, workspace, route, _codex_root, _ = route_fixture(tmp_path, analyzer)

    class CountingResolvers:
        def __init__(self, delegate):
            self.delegate = delegate
            self.inventory_calls = 0

        def inventory(self, *args, **kwargs):
            self.inventory_calls += 1
            return self.delegate.inventory(*args, **kwargs)

        def refresh_sources(self, *args, **kwargs):
            return self.delegate.refresh_sources(*args, **kwargs)

        def read_chunk(self, *args, **kwargs):
            return self.delegate.read_chunk(*args, **kwargs)

    counting = CountingResolvers(route.conversation_runtime.resolvers)
    route.conversation_runtime.resolvers = counting
    append_hook_inbox_messages(state, workspace, [("user", "当前讨论 AAA"), ("assistant", "先采用同步方案")])
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)
    append_hook_inbox_messages(state, workspace, [("user", "只调整 BBB"), ("assistant", "BBB 改为异步")])
    run_reconcile(route, identity, workspace, 2)

    first_messages = [item["text"] for item in calls[0]["input_chunks"][0]["messages"]]
    second_messages = [item["text"] for item in calls[2]["input_chunks"][0]["messages"]]
    with sqlite3.connect(route.conversation_runtime.db_path) as connection:
        inbox_cursor = connection.execute(
            """SELECT binding.committed_cursor FROM consumer_bindings binding
               JOIN source_catalog catalog ON catalog.source_ref_id=binding.source_ref_id
               WHERE binding.route_scope='design_thinking' AND catalog.metadata_json LIKE '%hook_inbox%'"""
        ).fetchone()[0]
    assert counting.inventory_calls == 1
    assert first_messages == ["当前讨论 AAA", "先采用同步方案"]
    assert second_messages == ["只调整 BBB", "BBB 改为异步"]
    assert inbox_cursor == 4


def test_hook_inbox_retention_prunes_old_rows_without_reusing_cursor(tmp_path: Path, monkeypatch) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270", team_id="team-a")
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    workspace = state.enable_workspace(workspace_path, workspace_id="workspace-a")
    inbox = ConversationInbox(state)
    refs = {"window_id_hash": "window-current", "session_id_hash": "session-current"}
    base_epoch = 1_700_000_000
    monkeypatch.setattr("shared_context.plugin.conversation_inbox.time.time", lambda: base_epoch)

    first = inbox.capture(
        "cursor",
        "beforeSubmitPrompt",
        {"prompt": "已经过期的当前聊天", "turn_id": "turn-1"},
        workspace,
        refs,
        identity,
    )
    monkeypatch.setattr(
        "shared_context.plugin.conversation_inbox.time.time",
        lambda: base_epoch + 15 * 24 * 60 * 60,
    )
    second = inbox.capture(
        "cursor",
        "beforeSubmitPrompt",
        {"prompt": "仍在保留期的新聊天", "turn_id": "turn-2"},
        workspace,
        refs,
        identity,
    )

    path = inbox.path_for(first["inbox_ref_id"])
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    index = state.store.read_json(state.paths.conversation_inbox_index, {"windows": {}})
    window = index["windows"][first["inbox_ref_id"]]
    resolver = HookInboxResolver(state.paths.conversation_inbox, state.paths.conversation_inbox_index)
    sources, _coverage = resolver.inventory(workspace)
    chunk = resolver.read_chunk(sources[0], 0, sources[0].end_cursor, 20, 24000)

    assert second["inbox_high_watermark"] == 2
    assert [item["cursor"] for item in records] == [2]
    assert [item["text"] for item in records] == ["仍在保留期的新聊天"]
    assert window["pruned_through_cursor"] == 1
    assert window["retained_from_cursor"] == 2
    assert window["retained_record_count"] == 1
    assert [item.cursor for item in chunk.messages] == [2]
    assert chunk.coverage["retention_gap_before_requested_range"] is True


def test_claude_history_projection_keeps_summary_user_and_final_only(tmp_path: Path) -> None:
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    workspace = state.enable_workspace(workspace_path, workspace_id="workspace-a")
    claude_root = tmp_path / "claude"
    path = claude_root / "bound" / "session.jsonl"
    path.parent.mkdir(parents=True)
    timestamp = now_iso()
    rows = [
        {"timestamp": timestamp, "type": "summary", "cwd": str(workspace_path), "summary": "此前否定同步方案"},
        {"timestamp": timestamp, "type": "user", "cwd": str(workspace_path), "message": {"role": "user", "content": "<system-reminder>\n运行时提醒\n</system-reminder>"}},
        {"timestamp": timestamp, "type": "user", "cwd": str(workspace_path), "message": {"role": "user", "content": "<turn_aborted>\nThe user interrupted the previous turn on purpose.\n</turn_aborted>"}},
        {"timestamp": timestamp, "type": "user", "cwd": str(workspace_path), "message": {"role": "user", "content": "调整 BBB"}},
        {"timestamp": timestamp, "type": "assistant", "cwd": str(workspace_path), "message": {"role": "assistant", "content": "正在运行测试"}},
        {"timestamp": timestamp, "type": "assistant", "cwd": str(workspace_path), "message": {"role": "assistant", "content": "最终把 BBB 改为异步"}},
    ]
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n", encoding="utf-8")
    registry = AgentHistoryResolverRegistry(
        codex_root=tmp_path / "missing-codex",
        claude_root=claude_root,
        cursor_root=tmp_path / "missing-cursor",
    )

    inventory = registry.inventory(workspace, history_since_at="2000-01-01T00:00:00+00:00")
    source = inventory.sources[0]
    chunk = registry.read_chunk(source, 0, source.end_cursor, 20, 24000)

    assert source.metadata["projection_version"] == "claude_native_window.v3"
    assert [item.role for item in chunk.messages] == ["summary", "user", "assistant"]
    assert [item.text for item in chunk.messages] == ["此前否定同步方案", "调整 BBB", "最终把 BBB 改为异步"]


def test_low_confidence_design_candidate_stays_local_and_is_not_published(tmp_path: Path) -> None:
    def analyzer(payload):
        result = note_output(payload)
        if payload["task"] == "admit_persistent_design_objects":
            result["objects"][0]["confidence"] = 0.4
        return result

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    write_codex_transcript(codex_root / "session.jsonl", Path(workspace.root_path), [("user", "也许做 AAA"), ("assistant", "还不确定")])
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)

    candidates = state.store.read_json(state.paths.runtime_design_thinking / "candidates.json", {"candidates": {}})
    assert candidates["candidates"]
    candidate = next(iter(candidates["candidates"].values()))
    assert candidate["source_refs"]
    assert candidate["source_episode_refs"]
    assert not [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    assert route.generated_proposals.list_pending() == []


def test_upload_disabled_keeps_formal_note_local_only_without_central_queue(tmp_path: Path) -> None:
    def analyzer(payload):
        return note_output(payload)

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    policies = state.get_policies()
    policies.upload_enabled = False
    state.save_policies(policies)
    write_codex_transcript(codex_root / "session.jsonl", Path(workspace.root_path), [("user", "设计 AAA"), ("assistant", "改为异步")])
    route.run_event(workspace_event(identity, workspace), identity, workspace, policies)
    run_reconcile(route, identity, workspace, 2)

    resource = next(item for item in state.list_resources() if item.resource_type == "design_evolution")
    assert resource.source.metadata["proposal_state"] == "local_only"
    assert resource.source.metadata["source_refs"]
    assert resource.source.metadata["source_episode_refs"]
    assert route.generated_assets.read_local_head("design_thinking", resource.resource_id) is not None
    assert route.generated_proposals.list_pending() == []
    assert not (state.paths.queue / "route-hints" / "design_thinking.jsonl").exists()


@pytest.mark.parametrize(
    ("outcome", "expected_state"),
    [
        ("completed", "completed"),
        ("review_required", "review_required"),
        ("rejected", "rejected"),
    ],
)
def test_design_terminal_receipt_converges_local_proposal_state(
    tmp_path: Path,
    outcome: str,
    expected_state: str,
) -> None:
    state, identity, workspace, route, codex_root, _ = route_fixture(
        tmp_path,
        note_output,
    )
    write_codex_transcript(
        codex_root / "terminal-receipt.jsonl",
        Path(workspace.root_path),
        [("user", "设计战斗系统"), ("assistant", "采用事件驱动架构")],
    )
    route.run_event(
        workspace_event(identity, workspace),
        identity,
        workspace,
        state.get_policies(),
    )
    run_reconcile(route, identity, workspace, 2)
    proposal = route.generated_proposals.list_pending()[0]
    resource = next(
        item
        for item in state.list_resources()
        if item.resource_id == proposal.local_resource_id
    )
    assert resource.source.metadata["proposal_state"] == "queued"
    completed = outcome == "completed"
    route.generated_proposals.record_receipt(
        GeneratedProposalReceipt(
            proposal_id=proposal.proposal_id,
            proposal_payload_hash=proposal.proposal_payload_hash,
            route_scope="design_thinking",
            outcome=outcome,
            engine_action="create_revision" if completed else outcome,
            route_decision_code="new" if completed else outcome,
            binding_action="created" if completed else "unchanged",
            owner_user_id=proposal.owner_user_id,
            origin_endpoint_id=proposal.origin_endpoint_id,
            local_resource_id=proposal.local_resource_id,
            local_revision=proposal.local_revision,
            local_content_hash=proposal.local_content_hash,
            canonical_resource_id="canonical-design" if completed else "",
            accepted_canonical_revision=1 if completed else 0,
            accepted_canonical_content_hash=(
                proposal.local_content_hash if completed else ""
            ),
            reason=f"terminal {outcome}",
            receipt_cursor=1,
        )
    )

    first = route._reconcile_generated_proposals(workspace)
    second = route._reconcile_generated_proposals(workspace)
    reconciled = next(
        item
        for item in state.list_resources()
        if item.resource_id == proposal.local_resource_id
    )

    assert reconciled.source.metadata["proposal_state"] == expected_state
    assert reconciled.source.metadata["canonical_binding_status"] == (
        "bound" if completed else outcome
    )
    assert first["applied_binding_count"] == 1
    assert second["applied_binding_count"] == 0
    assert first["pending_proposal_count"] == 0


def test_low_confidence_candidate_is_reused_by_later_delta_and_removed_after_formal_note(tmp_path: Path) -> None:
    calls = []

    def analyzer(payload):
        calls.append(payload)
        result = note_output(payload)
        admission_calls = len([item for item in calls if item["task"] == "admit_persistent_design_objects"])
        if payload["task"] == "admit_persistent_design_objects" and admission_calls == 1:
            result["objects"][0]["confidence"] = 0.4
        elif payload["task"] == "admit_persistent_design_objects":
            assert payload["pending_candidates"]
            result["objects"][0]["confidence"] = 0.9
            result["objects"][0]["matched_candidate_id"] = payload["pending_candidates"][0]["candidate_id"]
        return result

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    transcript = codex_root / "session.jsonl"
    write_codex_transcript(transcript, Path(workspace.root_path), [("user", "也许做 AAA"), ("assistant", "尚未确定")])
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)
    append_hook_inbox_messages(state, workspace, [("user", "确认采用 AAA"), ("assistant", "BBB 因延迟改为异步")])
    run_reconcile(route, identity, workspace, 2)

    resources = [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    candidates = state.store.read_json(state.paths.runtime_design_thinking / "candidates.json", {"candidates": {}})
    assert [item["task"] for item in calls] == [
        "admit_persistent_design_objects",
        "admit_persistent_design_objects",
        "maintain_bound_design_notes",
    ]
    assert len(resources) == 1
    assert candidates["candidates"] == {}


def test_sidecar_restart_recovers_pending_adoption_without_duplicate_revision(tmp_path: Path) -> None:
    def analyzer(payload):
        return note_output(payload)

    state, identity, workspace, route, codex_root, claude_root = route_fixture(tmp_path, analyzer)
    write_codex_transcript(codex_root / "session.jsonl", Path(workspace.root_path), [("user", "设计 AAA"), ("assistant", "改为异步")])
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())

    restarted_state = LocalState(state.paths.root, state.paths.team_root)
    restarted = build_design_route(
        restarted_state,
        resolvers=AgentHistoryResolverRegistry(
            codex_root=codex_root,
            claude_root=claude_root,
            cursor_root=tmp_path / "missing-cursor",
        ),
        llm=DesignThinkingLLM(analyzer=analyzer),
        task_batch_size=8,
    )
    run_reconcile(restarted, identity, workspace, 3)
    resource = next(item for item in restarted_state.list_resources() if item.resource_type == "design_evolution")
    first_revision = restarted.generated_assets.read_local_head("design_thinking", resource.resource_id)
    run_reconcile(restarted, identity, workspace, 2)

    assert first_revision.revision == 1
    assert restarted.generated_assets.read_local_head("design_thinking", resource.resource_id).revision == 1


def test_generic_window_activity_producer_emits_long_silence_once_per_period(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_SECONDS", "60")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    workspace = sidecar.state.enable_workspace(workspace_path, workspace_id="workspace-a")
    base_epoch = 2_000_000_000
    sidecar._record_window_activity(
        workspace,
        {
            "window_id_hash": "window_hash",
            "window_identity_reliable": True,
            "session_id_hash": "session_hash",
            "agent_name": "codex",
            "native_hook_event": "Stop",
            "observed_at": datetime.fromtimestamp(
                base_epoch, timezone.utc
            ).isoformat(),
        },
    )
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.time",
        lambda: base_epoch + 60,
    )
    captured = []

    class CaptureDispatcher:
        def dispatch(self, event, *_args, **_kwargs):
            captured.append(event)
            return {"status": "ok", "routes_executed": 0, "route_results": [], "event": {"action": event.action}}

    sidecar.event_dispatcher = CaptureDispatcher()
    first = sidecar._emit_long_silence_events(identity)
    second = sidecar._emit_long_silence_events(identity)

    assert len(first) == 1
    assert second == []
    assert captured[0].action == "agent_window_long_silence_observed"
    assert captured[0].payload["raw_text_included"] is False
    assert captured[0].payload["active_operation_count"] == 0


def test_long_silence_route_consumption_dispatches_each_quiet_window(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_SECONDS", "60")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    workspace = sidecar.state.enable_workspace(
        workspace_path,
        workspace_id="workspace-a",
    )
    base_epoch = 2_000_000_000
    for index in range(2):
        sidecar._record_window_activity(
            workspace,
            {
                "window_id_hash": f"window-{index}",
                "window_identity_reliable": True,
                "session_id_hash": f"session-{index}",
                "session_identity_reliable": True,
                "agent_name": "codex",
                "native_hook_event": "Stop",
                "observed_at": datetime.fromtimestamp(
                    base_epoch,
                    timezone.utc,
                ).isoformat(),
                "observed_order": index + 1,
            },
        )
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.time",
        lambda: base_epoch + 60,
    )
    dispatched: list[str] = []

    class CaptureDispatcher:
        def dispatch(self, event, *_args, **kwargs):
            dispatched.append(
                str(kwargs["producer_execution_authority"].authority_id)
            )
            return {
                "status": "ok",
                "routes_executed": 3,
                "route_results": [],
                "event": {"action": event.action},
            }

    sidecar.event_dispatcher = CaptureDispatcher()
    results = sidecar._emit_long_silence_events(identity)

    assert len(results) == 2
    assert len(dispatched) == 2
    assert len(set(dispatched)) == 2
    assert all(item["claim_status"]["status"] == "completed" for item in results)
    assert all(
        "workspace_route_consumption_coalesced"
        not in item["dispatch_result"]
        for item in results
    )


def test_design_projection_preemption_releases_only_resumed_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, identity, workspace, route, _codex_root, _claude_root = route_fixture(
        tmp_path,
        lambda _payload: {},
    )

    class ReleaseRuntime:
        def __init__(self) -> None:
            self.released: list[list[str]] = []

        def release_projection_batch(self, **value):
            self.released.append(
                [
                    str(item["processing_unit_id"])
                    for item in value["projections"]
                ]
            )
            return {"status": "released"}

    runtime = ReleaseRuntime()
    route.conversation_runtime = runtime  # type: ignore[assignment]
    processed_origins: list[str] = []

    def process_origin(batch, **value):
        value["execution_guard"]()
        processed_origins.append(str(batch[0]["origin_window_id_hash"]))
        return {
            "processed": [str(batch[0]["processing_unit_id"])],
            "deferred": [],
            "continuations": [],
            "failed": [],
            "note_maintenance_waves": 1,
            "note_maintenance_max_concurrency": 1,
            "stop_refill": False,
        }

    monkeypatch.setattr(route, "_process_origin_projection_batch", process_origin)
    exact_checks: list[str] = []

    def authority_guard(*, origin_window_id_hash: str = "") -> None:
        if origin_window_id_hash:
            exact_checks.append(origin_window_id_hash)
        if origin_window_id_hash == "window-a":
            raise LeaseLostError("origin_window_became_active")

    batch = [
        {
            "processing_unit_id": "unit-a",
            "lease_token": "lease-a",
            "activity_generation": 2,
            "origin_window_id_hash": "window-a",
        },
        {
            "processing_unit_id": "unit-b",
            "lease_token": "lease-b",
            "activity_generation": 3,
            "origin_window_id_hash": "window-b",
        },
        {
            "processing_unit_id": "unit-history",
            "lease_token": "lease-history",
            "activity_generation": 0,
            "origin_window_id_hash": "window-active-but-conservative",
        },
    ]

    result = route._process_claimed_projection_batch(
        batch,
        identity=identity,
        workspace=workspace,
        policies=state.get_policies(),
        execution_guard=authority_guard,
    )

    assert runtime.released == [["unit-a"]]
    assert processed_origins == ["window-b", "window-active-but-conservative"]
    assert exact_checks == ["window-a", "window-b"]
    assert result["released"][0]["processing_unit_id"] == "unit-a"
    assert result["processed"] == ["unit-b", "unit-history"]


def test_design_history_triage_forwards_window_selectors(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, route, _codex_root, _claude_root = route_fixture(
        tmp_path,
        lambda _payload: {},
    )

    class SelectorRuntime:
        def __init__(self) -> None:
            self.queries: list[tuple[str, dict[str, object]]] = []

        def due_history_triage_work(self, **value):
            self.queries.append(("due", value))
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_history_triage_batch(self, **value):
            self.queries.append(("claim", value))
            return []

    runtime = SelectorRuntime()
    route.conversation_runtime = runtime  # type: ignore[assignment]
    result = route._drain_history_triage_batch(
        identity,
        workspace,
        execution_guard=lambda **_kwargs: None,
        origin_window_id_hash="window-b",
        excluded_origin_window_id_hashes=("window-a",),
    )

    assert result["reason"] == "history_triage_claim_race"
    assert [kind for kind, _value in runtime.queries] == ["due", "claim"]
    assert all(
        value["origin_window_id_hash"] == "window-b"
        and value["excluded_origin_window_id_hashes"] == ("window-a",)
        for _kind, value in runtime.queries
    )


def test_design_history_triage_releases_only_window_resumed_after_llm(
    tmp_path: Path,
) -> None:
    resumed_after_llm = False

    def analyzer(payload):
        nonlocal resumed_after_llm
        assert payload["task"] == "triage_design_history_windows"
        if any(
            item["binding_id"] == "binding-a" for item in payload["windows"]
        ):
            resumed_after_llm = True
        return {
            "results": [
                {
                    "binding_id": item["binding_id"],
                    "preview_digest": item["preview_digest"],
                    "decision": "relevant",
                    "reason": "persistent design object",
                }
                for item in payload["windows"]
            ]
        }

    _state, identity, workspace, route, _codex_root, _claude_root = route_fixture(
        tmp_path,
        analyzer,
    )
    route.llm = DesignThinkingLLM(analyzer=analyzer)

    class WindowTriageRuntime:
        def __init__(self) -> None:
            self.committed: list[str] = []
            self.released: list[str] = []
            self.batch = [
                {
                    "binding_id": "binding-a",
                    "preview_digest": "digest-a",
                    "preview": {},
                    "lease_token": "lease-a",
                    "activity_generation": 2,
                    "origin_window_id_hash": "window-a",
                },
                {
                    "binding_id": "binding-b",
                    "preview_digest": "digest-b",
                    "preview": {},
                    "lease_token": "lease-b",
                    "activity_generation": 3,
                    "origin_window_id_hash": "window-b",
                },
                {
                    "binding_id": "binding-history",
                    "preview_digest": "digest-history",
                    "preview": {},
                    "lease_token": "lease-history",
                    "activity_generation": 0,
                    "origin_window_id_hash": "window-a",
                },
            ]

        def due_history_triage_work(self, **_value):
            return {
                "status": "due",
                "due_count": len(self.batch),
                "pending_count": len(self.batch),
            }

        def claim_history_triage_batch(self, **_value):
            return list(self.batch)

        def commit_history_triage(self, **value):
            self.committed.append(str(value["binding_id"]))
            return {"status": "relevant", "binding_id": value["binding_id"]}

        def continue_history_triage(self, **value):
            self.released.append(str(value["binding_id"]))

    runtime = WindowTriageRuntime()
    route.conversation_runtime = runtime  # type: ignore[assignment]
    exact_checks: list[str] = []

    def authority_guard(*, origin_window_id_hash: str = "") -> None:
        if not origin_window_id_hash:
            return
        exact_checks.append(origin_window_id_hash)
        if resumed_after_llm and origin_window_id_hash == "window-a":
            raise LeaseLostError("origin_window_became_active")

    result = route._drain_history_triage_batch(
        identity,
        workspace,
        execution_guard=authority_guard,
    )

    assert runtime.released == ["binding-a"]
    assert runtime.committed == ["binding-b", "binding-history"]
    assert exact_checks.count("window-a") == 2
    assert exact_checks.count("window-b") == 2
    assert result["released"] == [
        {
            "binding_id": "binding-a",
            "origin_window_id_hash": "window-a",
        }
    ]
    assert [item["binding_id"] for item in result["processed"]] == [
        "binding-b",
        "binding-history",
    ]
