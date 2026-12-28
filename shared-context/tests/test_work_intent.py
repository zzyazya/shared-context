from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from helpers import call_mcp_tool, start_broker, stop_server, write_runtime_config
from shared_context.contracts.utils import sha256_file
from shared_context.contracts.work_intent import normalize_work_intent_payload
from shared_context.mcp import server as mcp_server
from shared_context.plugin.sidecar import LocalSidecar


def bug_intent() -> dict:
    return {
        "intent_type": "bug_diagnosis",
        "title": "切换场景时背包消失",
        "problem": "从大厅快速切换至战斗场景，背包 UI 有时不出现。",
        "goal": "确认复现和触发条件。",
        "next_action": "在测试构建尝试低帧率下切换场景，记录界面初始化时序。",
        "scope_summary": "已调整 src/ui/Inventory.lua 的 setupInventory，变更 CL-142。",
        "sections": [
            {
                "kind": "reproduction",
                "items": [{"text": "从大厅快速切换到战斗场景。", "status": "confirmed"}],
            },
            {
                "kind": "checks_tried",
                "items": [{"text": "本地模拟中快速切换场景两次，背包均正常显示。", "status": "confirmed"}],
            },
        ],
        "ai_hypotheses": [
            {
                "text": "初始化可能晚于首帧。",
                "status": "ai_hypothesis",
                "basis": "快速切换时才出现。",
                "verification": "记录场景加载和 UI 初始化时间戳。",
            }
        ],
        "open_questions": ["是否只有低帧率场景受影响？"],
    }


def test_cross_endpoint_work_handoff_is_frozen_and_visible_to_recipient_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = start_broker(tmp_path / "team")
    broker_url = f"http://127.0.0.1:{broker.server_port}"

    def endpoint(
        user_id: str, team_id: str = "team-a", display_name: str = ""
    ) -> LocalSidecar:
        endpoint_path = tmp_path / f"{team_id}-{user_id}"
        write_runtime_config(endpoint_path, broker_url)
        sidecar = LocalSidecar(endpoint_path)
        identity = sidecar.state.register_identity(
            user_id, team_id=team_id, display_name=display_name
        )
        sidecar.refresh_identity_binding()
        assert sidecar._register_owner_endpoint(identity)["status"] == "ok"
        return sidecar

    try:
        sender = endpoint("gz1001")
        recipient = endpoint("gz10001", display_name="张三")
        other_member = endpoint("gz1003")
        other_team = endpoint("gz10001", "team-b", display_name="张三")
        profile_update = recipient.setup_identity("gz10001", job_title="程序")
        assert profile_update["central_registration"]["member_profile_sync"] == "synced"
        assert profile_update["identity"]["display_name"] == "张三"
        profile = recipient.inspect_user_context("gz10001")["target_user"]
        assert profile["display_name"] == "张三"
        assert profile["job_title"] == "程序"
        foreign_profile = other_team.inspect_user_context("gz10001")["target_user"]
        assert not foreign_profile.get("job_title")
        workspace = tmp_path / "project"
        workspace.mkdir()
        sender.state.enable_workspace(workspace, workspace_id="project-a")
        assert sender.team.ensure_workspace_project(
            workspace_id="project-a", display_name="Project A", aliases=[], repo_fingerprints=[]
        )["status"] == "ok"
        monkeypatch.setattr(mcp_server, "sidecar", lambda: sender)
        server = mcp_server.build_mcp_server("legacy")
        links = [
            {
                "url": "https://docs.popo.netease.com/team/pc/example/pageDetail/example?popo_locale=zh#edit",
                "kind": "document",
                "title": "复测说明",
            },
            {"url": "https://files.example.test/retest.mp4", "kind": "video", "title": "复测录像"},
        ]
        draft_args = {
            "command_id": "draft-1",
            "workspace_path": str(workspace),
            "intent": {**bug_intent(), "external_links": links},
        }
        draft = call_mcp_tool("create_work_intent_tool", draft_args, server=server)
        assert draft["revision"] == 1, draft
        handoff_args = {
            "command_id": "handoff-1",
            "intent_id": draft["intent_id"],
            "expected_revision": 1,
            "confirmed_by_user": False,
            "recipients": [{"kind": "display_name", "ref": "张三"}],
        }
        preview = call_mcp_tool("handoff_work_intent_tool", handoff_args, server=server)
        assert preview["status"] == "confirmation_required"
        assert recipient.list_work_intents(direction="incoming")["items"] == []

        handoff_args["confirmed_by_user"] = True
        original_submit = sender.team.submit_work_handoff

        def broker_unavailable(_snapshot):
            raise TimeoutError()

        monkeypatch.setattr(sender.team, "submit_work_handoff", broker_unavailable)
        queued = call_mcp_tool("handoff_work_intent_tool", handoff_args, server=server)
        assert queued["status"] == "queued", queued
        assert recipient.list_work_intents(direction="incoming")["items"] == []
        sender_id = sender.state.require_identity()
        other_member.team.register_work_handoff_name("张三")
        ambiguous = call_mcp_tool(
            "handoff_work_intent_tool", {**handoff_args, "command_id": "ambiguous"}, server=server
        )
        assert ambiguous["reason"] == "ambiguous_recipient", ambiguous
        monkeypatch.setattr(sender.team, "submit_work_handoff", original_submit)
        assert sender._sync_work_handoffs(sender_id)["delivered"] == 1
        delivered = call_mcp_tool("handoff_work_intent_tool", handoff_args, server=server)
        assert delivered["status"] == "ok", delivered
        assert delivered["handoff_id"] == queued["handoff_id"]

        edit = sender.create_work_intent(
            command_id="draft-2", workspace_path=str(workspace), intent_id=draft["intent_id"],
            expected_revision=1, intent={**bug_intent(), "goal": "新的目标"},
        )
        assert edit["revision"] == 2

        monkeypatch.setattr(mcp_server, "sidecar", lambda: recipient)
        inbox = call_mcp_tool("list_work_intents_tool", {"direction": "incoming"}, server=server)
        [item] = inbox["items"]
        received = call_mcp_tool(
            "read_work_intent_tool", {"handoff_id": item["handoff_id"]}, server=server
        )
        assert received["intent_revision"] == 1
        assert received["intent"]["goal"] == bug_intent()["goal"]
        assert received["intent"]["external_links"] == links
        assert received["intent"]["ai_hypotheses"][0]["status"] == "ai_hypothesis"
        reproduction, simulated_check = received["intent"]["sections"]
        assert reproduction["kind"] == "reproduction"
        assert "低帧率" not in reproduction["items"][0]["text"]
        assert "低帧率" in received["intent"]["next_action"]
        assert simulated_check["kind"] == "checks_tried"
        assert "本地模拟" in simulated_check["items"][0]["text"]
        assert "CL-142" in received["intent"]["scope_summary"]
        for unauthorized in (other_member, other_team):
            assert unauthorized.list_work_intents(direction="incoming")["items"] == []
            assert unauthorized.read_work_intent(handoff_id=item["handoff_id"])["status"] == "not_found"

        screenshot = workspace / "crash.png"
        video = workspace / "retest.mp4"
        screenshot_bytes = b"\x89PNG\r\n\x1a\nfixture"
        video_bytes = b"\x00\x00\x00\x18ftypmp42" + b"x" * (9 * 1024 * 1024)
        screenshot.write_bytes(screenshot_bytes)
        video.write_bytes(video_bytes)
        monkeypatch.setattr(mcp_server, "sidecar", lambda: sender)
        media_draft = call_mcp_tool(
            "create_work_intent_tool",
            {
                **draft_args,
                "command_id": "draft-with-media",
                "evidence_paths": [{"path": "crash.png", "role": "screenshot"}],
                "demo_paths": ["retest.mp4"],
            },
            server=server,
        )
        assert media_draft["unresolved_demo_indices"] == []
        assert media_draft["unresolved_evidence_indices"] == []
        assert [entry["file_name"] for entry in media_draft["intent"]["media"]] == ["retest.mp4", "crash.png"]
        corrupted_id = "work-handoff_corrupt-media"
        media_root = sender.work_intents.media_root(sender_id.user_id)
        staged_image = media_root / media_draft["intent"]["media"][1]["media_id"]
        staged_image.write_bytes(b"x" * len(screenshot_bytes))
        rejected = sender.team.submit_work_handoff_media(
            {
                "handoff_id": corrupted_id,
                "intent_id": media_draft["intent_id"],
                "intent_revision": 1,
                "workspace_id": "project-a",
                "intent": media_draft["intent"],
                "recipients": [{"kind": "user", "ref": "gz10001"}],
            },
            media_root,
        )
        assert rejected == {"status": "rejected", "reason": "work_intent_media_digest_mismatch"}
        assert recipient.read_work_intent(handoff_id=corrupted_id)["status"] == "not_found"
        staged_image.write_bytes(screenshot_bytes)
        screenshot.write_bytes(b"source changed after creating the draft")
        media_handoff = call_mcp_tool(
            "handoff_work_intent_tool",
            {
                **handoff_args, "command_id": "handoff-with-media",
                "intent_id": media_draft["intent_id"], "recipients": [{"kind": "user", "ref": "gz10001"}],
            },
            server=server,
        )
        assert media_handoff["status"] == "ok", media_handoff
        monkeypatch.setattr(mcp_server, "sidecar", lambda: recipient)
        media_delivery = call_mcp_tool(
            "read_work_intent_tool", {"handoff_id": media_handoff["handoff_id"]}, server=server,
        )
        assert "local_path" not in str(media_delivery) and str(workspace) not in str(media_delivery)
        for media_item, original in zip(media_delivery["intent"]["media"], (video_bytes, screenshot_bytes)):
            download_args = {"handoff_id": media_handoff["handoff_id"], "media_id": media_item["media_id"]}
            assert other_member.read_work_intent(**download_args)["status"] == "not_found"
            denied = other_member.team.download_work_handoff_media(
                media_handoff["handoff_id"], media_item, tmp_path / "unauthorized-download",
            )
            assert denied["status"] == "not_found"
            downloaded = call_mcp_tool("read_work_intent_tool", download_args, server=server)
            assert downloaded["status"] == "ok", downloaded
            assert Path(downloaded["local_path"]).read_bytes() == original
        access_change = sender.team.set_project_access(
            "project-a", access_mode="restricted", allowed_user_ids=[],
            actor=sender_id,
        )
        assert access_change["status"] == "ok", access_change
        assert recipient.list_work_intents(direction="incoming")["items"] == []
        assert recipient.read_work_intent(handoff_id=item["handoff_id"])["status"] == "not_found"
        assert recipient.read_work_intent(**download_args)["status"] == "not_found"
        assert not (tmp_path / "unauthorized-download").exists()
    finally:
        stop_server(broker)


@pytest.mark.parametrize("url", [
    "file:///tmp/private.md",
    "javascript:alert(1)",
    "https://user:password@example.test/document",
    "https://example.test/document\nanother-line",
])
def test_work_intent_rejects_invalid_external_links(url: str) -> None:
    with pytest.raises(ValueError, match="work_intent_external_link_invalid"):
        normalize_work_intent_payload(
            {**bug_intent(), "external_links": [{"kind": "document", "url": url}]},
            owner_user_id="gz1001",
        )


def test_work_intent_rejects_misclassified_evidence_and_stale_updates(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "sender")
    sidecar.state.register_identity("gz1001")
    path = tmp_path / "project"
    path.mkdir()
    sidecar.state.enable_workspace(path, workspace_id="project-a")
    arguments = {"command_id": "draft-1", "workspace_path": str(path)}
    malformed = {**bug_intent(), "confirmed_facts": [{"text": "AI猜测", "status": "ai_hypothesis"}]}
    with pytest.raises(ValueError, match="evidence_status_mismatch"):
        sidecar.create_work_intent(**arguments, intent=malformed)
    with pytest.raises(ValueError, match="sections_type_mismatch"):
        sidecar.create_work_intent(**arguments, intent={**bug_intent(), "intent_type": "new_feature_design"})
    proposed_reproduction = bug_intent()
    proposed_reproduction["sections"][0]["items"][0]["status"] = "inferred"
    with pytest.raises(ValueError, match="reproduction_requires_observation"):
        sidecar.create_work_intent(**arguments, intent=proposed_reproduction)
    draft = sidecar.create_work_intent(**arguments, intent=bug_intent())
    with pytest.raises(RuntimeError, match="command_conflict"):
        sidecar.create_work_intent(**arguments, intent={**bug_intent(), "title": "另一项工作"})
    with pytest.raises(RuntimeError, match="revision_conflict"):
        sidecar.create_work_intent(
            command_id="stale-update", workspace_path=str(path), intent=bug_intent(),
            intent_id=draft["intent_id"], expected_revision=2,
        )


def test_work_intent_binds_registered_demo_revision_and_surfaces_outdated_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sidecar = LocalSidecar(tmp_path / "sender")
    sidecar.state.register_identity("gz1001")
    workspace = tmp_path / "project"
    workspace.mkdir()
    sidecar.state.enable_workspace(workspace, workspace_id="project-a")
    demo = workspace / "demo.md"
    demo.write_text("Demo v1", encoding="utf-8")
    projection = SimpleNamespace(
        workspace_id="project-a",
        owner_user_id="gz1001",
        source=SimpleNamespace(
            locator=str(demo),
            metadata={
                "governed_view_scope_ref": "scope_project",
                "artifact_view_id": "aview_demo",
                "artifact_view_revision": 2,
                "artifact_record_revision": 3,
            },
        ),
    )
    monkeypatch.setattr(sidecar.state, "list_artifact_views", lambda: [projection])
    binding = {
        "status": "bound",
        "artifact_view_revision": 2,
        "accepted_local_record_revision": 3,
        "canonical_view_id": "cview_demo",
        "canonical_resource_id": "cart_demo",
        "canonical_record_revision": 4,
        "canonical_view_revision": 5,
        "canonical_content_digest": sha256_file(demo),
        "view_scope_ref": "scope_project",
    }
    monkeypatch.setattr(sidecar.local_artifact_registry, "get_canonical_view_binding", lambda _id: binding)

    draft = sidecar.create_work_intent(
        command_id="draft-1", workspace_path=str(workspace), intent=bug_intent(),
        demo_paths=["demo.md", "unregistered.md", "../outside.md"],
    )
    assert draft["unresolved_demo_indices"] == [1, 2]
    [attachment] = draft["intent"]["artifacts"]
    assert attachment["exact_selector"]["canonical_view_revision"] == 5
    assert str(workspace) not in str(attachment)
    assert attachment["requirement_status"] == "pending_confirmation"

    demo.write_text("Demo v2", encoding="utf-8")
    retry = sidecar.create_work_intent(
        command_id="draft-1", workspace_path=str(workspace), intent=bug_intent(),
        demo_paths=["demo.md", "unregistered.md", "../outside.md"],
    )
    assert retry == draft
    updated_draft = sidecar.create_work_intent(
        command_id="draft-2", workspace_path=str(workspace), intent=bug_intent(),
        demo_paths=["demo.md"],
    )
    assert updated_draft["unresolved_demo_indices"] == [0]
    assert updated_draft["intent"]["artifacts"] == []


def test_work_intent_binds_registered_bug_evidence_and_reports_missing_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = LocalSidecar(tmp_path / "sender")
    sidecar.state.register_identity("gz1001")
    workspace = tmp_path / "project"
    workspace.mkdir()
    sidecar.state.enable_workspace(workspace, workspace_id="project-a")
    screenshot = workspace / "crash.txt"
    screenshot.write_bytes(b"fixture")
    projection = SimpleNamespace(
        workspace_id="project-a",
        owner_user_id="gz1001",
        source=SimpleNamespace(
            locator=str(screenshot),
            metadata={
                "governed_view_scope_ref": "scope_project",
                "artifact_view_id": "aview_crash",
                "artifact_view_revision": 2,
                "artifact_record_revision": 3,
            },
        ),
    )
    monkeypatch.setattr(sidecar.state, "list_artifact_views", lambda: [projection])
    binding = {
        "status": "bound",
        "artifact_view_revision": 2,
        "accepted_local_record_revision": 3,
        "canonical_view_id": "cview_crash",
        "canonical_resource_id": "cart_crash",
        "canonical_record_revision": 4,
        "canonical_view_revision": 5,
        "canonical_content_digest": sha256_file(screenshot),
        "view_scope_ref": "scope_project",
    }
    monkeypatch.setattr(sidecar.local_artifact_registry, "get_canonical_view_binding", lambda _id: binding)
    monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar)
    report = workspace / "test-results.md"
    report.write_text("local result", encoding="utf-8")
    server = mcp_server.build_mcp_server("legacy")
    arguments = {
        "command_id": "bug-with-evidence",
        "workspace_path": str(workspace),
        "intent": bug_intent(),
        "demo_paths": ["missing-demo.md"],
        "evidence_paths": [
            {"path": str(screenshot), "role": "error_log"},
            {"path": "test-results.md", "role": "test_report"},
            {"path": "../changes.diff", "role": "fix_diff"},
        ],
    }
    draft = call_mcp_tool("create_work_intent_tool", arguments, server=server)
    assert draft["unresolved_demo_indices"] == [0]
    assert draft["unresolved_evidence_indices"] == [1, 2]
    [attachment] = draft["intent"]["artifacts"]
    assert attachment["role"] == "error_log"
    assert attachment["requirement_status"] == "illustrative"
    assert attachment["exact_selector"]["canonical_view_revision"] == 5
    assert str(screenshot) not in str(draft)
    assert "test-results.md" not in str(draft)

    screenshot.write_bytes(b"changed")
    replay = call_mcp_tool("create_work_intent_tool", arguments, server=server)
    assert replay["intent"] == draft["intent"]
    assert replay["revision"] == draft["revision"]
    assert replay["unresolved_evidence_indices"] == draft["unresolved_evidence_indices"]
    updated = call_mcp_tool(
        "create_work_intent_tool",
        {**arguments, "command_id": "changed-evidence", "intent_id": draft["intent_id"], "expected_revision": 1},
        server=server,
    )
    assert updated["intent"]["artifacts"] == []
    assert updated["unresolved_evidence_indices"] == [0, 1, 2]
