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
    assert "assist_checkpoint_tool" in instructions[0]["systemMessage"]["systemMessage"]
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
