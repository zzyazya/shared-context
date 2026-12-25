from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from shared_context.contracts.llm_transport import cli_sandbox_root
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.work_intent import (
    COLLABORATION_INBOUND_PREFIX,
    COLLABORATION_REPLY_PREFIX,
    FORBIDDEN_COLLABORATION_CLI_FLAGS,
    build_inbound_collaboration_prompt,
    build_reply_continuation_prompt,
    normalize_work_intent_payload,
)
from shared_context.plugin import agent_launcher
from shared_context.plugin.agent_launcher import (
    VisibleAgentLauncher,
    build_agent_cli_argv,
    extract_last_assistant_message_from_codex_jsonl,
    find_latest_codex_session,
    validate_collaboration_cli_command,
    validate_collaboration_prompt_attribution,
)


def test_general_intent_allows_flexible_fields_while_preserving_legacy_rules() -> None:
    general = normalize_work_intent_payload(
        {
            "intent_type": "general_intent",
            "title": "帮我检查你本机的端口配置",
            "message": "看一下 18765 端口有没有冲突，顺便贴一下最近的启动报错。",
            "collaboration_mode": "collaborate",
            "thread_id": "thread-001",
            "origin_session": {
                "agent": "antigravity",
                "session_id": "conv-abc-123",
                "summary": "排查局域网联调连接",
            },
        },
        owner_user_id="gz10001",
        workspace_id="ws-demo",
    )
    assert general["intent_type"] == "general_intent"
    assert general["problem"] == ""
    assert "18765" in general["goal"]
    assert general["next_action"] == general["goal"]
    assert general["collaboration_mode"] == "collaborate"
    assert general["thread_id"] == "thread-001"
    assert general["origin_session"]["agent"] == "antigravity"

    # Legacy types still require title + problem + goal.
    with pytest.raises(ValueError, match="work_intent_title_problem_goal_required"):
        normalize_work_intent_payload(
            {
                "intent_type": "bug_diagnosis",
                "title": "仅标题和目标",
                "goal": "没有 problem 字段",
            },
            owner_user_id="gz10001",
        )


def test_prompt_builders_enforce_explicit_attribution_prefixes() -> None:
    inbound = build_inbound_collaboration_prompt(
        handoff_id="work-handoff_1",
        thread_id="thread-1",
        sender_user_id="gz10001",
        sender_display_name="张三",
        recipient_user_id="gz10002",
        workspace_label=r"F:\demo",
        collaboration_mode="collaborate",
        intent={
            "intent_type": "general_intent",
            "title": "更新本地工具包",
            "goal": "拉取最新代码并重启本地 Sidecar",
        },
        expect_reply=True,
    )
    assert inbound.startswith(COLLABORATION_INBOUND_PREFIX)
    assert "张三 (gz10001)" in inbound
    assert "work-handoff_1" in inbound
    assert "inbox_work_intents(action='reply'" in inbound
    validate_collaboration_prompt_attribution(inbound)

    reply = build_reply_continuation_prompt(
        handoff_id="work-handoff_1",
        thread_id="thread-1",
        replier_user_id="gz10002",
        replier_display_name="李四",
        summary="已完成更新并重启，健康检查正常。",
        details="端口 18765 返回 status=ok。",
        execution_agent="codex",
        execution_mode="interactive",
        remote_session_id="11111111-2222-3333-4444-555555555555",
    )
    assert reply.startswith(COLLABORATION_REPLY_PREFIX)
    assert "李四 (gz10002)" in reply
    assert "已完成更新并重启" in reply
    validate_collaboration_prompt_attribution(reply)

    with pytest.raises(ValueError, match="collaboration_prompt_missing_attribution_prefix"):
        validate_collaboration_prompt_attribution("请帮我执行 git pull")


def test_cli_validator_rejects_ephemeral_and_sandbox_and_internal_llm_env(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    for flag in FORBIDDEN_COLLABORATION_CLI_FLAGS:
        with pytest.raises(ValueError, match="collaboration_cli_forbidden_flag"):
            validate_collaboration_cli_command(
                ["codex.exe", flag, "hello"],
                working_dir=ws,
            )

    sandbox = cli_sandbox_root(tmp_path / "home")
    sandbox.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError, match="collaboration_cli_sandbox_workspace_forbidden"):
        validate_collaboration_cli_command(
            ["codex.exe", "hello"],
            working_dir=sandbox,
            home=tmp_path / "home",
        )

    with pytest.raises(ValueError, match="collaboration_cli_internal_llm_flag_forbidden"):
        validate_collaboration_cli_command(
            ["codex.exe", "hello"],
            working_dir=ws,
            env={"SHARED_CONTEXT_INTERNAL_LLM_CALL": "1"},
        )


def test_build_codex_argv_never_skips_chat_history_and_supports_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(agent_launcher, "codex_executable", lambda _env=None: str(fake_codex))

    prompt = f"{COLLABORATION_INBOUND_PREFIX}\n具体任务：检查配置"
    for mode in ("interactive", "quick_query"):
        argv = build_agent_cli_argv(
            agent="codex",
            workspace_path=ws,
            prompt_text=prompt,
            mode=mode,
            reply_output_path=(tmp_path / "out.md" if mode == "quick_query" else None),
            home=tmp_path / "home",
        )
        lowered = [part.casefold() for part in argv]
        for forbidden in FORBIDDEN_COLLABORATION_CLI_FLAGS:
            assert forbidden not in lowered
        assert str(ws.resolve()) in argv

    reply_prompt = f"{COLLABORATION_REPLY_PREFIX}\n结论：已修复"
    resume_argv = build_agent_cli_argv(
        agent="codex",
        workspace_path=ws,
        prompt_text=reply_prompt,
        mode="interactive",
        resume_session_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        home=tmp_path / "home",
    )
    assert resume_argv[1] == "resume"
    assert "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" in resume_argv
    for forbidden in FORBIDDEN_COLLABORATION_CLI_FLAGS:
        assert forbidden not in [part.casefold() for part in resume_argv]


@pytest.mark.skipif(os.name != "nt", reason="Windows collaboration terminal")
@pytest.mark.parametrize("resume", ["", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"])
@pytest.mark.parametrize("mode,support", [
    ("interactive", True), ("interactive", False), ("interactive", None), ("quick_query", True),
])
def test_codex_runner_uses_validated_interactive_flags_only(tmp_path, monkeypatch, resume, mode, support):
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    paths.ensure()
    workspace = tmp_path / "project with spaces"
    workspace.mkdir()
    executable = str(tmp_path / "app" / "resources" / "codex.exe")
    monkeypatch.setattr(agent_launcher, "codex_executable", lambda env: executable)
    probes = []

    def probe(path):
        probes.append(path)
        return support

    monkeypatch.setattr(agent_launcher, "codex_no_daemon_support", probe)
    prompt = f"{COLLABORATION_INBOUND_PREFIX}\n仅从提示文件中读取"
    result = VisibleAgentLauncher(paths).launch(
        actor_user_id="gz10002", agent="codex", workspace_path=workspace,
        prompt_text=prompt, handoff_id="work-handoff_codex", mode=mode,
        resume_session_id=resume, image_paths=["it's a test.png"], dry_run=True,
    )
    preview = result["cli_argv_preview"]
    runner = Path(result["launch_command"][-1]).read_text(encoding="utf-8-sig")
    assert prompt not in runner
    assert preview[0] == executable
    assert probes == ([executable] if mode == "interactive" else [])
    expected = ["--no-daemon"] if mode == "interactive" and support else []
    if mode == "quick_query":
        expected.append("exec")
        assert result["reply_output_file"] in preview
        assert "$promptText | & " in runner
    if resume:
        expected.append("resume")
        assert resume in preview
    else:
        assert "'-i', 'it''s a test.png'" in runner
    assert preview[1:1 + len(expected)] == expected
    assert preview.count("--no-daemon") == expected.count("--no-daemon")
    parts = ["'" + arg.replace("'", "''") + "'" for arg in preview[1:-1]]
    parts.append("'-'" if mode == "quick_query" else "$promptText")
    assert "$cliArgs = @(" + ", ".join(parts) + ")" in runner


def test_visible_launcher_records_audit_archive_and_antigravity_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    paths.ensure()
    ws = tmp_path / "project"
    ws.mkdir()
    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(agent_launcher, "codex_executable", lambda _env=None: str(fake_codex))
    monkeypatch.setattr(agent_launcher, "antigravity_cli_executable", lambda _env=None: "")
    monkeypatch.setattr(agent_launcher, "antigravity_desktop_executable", lambda _env=None: "")
    monkeypatch.setattr(agent_launcher, "copy_text_to_clipboard", lambda _text: True)

    prompt = f"{COLLABORATION_INBOUND_PREFIX}\n来源：张三 -> 本机\n具体要求：运行检查"
    launcher = VisibleAgentLauncher(paths)
    res = launcher.launch(
        actor_user_id="gz10002",
        agent="codex",
        workspace_path=ws,
        prompt_text=prompt,
        handoff_id="work-handoff_audit1",
        mode="interactive",
        dry_run=True,
    )
    assert res["status"] == "ok"
    assert res["history_persisted"] is True
    assert res["visible_terminal"] is True
    archive_path = Path(res["prompt_archive_path"])
    assert archive_path.is_file()
    assert archive_path.read_text(encoding="utf-8") == prompt

    if os.name == "nt":
        runner_text = (paths.runtime / "collaboration" / "launches" / f"{res['launch_id']}.ps1").read_text(
            encoding="utf-8-sig"
        )
        assert "--ephemeral" not in runner_text
        assert "Remove-Item Env:SHARED_CONTEXT_INTERNAL_LLM_CALL" in runner_text

    # Antigravity fallback when CLI is absent copies attributed prompt and audits fallback.
    agy_res = launcher.launch(
        actor_user_id="gz10002",
        agent="antigravity",
        workspace_path=ws,
        prompt_text=prompt,
        handoff_id="work-handoff_audit2",
        mode="interactive",
        dry_run=True,
    )
    assert agy_res["status"] == "fallback_clipboard"
    assert agy_res["clipboard_copied"] is True

    audit_lines = [
        json.loads(line)
        for line in (paths.logs / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(audit_lines) == 2
    assert audit_lines[0]["payload"]["history_persisted"] is True
    assert audit_lines[0]["payload"]["prompt_sha256"] == res["prompt_sha256"]
    assert audit_lines[1]["action"] == "launch_fallback"


def test_codex_session_discovery_and_last_message_extraction(tmp_path: Path) -> None:
    ws = tmp_path / "game-client"
    ws.mkdir()
    sessions_dir = tmp_path / "sessions" / "2026" / "12" / "24"
    sessions_dir.mkdir(parents=True)
    sid = "12345678-1234-5678-1234-567812345678"
    rollout = sessions_dir / f"rollout-2026-12-24T15-00-00-{sid}.jsonl"
    rollout.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {"cwd": str(ws), "id": sid}}),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": f"{COLLABORATION_INBOUND_PREFIX} work-handoff_findme"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "已检查完成：端口 18765 正常监听。"}],
                        },
                    }
                ),
            ]
        ),
        encoding="utf-8",
    )

    found = find_latest_codex_session(
        workspace_path=str(ws),
        prompt_marker="work-handoff_findme",
        sessions_root=tmp_path / "sessions",
    )
    assert found is not None
    assert found["session_id"] == sid
    assert extract_last_assistant_message_from_codex_jsonl(Path(found["transcript_path"])) == (
        "已检查完成：端口 18765 正常监听。"
    )
