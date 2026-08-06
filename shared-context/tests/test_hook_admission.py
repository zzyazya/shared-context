from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import time

import pytest

from shared_context.hook_admission import (
    GATE_TTL_SECONDS,
    classify_hook,
    high_confidence_work_state_hint,
)


def _prompt(text: str) -> dict[str, str]:
    return {
        "session_id": "session-redacted",
        "thread_id": "thread-redacted",
        "prompt": text,
    }


def test_pause_state_is_atomic_and_never_persists_prompt(tmp_path: Path) -> None:
    home = str(tmp_path / "home")
    secret = "SECRET_PROMPT_MUST_NOT_PERSIST"

    def pause(index: int) -> None:
        decision = classify_hook(
            agent_name="codex",
            native_hook_event="UserPromptSubmit",
            native_payload=_prompt(
                f"不要使用 shared-context {secret} {index}"
            ),
            workspace_path=str(tmp_path / "project"),
            home=home,
            now=1000.0 + index,
        )
        assert decision.state == "paused"

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(pause, range(8)))

    state_files = list((Path(home) / "runtime" / "hook-gate").glob("*.json"))
    assert len(state_files) == 1
    raw = state_files[0].read_text(encoding="utf-8")
    state = json.loads(raw)
    assert set(state) == {"schema", "window_key", "state", "reason", "updated_at"}
    assert state["state"] == "paused"
    assert secret not in raw
    assert not list(state_files[0].parent.glob(".gate-*.tmp"))


def test_expired_gate_state_returns_to_cold_and_is_removed(tmp_path: Path) -> None:
    home = str(tmp_path / "home")
    workspace = str(tmp_path / "project")
    started_at = time.time()
    paused = classify_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload=_prompt("不要使用 shared-context"),
        workspace_path=workspace,
        home=home,
        now=started_at,
    )
    state_path = (
        Path(home) / "runtime" / "hook-gate" / f"{paused.window_key}.json"
    )
    assert state_path.exists()
    expired_at = started_at + GATE_TTL_SECONDS + 1
    os.utime(state_path, (started_at, started_at))

    expired = classify_hook(
        agent_name="codex",
        native_hook_event="Stop",
        native_payload=_prompt(""),
        workspace_path=workspace,
        home=home,
        now=expired_at,
    )

    assert expired.state == "cold"
    assert expired.reason == "no_hook_owned_task"

    classify_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={
            "session_id": "new-session",
            "thread_id": "new-thread",
            "prompt": "不要使用 shared-context",
        },
        workspace_path=workspace,
        home=home,
        now=expired_at,
    )
    assert not state_path.exists()


@pytest.mark.parametrize(
    "text",
    (
        "根据项目当前真实状态告诉我唯一工作包、依赖和解锁项",
        "这个接口当初为什么没有支持批量？实现前先确认团队以前的取舍",
        "请解释 Python 的依赖注入规则，这个问题只需要通用知识",
        "review 这个本地函数并运行现有测试",
    ),
)
def test_policy_fence_leaves_implicit_semantics_to_agent(
    tmp_path: Path,
    text: str,
) -> None:
    decision = classify_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload=_prompt(text),
        workspace_path=str(tmp_path / "project"),
        home=str(tmp_path / "home"),
        now=1000.0,
    )

    assert decision.state == "cold"
    assert decision.reason == "no_shared_context_signal"


@pytest.mark.parametrize(
    ("text", "expected"),
    (
        (
            "不要修改任何状态。告诉我 Current Head 合并与 Feature Progress"
            "现在实现到了哪里、还缺什么，以及为什么还不能正式完成。",
            True,
        ),
        ("请解释工作包依赖规则，这个问题只需要通用知识", False),
        ("不要使用共享上下文，只看本地代码；当前项目状态如何？", False),
        (
            "不要使用共享上下文。告诉我 Current Head 合并与 Feature Progress "
            "现在实现到了哪里、还缺什么，以及为什么还不能正式完成。",
            False,
        ),
    ),
)
def test_high_confidence_work_state_hint_is_local_conservative(
    text: str,
    expected: bool,
) -> None:
    assert high_confidence_work_state_hint(text) is expected


@pytest.mark.parametrize(
    "text",
    (
        "根据项目规则和工作包依赖回答，但不要使用共享上下文",
        "共享上下文不要用，只看本地代码",
        "只看当前项目代码，不要读取其它信息",
        "不要使用插件，仅依据我提供的材料",
        "Do not use shared context; use only the provided text.",
        "No tools, local only.",
    ),
)
def test_policy_fence_hard_veto_wins_over_positive_terms(
    tmp_path: Path,
    text: str,
) -> None:
    decision = classify_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload=_prompt(text),
        workspace_path=str(tmp_path / "project"),
        home=str(tmp_path / "home"),
        now=1000.0,
    )

    assert decision.state == "paused"
    assert decision.reason == "explicit_pause"


@pytest.mark.parametrize(
    "text",
    (
        "@shared-context 帮我找当前项目的正式方案",
        "请使用共享上下文检查历史设计取舍",
        "Use shared context to check the current project rules.",
    ),
)
def test_policy_fence_leaves_explicit_requests_to_agent_semantic_admission(
    tmp_path: Path,
    text: str,
) -> None:
    decision = classify_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload=_prompt(text),
        workspace_path=str(tmp_path / "project"),
        home=str(tmp_path / "home"),
        now=1000.0,
    )

    assert decision.state == "cold"
    assert decision.reason == "agent_semantic_admission"
    assert not list((tmp_path / "home" / "runtime" / "hook-gate").glob("*.json"))


def test_explicit_request_resumes_local_pause_without_contacting_sidecar(
    tmp_path: Path,
) -> None:
    home = str(tmp_path / "home")
    workspace = str(tmp_path / "project")
    identity = _prompt("不要使用共享上下文")
    paused = classify_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload=identity,
        workspace_path=workspace,
        home=home,
        now=1000.0,
    )
    still_paused = classify_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={**identity, "prompt": "继续本地工作"},
        workspace_path=workspace,
        home=home,
        now=1001.0,
    )
    resumed = classify_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={**identity, "prompt": "@shared-context 查询正式依据"},
        workspace_path=workspace,
        home=home,
        now=1002.0,
    )

    assert paused.state == "paused"
    assert still_paused.reason == "explicit_pause_active"
    assert resumed.state == "cold"
    assert resumed.reason == "explicit_resume"
