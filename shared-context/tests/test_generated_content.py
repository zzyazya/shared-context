from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from helpers import start_broker, stop_server

from shared_context.central.broker import TeamBroker
from shared_context.central.registry import build_search_query_plan, stable_canonical_design_resource_id
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    GeneratedContentRevision,
    Identity,
    ResourceManifest,
    ResourceSource,
    WorkspaceRecord,
)
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.state import LocalState
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.central_client import HttpTeamBrokerClient


def generated_manifest(owner: Identity, content: str, shared: bool = False) -> ResourceManifest:
    principals = [f"user:{owner.user_id}"]
    if shared:
        principals.append("workspace:workspace-a")
    return ResourceManifest(
        resource_id="res_design_a",
        resource_type="design_evolution",
        title="AAA 方案",
        owner_user_id=owner.user_id,
        space="workspace" if shared else "personal",
        workspace_id="workspace-a",
        visibility="workspace" if shared else "private",
        source=ResourceSource(
            source_type="generated_route_asset",
            last_known_hash=sha256_text(content),
            metadata={
                "route_scope": "design_thinking",
                "module_terms": ["BBB"],
                "design_domain": "technology",
                "object_kind": "system",
                "design_object_key": "aaa-system",
                "canonical_name": "AAA 系统",
                "object_aliases": ["AAA"],
                "governed_scope_type": "project",
                "governed_scope_id": "workspace-a",
                "binding_status": "bound",
                "binding_evidence_hashes": ["binding-hash"],
                "source_workspace_ids": ["workspace-a"],
            },
        ),
        content_strategy=ContentStrategy(
            mode="snapshot_authorized",
            snapshot_policy="full_snapshot",
            max_bytes=262144,
            allowed_load_modes=["summary", "search", "line_range", "full_text"],
        ),
        access=AccessPolicy(
            discover=principals,
            read=principals,
            publish_state="shared" if shared else "private",
        ),
        content_index=ContentIndex(summary="AAA 当前使用异步治理。", tags=["AAA", "BBB"], intents=["设计原因"]),
        status="shared" if shared else "private",
    )


def generated_revision(content: str, number: int = 1, parent: int = 0, base_hash: str = "") -> GeneratedContentRevision:
    return GeneratedContentRevision(
        resource_id="res_design_a",
        revision=number,
        parent_revision=parent,
        base_content_hash=base_hash,
        content=content,
        content_hash=sha256_text(content),
        source_hashes=[f"source-{number}"],
        artifact_refs=["docs/aaa.md"],
        coverage={"codex": "complete"},
    )


def mark_design_proposal(manifest: ResourceManifest, proposal_id: str = "proposal-test") -> ResourceManifest:
    manifest.source.metadata.update(
        {
            "object_level": manifest.source.metadata.get("object_level") or "system",
            "standalone_value": "high",
            "submission_mode": "design_change_proposal",
            "proposal_schema_version": "design_change_proposal.v1",
            "proposal_id": proposal_id,
            "artifact_members": list(manifest.source.metadata.get("artifact_members", [])),
        }
    )
    return manifest


def persist_canonical(
    broker: TeamBroker,
    manifest: ResourceManifest,
    revision: GeneratedContentRevision,
    owner: Identity,
) -> dict:
    manifest.source.metadata.update(
        {
            "canonical_state": True,
            "submission_mode": "central_canonical_revision",
            "object_level": manifest.source.metadata.get("object_level") or "system",
            "standalone_value": "high",
        }
    )
    return broker.registry.upsert_generated_resource(manifest, revision, owner)


def test_local_generated_revisions_are_durable_and_cache_independent(tmp_path: Path) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    first_text = "# AAA\n\n## 当前摘要\n\n第一版。\n\n## 演进过程\n\n从同步开始。\n"
    first = generated_revision(first_text)
    stored = state.persist_generated_revision(first)
    second_text = first_text.replace("第一版", "第二版").replace("从同步开始", "从同步改为异步，因为同步会阻塞")
    second = generated_revision(second_text, 2, 1, first.content_hash)
    state.persist_generated_revision(second)
    third_text = second_text.replace("第二版", "第三版")
    third = generated_revision(third_text, 3, 2, second.content_hash)
    state.persist_generated_revision(third)

    (state.paths.cache / "throwaway").mkdir(parents=True)
    shutil.rmtree(state.paths.cache)

    assert stored["status"] == "stored"
    assert state.read_generated_revision("res_design_a", 1) is None
    assert state.read_generated_revision("res_design_a", 2).content == second_text
    assert state.read_generated_revision("res_design_a").content == third_text
    root = state.generated_resource_dir("res_design_a")
    assert {path.name for path in root.iterdir()} == {
        "history.json",
        "latest.json",
        "latest.md",
        "previous.json",
        "previous.md",
    }
    history = json.loads((root / "history.json").read_text(encoding="utf-8"))
    assert [item["revision"] for item in history["entries"]] == [1, 2, 3]
    assert history["full_historical_bodies_stored"] is False


def test_central_rejects_unbound_design_candidate_even_with_generated_body(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner-device", team_id="team-a")
    content = "# 未绑定对象\n\n## 当前摘要\n\n候选。\n\n## 演进过程\n\n候选演进。\n"
    manifest = mark_design_proposal(generated_manifest(owner, content))
    manifest.source.metadata["binding_status"] = "unbound"

    result = broker.publish_generated_resource(manifest, generated_revision(content), owner)

    assert result["status"] == "conflict"
    assert result["reason"] == "generated_design_object_must_be_bound"
    assert broker.registry.find_resource(manifest.resource_id) is None


def test_central_rejects_legacy_direct_design_note_publish(tmp_path: Path) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner-device", team_id="team-a")
    content = "# AAA\n\n## 当前摘要\n\n旧直发。\n\n## 演进过程\n\n不再接受。\n"
    manifest = generated_manifest(owner, content)

    result = broker.publish_generated_resource(manifest, generated_revision(content), owner)

    assert result["status"] == "conflict"
    assert result["reason"] == "design_change_proposal_mode_required"
    assert broker.registry.find_resource(manifest.resource_id) is None


def test_central_merges_cross_agent_design_proposals_into_one_canonical_note(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "1")
    monkeypatch.setattr(
        "shared_context.central.registry.central_steward_json",
        lambda *_args, **_kwargs: {
            "summary": "中央 canonical AIMC2 设计对象。",
            "tags": ["AIMC2"],
            "intents": ["当前方案", "设计原因"],
            "view_route": "projects",
            "reason": "这是项目内的上层技术框架。",
            "confidence": 0.95,
            "maintenance_actions": [],
        },
    )
    decisions = []

    def govern(payload):
        current = payload["current_canonical"]
        if payload["proposal"]["proposal_id"] == "proposal-conflict":
            decisions.append("conflict")
            return {
                "decision": "conflict",
                "reason": "新窗口要求同步覆盖，与当前异步边界冲突。",
                "confidence": 0.94,
                "canonical_name": current["canonical_name"],
                "matched_canonical_resource_id": "",
                "object_key": current["object_key"],
                "object_level": "framework",
                "summary": "",
                "evolution_text": "",
                "artifact_members": payload["allowed_artifact_members"],
                "conflict_summary": "同步覆盖与当前异步 Effect 回写互斥。",
            }
        related = [item for item in payload["related_canonical_candidates"] if item]
        matched = related[0] if not current and related else None
        merging = bool(current or matched)
        decisions.append("merge" if merging else "create")
        return {
            "decision": "merge" if merging else "create",
            "reason": "不同 Agent 的变化属于同一 AIMC2 上层框架。",
            "confidence": 0.96,
            "canonical_name": "AIMC2 局面态势与能力路由框架",
            "matched_canonical_resource_id": matched["resource_id"] if matched else "",
            "object_key": (current or matched or {"object_key": "aimc2-framework"})["object_key"],
            "object_level": "framework",
            "summary": "当前统一局面态势、能力路由与 Effect 回写。" if merging else "当前统一局面态势与能力路由。",
            "evolution_text": (
                "Codex 先形成局面态势框架；Cursor 后续补充 Effect 统一回写边界。"
                if merging
                else "Codex 首先形成局面态势与能力路由边界。"
            ),
            "artifact_members": payload["allowed_artifact_members"],
            "conflict_summary": "",
        }

    monkeypatch.setattr("shared_context.central.registry.central_design_proposal_json", govern)
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "device-a", team_id="team-a")

    def proposal(
        resource_id: str,
        proposal_id: str,
        content: str,
        relative_path: str,
        object_key: str,
    ) -> tuple[ResourceManifest, GeneratedContentRevision]:
        manifest = generated_manifest(owner, content, shared=True)
        manifest.resource_id = resource_id
        manifest.source.last_known_hash = sha256_text(content)
        manifest.source.metadata.update(
                {
                    "design_object_key": object_key,
                    "canonical_name": "AIMC2 局面态势与能力路由框架",
                    "object_level": "framework",
                "standalone_value": "high",
                "submission_mode": "design_change_proposal",
                "proposal_schema_version": "design_change_proposal.v1",
                "proposal_id": proposal_id,
                "artifact_members": [
                    {
                        "relative_path": relative_path,
                        "content_hash": f"sha256:{proposal_id}",
                        "title": Path(relative_path).stem,
                        "document_role": "subsystem_spec",
                        "module_terms": ["AIMC2"],
                    }
                ],
            }
        )
        revision = GeneratedContentRevision(
            resource_id=resource_id,
            revision=1,
            content=content,
            content_hash=sha256_text(content),
            source_hashes=[f"source:{proposal_id}"],
            artifact_refs=[relative_path],
            coverage={"agent": "codex" if proposal_id == "proposal-codex" else "cursor"},
        )
        return manifest, revision

    first = proposal(
        "res_local_codex_draft",
        "proposal-codex",
        "# AIMC2\n\n## 当前摘要\n\n局面态势与能力路由。\n\n## 演进过程\n\n首次形成框架。\n",
        "docs/AIMC2框架方案.md",
        "aimc2-framework",
    )
    second = proposal(
        "res_local_cursor_draft",
        "proposal-cursor",
        "# AIMC2\n\n## 当前摘要\n\n增加 Effect 回写。\n\n## 演进过程\n\n补充跨模块边界。\n",
        "docs/AIMC2-Effect回写方案.md",
        "aimc2-ability-routing",
    )
    conflicting = proposal(
        "res_local_claude_draft",
        "proposal-conflict",
        "# AIMC2\n\n## 当前摘要\n\n改回同步覆盖。\n\n## 演进过程\n\n与当前异步边界冲突。\n",
        "docs/AIMC2-同步覆盖候选.md",
        "aimc2-framework",
    )
    first[0].source.metadata["module_terms"] = ["局面态势"]
    second[0].source.metadata["module_terms"] = ["Effect 回写"]
    conflicting[0].source.metadata["module_terms"] = ["同步覆盖"]

    assert broker.publish_generated_resource(*first, owner)["publish_action"] == "proposal_queued"
    first_run = broker.registry.run_maintenance_jobs(limit=10)
    assert broker.publish_generated_resource(*second, owner)["publish_action"] == "proposal_queued"
    second_run = broker.registry.run_maintenance_jobs(limit=10)
    assert broker.publish_generated_resource(*conflicting, owner)["publish_action"] == "proposal_queued"
    conflict_run = broker.registry.run_maintenance_jobs(limit=10)

    canonical = [
        item
        for item in broker.registry.list_resources(include_revoked=False)
        if item.resource_type == "design_evolution" and item.source.metadata.get("canonical_state") is True
    ]
    assert decisions == ["create", "merge", "conflict"]
    assert len(canonical) == 1
    latest = broker.registry.read_generated_revision(canonical[0].resource_id)
    assert latest.revision == 2
    assert "Cursor 后续补充 Effect" in latest.content
    assert {item["relative_path"] for item in canonical[0].source.metadata["artifact_members"]} == {
        "docs/AIMC2框架方案.md",
        "docs/AIMC2-Effect回写方案.md",
    }
    assert set(canonical[0].source.metadata["module_terms"]) == {"局面态势", "Effect 回写", "AIMC2"}
    assert first_run["processed"][0]["decision"] == "create"
    assert second_run["processed"][0]["decision"] == "merge"
    assert conflict_run["processed"][0]["decision"] == "conflict"
    assert conflict_run["processed"][0]["status"] == "proposed"
    assert broker.registry.read_generated_revision(canonical[0].resource_id).revision == 2
    proposal_dir = tmp_path / "team" / "proposals" / "design-thinking"
    assert {path.name for path in proposal_dir.glob("*.json")} == {"proposal-conflict.json", "receipts.json"}
    receipts = json.loads((proposal_dir / "receipts.json").read_text(encoding="utf-8"))
    assert set(receipts["receipts"]) == {"proposal-codex", "proposal-cursor"}
    assert receipts["terminal_proposal_content_stored"] is False


def test_central_noop_proposal_keeps_revision_and_compact_receipt(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")

    def govern(payload):
        current = payload["current_canonical"]
        if current and payload["proposal"]["proposal_id"] == "proposal-exact-content":
            return {
                "decision": "merge",
                "reason": "正文无需变化，但补充受治理 Artifact member。",
                "confidence": 0.98,
                "canonical_name": current["canonical_name"],
                "matched_canonical_resource_id": "",
                "object_key": current["object_key"],
                "object_level": "system",
                "summary": current["summary"],
                "evolution_text": current["evolution_text"],
                "artifact_members": payload["allowed_artifact_members"],
                "conflict_summary": "",
            }
        if current:
            return {
                "decision": "noop",
                "reason": "当前 canonical 已经完整吸收该证据。",
                "confidence": 0.98,
                "canonical_name": current["canonical_name"],
                "matched_canonical_resource_id": "",
                "object_key": current["object_key"],
                "object_level": "system",
                "summary": "",
                "evolution_text": "",
                "artifact_members": [],
                "conflict_summary": "",
            }
        return {
            "decision": "create",
            "reason": "建立 AAA canonical。",
            "confidence": 0.98,
            "canonical_name": "AAA 系统",
            "matched_canonical_resource_id": "",
            "object_key": payload["proposal"]["object_key"],
            "object_level": "system",
            "summary": "AAA 当前方案。",
            "evolution_text": "AAA 从同步演进为异步。",
            "artifact_members": [],
            "conflict_summary": "",
        }

    monkeypatch.setattr("shared_context.central.registry.central_design_proposal_json", govern)
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "device-a", team_id="team-a")
    first_text = "# AAA\n\n## 当前摘要\n\n当前方案。\n\n## 演进过程\n\n同步改异步。\n"
    repeated_text = first_text.replace("同步改异步", "再次确认同步改异步")
    first_manifest = mark_design_proposal(generated_manifest(owner, first_text), proposal_id="proposal-create")
    repeated_manifest = mark_design_proposal(generated_manifest(owner, repeated_text), proposal_id="proposal-noop")
    exact_manifest = mark_design_proposal(generated_manifest(owner, repeated_text), proposal_id="proposal-exact-content")
    exact_manifest.source.metadata["artifact_members"] = [
        {
            "relative_path": "docs/AAA补充方案.md",
            "content_hash": "sha256:member",
            "title": "AAA 补充方案",
            "document_role": "subsystem_spec",
            "module_terms": ["AAA"],
        }
    ]

    broker.publish_generated_resource(first_manifest, generated_revision(first_text), owner)
    first_run = broker.registry.run_maintenance_jobs(limit=10)
    broker.publish_generated_resource(repeated_manifest, generated_revision(repeated_text), owner)
    second_run = broker.registry.run_maintenance_jobs(limit=10)
    broker.publish_generated_resource(exact_manifest, generated_revision(repeated_text), owner)
    third_run = broker.registry.run_maintenance_jobs(limit=10)

    canonical = next(
        item
        for item in broker.registry.list_resources(include_revoked=False)
        if item.resource_type == "design_evolution" and item.source.metadata.get("canonical_state") is True
    )
    assert next(item for item in first_run["processed"] if item.get("proposal_id") == "proposal-create")["decision"] == "create"
    assert next(item for item in second_run["processed"] if item.get("proposal_id") == "proposal-noop")["decision"] == "noop"
    assert next(item for item in third_run["processed"] if item.get("proposal_id") == "proposal-exact-content")["decision"] == "noop"
    assert broker.registry.read_generated_revision(canonical.resource_id).revision == 1
    refreshed = broker.registry.find_resource(canonical.resource_id)
    assert refreshed.source.metadata["artifact_members"][0]["relative_path"] == "docs/AAA补充方案.md"
    assert broker.publish_generated_resource(repeated_manifest, generated_revision(repeated_text), owner)["publish_action"] == "proposal_noop"
    proposal_dir = tmp_path / "team" / "proposals" / "design-thinking"
    assert {path.name for path in proposal_dir.glob("*.json")} == {"receipts.json"}
    receipts = json.loads((proposal_dir / "receipts.json").read_text(encoding="utf-8"))["receipts"]
    assert receipts["proposal-noop"]["decision"] == "noop"
    assert receipts["proposal-exact-content"]["decision"] == "noop"


def test_related_canonical_candidates_do_not_cross_private_and_shared_permission_dimensions(tmp_path: Path) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner_a = Identity("owner-a", "device-a", team_id="team-a")
    owner_b = Identity("owner-b", "device-b", team_id="team-a")
    content = "# AAA\n\n## 当前摘要\n\n当前方案。\n\n## 演进过程\n\n逐步形成。\n"

    private = generated_manifest(owner_a, content)
    private.resource_id = "res_private_owner_a"
    private.source.metadata["canonical_state"] = True
    shared = generated_manifest(owner_a, content, shared=True)
    shared.resource_id = "res_shared_project"
    shared.source.metadata["canonical_state"] = True
    broker.store.write_json(broker.paths.team_resources / f"{private.resource_id}.json", private)
    broker.store.write_json(broker.paths.team_resources / f"{shared.resource_id}.json", shared)

    proposal_metadata = generated_manifest(owner_b, content).source.metadata
    owner_b_private = broker.registry._related_canonical_design_resources(
        proposal_metadata,
        owner_user_id=owner_b.user_id,
        shared=False,
    )
    owner_a_private = broker.registry._related_canonical_design_resources(
        proposal_metadata,
        owner_user_id=owner_a.user_id,
        shared=False,
    )
    project_shared = broker.registry._related_canonical_design_resources(
        proposal_metadata,
        owner_user_id=owner_b.user_id,
        shared=True,
    )

    assert owner_b_private == []
    assert [item.resource_id for item in owner_a_private] == [private.resource_id]
    assert [item.resource_id for item in project_shared] == [shared.resource_id]


def test_current_design_plan_is_not_misclassified_as_rationale_and_uses_fast_path(monkeypatch, tmp_path: Path) -> None:
    workspace = WorkspaceRecord("workspace-a", str(tmp_path), "workspace-a")
    plan = build_search_query_plan(
        "AIMC2当前完整的技术框架设计方案是怎么样的？",
        workspace,
        [],
        {},
    )
    assert "current_solution" in plan["question_types"]
    assert "design_rationale" not in plan["question_types"]
    assert all(term == term.strip() for term in plan["terms"])

    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner-device", team_id="team-a")
    content = "# AIMC2\n\n## 当前摘要\n\n当前技术框架。\n\n## 演进过程\n\n形成统一路由。\n"
    manifest = generated_manifest(owner, content, shared=True)
    manifest.title = "AIMC2 局面态势与能力路由框架"
    manifest.source.metadata.update(
        {
            "design_object_key": "aimc2-framework",
            "canonical_name": "AIMC2 局面态势与能力路由框架",
            "object_aliases": ["AIMC2 技术框架"],
            "object_level": "framework",
            "standalone_value": "high",
        }
    )
    persist_canonical(broker, manifest, generated_revision(content), owner)

    def should_not_call(*_args, **_kwargs):
        raise AssertionError("exact current solution query must not wait for design LLM")

    monkeypatch.setattr("shared_context.central.registry.central_design_search_json", should_not_call)
    result = broker.registry.search_resources(
        owner,
        workspace=workspace,
        query="AIMC2当前完整的技术框架设计方案是怎么样的？",
        limit=5,
    )

    assert result["resources"][0]["resource_id"] == "res_design_a"
    assert result["design_evolution_judgment"]["engineering_exact_match"] is True


def test_design_semantic_cache_survives_unrelated_catalog_generation(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner-device", team_id="team-a")
    workspace = WorkspaceRecord("workspace-a", str(tmp_path), "workspace-a")
    content = "# AAA\n\n## 当前摘要\n\n当前走异步。\n\n## 演进过程\n\nBBB 因阻塞从同步改为异步。\n"
    manifest = generated_manifest(owner, content, shared=True)
    manifest.source.metadata.update({"evolution_excerpt": "BBB 因阻塞从同步改为异步。", "revision": 1})
    persist_canonical(broker, manifest, generated_revision(content), owner)
    calls = []

    def judge(_query, _query_plan, candidates):
        calls.append([item["resource_id"] for item in candidates])
        return {"resource_ids": [candidates[0]["resource_id"]], "reason": "命中 AAA 原因。", "candidate_reasons": {}}

    monkeypatch.setattr("shared_context.central.registry.central_design_search_json", judge)
    first = broker.registry.search_resources(owner, workspace=workspace, query="AAA 为什么改成异步？", limit=5)

    unrelated = ResourceManifest(
        resource_id="res_unrelated_rule",
        resource_type="cursor_rule",
        title="不相关代码规则",
        owner_user_id=owner.user_id,
        workspace_id="workspace-a",
        space="workspace",
        visibility="workspace",
        source=ResourceSource(source_type="local_file", relative_path="rules/code.mdc", last_known_hash="sha256:rule"),
        content_strategy=ContentStrategy(mode="reference_only", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=[f"user:{owner.user_id}", "workspace:workspace-a"], read=[f"user:{owner.user_id}"], publish_state="shared"),
        content_index=ContentIndex(summary="只约束代码格式，与设计方案无关。", tags=["代码规则"], intents=["代码格式"]),
        status="shared",
    )
    broker.registry.store.write_json(tmp_path / "team" / "resources" / "res_unrelated_rule.json", unrelated)
    broker.registry.rebuild_indexes()
    second = broker.registry.search_resources(owner, workspace=workspace, query="AAA 为什么改成异步？", limit=5)

    assert len(calls) == 1
    assert first["design_evolution_judgment"]["semantic_cache"] == "miss"
    assert second["design_evolution_judgment"]["semantic_cache"] == "hit"


def test_central_generated_revision_progression_acl_and_reads(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner-device", team_id="team-a")
    teammate = Identity("gz1002", "teammate-device", team_id="team-a")
    workspace = WorkspaceRecord("workspace-a", str(tmp_path), "workspace-a")
    first_text = "# AAA\n\n## 当前摘要\n\n当前走异步。\n\n## 演进过程\n\nBBB 因阻塞问题从同步改为异步。\n"
    first = generated_revision(first_text)
    manifest = generated_manifest(owner, first_text, shared=False)

    published = persist_canonical(broker, manifest, first, owner)
    idempotent = persist_canonical(broker, manifest, first, owner)
    owner_full = broker.read_generated_content("res_design_a", owner)
    owner_search = broker.read_generated_content_slice("res_design_a", owner, operation="search", query="BBB")
    owner_lines = broker.read_generated_content_slice("res_design_a", owner, operation="line_range", start_line=1, line_count=3)
    forbidden = broker.read_generated_content("res_design_a", teammate)

    assert published["status"] == "ok"
    assert idempotent["publish_action"] == "noop"
    assert owner_full.status == "readable_now"
    assert owner_full.content == first_text
    assert owner_full.source_boundary == "central_generated_content"
    assert owner_search["match_count"] == 1
    assert owner_lines["line_count"] == 3
    assert forbidden.status == "needs_permission"
    assert broker.list_generated_revisions("res_design_a", owner)["latest_revision"] == 1

    second_text = first_text.replace("当前走异步", "当前走后台异步")
    second = generated_revision(second_text, 2, 1, first.content_hash)
    manifest.source.last_known_hash = second.content_hash
    assert persist_canonical(broker, manifest, second, owner)["status"] == "ok"
    assert broker.read_generated_content("res_design_a", owner, revision=1).content == first_text
    assert broker.read_generated_content("res_design_a", owner, revision=2).content == second_text

    conflicting = generated_revision(second_text + "冲突", 2, 1, first.content_hash)
    manifest.source.last_known_hash = conflicting.content_hash
    with pytest.raises(ValueError, match="generated_revision_conflict"):
        persist_canonical(broker, manifest, conflicting, owner)
    out_of_order = generated_revision(first_text, 1)
    manifest.source.last_known_hash = out_of_order.content_hash
    with pytest.raises(ValueError, match="generated_revision_out_of_order"):
        persist_canonical(broker, manifest, out_of_order, owner)
    bad_parent = generated_revision(second_text + "第三版", 3, 1, first.content_hash)
    manifest.source.last_known_hash = bad_parent.content_hash
    with pytest.raises(ValueError, match="generated_revision_parent_mismatch"):
        persist_canonical(broker, manifest, bad_parent, owner)

    shared_manifest = generated_manifest(owner, second_text, shared=True)
    shared_manifest.source.last_known_hash = second.content_hash
    shared = persist_canonical(broker, shared_manifest, second, owner)
    assert shared["status"] == "ok"
    assert broker.read_generated_content("res_design_a", teammate, workspace=workspace).status == "readable_now"

    third_text = second_text.replace("后台异步", "受控后台异步")
    third = generated_revision(third_text, 3, 2, second.content_hash)
    shared_manifest.source.last_known_hash = third.content_hash
    persist_canonical(broker, shared_manifest, third, owner)
    central_root = broker.paths.team_generated_resources / "res_design_a"
    assert broker.read_generated_content("res_design_a", owner, revision=1).status == "missing"
    assert broker.read_generated_content("res_design_a", owner, revision=2).content == second_text
    assert broker.read_generated_content("res_design_a", owner).content == third_text
    assert [item["revision"] for item in broker.registry.list_generated_revisions("res_design_a")] == [2, 3]
    assert {path.name for path in central_root.iterdir()} == {
        "history.json",
        "latest.json",
        "latest.md",
        "previous.json",
        "previous.md",
    }


def test_generated_search_index_has_design_question_types_and_no_full_body(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner-device", team_id="team-a")
    text = "# AAA\n\n## 当前摘要\n\n当前方案。\n\n## 演进过程\n\nUNIQUE_FULL_EVOLUTION_BODY BBB 因延迟而拆分。\n"
    manifest = generated_manifest(owner, text)
    manifest.source.metadata.update({"evolution_excerpt": "BBB 因延迟而拆分。", "module_terms": ["BBB"], "revision": 1})
    persist_canonical(broker, manifest, generated_revision(text), owner)

    docs = []
    for path in (tmp_path / "team" / "indexes" / "search" / "docs").glob("*.jsonl"):
        docs.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line)
    design = next(item for item in docs if item["resource_id"] == "res_design_a")

    assert {"current_solution", "design_rationale", "module_change_reason"}.issubset(design["question_types"])
    assert design["module_terms"] == ["BBB"]
    assert design["design_domain"] == "technology"
    assert design["design_object_key"] == "aaa-system"
    assert design["governed_scope_id"] == "workspace-a"
    assert "UNIQUE_FULL_EVOLUTION_BODY" not in json.dumps(docs, ensure_ascii=False)


def test_local_generated_revision_rejects_conflict_and_parent_mismatch(tmp_path: Path) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    first = generated_revision("first")
    state.persist_generated_revision(first)
    with pytest.raises(ValueError, match="generated_revision_conflict"):
        state.persist_generated_revision(generated_revision("different", 1))
    with pytest.raises(ValueError, match="generated_revision_parent_mismatch"):
        state.persist_generated_revision(generated_revision("second", 2, 0, ""))


def test_share_disabled_still_owner_private_persists_but_upload_disabled_is_local_only(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    owner = sidecar.state.register_identity("gz1001", team_id="team-a")
    content = "# AAA\n\n## 当前摘要\n\n当前方案。\n\n## 演进过程\n\n因为延迟改为异步。\n"
    resource = mark_design_proposal(generated_manifest(owner, content, shared=True))
    revision = generated_revision(content)
    sidecar.state.persist_generated_revision(revision)
    sidecar.state.upsert_resource(resource)

    class CaptureTeam:
        def __init__(self):
            self.calls = []

        def health(self):
            return {"status": "ok"}

        def publish_generated_resource(self, published, saved, actor):
            self.calls.append((published, saved, actor))
            return {
                "status": "ok",
                "resource_id": published.resource_id,
                "publish_action": "proposal_queued",
                "persistence_status": "proposal_submitted",
                "proposal_id": "proposal-test",
            }

    team = CaptureTeam()
    sidecar.team = team
    policies = sidecar.state.get_policies()
    policies.share_enabled = False
    policies.upload_enabled = True
    sidecar.state.save_policies(policies)
    persisted = sidecar._auto_publish_generated_revisions([resource.resource_id], owner)

    assert persisted["status"] == "ok"
    central_resource = team.calls[0][0]
    assert central_resource.visibility == "private"
    assert central_resource.status == "private"
    assert central_resource.access.discover == ["user:gz1001"]
    assert central_resource.content_strategy.mode == "snapshot_authorized"
    assert sidecar.state.find_resource(resource.resource_id).source.metadata["persistence_status"] == "proposal_submitted"

    policies.upload_enabled = False
    sidecar.state.save_policies(policies)
    local_only = sidecar._auto_publish_generated_revisions([resource.resource_id], owner)
    assert local_only["reason"] == "generated_content_upload_disabled"
    assert len(team.calls) == 1
    assert sidecar.state.find_resource(resource.resource_id).source.metadata["persistence_status"] == "local_only"


def test_owner_reads_local_generated_content_even_when_central_is_offline(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    owner = sidecar.state.register_identity("gz1001", team_id="team-a")
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    sidecar.state.enable_workspace(workspace_path, workspace_id="workspace-a")
    content = "# AAA\n\n## 当前摘要\n\n当前方案。\n\n## 演进过程\n\nBBB 因延迟改为异步。\n"
    resource = mark_design_proposal(generated_manifest(owner, content))
    sidecar.state.persist_generated_revision(generated_revision(content))
    sidecar.state.upsert_resource(resource)

    full = sidecar.read_context_resource(resource.resource_id, operation="full_text", workspace_path=str(workspace_path))
    searched = sidecar.read_context_resource(resource.resource_id, operation="search", query="BBB", workspace_path=str(workspace_path))

    assert full["status"] == "readable_now"
    assert full["content"] == content
    assert full["source_boundary"] == "local_durable_generated_content"
    assert searched["match_count"] == 1


def test_new_device_restores_only_latest_central_snapshot(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "new-device", tmp_path / "team")
    owner = sidecar.state.register_identity("gz1001", team_id="team-a")
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    workspace = sidecar.state.enable_workspace(workspace_path, workspace_id="workspace-a")
    first_text = "# AAA\n\n## 当前摘要\n\n第一版。\n\n## 演进过程\n\n同步。\n"
    second_text = "# AAA\n\n## 当前摘要\n\n第二版。\n\n## 演进过程\n\n因延迟改为异步。\n"
    first = generated_revision(first_text)
    second = generated_revision(second_text, 2, 1, first.content_hash)
    resource = generated_manifest(owner, second_text)
    resource.source.metadata.update(
        {
            "revision": 2,
            "parent_revision": 1,
            "base_content_hash": first.content_hash,
            "canonical_state": True,
            "submission_mode": "central_canonical_revision",
        }
    )
    resource.source.last_known_hash = second.content_hash

    class RestoreTeam:
        def search_resources(self, *_args, **_kwargs):
            return {"status": "ok", "resources": [{"resource_id": resource.resource_id}]}

        def get_resource(self, *_args, **_kwargs):
            return resource

        def list_generated_revisions(self, *_args, **_kwargs):
            raise AssertionError("latest_snapshot_restore_must_not_list_revision_chain")

        def read_generated_content(self, _resource_id, _identity, revision=0, **_kwargs):
            from shared_context.contracts.models import ReadResult

            assert revision == 0
            return ReadResult("readable_now", second.resource_id, content=second.content, content_hash=second.content_hash, loaded_mode="full_text")

    sidecar.team = RestoreTeam()
    restored = sidecar._recover_generated_resources(owner, workspace)

    assert restored["status"] == "ok"
    assert restored["restored"][0]["revision"] == 2
    assert sidecar.state.read_generated_revision(resource.resource_id, 1) is None
    assert sidecar.state.read_generated_revision(resource.resource_id).content == second_text
    assert sidecar.state.find_resource(resource.resource_id).source.metadata["persistence_status"] == "centrally_persisted"


def test_design_search_llm_only_receives_prefiltered_candidate_and_bounded_snippets(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    captured = {}

    def fake_design_search(query, query_plan, candidates):
        captured.update({"query": query, "query_plan": query_plan, "candidates": candidates})
        return {
            "resource_ids": [candidates[0]["resource_id"]],
            "reason": "候选直接包含 BBB 改动原因",
            "candidate_reasons": {candidates[0]["resource_id"]: "BBB 延迟原因匹配"},
        }

    monkeypatch.setattr("shared_context.central.registry.central_design_search_json", fake_design_search)
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner-device", team_id="team-a")
    text = "# AAA\n\n## 当前摘要\n\n当前方案。\n\n## 演进过程\n\nBBB 模块因为同步分类延迟而拆分快速发布与后台治理。\n\n其他不相关演进。\n"
    manifest = generated_manifest(owner, text)
    manifest.source.metadata.update({"evolution_excerpt": "BBB 因延迟拆分。", "module_terms": ["BBB"], "revision": 1})
    persist_canonical(broker, manifest, generated_revision(text), owner)

    result = broker.search_resources(owner, query="当前 AAA 方案中的 BBB 模块为什么要改动", rerank="on")

    assert result["resources"][0]["resource_id"] == "res_design_a"
    assert result["design_evolution_judgment"]["status"] == "used"
    assert len(captured["candidates"]) == 1
    assert captured["candidates"][0]["resource_id"] == "res_design_a"
    assert len(captured["candidates"][0]["evolution_snippets"]) <= 4
    assert "BBB" in json.dumps(captured["candidates"][0]["evolution_snippets"], ensure_ascii=False)
    assert "locator" not in json.dumps(captured, ensure_ascii=False)


def test_three_product_questions_recall_design_note_with_correct_query_plan(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")

    def fake_design_search(_query, _query_plan, candidates):
        return {"resource_ids": [candidates[0]["resource_id"]], "reason": "matched", "candidate_reasons": {}}

    monkeypatch.setattr("shared_context.central.registry.central_design_search_json", fake_design_search)
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner-device", team_id="team-a")
    text = "# AAA\n\n## 当前摘要\n\n当前采用异步治理。\n\n## 演进过程\n\nBBB 模块由于同步阻塞改为快速发布与后台治理。\n"
    manifest = generated_manifest(owner, text)
    manifest.source.metadata.update({"evolution_excerpt": "BBB 因同步阻塞改动。", "module_terms": ["BBB"], "revision": 1})
    persist_canonical(broker, manifest, generated_revision(text), owner)

    questions = {
        "当前AAA方案是怎么样的": "current_solution",
        "当前AAA方案是为什么这么设计": "design_rationale",
        "当前AAA方案中的BBB模块为什么要改动": "module_change_reason",
    }
    for query, expected_type in questions.items():
        result = broker.search_resources(owner, query=query, rerank="on")
        assert result["resources"][0]["resource_id"] == "res_design_a"
        assert expected_type in result["query_plan"]["question_types"]
        assert result["design_evolution_judgment"]["status"] == "used"


def test_design_query_skips_generic_rerank_and_uses_specialized_judgment(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")

    def generic_rerank_must_not_run(*_args, **_kwargs):
        pytest.fail("design query must not call the heterogeneous generic reranker")

    def fake_design_search(_query, _query_plan, candidates):
        design = next(item for item in candidates if item["resource_id"] == "res_design_a")
        return {"resource_ids": [design["resource_id"]], "reason": "matched", "candidate_reasons": {}}

    monkeypatch.setattr("shared_context.central.registry.central_search_rerank_json", generic_rerank_must_not_run)
    monkeypatch.setattr("shared_context.central.registry.central_design_search_json", fake_design_search)
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner-device", team_id="team-a")
    text = "# AAA\n\n## 当前摘要\n\n当前采用无感蒸馏。\n\n## 演进过程\n\n从人工提交改为后台提取。\n"
    persist_canonical(broker, generated_manifest(owner, text), generated_revision(text), owner)
    skill = ResourceManifest(
        resource_id="res_skill_a",
        resource_type="codex_skill",
        title="团队技能工具",
        owner_user_id=owner.user_id,
        workspace_id="workspace-a",
        space="workspace",
        visibility="workspace",
        source=ResourceSource(source_type="owner_local_file", locator="owner-local", relative_path="skills/team/SKILL.md"),
        content_strategy=ContentStrategy(mode="reference_only", snapshot_policy="none"),
        access=AccessPolicy(discover=["user:gz1001"], read=["user:gz1001"], publish_state="private"),
        content_index=ContentIndex(summary="团队技能方案工具。", tags=["团队技能", "方案"], intents=["能力复用"]),
    )
    broker.publish_resource(skill, owner)

    result = broker.search_resources(owner, query="当前 AAA 方案是怎么样的", rerank="on")

    assert result["resources"][0]["resource_id"] == "res_design_a"
    assert result["rerank"] == {"status": "skipped", "reason": "design_query_uses_specialized_judgment"}
    assert result["design_evolution_judgment"]["status"] == "used"


def test_generated_content_http_api_round_trip(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    monkeypatch.setattr(
        "shared_context.central.registry.central_design_proposal_json",
        lambda payload: {
            "decision": "create",
            "reason": "形成 AAA canonical Note。",
            "confidence": 0.95,
            "canonical_name": "AAA 系统",
            "matched_canonical_resource_id": "",
            "object_key": payload["proposal"]["object_key"],
            "object_level": "system",
            "summary": "当前方案。",
            "evolution_text": "BBB 因延迟改动。",
            "artifact_members": payload["allowed_artifact_members"],
            "conflict_summary": "",
        },
    )
    server = start_broker(tmp_path / "team", token="broker-token")
    client = HttpTeamBrokerClient(f"http://127.0.0.1:{server.server_port}", "broker-token")
    owner = Identity("gz1001", "owner-device", team_id="team-a")
    text = "# AAA\n\n## 当前摘要\n\n当前方案。\n\n## 演进过程\n\nBBB 因延迟改动。\n"
    canonical_id = stable_canonical_design_resource_id(
        owner_user_id=owner.user_id,
        governed_scope_type="project",
        governed_scope_id="workspace-a",
        design_domain="technology",
        object_key="aaa-system",
        shared=False,
    )
    try:
        proposal = mark_design_proposal(generated_manifest(owner, text), proposal_id="proposal-http")
        published = client.publish_generated_resource(proposal, generated_revision(text), owner)
        client.run_maintenance_jobs(limit=10)
        full = client.read_generated_content(canonical_id, owner)
        searched = client.read_generated_content_slice(canonical_id, owner, operation="search", query="BBB")
        revisions = client.list_generated_revisions(canonical_id, owner)
    finally:
        stop_server(server)

    assert published["status"] == "ok"
    assert full.status == "readable_now"
    assert "当前方案。" in full.content
    assert "BBB 因延迟改动。" in full.content
    assert searched["match_count"] == 1
    assert revisions["latest_revision"] == 1


def test_design_search_never_fetches_evolution_snippets_without_read_permission(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    captured = {}

    def fake_design_search(_query, _query_plan, candidates):
        captured["candidates"] = candidates
        return {"resource_ids": [candidates[0]["resource_id"]], "reason": "summary only", "candidate_reasons": {}}

    monkeypatch.setattr("shared_context.central.registry.central_design_search_json", fake_design_search)
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner-device", team_id="team-a")
    teammate = Identity("gz1002", "reader-device", team_id="team-a")
    text = "# AAA\n\n## 当前摘要\n\n当前方案。\n\n## 演进过程\n\nPRIVATE_BBB_REASON。\n"
    manifest = generated_manifest(owner, text)
    manifest.access.discover = ["team:team-a"]
    manifest.access.read = ["user:gz1001"]
    manifest.source.metadata.update({"evolution_excerpt": "仅有公开摘要级线索。", "module_terms": ["BBB"]})
    persist_canonical(broker, manifest, generated_revision(text), owner)

    result = broker.search_resources(teammate, query="当前 AAA 方案中的 BBB 模块为什么改动", rerank="on")

    assert result["resources"][0]["access_status"] == "needs_permission"
    assert captured["candidates"][0]["content_readable"] is False
    assert captured["candidates"][0]["evolution_snippets"] == []
    assert "PRIVATE_BBB_REASON" not in json.dumps(captured, ensure_ascii=False)


def test_generated_revision_retry_repairs_partial_body_writes(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    content = "# AAA\n\n## 当前摘要\n\n当前方案。\n\n## 演进过程\n\n异步。\n"
    revision = generated_revision(content)

    state = LocalState(tmp_path / "home", tmp_path / "team-local")
    state.persist_generated_revision(revision)
    root = state.generated_resource_dir(revision.resource_id)
    (root / "latest.md").unlink()
    repaired = state.persist_generated_revision(revision)
    assert repaired["status"] == "repaired"
    assert state.read_generated_revision(revision.resource_id, 1).content == content

    owner = Identity("gz1001", "owner-device", team_id="team-a")
    broker = TeamBroker(tmp_path / "team-central")
    manifest = generated_manifest(owner, content)
    persist_canonical(broker, manifest, revision, owner)
    central_root = broker.paths.team_generated_resources / revision.resource_id
    (central_root / "latest.md").unlink()
    central_repaired = persist_canonical(broker, manifest, revision, owner)
    assert central_repaired["status"] == "ok"
    assert broker.read_generated_content(revision.resource_id, owner, revision=1).content == content
