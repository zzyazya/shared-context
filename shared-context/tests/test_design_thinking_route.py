from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from shared_context.contracts.models import ContextEvent
from shared_context.plugin.design_thinking import AgentHistoryResolverRegistry, DesignThinkingLLM, DesignThinkingLLMError, DesignThinkingRouteEngine
from shared_context.plugin.conversation_inbox import ConversationInbox
from shared_context.plugin.design_thinking.llm import design_llm_timeout_seconds
from shared_context.plugin.design_thinking.resolvers import HookInboxResolver
from shared_context.plugin.route_registry import RouteRuntimeServices
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.state import LocalState
from shared_context.contracts.utils import now_iso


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
    route = DesignThinkingRouteEngine(
        state,
        services=RouteRuntimeServices(),
        resolvers=resolvers,
        llm=DesignThinkingLLM(analyzer=analyzer),
        task_batch_size=8,
        source_chunk_messages=20,
    )
    return state, identity, workspace, route, codex_root, claude_root


def workspace_event(identity, workspace) -> ContextEvent:
    return ContextEvent(identity.user_id, "workspace_enabled", "test", workspace_path=workspace.root_path, payload={"schema_version": "workspace_enabled.v1", "raw_text_included": False})


def service_event(identity, workspace) -> ContextEvent:
    return ContextEvent(identity.user_id, "service_reconcile", "test", workspace_path=workspace.root_path, payload={"schema_version": "service_reconcile.v1", "raw_text_included": False})


def run_reconcile(route, identity, workspace, count: int = 1):
    return [route.run_event(service_event(identity, workspace), identity, workspace, route.state.get_policies()) for _ in range(count)]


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
    states = {item["binding_status"] for item in objects}
    decision = (
        "formal_note_candidate"
        if states == {"bound"}
        else "unbound_design_candidate"
        if states == {"unbound"}
        else "rejected"
        if states == {"rejected"}
        else "mixed"
    )
    return {"decision": decision, "confidence": 0.93, "reason": "持久对象准入判断", "objects": objects}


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
    assert metadata["source_workspace_ids"] == [workspace.workspace_id]
    assert metadata["binding_evidence_hashes"]


def test_adoption_consumes_first_backfill_in_same_background_pass(tmp_path: Path) -> None:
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

    result = route.run_event(service_event(identity, workspace), identity, workspace, state.get_policies())

    assert [item["phase"] for item in result["processed_tasks"]] == ["adoption", "backfill"]
    assert calls == ["admit_persistent_design_objects", "maintain_bound_design_notes"]
    assert len([item for item in state.list_resources() if item.resource_type == "design_evolution"]) == 1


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
    route.run_event(service_event(identity, workspace), identity, workspace, state.get_policies())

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
    assert not state.paths.queue_design_publish.exists()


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


def test_unbound_and_low_confidence_candidates_expire_without_touching_formal_notes(tmp_path: Path) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    route = DesignThinkingRouteEngine(state)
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

    result = route.storage.prune_candidates(retention_days=30)

    assert result["removed"] == 2
    assert state.store.read_json(
        state.paths.runtime_design_thinking / "unbound-candidates.json",
        {"candidates": {}},
    )["candidates"] == {}
    assert not [item for item in state.list_resources() if item.resource_type == "design_evolution"]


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

    route = DesignThinkingRouteEngine(
        state,
        services=RouteRuntimeServices(),
        resolvers=resolvers,
        llm=DesignThinkingLLM(analyzer=analyzer),
        task_batch_size=8,
        source_chunk_messages=20,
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
    assert "workspace:workspace-b" in resource.access.read
    assert "workspace:workspace-a" not in resource.access.read
    assert state.read_generated_revision(resource.resource_id).revision == 2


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
    saved = state.read_generated_revision(resources[0].resource_id)
    assert saved is not None
    assert saved.revision == 1
    assert "后台异步治理" in saved.content
    generated_root = state.generated_resource_dir(resources[0].resource_id)
    assert {path.name for path in generated_root.iterdir()} == {"history.json", "latest.json", "latest.md"}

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

    adoption = route.storage.adoption(workspace.workspace_id)
    source = next(iter(adoption["sources"].values()))
    tasks = state.store.read_json(route.storage.tasks_path, {"tasks": {}})["tasks"].values()
    assert source["last_processed_cursor"] == 0
    assert any(item["status"] == "retryable" and "temporary_llm_failure" in item["last_error"] for item in tasks)
    assert any(
        processed.get("status") == "retryable" and processed["cursor_advanced"] is False
        for result in results
        for processed in result["processed_tasks"]
    )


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
    latest = state.read_generated_revision(resources[0].resource_id)
    adoption = route.storage.adoption(workspace.workspace_id)
    sources = list(adoption["sources"].values())
    history_source = next(item for item in sources if item["metadata"].get("source_kind") != "hook_inbox")
    inbox_source = next(item for item in sources if item["metadata"].get("source_kind") == "hook_inbox")
    assert [item["task"] for item in calls] == [
        "admit_persistent_design_objects",
        "maintain_bound_design_notes",
        "admit_persistent_design_objects",
        "maintain_bound_design_notes",
    ]
    assert len(resources) == 1
    assert latest.revision == 2
    assert history_source["bootstrap_end_cursor"] == 2
    assert history_source["last_processed_cursor"] == 2
    assert inbox_source["bootstrap_end_cursor"] == 0
    assert inbox_source["last_processed_cursor"] == 2
    assert inbox_source["processing_phase"] == "incremental"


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
    assert all(state.read_generated_revision(item.resource_id).revision == 1 for item in resources)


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

    adoption = route.storage.adoption(workspace.workspace_id)
    resources = [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    assert len(adoption["sources"]) == 2
    assert [item["task"] for item in calls] == ["admit_persistent_design_objects", "maintain_bound_design_notes"]
    assert len(resources) == 1
    assert state.read_generated_revision(resources[0].resource_id).revision == 1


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
    transcript = codex_root / "legacy.jsonl"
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

    adoption = route.storage.adoption(workspace.workspace_id)
    coverage = next(item for item in adoption["coverage"] if item["agent_name"] == "codex")
    assert adoption["history_lookback_days"] == 30
    assert adoption["history_window_start_at"]
    assert len(adoption["sources"]) == 2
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


def test_retryable_backfill_loses_priority_to_live_reconcile(tmp_path: Path) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    workspace = state.enable_workspace(workspace_path, workspace_id="workspace-a")
    storage = DesignThinkingRouteEngine(state).storage
    old_task = storage.enqueue(workspace.workspace_id, "backfill", "old", source_id="old", cursor_to=20, priority=45)
    claimed = storage.claim(workspace.workspace_id, 1)[0]
    assert claimed.task_id == old_task.task_id
    storage.retry(claimed, "temporary")
    live_task = storage.enqueue(workspace.workspace_id, "reconcile", "live", priority=125)

    next_claim = storage.claim(workspace.workspace_id, 1)[0]
    assert next_claim.task_id == live_task.task_id


def test_retryable_task_in_backoff_is_pending_but_not_immediately_runnable(tmp_path: Path) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    workspace = state.enable_workspace(workspace_path, workspace_id="workspace-a")
    storage = DesignThinkingRouteEngine(state).storage
    storage.enqueue(workspace.workspace_id, "backfill", "old", source_id="old", cursor_to=20, priority=45)
    claimed = storage.claim(workspace.workspace_id, 1)[0]

    storage.retry(claimed, "temporary")

    assert storage.pending_count(workspace.workspace_id) == 1
    assert storage.runnable_count(workspace.workspace_id) == 0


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

        def read_chunk(self, *args, **kwargs):
            return self.delegate.read_chunk(*args, **kwargs)

    counting = CountingResolvers(route.resolvers)
    route.resolvers = counting
    append_hook_inbox_messages(state, workspace, [("user", "当前讨论 AAA"), ("assistant", "先采用同步方案")])
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)
    append_hook_inbox_messages(state, workspace, [("user", "只调整 BBB"), ("assistant", "BBB 改为异步")])
    run_reconcile(route, identity, workspace, 2)

    adoption = route.storage.adoption(workspace.workspace_id)
    first_messages = [item["text"] for item in calls[0]["input_chunks"][0]["messages"]]
    second_messages = [item["text"] for item in calls[2]["input_chunks"][0]["messages"]]
    inbox_source = next(item for item in adoption["sources"].values() if item["metadata"].get("source_kind") == "hook_inbox")
    assert counting.inventory_calls == 1
    assert adoption["history_inventory_status"] == "closed"
    assert adoption["history_inventory_closed_at"]
    assert first_messages == ["当前讨论 AAA", "先采用同步方案"]
    assert second_messages == ["只调整 BBB", "BBB 改为异步"]
    assert inbox_source["bootstrap_end_cursor"] == 0
    assert inbox_source["last_processed_cursor"] == 4
    assert inbox_source["processing_phase"] == "incremental"


def test_hook_inbox_retention_prunes_old_rows_without_reusing_cursor(tmp_path: Path, monkeypatch) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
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
    published = []

    def analyzer(payload):
        result = note_output(payload)
        if payload["task"] == "admit_persistent_design_objects":
            result["objects"][0]["confidence"] = 0.4
        return result

    state, identity, workspace, route, codex_root, _ = route_fixture(tmp_path, analyzer)
    route.services = RouteRuntimeServices(publish_generated_revision_ids=lambda ids, _identity: published.extend(ids) or {"status": "ok"})
    write_codex_transcript(codex_root / "session.jsonl", Path(workspace.root_path), [("user", "也许做 AAA"), ("assistant", "还不确定")])
    route.run_event(workspace_event(identity, workspace), identity, workspace, state.get_policies())
    run_reconcile(route, identity, workspace, 2)

    candidates = state.store.read_json(state.paths.runtime_design_thinking / "candidates.json", {"candidates": {}})
    assert candidates["candidates"]
    assert not [item for item in state.list_resources() if item.resource_type == "design_evolution"]
    assert published == []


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
    assert resource.source.metadata["persistence_status"] == "local_only"
    assert state.read_generated_revision(resource.resource_id) is not None
    assert not state.paths.queue_design_publish.exists()
    assert not (state.paths.queue / "route-hints" / "design_thinking.jsonl").exists()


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
    restarted = DesignThinkingRouteEngine(
        restarted_state,
        services=RouteRuntimeServices(),
        resolvers=AgentHistoryResolverRegistry(
            codex_root=codex_root,
            claude_root=claude_root,
            cursor_root=tmp_path / "missing-cursor",
        ),
        llm=DesignThinkingLLM(analyzer=analyzer),
        task_batch_size=8,
        source_chunk_messages=20,
    )
    run_reconcile(restarted, identity, workspace, 3)
    resource = next(item for item in restarted_state.list_resources() if item.resource_type == "design_evolution")
    first_revision = restarted_state.read_generated_revision(resource.resource_id)
    run_reconcile(restarted, identity, workspace, 2)

    assert first_revision.revision == 1
    assert restarted_state.read_generated_revision(resource.resource_id).revision == 1


def test_generic_window_activity_producer_emits_long_silence_once_per_period(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_SECONDS", "60")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    workspace = sidecar.state.enable_workspace(workspace_path, workspace_id="workspace-a")
    sidecar.state.store.write_json(
        sidecar.paths.runtime / "window_activity.json",
        {
            "windows": {
                "window_hash": {
                    "window_id_hash": "window_hash",
                    "session_id_hash": "session_hash",
                    "workspace_id": workspace.workspace_id,
                    "agent_name": "codex",
                    "last_activity_at": "2000-01-01T00:00:00+00:00",
                    "active_operation_count": 0,
                }
            }
        },
    )
    captured = []

    class CaptureDispatcher:
        def dispatch(self, event, *_args):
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
