from __future__ import annotations

from types import SimpleNamespace

import pytest

from shared_context.contracts.utils import sha256_text
from shared_context.plugin.assist_runtime.application.notification_policy import (
    NotificationPolicy,
)
from shared_context.plugin.assist_runtime.domain._validation import (
    AssistDomainError,
)
from shared_context.plugin.assist_runtime.domain.attention_policy import (
    TaskAttentionPolicy,
)
from shared_context.plugin.assist_runtime.domain.notification_decision import (
    NOTIFICATION_DECISION_SCHEMA,
    NotificationDecision,
    NotificationNoticeItem,
    NotificationOpportunity,
)
from shared_context.plugin.assist_runtime.route_adapters.shared import (
    authority_permission_signal,
)


NOW = "2026-07-29T10:00:00+08:00"


def _decision(
    *,
    intervention: str = "no_op",
    user_message: str | None = None,
    signals: tuple[NotificationOpportunity, ...] = (),
    envelopes: tuple[object, ...] = (),
) -> SimpleNamespace:
    return SimpleNamespace(
        intervention=SimpleNamespace(
            intervention=intervention,
            user_message=user_message,
        ),
        policy_signals=signals,
        envelopes=envelopes,
    )


def test_notification_decision_is_an_exact_closed_round_trip() -> None:
    value = NotificationDecision(
        delivery="deliver",
        required=True,
        reason="required_notice_delivered",
        message="需要先处理权限边界。",
        notice_items=(
            NotificationNoticeItem(
                notice_key=sha256_text("permission"),
                notice_kind="permission_boundary",
            ),
        ),
    )
    serialized = value.to_dict()
    assert serialized["schema"] == NOTIFICATION_DECISION_SCHEMA
    assert NotificationDecision.from_dict(serialized) == value

    with pytest.raises(AssistDomainError, match="fields_invalid"):
        NotificationDecision.from_dict({**serialized, "legacy_message": "x"})
    with pytest.raises(AssistDomainError, match="required_mismatch"):
        NotificationDecision(
            delivery="deliver",
            required=False,
            reason="notice_delivered",
            message="x",
            notice_items=value.notice_items,
        )


def test_required_signal_bypasses_user_silence_but_exact_repeat_is_deduped() -> None:
    signal = NotificationOpportunity(
        notice_key=sha256_text("completion-failure"),
        notice_kind="completion_gate",
        message="当前完成声明尚未通过。",
    )
    policy = TaskAttentionPolicy.default().set_policy("critical_only")
    visibility = NotificationPolicy()

    first, policy = visibility.decide(
        _decision(signals=(signal,)),
        policy,
        observed_at=NOW,
    )
    assert first.delivery == "deliver"
    assert first.required is True
    assert first.notice_items[0].notice_key == signal.notice_key

    repeated, unchanged = visibility.decide(
        _decision(signals=(signal,)),
        policy,
        observed_at=NOW,
    )
    assert repeated.delivery == "suppressed"
    assert repeated.required is True
    assert repeated.reason == "notice_already_delivered"
    assert unchanged == policy


def test_optional_visibility_is_suppressed_without_removing_agent_context() -> None:
    envelope = SimpleNamespace(
        profile_id="project_context.v1",
        envelope_id="envelope_rule_1",
        action_delta="应用当前项目规则",
    )
    decision = _decision(
        intervention="suggest",
        user_message="有一项设计上下文需要留意。",
        envelopes=(envelope,),
    )
    result, policy = NotificationPolicy().decide(
        decision,
        TaskAttentionPolicy.default().set_policy("critical_only"),
        observed_at=NOW,
    )
    assert result.delivery == "suppressed"
    assert result.required is False
    assert result.notice_items[0].notice_kind == "project_context_delta"
    assert decision.envelopes == (envelope,)
    assert policy.delivery_mode == "critical_only"


@pytest.mark.parametrize("capability", ("explain", "apply", "compare"))
def test_initial_design_consumption_is_not_mislabeled_as_design_delta(
    capability: str,
) -> None:
    envelope = SimpleNamespace(
        profile_id="design_decision.v1",
        envelope_id=f"envelope_design_{capability}",
        capability=capability,
        action_delta="使用已治理的设计事实完成当前动作",
    )

    result, policy = NotificationPolicy().decide(
        _decision(
            intervention="suggest",
            user_message="已取得与当前动作有关的设计上下文。",
            envelopes=(envelope,),
        ),
        TaskAttentionPolicy.default(),
        observed_at=NOW,
    )

    assert result == NotificationDecision.none()
    assert policy == TaskAttentionPolicy.default()


def test_silent_load_has_no_user_notification_opportunity() -> None:
    result, policy = NotificationPolicy().decide(
        _decision(
            intervention="silent_load",
            envelopes=(
                SimpleNamespace(
                    profile_id="project_context.v1",
                    envelope_id="envelope_rule_1",
                    action_delta="应用规则",
                ),
            ),
        ),
        TaskAttentionPolicy.default(),
        observed_at=NOW,
    )
    assert result == NotificationDecision.none()
    assert policy == TaskAttentionPolicy.default()


def test_permission_boundary_is_typed_at_authority_normalization() -> None:
    signal = authority_permission_signal(
        {"status": "forbidden", "reason": "permission_denied"},
        route_scope="design_thinking",
        subject_ref="design_1",
    )
    assert signal is not None
    assert signal.notice_kind == "permission_boundary"
    assert signal.required is True
    assert "permission_denied" not in signal.message

    assert (
        authority_permission_signal(
            {"status": "unavailable", "reason": "transport_timeout"},
            route_scope="design_thinking",
            subject_ref="design_1",
        )
        is None
    )


def test_large_mandatory_fanout_is_compressed_without_truncation_or_muting() -> None:
    signals = tuple(
        NotificationOpportunity(
            notice_key=sha256_text(f"conflict-{index}"),
            notice_kind="authority_conflict",
            message="发现正式冲突，需要用户选择。",
        )
        for index in range(20)
    )
    result, policy = NotificationPolicy().decide(
        _decision(signals=signals),
        TaskAttentionPolicy.default().set_policy("critical_only"),
        observed_at=NOW,
    )
    assert result.delivery == "deliver"
    assert result.required is True
    assert len(result.notice_items) == 1
    assert result.notice_items[0].notice_kind == "authority_conflict"
    assert len(policy.notice_records) == 1


def test_compressed_mandatory_fanout_respects_intermediate_message_bound() -> None:
    signals = tuple(
        NotificationOpportunity(
            notice_key=sha256_text(f"long-conflict-{index}"),
            notice_kind="authority_conflict",
            message=f"冲突 {index}: " + ("x" * 1900),
        )
        for index in range(20)
    )

    result, policy = NotificationPolicy().decide(
        _decision(signals=signals),
        TaskAttentionPolicy.default(),
        observed_at=NOW,
    )

    assert result.delivery == "deliver"
    assert result.required is True
    assert len(result.message) == 2000
    assert len(result.notice_items) == 1
    assert len(policy.notice_records) == 1
