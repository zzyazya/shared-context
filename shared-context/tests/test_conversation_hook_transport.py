from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from shared_context.hook_adapter import dispatch_hook
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.state import LocalState


def test_antigravity_pre_invocation_injects_once_per_root_conversation(tmp_path: Path) -> None:
    prompt = "Review the project's shared design before making changes"
    native_payload = {"cwd": str(tmp_path), "conversationId": "root", "lastUserInput": prompt, "invocationNum": 0}
    runtime_home = tmp_path / "runtime-state"

    def invoke(**overrides) -> dict:
        return dispatch_hook(
            agent_name="antigravity", native_hook_event="PreInvocation",
            native_payload={**native_payload, **overrides}, workspace_path="", home=str(runtime_home),
        )

    assert invoke(invocationNum=1)["host_output"] == {}
    assert invoke(rootConversationId="parent")["host_output"] == {}
    assert invoke(lastUserInput="do not use shared-context")["host_output"] == {}
    assert invoke()["host_output"] == {}
    first = invoke(lastUserInput="use shared-context for the project design")
    assert first["status"] == "local_contract_injected"
    assert first["endpoint_source"] == "not_contacted"
    assert first["lifecycle"] == "turn_start"
    assert set(first["host_output"]) == {"injectSteps"}
    instructions = first["host_output"]["injectSteps"]
    assert len(instructions) == 1
    assert "consult_context" in instructions[0]["systemMessage"]["systemMessage"]
    assert prompt not in json.dumps(first)
    assert invoke()["host_output"] == {}
    assert invoke(lastUserInput="do not use shared-context")["host_output"] == {}
    assert invoke(lastUserInput="use shared-context for the project design")["host_output"] == {}
    assert "injectSteps" in invoke(conversationId="another-root")["host_output"]


def test_new_host_hooks_send_visible_dialogue_to_local_governance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_home = tmp_path / "state"
    team_home = tmp_path / "team"
    workspace_path = tmp_path / "workspace"
    workspace_path.mkdir()
    state = LocalState(runtime_home, team_home)
    identity = state.register_identity("gz10001")
    state.enable_workspace(workspace_path)
    transcript_root = tmp_path / "antigravity"
    monkeypatch.setenv("SHARED_CONTEXT_ANTIGRAVITY_DATA_ROOT", str(transcript_root))
    transcript = transcript_root / "brain" / "conversation-two" / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {
            "type": "USER_INPUT", "source": "USER_EXPLICIT", "step_index": 0,
            "created_at": "2026-07-08T14:18:27Z",
            "content": "<USER_REQUEST>\n优化切换关卡时的加载提示\n</USER_REQUEST>",
        },
        {
            "type": "PLANNER_RESPONSE", "source": "MODEL", "step_index": 1,
            "content": "PRIVATE_TOOL_RESULT", "tool_calls": [{"name": "view_file"}],
        },
        {
            "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "step_index": 2,
            "content": "加载期间保留上一个画面，并提供明确进度", "thinking": "PRIVATE_REASONING",
        },
    ]
    transcript.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    server = make_sidecar_server("127.0.0.1", 0, runtime_home, team_home, token="test-token")
    service_record = runtime_home / "runtime" / "services" / "sidecar.json"
    service_record.write_text(json.dumps({
        "port": server.server_port, "mode": "sidecar", "auth_scope": "sidecar",
        "home": str(runtime_home),
    }), encoding="utf-8")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def observe(agent: str, event: str, fields: dict, cwd: Path = workspace_path) -> dict:
        return dispatch_hook(
            agent_name=agent,
            native_hook_event=event,
            native_payload={"cwd": str(cwd), **fields},
            workspace_path="",
            home=str(runtime_home),
        )

    try:
        code_maker_turn = {"session_id": "session-one", "turn_id": "turn-one"}
        prompt = observe("codemaker", "UserPromptSubmit", {
            **code_maker_turn, "prompt": "界面刷新后状态丢失", "tool_result": "PRIVATE_TOOL_RESULT",
        })
        complete = observe("codemaker", "Stop", {
            **code_maker_turn, "last_assistant_message": "可能是重建时未读取已保存状态",
        })
        antigravity_turn = {
            "conversationId": "conversation-two",
            "fullyIdle": True,
            "lastUserInput": "优化切换关卡时的加载提示",
            "transcriptPath": str(transcript),
        }
        antigravity = observe("antigravity", "Stop", antigravity_turn)
        repeated = observe("antigravity", "Stop", antigravity_turn)
        antigravity_background = observe("antigravity", "Stop", {
            **antigravity_turn, "fullyIdle": False, "lastUserInput": "BACKGROUND",
        })
        unregistered = observe(
            "antigravity", "Stop", {**antigravity_turn, "lastUserInput": "UNREGISTERED"},
            tmp_path / "other-workspace",
        )
        assert server.hook_ingress.wait_until_idle()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert prompt["host_output"] == {"continue": True}
    assert complete["host_output"] == antigravity["host_output"] == {}
    assert {result["observation_delivery"] for result in (prompt, complete, antigravity, repeated, unregistered)} == {"forwarded"}
    assert antigravity_background["endpoint_source"] == "not_contacted"
    by_agent = {}
    for inbox_path in state.paths.conversation_inbox.glob("inbox_*.jsonl"):
        rows = [json.loads(line) for line in inbox_path.read_text(encoding="utf-8").splitlines()]
        assert all(row["authenticated_user_id"] == identity.user_id for row in rows)
        assert all(row["central_publish_forbidden"] for row in rows)
        by_agent[rows[0]["agent_name"]] = [(row["role"], row["text"]) for row in rows]
    assert by_agent == {
        "codemaker": [("user", "界面刷新后状态丢失"), ("assistant", "可能是重建时未读取已保存状态")],
        "antigravity": [("user", "优化切换关卡时的加载提示"), ("assistant", "加载期间保留上一个画面，并提供明确进度")],
    }


def test_new_host_observation_fails_open_without_managed_service(tmp_path: Path) -> None:
    result = dispatch_hook(
        agent_name="antigravity",
        native_hook_event="Stop",
        native_payload={"cwd": str(tmp_path), "conversationId": "session", "fullyIdle": True},
        workspace_path="",
        home=str(tmp_path / "not-installed"),
    )

    assert result["host_output"] == {}
    assert result["observation_delivery"] == "sidecar_unavailable"


def test_antigravity_stop_recovers_reply_and_artifacts_without_transcript_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_home = tmp_path / "state"
    team_home = tmp_path / "team"
    workspace_path = tmp_path / "workspace"
    docs_dir = workspace_path / "docs"
    docs_dir.mkdir(parents=True)
    design_doc = docs_dir / "wardrobe-design.md"
    design_doc.write_text("# 衣柜开合与躲藏技术方案\n", encoding="utf-8")

    state = LocalState(runtime_home, team_home)
    state.register_identity("gz0001")
    state.enable_workspace(workspace_path)

    transcript_root = tmp_path / "antigravity"
    monkeypatch.setenv("SHARED_CONTEXT_ANTIGRAVITY_DATA_ROOT", str(transcript_root))
    logs_dir = transcript_root / "brain" / "conv-fallback" / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    compact_records = [
        {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "step_index": 0,
            "created_at": "2026-12-28T10:00:00Z",
            "content": "<USER_REQUEST>\n实现衣柜开合与躲藏方案并落盘文档\n</USER_REQUEST>",
        },
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-28T10:01:00Z",
            "tool_calls": [
                {"name": "write_file", "args": {"Path": json.dumps(str(design_doc))}},
            ],
            "truncated_fields": ["tool_calls"],
        },
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "step_index": 2,
            "created_at": "2026-12-28T10:02:00Z",
            "content": "truncated prefix...",
            "truncated_fields": ["content"],
        },
    ]
    full_records = [
        compact_records[0],
        {
            **compact_records[1],
            "truncated_fields": [],
        },
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "step_index": 2,
            "created_at": "2026-12-28T10:02:00Z",
            "content": "已完成衣柜开合与躲藏系统方案，明确服务端权威状态与 HideCltMod 表现分离。",
        },
    ]
    (logs_dir / "transcript.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in compact_records) + "\n",
        encoding="utf-8",
    )
    (logs_dir / "transcript_full.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in full_records) + "\n",
        encoding="utf-8",
    )

    server = make_sidecar_server("127.0.0.1", 0, runtime_home, team_home, token="test-token")
    (runtime_home / "runtime" / "services" / "sidecar.json").write_text(
        json.dumps({
            "port": server.server_port,
            "mode": "sidecar",
            "auth_scope": "sidecar",
            "home": str(runtime_home),
        }),
        encoding="utf-8",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        res = dispatch_hook(
            agent_name="antigravity",
            native_hook_event="Stop",
            native_payload={
                "cwd": str(workspace_path),
                "conversationId": "conv-fallback",
                "fullyIdle": True,
                "lastUserInput": "实现衣柜开合与躲藏方案并落盘文档",
                # Deliberately omit transcriptPath to verify session_id fallback!
            },
            workspace_path="",
            home=str(runtime_home),
        )
        assert server.hook_ingress.wait_until_idle()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert res["observation_delivery"] == "forwarded"
    inbox_files = list(state.paths.conversation_inbox.glob("inbox_*.jsonl"))
    assert len(inbox_files) == 1
    rows = [json.loads(line) for line in inbox_files[0].read_text(encoding="utf-8").splitlines()]
    assert [(r["role"], r["text"]) for r in rows] == [
        ("user", "实现衣柜开合与躲藏方案并落盘文档"),
        ("assistant", "已完成衣柜开合与躲藏系统方案，明确服务端权威状态与 HideCltMod 表现分离。"),
    ]
    assert all(r["turn_ref_hash"] for r in rows)

    obs_path = state.paths.queue / "artifact-inbox" / "observations.jsonl"
    assert obs_path.is_file()
    obs_rows = [json.loads(line) for line in obs_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(
        o.get("agent_name") == "antigravity" and o.get("relative_path") == "docs/wardrobe-design.md"
        for o in obs_rows
    )


def test_antigravity_history_resolver_discovers_workspace_sessions_and_artifacts(
    tmp_path: Path,
) -> None:
    import sqlite3
    from shared_context.contracts.models import WorkspaceRecord
    from shared_context.plugin.conversation_sources import AntigravityHistoryResolver

    workspace_path = tmp_path / "qz_luaworkspace"
    doc_path = workspace_path / "docs" / "storage-master.md"
    doc_path.parent.mkdir(parents=True)
    doc_path.write_text("# 收纳大师落地方案\n", encoding="utf-8")

    agy_root = tmp_path / "antigravity"
    agy_root.mkdir()
    db_path = agy_root / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT,
            title TEXT,
            workspace_uris TEXT,
            parent_conversation_id TEXT,
            nesting_depth INTEGER
        )
        """
    )
    ws_uri = workspace_path.resolve().as_uri()
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
        ("conv-top", "收纳大师规则玩法开发", json.dumps([ws_uri]), "", 0),
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
        ("conv-sub", "", json.dumps([ws_uri]), "conv-top", 1),
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
        ("conv-other", "其他项目", json.dumps([(tmp_path / "other").resolve().as_uri()]), "", 0),
    )
    conn.commit()
    conn.close()

    for cid, text in (
        ("conv-top", "设计收纳大师规则玩法"),
        ("conv-sub", "subagent internal step"),
        ("conv-other", "unrelated project"),
    ):
        logs_dir = agy_root / "brain" / cid / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        recs = [
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "step_index": 0,
                "created_at": "2026-12-28T09:00:00Z",
                "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
            },
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "step_index": 1,
                "created_at": "2026-12-28T09:01:00Z",
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": json.dumps(str(doc_path))}},
                ],
            },
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "step_index": 2,
                "created_at": "2026-12-28T09:02:00Z",
                "content": "已沉淀收纳大师规则生命周期与双端同步方案。",
            },
        ]
        (logs_dir / "transcript_full.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n",
            encoding="utf-8",
        )

    workspace = WorkspaceRecord(
        workspace_id="qz_luaworkspace",
        display_name="qz_luaworkspace",
        root_path=str(workspace_path),
        enabled=True,
    )
    resolver = AntigravityHistoryResolver(agy_root)
    sources, coverage = resolver.inventory(workspace, history_since_at="2026-12-01T00:00:00Z")

    assert coverage.status == "complete"
    assert len(sources) == 1
    src = sources[0]
    assert src.agent_name == "antigravity"
    assert src.end_cursor == 2
    assert "session" in src.metadata["logical_conversation_identity_refs"]
    assert "window" in src.metadata["logical_conversation_identity_refs"]
    assert any(
        o.get("relative_path") == "docs/storage-master.md"
        for o in src.metadata["artifact_observations"]
    )
    chunk = resolver.read_chunk(src, 0, src.end_cursor, 20, 24_000)
    assert [(m.role, m.text) for m in chunk.messages] == [
        ("user", "设计收纳大师规则玩法"),
        ("assistant", "已沉淀收纳大师规则生命周期与双端同步方案。"),
    ]
