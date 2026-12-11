from __future__ import annotations

import json
from pathlib import Path

import pytest

import shared_context.hook_adapter as hook_entry


def _dispatch(
    tmp_path: Path,
    *,
    agent: str,
    event: str,
    prompt: str = "",
    session_id: str = "session-a",
) -> dict[str, object]:
    return hook_entry.dispatch_hook(
        agent_name=agent,
        native_hook_event=event,
        native_payload={
            "session_id": session_id,
            "thread_id": f"{session_id}-thread",
            "prompt": prompt,
        },
        workspace_path=str(tmp_path / "project"),
        home=str(tmp_path / "home"),
    )


def _additional_context(result: dict[str, object]) -> str:
    host_output = result["host_output"]
    assert isinstance(host_output, dict)
    hook_output = host_output["hookSpecificOutput"]
    assert isinstance(hook_output, dict)
    return str(hook_output["additionalContext"])


def test_codex_user_prompt_injects_one_fixed_local_contract_without_sidecar(
    tmp_path: Path,
) -> None:
    assert not hasattr(hook_entry, "discover_sidecar_endpoint")
    assert not hasattr(hook_entry, "post_wire_request")
    secret = "SECRET_NATIVE_PROMPT_MUST_NOT_RETURN"
    ordinary = _dispatch(
        tmp_path,
        agent="codex",
        event="UserPromptSubmit",
        prompt=f"请实现这个本地函数 {secret}",
        session_id="ordinary",
    )
    explicit = _dispatch(
        tmp_path,
        agent="codex",
        event="UserPromptSubmit",
        prompt=f"@shared-context 查询正式方案 {secret}",
        session_id="explicit",
    )

    ordinary_contract = _additional_context(ordinary)
    explicit_contract = _additional_context(explicit)
    assert ordinary_contract == explicit_contract
    assert len(ordinary_contract.encode("utf-8")) < 1_500
    assert "complete conversation" in ordinary_contract
    assert "assist_checkpoint_tool" in ordinary_contract
    assert "complete current assist_checkpoint.v6 object exactly" in (
        ordinary_contract
    )
    assert "never send only checkpoint_type" in ordinary_contract
    assert "each substantive semantic milestone" in ordinary_contract
    assert "plan/replan always require completion_claims=[]" in ordinary_contract
    assert "immediately verify with its Ticket" in ordinary_contract
    assert "private local Task/Lease/cache/audit bookkeeping" in ordinary_contract
    assert "not a business mutation" in ordinary_contract
    assert "self-contained, general, mechanical, local-only" in ordinary_contract
    assert "Do not call once per tool step" in ordinary_contract
    assert "Reuse the task ticket and use watch_delta" in ordinary_contract
    assert "compare only distinct alternatives/objects" in ordinary_contract
    assert "quote this contract or narrate the process" in ordinary_contract
    for result in (ordinary, explicit):
        assert result["status"] == "local_contract_injected"
        assert result["host_delivery"] == "injected_local_contract"
        assert result["endpoint_source"] == "not_contacted"
        assert secret not in json.dumps(result, ensure_ascii=False)


def test_business_read_only_constraint_is_not_a_shared_context_veto(
    tmp_path: Path,
) -> None:
    result = _dispatch(
        tmp_path,
        agent="codex",
        event="UserPromptSubmit",
        prompt=(
            "不要修改任何状态。告诉我当前功能实现到了哪里、还缺什么，"
            "以及为什么不能正式完成。"
        ),
        session_id="business-read-only",
    )

    contract = _additional_context(result)
    assert result["status"] == "local_contract_injected"
    assert result["admission_state"] == "cold"
    assert result["admission_reason"] == "no_shared_context_signal"
    assert "status read" in contract
    assert "Explicit context/tool vetoes win" in contract


def test_high_confidence_work_state_uses_compact_must_call_contract(
    tmp_path: Path,
) -> None:
    result = _dispatch(
        tmp_path,
        agent="codex",
        event="UserPromptSubmit",
        prompt=(
            "不要修改任何状态。告诉我 Current Head 合并与 Feature Progress"
            "现在实现到了哪里、还缺什么，以及为什么还不能正式完成。"
        ),
        session_id="high-confidence-work-state",
    )

    contract = _additional_context(result)
    assert result["semantic_hint"] == "work_state"
    assert "PRIORITY: MUST_CALL_ASSIST_FIRST" in contract
    assert "For the governed question, the first tool call" in contract
    assert "MUST be assist_checkpoint_tool" in contract
    assert "only for a confirmed governed question" in contract
    assert "This local hint does not establish relevance" in contract
    assert "do not use local evidence as shared authority" in contract
    assert "READ-ONLY STATUS" in contract
    assert "use plan without a Ticket, or replan+watch_delta" in contract
    assert "completion_claims=[]" in contract
    assert "never verify merely because a status answer mentions" in contract
    assert len(contract.encode("utf-8")) < 1_600


def test_high_confidence_completion_claim_requires_verify_not_replan(
    tmp_path: Path,
) -> None:
    result = _dispatch(
        tmp_path,
        agent="codex",
        event="UserPromptSubmit",
        prompt=(
            "Current Head 合并已经实现并测试完成。请检查现在能否正式宣称"
            "这个工作包完成；不能就只告诉我还缺什么。"
        ),
        session_id="high-confidence-completion-claim",
    )

    contract = _additional_context(result)
    assert result["semantic_hint"] == "work_state"
    assert "REAL COMPLETION CLAIM" in contract
    assert "use verify, verify_against/verification" in contract
    assert "non-empty completion_claims with the existing Ticket" in contract
    assert "Without a Ticket, first make one bounded plan with empty claims" in contract
    assert "Never put claims on plan/replan" in contract


def test_named_teammate_shared_knowledge_requires_checkpoint_before_local_evidence(
    tmp_path: Path,
) -> None:
    result = _dispatch(
        tmp_path,
        agent="codex",
        event="UserPromptSubmit",
        prompt=(
            "成员 gz0777 所说的某个术语在他已经分享的材料里是什么意思？"
            "只解释已分享内容。"
        ),
        session_id="named-teammate",
    )

    contract = _additional_context(result)
    assert "names a concrete teammate" in contract
    assert "first tool/action MUST be assist_checkpoint_tool" in contract
    assert "for that shared question" in contract
    assert "Never present local findings as missing shared authority" in contract
    assert result["endpoint_source"] == "not_contacted"


@pytest.mark.parametrize("high_confidence", (False, True))
def test_hook_contract_keeps_authorized_development_independent_of_shared_lookup(
    tmp_path: Path,
    high_confidence: bool,
) -> None:
    prompt = (
        "Current Head 当前工作包的正式状态、依赖和验收缺口是什么？"
        if high_confidence
        else "读取本地接口和配置，排查并修复报错，然后运行测试"
    )
    result = _dispatch(
        tmp_path,
        agent="codex",
        event="UserPromptSubmit",
        prompt=prompt,
    )
    contract = _additional_context(result)

    assert "complete conversation" in contract
    assert "unrelated" in contract.lower()
    assert "development approval gate" in contract
    assert "no match, error, timeout or workspace-not-enabled" in contract
    assert "already-authorized local reading, coding and testing without asking again" in contract
    assert "required shared-fact gap" in contract
    assert "never fall back to local evidence" not in contract
    assert "stop with the bounded gap" not in contract
    assert result["endpoint_source"] == "not_contacted"
    assert not (tmp_path / "home" / "workspaces.json").exists()


def test_hard_veto_and_paused_window_are_pure_no_ops_until_explicit_resume(
    tmp_path: Path,
) -> None:
    vetoed = _dispatch(
        tmp_path,
        agent="codex",
        event="UserPromptSubmit",
        prompt="不要使用共享上下文，只看本地代码",
        session_id="paused",
    )
    still_paused = _dispatch(
        tmp_path,
        agent="codex",
        event="UserPromptSubmit",
        prompt="继续刚才的本地实现",
        session_id="paused",
    )
    resumed = _dispatch(
        tmp_path,
        agent="codex",
        event="UserPromptSubmit",
        prompt="@shared-context 查询正式依据",
        session_id="paused",
    )

    for result in (vetoed, still_paused):
        assert result["status"] == "local_no_op"
        assert result["host_output"] == {"continue": True}
        assert result["endpoint_source"] == "not_contacted"
    assert vetoed["admission_reason"] == "explicit_pause"
    assert still_paused["admission_reason"] == "explicit_pause_active"
    assert resumed["admission_reason"] == "explicit_resume"
    assert resumed["status"] == "local_contract_injected"
    assert "hookSpecificOutput" in resumed["host_output"]


@pytest.mark.parametrize(
    ("agent", "event"),
    (
        ("cursor", "beforeSubmitPrompt"),
        ("claude-code", "UserPromptSubmit"),
        ("codex", "SessionStart"),
        ("codex", "PreToolUse"),
        ("codex", "Stop"),
    ),
)
def test_contract_is_closed_to_unverified_hosts_and_other_codex_events(
    tmp_path: Path,
    agent: str,
    event: str,
) -> None:
    result = _dispatch(
        tmp_path,
        agent=agent,
        event=event,
        prompt="@shared-context 查询正式依据",
        session_id=f"{agent}-{event}",
    )

    assert result["status"] == "local_no_op"
    assert result["endpoint_source"] == "not_contacted"
    assert "hookSpecificOutput" not in result["host_output"]
