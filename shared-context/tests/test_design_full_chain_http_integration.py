from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from helpers import (
    call_mcp_tool,
    start_broker,
    stop_server,
    write_runtime_config,
)
from shared_context.central.generated_assets import (
    generated_command_payload_hash,
)
from shared_context.contracts.governance import AuthenticatedPrincipal
from shared_context.contracts.utils import now_iso, sha256_text, to_plain
from shared_context.plugin.conversation_sources import (
    AgentHistoryResolverRegistry,
)
from shared_context.plugin.sidecar import LocalSidecar


RAW_DESIGN_TRANSCRIPT_SENTINEL = "RAW_DESIGN_DIALOGUE_7C31"
CURRENT_SUMMARY = (
    "战斗系统当前采用事件驱动架构，将指令接收、规则判断和状态提交分层，"
    "避免业务模块直接交叉写入状态。"
)
EVOLUTION_SUMMARY = (
    "早期伤害结算模块同步直接写入多个状态；为隔离状态变更并保留可回放边界，"
    "后来改为命令流水线统一提交。"
)


class DeterministicDesignRouteLLM:
    def __init__(self) -> None:
        self.admission_payloads: list[dict[str, Any]] = []
        self.maintenance_payloads: list[dict[str, Any]] = []

    def admission(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.admission_payloads.append(payload)
        chunk = payload["input_chunks"][0]
        scopes = [
            item
            for item in payload["allowed_governed_scopes"]
            if item.get("scope_type") == "project"
            and item.get("current_workspace")
        ]
        assert scopes, payload["allowed_governed_scopes"]
        scope = next(
            (
                item
                for item in scopes
                if item.get("scope_id") == "design-workspace"
            ),
            scopes[0],
        )
        messages = list(chunk["messages"])
        assert {item["role"] for item in messages} == {"user", "assistant"}
        assert RAW_DESIGN_TRANSCRIPT_SENTINEL in json.dumps(
            messages,
            ensure_ascii=False,
        )
        source_ref = (
            f"source:{chunk['source_id']}:"
            f"{chunk['cursor_from']}:{chunk['cursor_to']}"
        )
        return {
            "decision": "formal_note_candidate",
            "confidence": 0.96,
            "reason": "当前项目中长期维护的上层技术系统设计。",
            "objects": [
                {
                    "binding_status": "bound",
                    "design_domain": "technology",
                    "object_kind": "system",
                    "object_level": "system",
                    "standalone_value": "high",
                    "parent_object_key": "",
                    "object_key": "battle-event-system",
                    "canonical_name": "战斗系统",
                    "aliases": ["战斗事件系统"],
                    "persistence_reason": "该系统会持续约束战斗功能和状态边界。",
                    "design_value_summary": CURRENT_SUMMARY,
                    "governed_scope_type": scope["scope_type"],
                    "governed_scope_id": scope["scope_id"],
                    "scope_relation": "current_scope",
                    "binding_basis": [
                        "explicit_scope_statement",
                        "stable_module_identity",
                    ],
                    "matched_resource_id": "",
                    "matched_candidate_id": "",
                    "binding_evidence_refs": [source_ref],
                    "artifact_refs": [],
                    "evidence_ranges": [
                        {
                            "source_id": chunk["source_id"],
                            "cursor_from": chunk["cursor_from"],
                            "cursor_to": chunk["cursor_to"],
                        }
                    ],
                    "missing_binding_evidence": "",
                    "rejection_reason": "",
                    "confidence": 0.96,
                }
            ],
        }

    def maintenance(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.maintenance_payloads.append(payload)
        chunk = payload["input_chunks"][0]
        admitted = payload["admitted_objects"][0]
        return {
            "notes": [
                {
                    "object_key": admitted["object_key"],
                    "subject": "战斗系统设计",
                    "matched_resource_id": admitted["matched_resource_id"],
                    "summary": CURRENT_SUMMARY,
                    "evolution_text": EVOLUTION_SUMMARY,
                    "artifact_refs": [],
                    "evidence_ranges": [
                        {
                            "source_id": chunk["source_id"],
                            "cursor_from": chunk["cursor_from"],
                            "cursor_to": chunk["cursor_to"],
                        }
                    ],
                    "tags": ["战斗系统", "事件驱动"],
                    "intents": ["当前方案", "设计原因", "模块改动原因"],
                    "module_terms": ["伤害结算模块", "命令流水线"],
                    "confidence": 0.95,
                }
            ]
        }


def write_verified_design_transcript(path: Path, workspace: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    timestamp = now_iso()
    epoch = int(
        datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
    )
    user_text = (
        "这是当前项目长期维护的战斗系统。当前采用事件驱动架构；"
        "伤害结算模块原来同步直接写状态，后来为了隔离状态变更改成命令流水线。"
        f"（{RAW_DESIGN_TRANSCRIPT_SENTINEL}）"
    )
    assistant_text = (
        "已确认当前项目的战斗系统边界：指令接收、规则判断、状态提交分层，"
        "伤害结算经命令流水线统一提交。"
    )
    rows = [
        {
            "timestamp": timestamp,
            "type": "session_meta",
            "payload": {"cwd": str(workspace)},
        },
        {
            "timestamp": timestamp,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": user_text}],
            },
        },
        {
            "timestamp": timestamp,
            "type": "event_msg",
            "payload": {
                "type": "task_started",
                "started_at": epoch,
                "turn_id": "turn-design-1",
            },
        },
        {
            "timestamp": timestamp,
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "completed_at": epoch,
                "turn_id": "turn-design-1",
                "last_agent_message": assistant_text,
            },
        },
    ]
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n",
        encoding="utf-8",
    )


def design_route_result(trigger_result: dict[str, Any]) -> dict[str, Any]:
    for trigger in trigger_result["results"]:
        route_results = trigger["dispatch_result"]["route_results"]
        for result in route_results:
            if result["route_scope"] == "design_thinking":
                return result
    raise AssertionError(trigger_result)


def mcp_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    from shared_context.mcp.server import build_mcp_server

    if name == "read_context_resource_tool":
        request = dict(arguments)
        if "exact_selector" in request:
            request["selector"] = request.pop("exact_selector")
        return call_mcp_tool("read_context", request)
    return call_mcp_tool(name, arguments, server=build_mcp_server(surface="all"))


def tree_text_hits(root: Path, needles: list[str]) -> list[str]:
    encoded = {needle: needle.encode("utf-8") for needle in needles}
    hits: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        payload = path.read_bytes()
        hits.extend(
            f"{path.relative_to(root)}:{label}"
            for label, value in encoded.items()
            if value in payload
        )
    return hits


def test_design_route_full_http_mcp_round_trip_is_exact_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "SHARED_CONTEXT_CENTRAL_LLM_POLL_SECONDS",
        "60",
    )
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_FAST_POLL_SECONDS", "60")
    route_llm = DeterministicDesignRouteLLM()
    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.llm.design_admission_json",
        route_llm.admission,
    )
    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.llm.design_note_maintenance_json",
        route_llm.maintenance,
    )
    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.llm.DesignThinkingLLM.triage_history_windows",
        lambda _self, windows: [
            {
                "binding_id": item["binding_id"],
                "preview_digest": item["preview_digest"],
                "decision": "relevant",
                "reason": "persistent combat-system design evolution",
            }
            for item in windows
        ],
    )

    central_decisions: list[dict[str, Any]] = []

    def central_design_decider(payload: dict[str, Any]) -> dict[str, Any]:
        central_decisions.append(deepcopy(payload))
        proposal = payload["proposal"]
        assert payload["current"] is None
        assert payload["candidates"] == []
        assert RAW_DESIGN_TRANSCRIPT_SENTINEL not in json.dumps(
            payload,
            ensure_ascii=False,
        )
        return {
            "decision": "new",
            "target_candidate_id": "",
            "merged_content": "",
            "normalized": {
                "title": "战斗系统设计",
                "description": "战斗系统的当前架构、设计原因和模块演进。",
                "summary": CURRENT_SUMMARY,
                "tags": ["战斗系统", "事件驱动"],
                "intents": ["当前方案", "设计原因", "模块改动原因"],
                "object_aliases": ["战斗事件系统"],
                "module_terms": ["伤害结算模块", "命令流水线"],
                "evolution_excerpt": EVOLUTION_SUMMARY,
            },
            "search_projection": {
                "subject": "战斗系统设计",
                "summary": CURRENT_SUMMARY,
                "evolution_excerpt": EVOLUTION_SUMMARY,
                "module_terms": ["伤害结算模块", "命令流水线"],
                "tags": ["战斗系统", "事件驱动"],
                "intents": ["当前方案", "设计原因", "模块改动原因"],
                "question_types": [
                    "current_solution",
                    "design_rationale",
                    "module_change_reason",
                ],
            },
            "stale_base_action": "conflict",
            "reason": (
                "该提案是授权项目范围内新的持久战斗系统设计对象；"
                f"正文长度 {len(proposal['proposed_content'])}。"
            ),
        }

    monkeypatch.setattr(
        "shared_context.central.design_canonical.central_design_canonical_json",
        central_design_decider,
    )

    central_team = tmp_path / "central-team"
    home_a = tmp_path / "pc-a-home"
    home_b = tmp_path / "pc-b-home"
    team_a = tmp_path / "pc-a-team"
    team_b = tmp_path / "pc-b-team"
    workspace_a = tmp_path / "pc-a-project"
    workspace_b = tmp_path / "pc-b-project"
    history_a = tmp_path / "pc-a-history"
    for workspace in (workspace_a, workspace_b):
        workspace.mkdir()
        (workspace / ".git").mkdir()
    transcript = history_a / "codex" / "design.jsonl"
    write_verified_design_transcript(transcript, workspace_a)

    broker = start_broker(central_team)
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    write_runtime_config(home_a, broker_url)
    write_runtime_config(home_b, broker_url)
    sidecar_a = LocalSidecar(home_a, team_a)
    sidecar_b = LocalSidecar(home_b, team_b)
    sidecar_a.conversation_runtime.resolvers = AgentHistoryResolverRegistry(
        codex_root=history_a / "codex",
        claude_root=history_a / "missing-claude",
        cursor_root=history_a / "missing-cursor",
    )
    sidecar_b.conversation_runtime.resolvers = AgentHistoryResolverRegistry(
        codex_root=tmp_path / "pc-b-history" / "missing-codex",
        claude_root=tmp_path / "pc-b-history" / "missing-claude",
        cursor_root=tmp_path / "pc-b-history" / "missing-cursor",
    )

    try:
        setup_a = sidecar_a.setup_workspace(
            str(workspace_a),
            user_id="gz1001",
            team_id="team-a",
            workspace_id="design-workspace",
            opened_by_agent="codex",
            confirmed_by_user=True,
        )
        setup_b = sidecar_b.setup_workspace(
            str(workspace_b),
            user_id="gz1001",
            team_id="team-a",
            workspace_id="design-workspace",
            opened_by_agent="codex",
            confirmed_by_user=True,
        )
        assert setup_a["status"] == "ready", setup_a
        assert setup_b["status"] == "ready", setup_b
        delivery_a = sidecar_a.drain_context_event_outbox_once(
            include_route_details=True,
        )
        sidecar_b.drain_context_event_outbox_once(
        )
        setup_design = next(
            item
            for item in delivery_a["results"][0]["dispatch_result"][
                "route_results"
            ]
            if item["route_scope"] == "design_thinking"
        )
        assert setup_design["source_event"]["action"] == "workspace_enabled"
        assert setup_design["route_action"] == (
            "mark_design_governance_candidate"
        )
        dialogue_profile = sidecar_a.conversation_runtime.projection_profiles[
            "design_thinking"
        ]
        assert dialogue_profile.message_mode == "verified_dialogue"
        assert dialogue_profile.preserve_message_roles is True
        identity_a = sidecar_a.state.require_identity()
        identity_b = sidecar_b.state.require_identity()
        assert identity_a.local_device_id != identity_b.local_device_id

        project = sidecar_a.create_public_project_view(
            str(workspace_a),
            project_id="design-workspace",
            display_name="Design E2E Project",
            confirmed_by_user=True,
        )
        assert project["status"] == "ok", project
        scope_sync_b = sidecar_b.governance_sync.sync_scopes(identity_b)
        assert scope_sync_b["status"] in {"updated", "unchanged"}, scope_sync_b

        triggered = sidecar_a.run_context_triggers(
            str(workspace_a),
            trigger_name="service_reconcile",
            force=True,
        )
        design_result = design_route_result(triggered)
        assert design_result["status"] == "ok", design_result
        assert design_result["processed_projections"] == []
        assert design_result["processing_deferred_to_durable_dispatcher"] is True
        design_route = next(
            route
            for route in sidecar_a.route_registry.durable_work_routes()
            if route.route_scope == "design_thinking"
        )
        durable = design_route.drain_due_work(
            identity_a,
            sidecar_a.state.find_workspace(
                workspace_id="design-workspace"
            ),
            sidecar_a.state.get_policies(),
        )
        assert len(durable["processed"]["projections"]) == 1, durable
        assert durable["processed"]["projections"][0]["status"] == "ok"
        assert len(route_llm.admission_payloads) == 1
        assert len(route_llm.maintenance_payloads) == 1

        notes = [
            item
            for item in sidecar_a.state.list_resources()
            if item.resource_type == "design_evolution"
        ]
        assert len(notes) == 1
        local_note = notes[0]
        local_revision = sidecar_a.local_generated_assets.read_local_head(
            "design_thinking",
            local_note.resource_id,
        )
        assert local_revision is not None
        assert CURRENT_SUMMARY in local_revision.content
        assert EVOLUTION_SUMMARY in local_revision.content
        assert RAW_DESIGN_TRANSCRIPT_SENTINEL not in local_revision.content
        pending = sidecar_a.generated_outboxes[
            "design_thinking"
        ].list_pending()
        assert len(pending) == 1
        proposal_json = json.dumps(to_plain(pending[0]), ensure_ascii=False)
        assert RAW_DESIGN_TRANSCRIPT_SENTINEL not in proposal_json
        assert str(workspace_a) not in proposal_json

        submitted = sidecar_a.governance_sync.sync_once(identity_a)
        assert submitted["status"] == "ok", submitted
        assert submitted["generated"]["design_thinking"]["submitted"] == 1

        processed = broker.governance_control_plane.process_once(
            limit_per_route=20,
        )
        proposal_status = broker.governance_control_plane.proposal_engine.get_status(
            AuthenticatedPrincipal.from_identity(identity_a),
            route_scope="design_thinking",
            proposal_id=pending[0].proposal_id,
            proposal_payload_hash=pending[0].proposal_payload_hash,
        )
        assert processed["generated"]["design_thinking"] == {
            "claimed": 1,
            "completed": 1,
            "quota_deferred": 0,
            "quota_released": 0,
            "retryable": 0,
            "failed": 0,
        }, proposal_status
        assert len(central_decisions) == 1

        receipt_sync = sidecar_a.governance_sync.sync_once(identity_a)
        assert receipt_sync["status"] == "ok", receipt_sync
        assert receipt_sync["generated"]["design_thinking"]["receipts"] == 1
        binding = sidecar_a.local_generated_assets.get_canonical_binding(
            "design_thinking",
            local_note.resource_id,
        )
        assert binding.binding_status == "bound"
        canonical_id = binding.canonical_resource_id
        assert canonical_id

        catalog_sync_b = sidecar_b.governance_sync.sync_once(identity_b)
        assert catalog_sync_b["status"] == "ok", catalog_sync_b
        assert catalog_sync_b["scopes"]["status"] in {"updated", "unchanged"}
        feed_state = sidecar_b.state.store.read_json(
            sidecar_b.generated_outboxes["design_thinking"].sync_root
            / "change-feed.json",
            {},
        )
        assert int(feed_state["cursor"]) >= 1

        monkeypatch.setenv("SHARED_CONTEXT_HOME", str(home_b))
        monkeypatch.setenv("SHARED_CONTEXT_TEAM_HOME", str(team_b))
        soul_questions = (
            "当前战斗系统方案是什么？",
            "战斗系统为什么这样设计？",
            "战斗系统的伤害结算模块为什么改动？",
        )
        selected_selector: dict[str, Any] | None = None
        for question in soul_questions:
            searched = mcp_call(
                "recommend_context_resources_tool",
                {
                    "query": question,
                    "scope": "workspace",
                    "workspace_path": str(workspace_b),
                    "limit": 10,
                },
            )
            selected = next(
                (
                    item
                    for item in searched["resources"]
                    if item["resource_id"] == canonical_id
                ),
                None,
            )
            assert selected is not None, json.dumps(
                searched,
                ensure_ascii=False,
                indent=2,
            )
            selector = dict(selected["exact_selector"])
            assert selector["plane"] == "generated"
            assert selector["canonical_revision"] == 1
            assert selector["scope_ref"] == local_note.source.metadata[
                "governed_scope_ref"
            ]
            assert selector["grant_id"]
            selected_selector = selector

            summary = mcp_call(
                "read_context_resource_tool",
                {
                    "resource_id": canonical_id,
                    "operation": "summary",
                    "workspace_path": str(workspace_b),
                    "exact_selector": selector,
                },
            )
            searched_slice = mcp_call(
                "read_context_resource_tool",
                {
                    "resource_id": canonical_id,
                    "operation": "search",
                    "query": question,
                    "workspace_path": str(workspace_b),
                    "exact_selector": selector,
                },
            )
            full_text = mcp_call(
                "read_context_resource_tool",
                {
                    "resource_id": canonical_id,
                    "operation": "full_text",
                    "workspace_path": str(workspace_b),
                    "exact_selector": selector,
                },
            )
            packed = mcp_call(
                "get_context_pack_tool",
                {
                    "resource_ids": [canonical_id],
                    "task": question,
                    "load_mode": "full_text",
                    "scope": "workspace",
                    "workspace_path": str(workspace_b),
                    "activation": "confirmed_by_user",
                    "exact_selectors": [selector],
                },
            )
            for exact in (summary, searched_slice, full_text):
                assert exact["status"] == "readable_now", exact
                assert exact["source_boundary"] == (
                    "canonical_generated_revision"
                )
                assert RAW_DESIGN_TRANSCRIPT_SENTINEL not in exact["content"]
                identity_material = {
                    "canonical_object_key": "battle-event-system",
                    "canonical_name": "战斗系统",
                    "governed_aliases": ["战斗事件系统"],
                    "governed_scope_ref": selector["scope_ref"],
                }
                assert exact["design_identity_projection"] == {
                    "schema": "design_identity_projection.v1",
                    "authority_basis": (
                        "exact_selected_governed_manifest"
                    ),
                    "resource_id": canonical_id,
                    "resource_kind": "design_evolution",
                    **identity_material,
                    "identity_digest": sha256_text(
                        json.dumps(
                            identity_material,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    ),
                    "exact_selector_digest": sha256_text(
                        json.dumps(
                            selector,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    ),
                }
            assert CURRENT_SUMMARY in summary["content"]
            assert (
                CURRENT_SUMMARY in searched_slice["content"]
                or EVOLUTION_SUMMARY in searched_slice["content"]
            )
            assert CURRENT_SUMMARY in full_text["content"]
            assert EVOLUTION_SUMMARY in full_text["content"]
            assert packed["loaded_resources"][0]["resource_id"] == canonical_id
            assert RAW_DESIGN_TRANSCRIPT_SENTINEL not in packed["pack"]

        assert selected_selector is not None
        stale_selector = deepcopy(selected_selector)
        stale_selector["canonical_revision"] += 1
        stale_selector["content_digest"] = sha256_text("stale-design")
        stale = mcp_call(
            "read_context_resource_tool",
            {
                "resource_id": canonical_id,
                "operation": "summary",
                "workspace_path": str(workspace_b),
                "exact_selector": stale_selector,
            },
        )
        assert stale["status"] == "stale", stale
        assert not stale.get("content")
        assert "design_identity_projection" not in stale

        repository = broker.governance_control_plane.generated_repository
        central_manifest = repository.get_manifest(canonical_id)
        central_heads = repository.get_heads(canonical_id)
        assert central_manifest is not None
        assert central_heads is not None
        revoke = {
            "command_id": "design-e2e-revoke",
            "route_scope": "design_thinking",
            "canonical_resource_id": canonical_id,
            "operation": "revoke",
            "expected_head_generation": int(central_heads["generation"]),
            "expected_lifecycle_epoch": int(
                central_manifest["lifecycle_epoch"]
            ),
            "exact_canonical_revision": int(
                selected_selector["canonical_revision"]
            ),
            "exact_canonical_content_hash": str(
                selected_selector["content_digest"]
            ),
        }
        revoke["command_payload_hash"] = generated_command_payload_hash(
            revoke
        )
        revoked = repository.apply_control_transition(
            AuthenticatedPrincipal.from_identity(identity_a),
            revoke,
        )
        assert revoked["outcome"] == "completed"

        after_revoke_search = mcp_call(
            "recommend_context_resources_tool",
            {
                "query": soul_questions[0],
                "scope": "workspace",
                "workspace_path": str(workspace_b),
                "limit": 10,
            },
        )
        assert canonical_id not in {
            item["resource_id"]
            for item in after_revoke_search["resources"]
        }
        revoked_read = mcp_call(
            "read_context_resource_tool",
            {
                "resource_id": canonical_id,
                "operation": "full_text",
                "workspace_path": str(workspace_b),
                "exact_selector": selected_selector,
            },
        )
        assert revoked_read["status"] != "readable_now", revoked_read
        assert not revoked_read.get("content")
        assert "design_identity_projection" not in revoked_read

        assert tree_text_hits(
            central_team,
            [
                RAW_DESIGN_TRANSCRIPT_SENTINEL,
                str(workspace_a),
                workspace_a.as_posix(),
                json.dumps(str(workspace_a), ensure_ascii=False)[1:-1],
            ],
        ) == []
    finally:
        stop_server(broker)
