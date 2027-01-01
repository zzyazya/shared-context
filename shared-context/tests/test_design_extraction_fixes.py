from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

import pytest

from helpers import start_broker, stop_server
from test_central_artifact_registry_v2 import (
    acknowledge_publish_grant,
    publish_payload,
    submit_inline,
)
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.artifact_inbox import (
    ARTIFACT_RUNNING_STALE_SECONDS,
    ArtifactInbox,
)
from shared_context.plugin.central_client import HttpTeamBrokerClient
from shared_context.plugin.desktop_projections import project_workspace_data
from shared_context.plugin.design_thinking.artifacts import (
    validate_artifact_classification,
)
from shared_context.plugin.design_thinking.llm import (
    DesignThinkingLLMError,
    design_admission_json,
    design_artifact_batch_json,
    normalize_design_domain_and_kind,
)
from shared_context.plugin.state import LocalState


def test_web_resources_expands_child_design_members_with_readable_titles_and_acl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_POLL_SECONDS", "60")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_FAST_POLL_SECONDS", "60")
    server = start_broker(tmp_path / "central-team")
    try:
        governance = server.governance_control_plane
        client = HttpTeamBrokerClient(
            f"http://127.0.0.1:{server.server_port}",
            token="broker-token",
        )
        reg = client.register_owner_endpoint(
            "e1",
            "gz1001",
            "team",
            url="http://127.0.0.1:9",
            token="endpoint-secret",
        )
        assert reg["status"] == "ok", reg

        principal = governance.endpoint_credentials.principal_for_registered_endpoint("e1")
        created_proj = governance.project_service.ensure_workspace_project(
            principal,
            workspace_id="ws_qz",
            display_name="qz_luaworkspace",
        )
        assert created_proj["status"] == "ok", created_proj
        project_id = str(created_proj["project"]["project_id"])
        scope = governance.scope_directory.resolve_workspace_project_scope(principal, "ws_qz")
        scope_ref = scope.scope_ref
        artifact_principal = governance.artifact_principal(principal)

        readme_digest = sha256_text("# 衣柜开合与躲藏交互系统\n总览")
        readme_payload = publish_payload(
            user="gz1001",
            endpoint="e1",
            local_id="lart_wardrobe_readme",
            local_binding_id="bind-readme",
            digest=readme_digest,
            visibility="project",
            scope=scope_ref,
            route_scope="design_thinking",
            view_scope_ref=scope_ref,
            key="wardrobe-readme",
            title="衣柜开合与躲藏交互系统总览",
            read_operations=("summary", "search", "line_range", "full_text"),
        )
        readme_payload["manifest"].update(
            {
                "artifact_role": "design_artifact",
                "binding_display": "docs/战斗框架md/功能设计/衣柜/README.md",
                "governed_scope_type": "project",
                "governed_scope_id": project_id,
                "governed_scope_ref": scope_ref,
                "scope_acl_version": scope.acl_version,
                "scope_lifecycle_epoch": scope.lifecycle_epoch,
                "design_domain": "technology",
                "object_kind": "system",
                "object_level": "system",
                "standalone_value": "high",
                "design_object_key": "wardrobe_hide_interaction",
                "canonical_name": "衣柜开合与躲藏交互系统",
                "summary": "衣柜系统入口总览。",
                "document_role": "current_spec",
                "lifecycle_state": "current",
                "full_version_digest": readme_digest,
                "does_not_include_raw_text": True,
            }
        )
        readme_receipt = submit_inline(
            governance.artifact_registry,
            "publish-wardrobe-readme",
            readme_payload,
            artifact_principal,
        )
        acknowledge_publish_grant(
            governance.artifact_registry,
            artifact_principal,
            canonical_view_id=readme_receipt["canonical_view_id"],
        )

        child_specs = [
            (
                "lart_wardrobe_01",
                "bind-01",
                "wardrobe_hide_req_align",
                "衣柜需求与现状对齐",
                "docs/战斗框架md/功能设计/衣柜/01-需求与现状对齐.md",
                "subsystem_spec",
            ),
            (
                "lart_wardrobe_02",
                "bind-02",
                "wardrobe_hide_tech_plan",
                "衣柜开合与躲藏技术方案",
                "docs/战斗框架md/功能设计/衣柜/02-技术方案.md",
                "subsystem_spec",
            ),
            (
                "lart_wardrobe_03",
                "bind-03",
                "wardrobe_hide_tasks",
                "衣柜任务拆解与验收",
                "docs/战斗框架md/功能设计/衣柜/03-任务拆解与验收.md",
                "implementation_plan",
            ),
        ]
        child_receipts: dict[str, dict[str, Any]] = {}
        child_digests: dict[str, str] = {}
        for lid, bid, key, title, rel, doc_role in child_specs:
            digest = sha256_text(f"# {title}\n正文 {rel}")
            child_digests[lid] = digest
            p = publish_payload(
                user="gz1001",
                endpoint="e1",
                local_id=lid,
                local_binding_id=bid,
                digest=digest,
                visibility="project",
                scope=scope_ref,
                route_scope="design_thinking",
                view_scope_ref=scope_ref,
                key=key,
                title=title,
                read_operations=("summary", "search", "line_range", "full_text"),
            )
            p["manifest"].update(
                {
                    "artifact_role": "design_artifact_member",
                    "binding_display": rel,
                    "governed_scope_type": "project",
                    "governed_scope_id": project_id,
                    "governed_scope_ref": scope_ref,
                    "scope_acl_version": scope.acl_version,
                    "scope_lifecycle_epoch": scope.lifecycle_epoch,
                    "design_domain": "technology",
                    "object_kind": "module",
                    "object_level": "child_detail",
                    "design_object_key": key,
                    "parent_object_key": "wardrobe_hide_interaction",
                    "canonical_name": title,
                    "summary": f"{title} 摘要。",
                    "document_role": doc_role,
                    "lifecycle_state": "current",
                    "full_version_digest": digest,
                    "does_not_include_raw_text": True,
                }
            )
            receipt = submit_inline(
                governance.artifact_registry,
                f"publish-{lid}",
                p,
                artifact_principal,
            )
            acknowledge_publish_grant(
                governance.artifact_registry,
                artifact_principal,
                canonical_view_id=receipt["canonical_view_id"],
            )
            child_receipts[lid] = receipt

        governance.generated_repository.commit_design_document(
            canonical_resource_id="gen_wardrobe_hide",
            manifest={
                "route_scope": "design_thinking",
                "resource_type": "design_evolution",
                "title": "衣柜开合与躲藏交互系统",
                "canonical_name": "衣柜开合与躲藏交互系统",
                "summary": "衣柜开合与躲藏交互系统摘要",
                "design_domain": "technology",
                "object_kind": "system",
                "object_level": "system",
                "standalone_value": "high",
                "design_object_key": "wardrobe_hide_interaction",
                "owner_user_id": "gz1001",
                "governed_scope_type": "project",
                "governed_scope_id": project_id,
                "governed_scope_ref": scope_ref,
                "scope_acl_version": scope.acl_version,
                "scope_lifecycle_epoch": scope.lifecycle_epoch,
                "artifact_members": [
                    {
                        "canonical_resource_id": readme_receipt["canonical_resource_id"],
                        "canonical_view_id": readme_receipt["canonical_view_id"],
                        "full_version_digest": readme_digest,
                        "governed_scope_ref": scope_ref,
                        "binding_display": "docs/战斗框架md/功能设计/衣柜/README.md",
                        "title": "衣柜开合与躲藏交互系统总览",
                        "document_role": "current_spec",
                    }
                ],
            },
            content="# 衣柜开合与躲藏交互系统\n\n## 当前方案\n主设计摘要。\n\n## 演进过程\n### 核心状态机\n- 入柜协议｜新增｜双端对齐\n",
        )

        web_res = client.post_route(
            "/web/resources",
            {
                "scope": "project",
                "workspace": {
                    "workspace_id": "ws_qz",
                    "root_path": "",
                    "display_name": "qz_luaworkspace",
                },
                "query": "",
                "limit": 50,
                "rerank": "off",
            },
        )
        assert web_res["status"] == "ok", web_res
        design_cards = [
            item
            for item in web_res["resources"]
            if (item.get("exact_selector") or {}).get("plane") == "generated"
        ]
        assert len(design_cards) == 1
        card = design_cards[0]
        members = card.get("design_artifact_members") or []
        assert len(members) == 4
        assert [m["binding_display"] for m in members] == [
            "docs/战斗框架md/功能设计/衣柜/README.md",
            "docs/战斗框架md/功能设计/衣柜/01-需求与现状对齐.md",
            "docs/战斗框架md/功能设计/衣柜/02-技术方案.md",
            "docs/战斗框架md/功能设计/衣柜/03-任务拆解与验收.md",
        ]
        # Real titles preserved (NOT overwritten by bare filename)
        assert members[0]["title"] == "衣柜开合与躲藏交互系统总览"
        assert members[2]["title"] == "衣柜开合与躲藏技术方案"

        # Clicking child doc 02-技术方案.md (which is NOT in generated.artifact_members) must resolve & read!
        child_02_vid = str(child_receipts["lart_wardrobe_02"]["canonical_view_id"])
        child_02_digest = child_digests["lart_wardrobe_02"]
        avail = client.resolve_design_artifact_member(
            {
                "parent_exact_selector": card["exact_selector"],
                "member_canonical_view_id": child_02_vid,
                "operation": "availability",
            }
        )
        assert avail["status"] == "ok", avail
        assert avail["result"]["availability_state"] == "available"
        assert avail["artifact_exact_selector"]["content_digest"] == child_02_digest

        # Withdrawing grant for child 02 must hide it from /web/resources AND fail closed on resolve!
        with sqlite3.connect(governance.artifact_registry.db_path) as db:
            db.execute(
                "UPDATE artifact_read_grants SET state='withdrawn' WHERE canonical_view_id=?",
                (child_02_vid,),
            )
            db.commit()
        web_after = client.post_route(
            "/web/resources",
            {
                "scope": "project",
                "workspace": {
                    "workspace_id": "ws_qz",
                    "root_path": "",
                    "display_name": "qz_luaworkspace",
                },
                "query": "",
                "limit": 50,
                "rerank": "off",
            },
        )
        card_after = next(
            item
            for item in web_after["resources"]
            if (item.get("exact_selector") or {}).get("plane") == "generated"
        )
        assert len(card_after["design_artifact_members"]) == 3
        assert child_02_vid not in {
            m["canonical_view_id"] for m in card_after["design_artifact_members"]
        }
        denied = client.resolve_design_artifact_member(
            {
                "parent_exact_selector": card["exact_selector"],
                "member_canonical_view_id": child_02_vid,
                "operation": "full_text",
            }
        )
        assert denied["result"]["availability_state"] == "permission_required"
    finally:
        stop_server(server)


def test_desktop_projection_formats_generic_doc_filenames_with_parent_dir() -> None:
    record = {
        "project_id": "proj_qz",
        "display_name": "qz_luaworkspace",
        "workspace_ids": ["ws_qz"],
        "member_user_ids": ["gz0001"],
        "maintainers": [],
    }

    def fake_call(route: str, _body: dict[str, Any]) -> dict[str, Any]:
        if route == "/web/resources":
            return {
                "status": "ok",
                "resources": [
                    {
                        "resource_id": "gen_wardrobe",
                        "resource_type": "design_evolution",
                        "title": "衣柜开合与躲藏交互系统",
                        "summary": "摘要",
                        "owner_user_id": "gz0001",
                        "updated_at": "2026-12-29T10:39:00Z",
                        "exact_selector": {
                            "plane": "generated",
                            "resource_id": "gen_wardrobe",
                            "canonical_resource_id": "gen_wardrobe",
                            "canonical_revision": 1,
                            "content_digest": "sha256:abc",
                            "scope_ref": "scope_1",
                            "grant_id": "grant_1",
                        },
                        "source": {
                            "metadata": {
                                "route_scope": "design_thinking",
                                "design_domain": "technology",
                                "design_object_key": "wardrobe_hide_interaction",
                            }
                        },
                        "design_artifact_members": [
                            {
                                "title": "衣柜开合与躲藏交互系统总览",
                                "binding_display": "docs/战斗框架md/功能设计/衣柜/README.md",
                                "canonical_resource_id": "cart_1",
                                "canonical_view_id": "cview_1",
                                "full_version_digest": "sha256:1",
                                "governed_scope_ref": "scope_1",
                            },
                            {
                                "title": "衣柜开合与躲藏技术方案",
                                "binding_display": "docs/战斗框架md/功能设计/衣柜/02-技术方案.md",
                                "canonical_resource_id": "cart_2",
                                "canonical_view_id": "cview_2",
                                "full_version_digest": "sha256:2",
                                "governed_scope_ref": "scope_1",
                            },
                            {
                                "title": "角色负重组件规格",
                                "binding_display": "openspec/specs/role-burden-comp/spec.md",
                                "canonical_resource_id": "cart_3",
                                "canonical_view_id": "cview_3",
                                "full_version_digest": "sha256:3",
                                "governed_scope_ref": "scope_1",
                            },
                        ],
                    }
                ],
            }
        if route == "/playbooks/list":
            return {"status": "ok", "playbooks": []}
        return {"status": "ok"}

    data, _refs = project_workspace_data(fake_call, record, "gz0001")
    design = next(item for item in data["items"] if item["kind"] == "designs")
    docs = design["documents"]
    assert len(docs) == 3
    assert docs[0]["title"] == "衣柜开合与躲藏交互系统总览"
    assert docs[0]["filename"] == "衣柜/README.md"
    assert docs[0]["path"] == "docs/战斗框架md/功能设计/衣柜/README.md"
    assert docs[1]["filename"] == "02-技术方案.md"
    assert docs[2]["filename"] == "role-burden-comp/spec.md"


def test_validate_artifact_classification_normalizes_cross_domain_slips() -> None:
    base = {
        "artifact_disposition": "standalone_resource",
        "reason": "独立玩法落地方案",
        "confidence": 0.9,
        "design_object_key": "dup_affix_noisy_theater",
        "canonical_name": "喧嚣剧场玩法",
        "object_level": "capability",
        "standalone_value": "high",
        "parent_object_key": "infinite_flow_rule_system",
        "parent_canonical_name": "无限流规则系统",
        "summary": "喧嚣剧场副本事件玩法的完整规则、触发时机与演进边界。",
        "document_role": "current_spec",
        "lifecycle_state": "current",
        "scope_relation": "current_scope",
    }
    prod_system = validate_artifact_classification(
        {**base, "design_domain": "product", "object_kind": "system"}
    )
    assert prod_system["design_domain"] == "product"
    assert prod_system["object_kind"] == "feature"

    tech_feature = validate_artifact_classification(
        {**base, "design_domain": "technology", "object_kind": "feature", "object_level": "system"}
    )
    assert tech_feature["design_domain"] == "technology"
    assert tech_feature["object_kind"] == "system"

    tech_child = validate_artifact_classification(
        {
            **base,
            "artifact_disposition": "parent_member",
            "design_domain": "technology",
            "object_kind": "feature",
            "object_level": "child_detail",
            "standalone_value": "insufficient",
        }
    )
    assert tech_child["design_domain"] == "technology"
    assert tech_child["object_kind"] == "module"

    art_system = validate_artifact_classification(
        {**base, "design_domain": "art", "object_kind": "system"}
    )
    assert art_system["design_domain"] == "art"
    assert art_system["object_kind"] == "asset_system"

    # Truly unknown enum values still fail closed
    assert normalize_design_domain_and_kind("product", "invalid_kind") == ("product", "invalid_kind")
    with pytest.raises(DesignThinkingLLMError, match="design_artifact_domain_or_kind_invalid"):
        validate_artifact_classification(
            {**base, "design_domain": "product", "object_kind": "invalid_kind"}
        )


def test_artifact_inbox_auto_reclaims_stale_running_items(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    doc_a = project / "01-running-man落地方案.md"
    doc_a.write_text("# RunningMan\n独立玩法落地方案。", encoding="utf-8")
    doc_b = project / "01-收纳大师落地方案.md"
    doc_b.write_text("# 收纳大师\n独立玩法落地方案。", encoding="utf-8")

    state = LocalState(tmp_path / "home", tmp_path / "team")
    state.register_identity("gz0001", team_id="team")
    workspace = state.enable_workspace(project, workspace_id="ws_qz")
    inbox = ArtifactInbox(state)

    now = [1_700_000_000]
    monkeypatch.setattr("shared_context.plugin.artifact_inbox.time.time", lambda: now[0])

    inbox.capture_path(workspace, str(doc_a), agent_name="antigravity", provenance="history_backfill")
    inbox.capture_path(workspace, str(doc_b), agent_name="antigravity", provenance="history_backfill")

    first_batch = inbox.claim(workspace.workspace_id, limit=2)
    assert len(first_batch) == 2
    assert inbox.runnable_count(workspace.workspace_id) == 0

    # Simulate legacy item on disk without claimed_at_epoch for doc_b
    with state.store.lock():
        data = state.store.read_json(inbox.index_path, {"items": {}})
        for item in data["items"].values():
            if item["relative_path"].endswith("收纳大师落地方案.md"):
                item.pop("claimed_at_epoch", None)
                item["updated_at"] = "2020-01-01T00:00:00Z"
        state.store.write_json(inbox.index_path, data)

    # Immediately: legacy stale doc_b is runnable, fresh doc_a is still running
    assert inbox.runnable_count(workspace.workspace_id) == 1

    # Advance past stale timeout: both become runnable and reclaimable without burning attempts
    now[0] += ARTIFACT_RUNNING_STALE_SECONDS + 10
    assert inbox.runnable_count(workspace.workspace_id) == 2

    reclaimed_batch = inbox.claim(workspace.workspace_id, limit=8)
    assert len(reclaimed_batch) == 2
    # Attempts stayed at 1 (reclaim decremented the crashed attempt before re-claim incremented it)
    assert all(item["attempts"] == 1 for item in reclaimed_batch)


def test_plan_a_prompts_include_domain_kind_contract_and_framework_distinction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    def fake_request(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return {}

    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.llm.request_design_json",
        fake_request,
    )
    design_admission_json({"task": "test"})
    design_artifact_batch_json({"documents": []})

    assert len(captured) == 2
    admission_call, artifact_call = captured
    assert "Built-On-Framework" in admission_call["system"]
    assert "Part-Of" in admission_call["system"]
    assert "Built-On-Framework" in artifact_call["system"]
    assert "domain_kind_contract" in artifact_call["rules"]
    assert "product 只能配 product 或 feature" in artifact_call["rules"]["domain_kind_contract"]


def test_design_artifact_members_dedup_latest_and_follow_live_registry_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Editing a linked design Markdown doc must never trap Workbench in '资料版本已变化'."""
    from shared_context.central.design_canonical import _unique_artifact_members
    from shared_context.plugin.desktop_projections import (
        fetch_source_content,
        project_designs_page,
    )

    # 1. _unique_artifact_members must replace older digests for the same artifact view
    merged = _unique_artifact_members(
        [
            {
                "artifact_ref": {"identity_kind": "canonical_artifact", "artifact_id": "cart_1", "artifact_view_id": "cview_1"},
                "canonical_resource_id": "cart_1",
                "canonical_view_id": "cview_1",
                "full_version_digest": sha256_text("v1"),
                "binding_display": "docs/plan.md",
            },
            {
                "artifact_ref": {"identity_kind": "canonical_artifact", "artifact_id": "cart_1", "artifact_view_id": "cview_1"},
                "canonical_resource_id": "cart_1",
                "canonical_view_id": "cview_1",
                "full_version_digest": sha256_text("v2"),
                "binding_display": "docs/plan.md",
            },
        ],
        [
            {
                "artifact_ref": {"identity_kind": "canonical_artifact", "artifact_id": "cart_1", "artifact_view_id": "cview_1"},
                "canonical_resource_id": "cart_1",
                "canonical_view_id": "cview_1",
                "full_version_digest": sha256_text("v3"),
                "binding_display": "docs/plan.md",
            },
        ],
    )
    assert len(merged) == 1
    assert merged[0]["full_version_digest"] == sha256_text("v3")

    # 2. Full Broker round-trip: legacy duplicate artifact_members + live artifact update v3 -> v4
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_POLL_SECONDS", "60")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_FAST_POLL_SECONDS", "60")
    server = start_broker(tmp_path / "team")
    try:
        governance = server.governance_control_plane
        client = HttpTeamBrokerClient(
            f"http://127.0.0.1:{server.server_port}",
            token="broker-token",
        )
        assert client.register_owner_endpoint(
            "e1", "gz1001", "team", url="http://127.0.0.1:9", token="endpoint-secret"
        )["status"] == "ok"
        principal = governance.endpoint_credentials.principal_for_registered_endpoint("e1")
        created_proj = governance.project_service.ensure_workspace_project(
            principal, workspace_id="ws_qz", display_name="qz_luaworkspace"
        )
        project_id = str(created_proj["project"]["project_id"])
        scope = governance.scope_directory.resolve_workspace_project_scope(principal, "ws_qz")
        scope_ref = scope.scope_ref
        artifact_principal = governance.artifact_principal(principal)

        v1_digest = sha256_text("# Plan v1\n")
        v2_digest = sha256_text("# Plan v2\n")
        v3_digest = sha256_text("# Plan v3\n")
        v4_text = "# Plan v4\n\nLatest edited design spec.\n"
        v4_digest = sha256_text(v4_text)

        # Publish initial artifact at v3
        payload_v3 = publish_payload(
            user="gz1001",
            endpoint="e1",
            local_id="lart_special_room",
            local_binding_id="bind_special_room",
            digest=v3_digest,
            visibility="project",
            scope=scope_ref,
            route_scope="design_thinking",
            view_scope_ref=scope_ref,
            key="special_room_base",
            title="特殊房玩法公共底座",
            read_operations=("summary", "search", "line_range", "full_text"),
        )
        payload_v3["manifest"].update(
            {
                "artifact_role": "design_artifact",
                "binding_display": "docs/地下停车场/01-公共底座.md",
                "governed_scope_type": "project",
                "governed_scope_id": project_id,
                "governed_scope_ref": scope_ref,
                "scope_acl_version": scope.acl_version,
                "scope_lifecycle_epoch": scope.lifecycle_epoch,
                "design_domain": "technology",
                "object_kind": "system",
                "object_level": "system",
                "design_object_key": "special_room_base",
                "canonical_name": "特殊房玩法公共底座",
                "summary": "底座方案",
                "document_role": "current_spec",
                "lifecycle_state": "current",
                "full_version_digest": v3_digest,
                "does_not_include_raw_text": True,
            }
        )
        receipt = submit_inline(
            governance.artifact_registry,
            "pub-special-v3",
            payload_v3,
            artifact_principal,
        )
        acknowledge_publish_grant(
            governance.artifact_registry,
            artifact_principal,
            canonical_view_id=receipt["canonical_view_id"],
        )
        cid = receipt["canonical_resource_id"]
        cview = receipt["canonical_view_id"]

        # Write a legacy design doc directly to vault containing 3 duplicate entries [v1, v2, v3]
        legacy_members = [
            {
                "artifact_ref": {"identity_kind": "canonical_artifact", "artifact_id": cid, "artifact_view_id": cview},
                "canonical_resource_id": cid,
                "canonical_view_id": cview,
                "full_version_digest": d,
                "governed_scope_ref": scope_ref,
                "binding_display": "docs/地下停车场/01-公共底座.md",
                "title": "特殊房玩法公共底座",
                "document_role": "current_spec",
            }
            for d in (v1_digest, v2_digest, v3_digest)
        ]
        governance.generated_repository.vault.put(
            doc_id="canonical_special_room",
            rel_path=f"{project_id}/special_room__canonical_special_room.md",
            frontmatter={
                "id": "canonical_special_room",
                "canonical_resource_id": "canonical_special_room",
                "route_scope": "design_thinking",
                "resource_type": "design_evolution",
                "title": "特殊房玩法公共底座",
                "canonical_name": "特殊房玩法公共底座",
                "summary": "公共底座摘要",
                "design_domain": "technology",
                "object_kind": "system",
                "object_level": "system",
                "standalone_value": "high",
                "design_object_key": "special_room_base",
                "owner_user_id": "gz1001",
                "project_id": project_id,
                "governed_scope_type": "project",
                "governed_scope_id": project_id,
                "governed_scope_ref": scope_ref,
                "scope_acl_version": scope.acl_version,
                "scope_lifecycle_epoch": scope.lifecycle_epoch,
                "lifecycle_status": "active",
                "artifact_members": legacy_members,
            },
            body="# 特殊房玩法公共底座\n\n当前方案正文。\n",
        )

        # Now update the linked local file to v4 in artifact_registry WITHOUT touching the design doc
        payload_v4 = publish_payload(
            user="gz1001",
            endpoint="e1",
            local_id="lart_special_room",
            local_binding_id="bind_special_room",
            local_record_revision=2,
            digest=v4_digest,
            canonical_id=cid,
            base_revision=receipt["accepted_canonical_record_revision"],
            base_digest=v3_digest,
            visibility="project",
            scope=scope_ref,
            route_scope="design_thinking",
            view_scope_ref=scope_ref,
            artifact_view_revision=2,
            key="special_room_base",
            title="特殊房玩法公共底座",
            read_operations=("summary", "search", "line_range", "full_text"),
        )
        payload_v4["manifest"].update(
            {
                **payload_v3["manifest"],
                "full_version_digest": v4_digest,
            }
        )
        receipt_v4 = submit_inline(
            governance.artifact_registry,
            "pub-special-v4",
            payload_v4,
            artifact_principal,
        )
        assert receipt_v4["accepted_full_content_digest"] == v4_digest, receipt_v4
        acknowledge_publish_grant(
            governance.artifact_registry,
            artifact_principal,
            canonical_view_id=receipt_v4["canonical_view_id"],
        )

        # Mock owner read-through returning v4 content
        def fake_owner_read(binding, _requester, *, operation: str, **_kwargs):
            lines = v4_text.splitlines()
            return {
                "status": "readable_now",
                "resource_id": binding["canonical_view_id"],
                "operation": operation,
                "loaded_mode": operation,
                "content": v4_text,
                "content_hash": v4_digest,
                "source_boundary": "owner_side_read_through",
                "start_line": 1,
                "end_line": len(lines),
                "total_lines": len(lines),
                "next_start_line": 0,
                "at_source_end": True,
                "truncated": False,
                "source_complete": True,
                "content_complete": True,
                "continuation_required": False,
                "must_not_infer_source_end": False,
                "returned_bytes": len(v4_text.encode("utf-8")),
                "source_total_bytes": len(v4_text.encode("utf-8")),
            }

        monkeypatch.setattr(
            governance.broker, "read_authorized_artifact_binding", fake_owner_read
        )

        record = {
            "project_id": project_id,
            "display_name": "qz_luaworkspace",
            "workspace_ids": ["ws_qz"],
            "member_user_ids": ["gz1001"],
            "maintainers": [],
        }
        page, refs = project_designs_page(
            lambda route, body: client.post_route(route, body),
            record,
            "gz1001",
        )
        assert len(page["items"]) == 1
        docs = page["items"][0]["documents"]
        assert len(docs) == 1
        doc_ref = refs[docs[0]["id"]]
        assert doc_ref[0] == "design_member"
        assert doc_ref[2]["full_version_digest"] == v4_digest

        # Clicking the linked doc in Workbench must succeed and return v4 content!
        content = fetch_source_content(
            lambda route, body: client.post_route(route, body),
            doc_ref,
        )
        assert "Latest edited design spec." in content

        # Stale parent selector still fails closed with stale
        stale_parent = dict(doc_ref[1])
        stale_parent["content_digest"] = sha256_text("wrong-parent")
        stale_resp = client.resolve_design_artifact_member(
            {
                "parent_exact_selector": stale_parent,
                "member_canonical_view_id": cview,
                "operation": "availability",
            }
        )
        assert stale_resp["status"] == "stale"

        # Withdrawing grant still fails closed with permission_required
        with sqlite3.connect(governance.artifact_registry.db_path) as db:
            db.execute(
                "UPDATE artifact_read_grants SET state='withdrawn' WHERE canonical_view_id=?",
                (cview,),
            )
            db.commit()
        denied = client.resolve_design_artifact_member(
            {
                "parent_exact_selector": doc_ref[1],
                "member_canonical_view_id": cview,
                "operation": "full_text",
            }
        )
        assert denied["result"]["availability_state"] == "permission_required"
    finally:
        stop_server(server)
