from __future__ import annotations

import ast
import hashlib
import json
import threading
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from helpers import make_project, start_broker, stop_server, write_runtime_config
from shared_context.central.feedback_store import CentralFeedbackStore
from shared_context.contracts.artifact_access import artifact_read_grant_directive_digest
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
)
from shared_context.contracts.hybrid_search import (
    expand_query_terms,
    hybrid_rerank_candidates,
    hybrid_text_score,
)
from shared_context.contracts.models import ContextEvent
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text
from shared_context.mcp.server import (
    build_mcp_server,
    tool_discovery_descriptions,
    tool_discovery_schemas,
    validate_mcp_tool_arguments,
)
from shared_context.mcp.session_state import AssistSessionStore
from shared_context.mcp.surface import (
    CONSUMER_MCP_TOOL_NAMES,
    LEGACY_CONSUMER_MCP_TOOL_NAMES,
    MCP_SURFACE_ALL,
    MCP_SURFACE_CONSUMER,
    MCP_SURFACE_LEGACY,
    resolve_mcp_surface,
)
from shared_context.mcp.tools_v2 import V2_TOOL_NAMES, build_v2_tools
from shared_context.plugin.artifact_registry.local import (
    ArtifactObservation,
    ArtifactPrincipal,
    ArtifactRouteClaim,
    ArtifactVersion,
    LocalArtifactRegistry,
)
from shared_context.plugin.extraction.engine import ProjectContextAssetExtractionEngine
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.sidecar_brief import build_module_onboarding_brief
from shared_context.plugin.sidecar_maintenance import resolve_claimed_history_triage
from shared_context.plugin.unified_history_triage import UnifiedHistoryTriageCache


def test_mcp_v2_surface_size_and_discovery() -> None:
    assert resolve_mcp_surface("") == MCP_SURFACE_CONSUMER
    assert resolve_mcp_surface("legacy") == MCP_SURFACE_LEGACY
    assert resolve_mcp_surface("all") == MCP_SURFACE_ALL
    assert CONSUMER_MCP_TOOL_NAMES == V2_TOOL_NAMES
    assert len(CONSUMER_MCP_TOOL_NAMES) == 10
    assert len(LEGACY_CONSUMER_MCP_TOOL_NAMES) == 31

    srv_v2 = build_mcp_server("consumer")
    srv_legacy = build_mcp_server("legacy")
    srv_all = build_mcp_server("all")
    assert srv_v2 is not None and srv_legacy is not None and srv_all is not None

    descs = tool_discovery_descriptions()
    schemas = tool_discovery_schemas()

    v2_chars = sum(
        len(name)
        + len(descs[name])
        + len(json.dumps(schemas[name], ensure_ascii=False, separators=(",", ":")))
        for name in CONSUMER_MCP_TOOL_NAMES
    )
    legacy_chars = sum(
        len(name)
        + len(descs[name])
        + len(json.dumps(schemas[name], ensure_ascii=False, separators=(",", ":")))
        for name in LEGACY_CONSUMER_MCP_TOOL_NAMES
    )
    total_v2 = v2_chars + len(srv_v2.instructions)
    total_legacy = legacy_chars + len(srv_legacy.instructions)

    assert total_v2 < 12_000, f"MCP v2 metadata too large: {total_v2}"
    assert total_v2 < total_legacy * 0.15, f"Expected >85% reduction, got {total_v2} vs {total_legacy}"

    # Verify flat schema validation accepts simple v2 calls cleanly
    validate_mcp_tool_arguments(
        "consult_context",
        {"goal": "检查战斗技能冷却规则", "domains": ["project_rules", "design_history"]},
    )
    validate_mcp_tool_arguments(
        "get_module_brief",
        {"workspace_path": ".", "module_or_topic": "combat", "max_tokens": 2000},
    )


def test_mcp_v2_consult_context_manages_tickets_and_auto_verify(tmp_path: Path) -> None:
    recorded_payloads: list[dict[str, Any]] = []

    class FakeSidecar:
        state = SimpleNamespace(get_identity=lambda: SimpleNamespace(user_id="gz1001"))

        def assist_checkpoint(self, payload: dict[str, Any]) -> dict[str, Any]:
            recorded_payloads.append(payload)
            rev = int(payload.get("expected_task_revision") or 0) + 1
            tid = payload.get("task_id") or "task_auto_001"
            gen = int(payload.get("task_generation") or 0) or 1
            return {
                "status": "ok",
                "task_id": tid,
                "task_generation": gen,
                "task_revision": rev,
                "checkpoint_type": payload["checkpoint_type"],
                "next_checkpoint_directive": {"directive_nonce": f"nonce_{rev}"},
                "consumption_envelopes": [],
                "active_modes": [],
            }

    store = AssistSessionStore()
    registry, _, _, _ = build_v2_tools(lambda: FakeSidecar(), session_store=store)
    consult = registry["consult_context"]

    # First call: no ticket -> plan
    r1 = consult(goal="查询认证方案设计演进", workspace_path=str(tmp_path), domains=["design_history"])
    assert r1["status"] == "ok"
    assert recorded_payloads[0]["checkpoint_type"] == "plan"
    assert recorded_payloads[0]["task_id"] == ""
    assert recorded_payloads[0]["consumption_request"]["subject_mode"] == "broad"

    # Second call in same session: automatically upgrades to replan with cached ticket!
    r2 = consult(goal="继续看登录超时策略", workspace_path=str(tmp_path), domains=["design_history"])
    assert r2["status"] == "ok"
    assert recorded_payloads[1]["checkpoint_type"] == "replan"
    assert recorded_payloads[1]["task_id"] == "task_auto_001"
    assert recorded_payloads[1]["expected_task_revision"] == 1
    assert recorded_payloads[1]["directive_nonce"] == "nonce_1"

    # Fresh verify without existing ticket: automatically executes plan -> verify!
    recorded_payloads.clear()
    r3 = consult(
        goal="确认已完成重试机制并补充单测",
        workspace_path=str(tmp_path),
        mode="verify",
        completion_claims=["已实现重试退避并跑通单元测试"],
        fresh=True,
    )
    assert r3["status"] == "ok"
    assert len(recorded_payloads) == 2
    assert recorded_payloads[0]["checkpoint_type"] == "plan"
    assert recorded_payloads[0]["completion_claims"] == []
    assert recorded_payloads[1]["checkpoint_type"] == "verify"
    assert recorded_payloads[1]["task_id"] == "task_auto_001"
    assert recorded_payloads[1]["expected_task_revision"] == 1
    assert recorded_payloads[1]["completion_claims"] == ["已实现重试退避并跑通单元测试"]


def test_get_module_brief_aggregates_all_four_routes(tmp_path: Path) -> None:
    class FakeSidecar:
        state = SimpleNamespace(get_identity=lambda: SimpleNamespace(user_id="gz1001"))

        def recommend_context_resources_for_assist(self, **_: Any) -> dict[str, Any]:
            return {
                "status": "ok",
                "recommendations": [
                    {
                        "resource_id": "rule_01",
                        "title": "战斗技能表规范",
                        "resource_type": "project_rule",
                        "summary": "所有技能冷却必须配置毫秒单位",
                        "score": 8.5,
                    },
                    {
                        "resource_id": "design_01",
                        "title": "连招输入缓冲演进",
                        "resource_type": "design_evolution",
                        "summary": "由 80ms 固定窗口改为按动作前摇动态缓冲",
                        "score": 9.1,
                    },
                ],
            }

        def search_playbooks(self, **_: Any) -> dict[str, Any]:
            return {
                "status": "ok",
                "results": [
                    {
                        "id": "pb_combat_01",
                        "owner_user_id": "gz1002",
                        "owner_name": "张三",
                        "title": "战斗手感帧级排查清单",
                        "kind": "workflow",
                        "status": "confirmed",
                        "tools_used": ["unityMCP:manage_animation"],
                        "skills_used": ["combat-frame-debug"],
                        "summary": "先录 60fps 输入帧再比对状态机切换点",
                    }
                ],
            }

    brief = build_module_onboarding_brief(
        FakeSidecar(),
        workspace_path=str(tmp_path),
        module_or_topic="战斗连招",
        include_methods=True,
        max_tokens=2000,
    )
    assert brief["status"] == "ok"
    assert brief["counts"] == {
        "rules": 1,
        "design_decisions": 1,
        "playbooks": 1,
        "team_methods": 1,
    }
    md = brief["brief_markdown"]
    assert "战斗技能表规范" in md
    assert "连招输入缓冲演进" in md
    assert "战斗手感帧级排查清单" in md


def test_hybrid_search_covers_embedded_cjk_terms_without_retokenizing(monkeypatch):
    from shared_context.contracts import hybrid_search

    original = hybrid_search._extract_raw_tokens
    seen = []

    def record(text):
        seen.append(text)
        return original(text)

    monkeypatch.setattr(hybrid_search, "_extract_raw_tokens", record)
    documents = ["处理当前环境变量的覆盖顺序", "音效调整"]
    scores = hybrid_search.score_hybrid_similarity("配置表", documents, use_embedding=False)
    assert scores[0] > scores[1]
    assert seen == ["配置表", *documents]


def test_hybrid_search_synonym_recall_and_feedback_weighting(tmp_path: Path) -> None:
    # Zero shared characters between Chinese query and English technical doc!
    zh_query = "登录鉴权令牌会话"
    en_auth_doc = "OAuth JWT authentication middleware and session token validation"
    en_audio_doc = "Wwise sound bank audio mixing bus guidelines"

    assert "auth" in expand_query_terms(zh_query) or "token" in expand_query_terms(zh_query)
    auth_score = hybrid_text_score(zh_query, en_auth_doc)
    audio_score = hybrid_text_score(zh_query, en_audio_doc)
    assert auth_score >= 0.45
    assert auth_score > audio_score + 0.35

    # Feedback store boosts helpful/pinned and demotes outdated/archived
    fb = CentralFeedbackStore(tmp_path / "feedback.sqlite3")
    fb.record_vote(team_id="team-a", user_id="gz1001", resource_id="res_fresh", vote="helpful")
    fb.record_vote(team_id="team-a", user_id="gz1002", resource_id="res_fresh", vote="helpful")
    fb.record_vote(team_id="team-a", user_id="gz1001", resource_id="res_stale", vote="outdated")
    fb.set_curation(team_id="team-a", actor_user_id="gz1001", resource_id="res_stale", archived=True)

    signals = fb.get_signals("team-a", ["res_fresh", "res_stale"], viewer_user_id="gz1001")
    assert signals["res_fresh"]["helpful"] == 2
    assert signals["res_fresh"]["viewer_vote"] == "helpful"
    assert signals["res_stale"]["outdated"] == 1
    assert signals["res_stale"]["archived"] is True

    candidates = [
        {"resource_id": "res_stale", "text": en_auth_doc, "score": 5.0},
        {"resource_id": "res_fresh", "text": en_auth_doc, "score": 4.0},
    ]
    ranked = hybrid_rerank_candidates(
        zh_query,
        candidates,
        text_fn=lambda item: item["text"],
        sparse_score_fn=lambda item: item["score"],
        feedback_multiplier_fn=lambda item: fb.score_multiplier(signals.get(item["resource_id"])),
    )
    assert ranked[0][2]["resource_id"] == "res_fresh"
    assert ranked[0][0] > ranked[1][0] * 2.0


def test_sidecar_triage_only_shares_equivalent_claimed_material(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_TRIAGE_CHEAP_GATE", "1")
    monkeypatch.setenv("SHARED_CONTEXT_UNIFIED_HISTORY_TRIAGE", "1")

    calls = []

    def fake_triage(payload):
        calls.append(payload)
        item, = payload["windows"]
        assert "lease_token" not in item
        return {"results": [{
            "binding_id": item["binding_id"], "preview_digest": item["preview_digest"],
            "design_thinking": "relevant", "user_distillation": "uncertain",
            "public_project_work_progress": "rejected", "reason": "arch_change",
        }]}

    monkeypatch.setattr(
        "shared_context.plugin.unified_history_triage.request_unified_history_triage_json", fake_triage
    )
    cache = UnifiedHistoryTriageCache()
    preview = {
        "source_ref_id": "src_arch", "triage_kind": "design_evolution",
        "role_counts": {"user": 1}, "first_turns": [{"cursor": 1, "role": "user", "text": "改用本地缓存"}],
    }
    design = {
        "binding_id": "design", "preview_digest": "first", "preview": preview, "source_generation": 1,
    }
    assert resolve_claimed_history_triage("design_thinking", [design], cache=cache) == ({}, [design])
    assert not calls
    design["lease_token"] = "private"
    first, remaining = resolve_claimed_history_triage("design_thinking", [design], cache=cache)
    assert not remaining and first["design"]["decision"] == "relevant"
    # Second call with identical claimed material hits the cache (0 additional LLM calls!)
    second, remaining2 = resolve_claimed_history_triage("design_thinking", [design], cache=cache)
    assert not remaining2 and second["design"]["decision"] == "relevant"
    assert len(calls) == 1


def test_reset_orphan_grant_auto_rebinds_by_digest(tmp_path: Path) -> None:
    paths = ContextPaths(root=tmp_path / "home", team_root=tmp_path / "team")
    paths.ensure()
    registry = LocalArtifactRegistry(paths.runtime / "artifact-registry")

    doc_file = tmp_path / "workspace" / "docs" / "combat.md"
    doc_file.parent.mkdir(parents=True, exist_ok=True)
    content = "# Combat Rules\nCooldown unit is milliseconds.\n"
    doc_file.write_text(content, encoding="utf-8")
    digest = sha256_text(content)

    # Simulate fresh local registry after reset_local_state (new local_artifact_id!)
    handle = registry.resolve_or_register(
        ArtifactObservation(
            principal=ArtifactPrincipal(user_id="gz1001", endpoint_id="ep_01"),
            resolver_kind="workspace_relative",
            source_namespace_id="ws_01",
            locator=str(doc_file),
            binding_display="docs/combat.md",
            source_kind="local_file",
        ),
        ArtifactVersion(
            full_content_digest=digest,
            bytes_hashed=len(content.encode("utf-8")),
            file_size=len(content.encode("utf-8")),
            mtime_ns=doc_file.stat().st_mtime_ns,
            stable_read_proof=sha256_text("proof-1"),
            file_identity_key=sha256_text("dev:ino:1"),
        ),
        ArtifactRouteClaim(
            route_scope="project_context_assets",
            claim_type="project_context_rule",
            metadata={"title": "Combat Rules"},
        ),
    )
    assert registry.get_record("lart_old_before_reset") is None

    # Central sends an install grant referencing old local_artifact_id & old artifact_view_id
    rebound = registry.rebind_orphan_grant_record(
        expected_full_content_digest=digest,
        canonical_resource_id="cart_001",
        canonical_view_id="cview_001",
        canonical_view_revision=1,
        artifact_view_id="aview_old_001",
        artifact_view_revision=1,
        route_scope="project_context_assets",
        governed_scope_ref="project:proj_01",
        source_binding_id="sbind_001",
        source_binding_revision=1,
        canonical_record_revision=1,
    )
    assert rebound is not None
    record, active_binding_id = rebound
    assert record["local_artifact_id"] == handle.local_artifact_id
    assert active_binding_id == handle.binding_id

    directive_digest = artifact_read_grant_directive_digest(
        grant_id="grant_001",
        grant_revision=1,
        canonical_resource_id="cart_001",
        canonical_view_id="cview_001",
        canonical_view_revision=1,
        artifact_view_id="aview_old_001",
        expected_artifact_view_revision=1,
        route_scope="project_context_assets",
        governed_scope_ref="project:proj_01",
        source_binding_id="sbind_001",
        expected_source_binding_revision=1,
        expected_local_record_revision=handle.record_revision,
        expected_full_content_digest=digest,
        owner_endpoint_id="ep_01",
        scope_ref="project:proj_01",
        acl_version=1,
        scope_lifecycle_epoch=1,
        operations=["summary", "full_text"],
    )
    installed = registry.install_scope_read_grant(
        handle,
        grant_id="grant_001",
        grant_revision=1,
        canonical_resource_id="cart_001",
        canonical_view_id="cview_001",
        canonical_view_revision=1,
        artifact_view_id="aview_old_001",
        artifact_view_revision=1,
        route_scope="project_context_assets",
        governed_scope_ref="project:proj_01",
        source_binding_id="sbind_001",
        source_binding_revision=1,
        scope_ref="project:proj_01",
        acl_version=1,
        scope_lifecycle_epoch=1,
        operations=["summary", "full_text"],
        directive_digest=directive_digest,
        command_id="cmd_rebind_001",
        command_payload_hash=directive_digest,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    assert installed["grant_id"] == "grant_001"
    activated = registry.activate_scope_read_grant(
        grant_id="grant_001",
        grant_revision=1,
        canonical_resource_id="cart_001",
        canonical_view_id="cview_001",
        canonical_view_revision=1,
        artifact_view_id="aview_old_001",
        artifact_view_revision=1,
        route_scope="project_context_assets",
        governed_scope_ref="project:proj_01",
        directive_digest=directive_digest,
    )
    assert activated["grant_id"] == "grant_001"
    assert str(activated.get("installation_proof_digest", "")).startswith("sha256:")
    active_grant = registry.get_active_scope_read_grant(
        "aview_old_001",
        governed_scope_ref="project:proj_01",
        acl_version=1,
        scope_lifecycle_epoch=1,
        required_operations=["summary", "full_text"],
    )
    assert active_grant is not None and active_grant["grant_id"] == "grant_001"


def test_method_action_requires_displayed_revision_and_current_grant(tmp_path):
    from shared_context.central.playbooks import CentralPlaybooksService
    from shared_context.central.web_mutations import handle_web_method_action
    from shared_context.contracts.http_server import HttpConflictError

    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    playbooks = CentralPlaybooksService(paths, scope_directory=directory)
    owner = AuthenticatedPrincipal(user_id="gz1001", team_id="team-a", endpoint_id="ep-1")
    created = playbooks.upsert(
        owner,
        {
            "title": "依赖质量门检查流程",
            "summary": "先约束依赖，再设置质量门",
            "kind": "workflow",
            "visibility": "team",
            "body": "## 步骤\n1. 约束依赖\n2. 设置质量门\n",
        },
    )
    pb_id = created["playbook_id"]
    rev1 = int(created["playbook"]["revision"])

    def submit(action, **overrides):
        return handle_web_method_action(
            owner,
            {"playbook_id": pb_id, "action": action, **overrides},
            governance=SimpleNamespace(playbooks=playbooks),
        )

    with pytest.raises(HttpConflictError):
        submit("revoke", expected_revision=rev1 + 1)
    confirmed = submit("confirm", expected_revision=rev1)
    assert confirmed["playbook"]["status"] == "confirmed"
    rev2 = int(confirmed["playbook"]["revision"])
    revoked = submit("revoke", expected_revision=rev2)
    assert revoked["playbook"]["status"] == "archived"


def test_generic_feedback_checks_resource_acl_before_saving_mixed_actions(tmp_path, monkeypatch):
    from shared_context.central.broker import TeamBroker
    from test_generic_acl_search_v6 import _resource

    server = start_broker(tmp_path / "team")
    resource = _resource("workflow_shared", owner_user_id="gz1001", discover=["user:gz1002"], quality=0.8)
    monkeypatch.setattr(TeamBroker, "find_resource", lambda self, rid: resource if rid == resource.resource_id else None)

    def feedback(user_id, **changes):
        return server.route_post("/web/feedback", {
            "_authenticated_principal": {"team_id": "team-a", "user_id": user_id, "endpoint_id": "test"},
            "resource_id": resource.resource_id, **changes,
        })

    try:
        assert feedback("gz1002", vote="helpful")["signals"]["helpful"] == 1
        with pytest.raises(PermissionError):
            feedback("gz1002", vote="inaccurate", archived=True)
        with pytest.raises(PermissionError):
            feedback("gz1003", vote="helpful")
        with pytest.raises(ValueError):
            feedback("gz1001", archived="false")
        assert feedback("gz1002")["signals"]["viewer_vote"] == "helpful"
        combined = feedback("gz1001", vote="helpful", pinned=True)["signals"]
        assert combined["pinned"] and combined["helpful"] == 2
        assert feedback("gz1001", archived=True)["signals"]["pinned"]
        resource.status = "revoked"
        with pytest.raises(PermissionError):
            feedback("gz1001", vote="outdated")
    finally:
        stop_server(server)


def test_web_closed_loop_curation_inbox_feedback_acl_brief_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "web"))
    import broker as web_broker
    import live as web_live

    import time
    from shared_context.plugin.plugin_llm import LocalExtractionHints

    def deterministic_hints(**_kwargs) -> LocalExtractionHints:
        return LocalExtractionHints(
            summary="这个项目开发时要遵守共享上下文集成规则。",
            tags=["project-rule", "integration-token"],
            intents=["这个项目开发时要遵守什么规则", "follow shared project rules"],
            examples=["How should this project be changed?"],
            project_context_role="project_rule",
            project_binding_evidence=["root AGENTS.md"],
        )

    def sync_until_bound(sidecar: LocalSidecar, local_artifact_id: str, broker_server) -> dict:
        identity = sidecar.state.require_identity()
        for _ in range(30):
            sidecar.governance_sync.sync_once(identity)
            broker_server.governance_control_plane.process_fast_once(limit=100)
            record = sidecar.local_artifact_registry.get_record(local_artifact_id)
            canonical = dict(record.get("canonical_binding", {})) if record else {}
            if record and canonical.get("canonical_resource_id"):
                pending = sidecar.local_artifact_registry.list_commands(
                    statuses=["queued", "leased", "retryable", "review_required"]
                )
                if not pending:
                    return record
            time.sleep(0.1)
        raise AssertionError("artifact_did_not_reach_terminal_binding")

    central = start_broker(tmp_path / "team")
    central.maintenance_stop_event.set()
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        deterministic_hints,
    )
    address = f"http://127.0.0.1:{central.server_port}"
    web = web_live.make_server({"central": {"url": address, "token": "broker-token"}}, port=0)
    threading.Thread(target=web.serve_forever, daemon=True).start()

    def make_member(user_id: str) -> LocalSidecar:
        root = tmp_path / user_id
        write_runtime_config(root, address)
        sc = LocalSidecar(root)
        ident = sc.state.register_identity(user_id, team_id="team-a")
        sc.refresh_identity_binding()
        assert sc._register_owner_endpoint(ident)["status"] == "ok"
        return sc

    def request(path: str, cookie: str = "", body: dict[str, Any] | None = None) -> tuple[int, Any]:
        conn = HTTPConnection("127.0.0.1", web.server_port, timeout=15)
        try:
            conn.request(
                "GET" if body is None else "POST",
                path,
                None if body is None else json.dumps(body),
                {"X-Workspace-Request": "1", "Cookie": cookie, "Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            raw = resp.read()
            parsed = json.loads(raw) if resp.headers.get_content_type() == "application/json" else raw
            return resp.status, parsed
        finally:
            conn.close()

    def login(user_id: str) -> str:
        code = web_broker.issue_code(tmp_path / user_id)
        conn = HTTPConnection("127.0.0.1", web.server_port, timeout=15)
        try:
            conn.request(
                "POST",
                "/api/live/login",
                json.dumps({"code": code}),
                {"X-Workspace-Request": "1", "Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            assert resp.status == 200
            return resp.headers["Set-Cookie"].split(";")[0]
        finally:
            conn.close()

    try:
        owner = make_member("gz1001")
        collab = make_member("gz1002")

        # Setup enabled workspace & publish a project rule + handoff from gz1001 -> gz1002
        proj_parent = tmp_path / "proj_alpha"
        proj_parent.mkdir(parents=True, exist_ok=True)
        proj_dir = make_project(proj_parent)
        (proj_dir / "CLAUDE.md").write_text("# Combat Rule\nAlways use ms cooldowns.\n", encoding="utf-8")
        owner.setup_workspace(workspace_path=str(proj_dir), confirmed_by_user=True)
        ws = owner.state.find_workspace(workspace_path=proj_dir, exact=True)
        assert ws is not None
        owner.create_public_project_view(
            workspace_path=str(proj_dir),
            project_id="proj_alpha",
            display_name="Alpha Game",
            confirmed_by_user=True,
        )
        owner.set_project_maintainers("proj_alpha", ["gz1001"], display_name="Alpha Game")
        owner.set_project_members("proj_alpha", ["gz1001", "gz1002"])
        owner_ident = owner.state.get_identity()
        assert owner_ident is not None
        engine = ProjectContextAssetExtractionEngine(owner.state, scope_directory=owner.scope_directory)
        ext_res = engine.run_event(
            ContextEvent(owner_ident.user_id, "index_workspace", "test", workspace_path=str(proj_dir)),
            owner_ident,
            ws,
            owner.state.get_policies(),
        )
        for artifact_id in ext_res["local_artifact_ids"]:
            sync_until_bound(owner, artifact_id, central)

        # Create & handoff a work intent from gz1001 -> gz1002
        draft = owner.create_work_intent(
            command_id="cmd-web-001",
            workspace_path=str(proj_dir),
            intent={
                "intent_type": "bug_diagnosis",
                "title": "技能冷却偶现少扣一帧",
                "problem": "高延迟下技能冷却计时偏短",
                "goal": "统一以服务端时间戳校准",
                "next_action": "请复测帧率波动场景并核对日志",
            },
        )
        assert draft["status"] in {"ok", "intent_structured"}
        intent_obj = draft.get("work_intent") or draft
        handed = owner.handoff_work_intent(
            command_id="cmd-web-002",
            intent_id=str(intent_obj["intent_id"]),
            recipients=[{"kind": "user", "ref": "gz1002"}],
            expected_revision=int(intent_obj["revision"]),
            next_action="请复测帧率波动场景并核对日志",
            confirmed_by_user=True,
        )
        assert handed["status"] in {"handed_off", "ok"}
        handoff_id = handed["handoff_id"]

        # Log in both members
        cookie_owner = login("gz1001")
        cookie_collab = login("gz1002")

        # 1. Collaborator checks inbox -> sees pending -> acknowledges -> resolves!
        st, inbox_data = request("/api/live/inbox", cookie_collab)
        assert st == 200
        all_inbox = [item for rows in inbox_data["projects"].values() for item in rows]
        target_handoff = next(item for item in all_inbox if item["id"] == handoff_id)
        assert target_handoff["recipient_status"] == "pending"

        st, ack_res = request(
            "/api/live/inbox/ack",
            cookie_collab,
            {"handoff_id": handoff_id, "status": "acknowledged", "note": "已开始排查"},
        )
        assert st == 200 and ack_res["recipient_status"] == "acknowledged"

        st, res_res = request(
            "/api/live/inbox/ack",
            cookie_collab,
            {"handoff_id": handoff_id, "status": "resolved", "note": "已修复并验证"},
        )
        assert st == 200 and res_res["recipient_status"] == "resolved"

        # Verify persisted across reload
        st, inbox_after = request("/api/live/inbox", cookie_collab)
        all_after = [item for rows in inbox_after["projects"].values() for item in rows]
        reloaded = next(item for item in all_after if item["id"] == handoff_id)
        assert reloaded["recipient_status"] == "resolved"
        assert reloaded["recipient_note"] == "已修复并验证"

        # Non-recipient (owner gz1001) cannot mutate recipient status -> HTTP 403!
        st, _ = request(
            "/api/live/inbox/ack",
            cookie_owner,
            {"handoff_id": handoff_id, "status": "resolved"},
        )
        assert st == 403

        # 2. Fetch project data & test quality feedback + ACL-enforced curation!
        st, ws_collab = request("/api/live", cookie_collab)
        assert st == 200 and ws_collab["projects"]
        proj_key = ws_collab["current"]["id"]
        doc_items = [item for item in ws_collab["current"]["items"] if item["kind"] in {"docs", "designs"} and item.get("resource_id")]
        assert doc_items, "Expected at least one indexed resource"
        doc = doc_items[0]

        # Collaborator can vote helpful -> HTTP 200
        st, vote_res = request(
            "/api/live/feedback",
            cookie_collab,
            {"project_id": proj_key, "item_id": doc["id"], "resource_id": doc["resource_id"], "vote": "helpful"},
        )
        assert st == 200 and vote_res["signals"]["helpful"] == 1

        # Collaborator (non-owner, non-maintainer) CANNOT archive -> HTTP 403!
        st, _ = request(
            "/api/live/design/action",
            cookie_collab,
            {"project_id": proj_key, "item_id": doc["id"], "resource_id": doc["resource_id"], "action": "archive"},
        )
        assert st == 403

        # Owner/maintainer CAN archive & edit summary -> HTTP 200!
        st, ws_owner = request("/api/live", cookie_owner)
        assert st == 200
        st, arch_res = request(
            "/api/live/design/action",
            cookie_owner,
            {"project_id": proj_key, "item_id": doc["id"], "resource_id": doc["resource_id"], "action": "archive"},
        )
        assert st == 200 and arch_res["signals"]["archived"] is True

        st, edit_res = request(
            "/api/live/design/action",
            cookie_owner,
            {
                "project_id": proj_key,
                "item_id": doc["id"],
                "resource_id": doc["resource_id"],
                "action": "edit_summary",
                "summary": "维护者修订摘要：统一毫秒冷却规范",
            },
        )
        assert st == 200 and edit_res["signals"]["summary_override"] == "维护者修订摘要：统一毫秒冷却规范"

        # 3. Module Onboarding Brief endpoint
        st, brief_res = request(f"/api/live/brief?project={proj_key}&module=Combat", cookie_collab)
        assert st == 200
        assert brief_res["status"] == "ok"
        assert "模块接手简报" in brief_res["brief_markdown"]

        # 4. Sanitized Diagnostics & Cost panel endpoint
        st, diag_res = request("/api/live/diagnostics", cookie_collab)
        assert st == 200
        assert diag_res["status"] == "ok"
        assert diag_res["optimization_flags"]["hybrid_search_enabled"] is True
        assert diag_res["feedback_stats"]["helpful"] >= 1
        assert diag_res["feedback_stats"]["archived"] >= 1
        assert "broker-token" not in json.dumps(diag_res)
    finally:
        stop_server(web)
        stop_server(central)


def test_module_boundary_no_plugin_central_cross_import() -> None:
    src_root = Path(__file__).parents[1] / "src" / "shared_context"
    violations: list[str] = []

    for side, forbidden in (("plugin", "central"), ("central", "plugin")):
        for py_file in (src_root / side).rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if f"shared_context.{forbidden}" in alias.name:
                            violations.append(f"{py_file.relative_to(src_root)}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if f"shared_context.{forbidden}" in mod or (node.level >= 2 and mod.startswith(forbidden)):
                        violations.append(f"{py_file.relative_to(src_root)}: from {'.'*node.level}{mod}")

    assert not violations, "Cross-boundary imports detected:\n" + "\n".join(violations)
