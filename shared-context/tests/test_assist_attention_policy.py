from __future__ import annotations

from dataclasses import replace

import pytest

from shared_context.contracts.utils import sha256_text
from shared_context.plugin.assist_runtime.application.attention_contracts import (
    ATTENTION_COMMAND_SCHEMA,
    TaskAttentionCommand,
)
from shared_context.plugin.assist_runtime.domain._validation import (
    AssistDomainError,
)
from shared_context.plugin.assist_runtime.domain.attention_policy import (
    ATTENTION_POLICY_SCHEMA,
    MAX_NOTICE_RECORDS,
    NOTICE_KINDS,
    REQUIRED_NOTICE_KINDS,
    SUPPRESSIBLE_NOTICE_KINDS,
    TaskAttentionPolicy,
)


NOW = "2026-07-29T10:00:00+08:00"
LATER = "2026-07-29T10:01:00+08:00"
LATEST = "2026-07-29T10:02:00+08:00"


def _key(label: str) -> str:
    return sha256_text(label)


def _opportunity(
    policy: TaskAttentionPolicy,
    label: str,
    kind: str = "design_delta",
) -> tuple[TaskAttentionPolicy, bool, str]:
    return policy.record_notification_opportunity(
        notice_key=_key(label),
        notice_kind=kind,
        observed_at=NOW,
    )


def _command(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "schema": ATTENTION_COMMAND_SCHEMA,
        "request_id": "attention_request_1",
        "task_id": "task_1",
        "task_generation": 1,
        "expected_task_revision": 3,
        "directive_nonce": "attention_nonce_1",
        "operation": "set_policy",
        "delivery_mode": "standard",
        "allowed_notice_kinds": [],
        "notice_key": "",
        "control_source": "explicit_user_request",
        "control_evidence_ref": "message:user-turn-7",
    }
    value.update(overrides)
    return value


def test_policy_is_an_exact_closed_round_trip_contract() -> None:
    policy = TaskAttentionPolicy.default()
    serialized = policy.to_dict()

    assert serialized == {
        "schema": ATTENTION_POLICY_SCHEMA,
        "delivery_mode": "standard",
        "allowed_notice_kinds": [],
        "notice_records": [],
        "cadence_counters": {
            kind: 0 for kind in sorted(NOTICE_KINDS)
        },
    }
    assert TaskAttentionPolicy.from_dict(serialized) == policy

    unknown = dict(serialized, legacy_muted=True)
    with pytest.raises(AssistDomainError, match="fields_invalid"):
        TaskAttentionPolicy.from_dict(unknown)

    missing = dict(serialized)
    missing.pop("notice_records")
    with pytest.raises(AssistDomainError, match="fields_invalid"):
        TaskAttentionPolicy.from_dict(missing)

    bad_counters = dict(serialized)
    bad_counters["cadence_counters"] = {
        "design_delta": 0,
    }
    with pytest.raises(
        AssistDomainError,
        match="cadence_counter_set_invalid",
    ):
        TaskAttentionPolicy.from_dict(bad_counters)

    impossible_counter = policy.to_dict()
    impossible_counter["cadence_counters"]["design_delta"] = 1
    with pytest.raises(
        AssistDomainError,
        match="cadence_counter_state_invalid",
    ):
        TaskAttentionPolicy.from_dict(impossible_counter)

    impossible_required_counter = policy.to_dict()
    impossible_required_counter["cadence_counters"]["authority_conflict"] = 1
    with pytest.raises(
        AssistDomainError,
        match="required_notice_cadence_forbidden",
    ):
        TaskAttentionPolicy.from_dict(impossible_required_counter)


@pytest.mark.parametrize("state", ("delivered", "dismissed"))
def test_policy_rejects_persisted_dismissal_of_required_notices(
    state: str,
) -> None:
    serialized = TaskAttentionPolicy.default().to_dict()
    serialized["notice_records"] = [
        {
            "notice_key": _key("required-dismissed"),
            "kind": "completion_gate",
            "state": state,
            "delivered_at": NOW,
            "dismissed_at": LATER,
        }
    ]

    with pytest.raises(
        AssistDomainError,
        match="required_notice_dismissal_forbidden",
    ):
        TaskAttentionPolicy.from_dict(serialized)


@pytest.mark.parametrize(
    ("field", "error"),
    (
        ("notice_records", "attention_notice_records_array_required"),
        ("cadence_counters", "attention_cadence_counters_mapping_required"),
    ),
)
def test_policy_deserialization_closes_collection_type_errors(
    field: str,
    error: str,
) -> None:
    serialized = TaskAttentionPolicy.default().to_dict()
    serialized[field] = None

    with pytest.raises(AssistDomainError, match=f"^{error}$"):
        TaskAttentionPolicy.from_dict(serialized)


@pytest.mark.parametrize(
    ("field", "error"),
    (
        ("notice_records", "notice_records_array_required"),
        ("cadence_counters", "cadence_counters_array_required"),
    ),
)
def test_policy_constructor_closes_collection_type_errors(
    field: str,
    error: str,
) -> None:
    policy = TaskAttentionPolicy.default()

    with pytest.raises(AssistDomainError, match=error):
        replace(policy, **{field: None})


@pytest.mark.parametrize(
    ("mode", "allowed", "error"),
    (
        ("unknown", (), "delivery_mode_invalid"),
        ("standard", ("design_delta",), "require_allowlist"),
        ("critical_only", ("design_delta",), "require_allowlist"),
        ("allowlist", (), "allowlist_notice_kind_required"),
        ("allowlist", ("completion_gate",), "allowed_notice_kind_invalid"),
    ),
)
def test_policy_mode_matrix_is_closed(
    mode: str,
    allowed: tuple[str, ...],
    error: str,
) -> None:
    with pytest.raises(AssistDomainError, match=error):
        TaskAttentionPolicy.default().set_policy(mode, allowed)


def test_standard_delivery_is_once_per_exact_notice_key() -> None:
    policy, deliver, reason = _opportunity(
        TaskAttentionPolicy.default(),
        "design-v4",
    )
    assert (deliver, reason) == (True, "notice_delivered")
    assert len(policy.notice_records) == 1
    assert set(policy.to_dict()["notice_records"][0]) == {
        "notice_key",
        "kind",
        "state",
        "delivered_at",
        "dismissed_at",
    }
    assert TaskAttentionPolicy.from_dict(policy.to_dict()) == policy
    bad_record = policy.to_dict()
    bad_record["notice_records"][0]["legacy_reason"] = "ignored"
    with pytest.raises(AssistDomainError, match="fields_invalid"):
        TaskAttentionPolicy.from_dict(bad_record)

    replay, deliver, reason = _opportunity(policy, "design-v4")
    assert replay is policy
    assert (deliver, reason) == (False, "notice_already_delivered")

    with pytest.raises(AssistDomainError, match="notice_key_kind_conflict"):
        policy.record_notification_opportunity(
            notice_key=_key("design-v4"),
            notice_kind="work_delta",
            observed_at=NOW,
        )


def test_critical_only_and_allowlist_filter_only_suppressible_notices() -> None:
    quiet = TaskAttentionPolicy.default().set_policy("critical_only")
    unchanged, deliver, reason = _opportunity(
        quiet,
        "quiet-design",
    )
    assert unchanged is quiet
    assert (deliver, reason) == (False, "attention_mode_critical_only")

    required, deliver, reason = _opportunity(
        quiet,
        "quiet-conflict",
        "authority_conflict",
    )
    assert (deliver, reason) == (True, "required_notice_delivered")
    assert required.notice_records[-1].notice_kind == "authority_conflict"

    selective = TaskAttentionPolicy.default().set_policy(
        "allowlist",
        ("design_delta",),
    )
    selective, deliver, reason = _opportunity(
        selective,
        "allowed-design",
    )
    assert (deliver, reason) == (True, "notice_delivered")
    blocked, deliver, reason = _opportunity(
        selective,
        "blocked-work",
        "work_delta",
    )
    assert blocked is selective
    assert (deliver, reason) == (False, "attention_kind_not_allowed")


def test_dismissed_record_count_drives_exponential_cadence() -> None:
    policy, deliver, _reason = _opportunity(
        TaskAttentionPolicy.default(),
        "notice-a",
    )
    assert deliver
    policy = policy.dismiss_notice(_key("notice-a"), dismissed_at=LATER)
    assert policy.dismissed_count("design_delta") == 1
    assert policy.cadence_interval("design_delta") == 2
    assert policy.cadence_counter("design_delta") == 0

    policy, deliver, reason = _opportunity(policy, "notice-b")
    assert (deliver, reason) == (False, "attention_cadence_throttled")
    assert policy.cadence_counter("design_delta") == 1
    policy, deliver, reason = _opportunity(policy, "notice-c")
    assert (deliver, reason) == (True, "notice_delivered")
    assert policy.cadence_counter("design_delta") == 0

    policy = policy.dismiss_notice(_key("notice-c"), dismissed_at=LATER)
    assert policy.dismissed_count("design_delta") == 2
    assert policy.cadence_interval("design_delta") == 4
    for label, expected_count in (
        ("notice-d", 1),
        ("notice-e", 2),
        ("notice-f", 3),
    ):
        policy, deliver, reason = _opportunity(policy, label)
        assert (deliver, reason) == (
            False,
            "attention_cadence_throttled",
        )
        assert policy.cadence_counter("design_delta") == expected_count
    policy, deliver, reason = _opportunity(policy, "notice-g")
    assert (deliver, reason) == (True, "notice_delivered")
    assert policy.cadence_counter("design_delta") == 0
    policy = policy.dismiss_notice(_key("notice-g"), dismissed_at=LATEST)
    assert policy.dismissed_count("design_delta") == 3
    assert policy.cadence_interval("design_delta") == 8
    for index in range(8):
        policy, deliver, reason = _opportunity(
            policy,
            f"notice-cap-{index}",
        )
        if index < 7:
            assert (deliver, reason) == (
                False,
                "attention_cadence_throttled",
            )
        else:
            assert (deliver, reason) == (True, "notice_delivered")
    policy = policy.dismiss_notice(_key("notice-cap-7"), dismissed_at=LATEST)
    assert policy.dismissed_count("design_delta") == 4
    assert policy.cadence_interval("design_delta") == 8


def test_feedback_resets_cadence_and_restore_never_replays_old_notice() -> None:
    policy, _deliver, _reason = _opportunity(
        TaskAttentionPolicy.default(),
        "notice-a",
    )
    policy = policy.dismiss_notice(_key("notice-a"), dismissed_at=LATER)
    policy, deliver, _reason = _opportunity(policy, "notice-b")
    assert not deliver and policy.cadence_counter("design_delta") == 1

    policy = policy.restore_notice(_key("notice-a"))
    assert policy.dismissed_count("design_delta") == 0
    assert policy.cadence_counter("design_delta") == 0
    restored = next(
        item for item in policy.notice_records if item.notice_key == _key("notice-a")
    )
    assert restored.state == "delivered"
    assert restored.dismissed_at == ""

    replay, deliver, reason = _opportunity(policy, "notice-a")
    assert replay is policy
    assert (deliver, reason) == (False, "notice_already_delivered")

    policy, deliver, _reason = _opportunity(policy, "notice-c")
    assert deliver
    policy = policy.dismiss_notice(_key("notice-c"), dismissed_at=LATEST)
    policy, deliver, _reason = _opportunity(policy, "notice-d")
    assert not deliver and policy.cadence_counter("design_delta") == 1
    reset = policy.set_policy("critical_only")
    assert reset.cadence_counter("design_delta") == 0


def test_reset_restores_standard_mode_without_deleting_once_only_history() -> None:
    policy, _deliver, _reason = _opportunity(
        TaskAttentionPolicy.default(),
        "notice-a",
    )
    policy = policy.dismiss_notice(_key("notice-a"), dismissed_at=LATER)
    policy = policy.set_policy("allowlist", ("work_delta",))
    reset = policy.reset()

    assert reset.delivery_mode == "standard"
    assert reset.allowed_notice_kinds == ()
    assert reset.notice_records[0].state == "delivered"
    assert all(item.opportunity_count == 0 for item in reset.cadence_counters)
    replay, deliver, reason = _opportunity(reset, "notice-a")
    assert replay is reset
    assert (deliver, reason) == (False, "notice_already_delivered")


@pytest.mark.parametrize("required_kind", sorted(REQUIRED_NOTICE_KINDS))
def test_required_notices_bypass_mode_dismiss_and_cadence(
    required_kind: str,
) -> None:
    policy = TaskAttentionPolicy.default().set_policy("critical_only")
    policy, deliver, reason = _opportunity(
        policy,
        f"required-{required_kind}",
        required_kind,
    )
    assert (deliver, reason) == (True, "required_notice_delivered")

    duplicate, deliver, reason = _opportunity(
        policy,
        f"required-{required_kind}",
        required_kind,
    )
    assert duplicate is policy
    assert (deliver, reason) == (False, "notice_already_delivered")
    with pytest.raises(
        AssistDomainError,
        match="required_notice_not_dismissible",
    ):
        policy.dismiss_notice(
            _key(f"required-{required_kind}"),
            dismissed_at=LATER,
        )


def test_notice_capacity_suppresses_optional_but_never_mutes_required() -> None:
    policy = TaskAttentionPolicy.default()
    for index in range(MAX_NOTICE_RECORDS):
        policy, deliver, reason = _opportunity(policy, f"notice-{index}")
        assert (deliver, reason) == (True, "notice_delivered")
    before = policy.notice_records

    full, deliver, reason = _opportunity(policy, "notice-overflow")
    assert full is policy
    assert (deliver, reason) == (
        False,
        "attention_notice_capacity_exhausted",
    )
    assert full.notice_records == before

    full, deliver, reason = _opportunity(
        policy,
        "required-overflow",
        "completion_gate",
    )
    assert (deliver, reason) == (
        True,
        "required_notice_delivered",
    )
    assert len(full.notice_records) == MAX_NOTICE_RECORDS
    assert before[0] not in full.notice_records
    assert full.notice_records[-1].notice_key == _key("required-overflow")
    assert full.notice_records[-1].notice_kind == "completion_gate"

    with pytest.raises(AssistDomainError, match="notice_records_too_many"):
        replace(
            policy,
            notice_records=(
                *policy.notice_records,
                replace(
                    policy.notice_records[-1],
                    notice_key=_key("record-513"),
                ),
            ),
        )


def test_command_is_exact_round_trip_and_applies_policy_operations() -> None:
    command = TaskAttentionCommand.from_dict(
        _command(
            delivery_mode="allowlist",
            allowed_notice_kinds=["work_delta", "design_delta"],
        )
    )
    assert TaskAttentionCommand.from_dict(command.to_dict()) == command
    policy = command.apply(TaskAttentionPolicy.default(), changed_at=NOW)
    assert policy.delivery_mode == "allowlist"
    assert policy.allowed_notice_kinds == ("design_delta", "work_delta")

    policy, deliver, _reason = _opportunity(policy, "design-to-dismiss")
    assert deliver
    dismiss = TaskAttentionCommand.from_dict(
        _command(
            operation="dismiss_notice",
            delivery_mode="",
            notice_key=_key("design-to-dismiss"),
        )
    )
    policy = dismiss.apply(policy, changed_at=LATER)
    assert policy.notice_records[0].state == "dismissed"

    restore = TaskAttentionCommand.from_dict(
        _command(
            operation="restore_notice",
            delivery_mode="",
            notice_key=_key("design-to-dismiss"),
        )
    )
    policy = restore.apply(policy, changed_at=LATEST)
    assert policy.notice_records[0].state == "delivered"

    reset = TaskAttentionCommand.from_dict(
        _command(operation="reset", delivery_mode="")
    )
    policy = reset.apply(policy, changed_at=LATEST)
    assert policy.delivery_mode == "standard"


@pytest.mark.parametrize(
    "updates",
    (
        {"operation": "set_policy", "delivery_mode": ""},
        {
            "operation": "set_policy",
            "delivery_mode": "standard",
            "allowed_notice_kinds": ["design_delta"],
        },
        {"operation": "set_policy", "delivery_mode": "allowlist"},
        {
            "operation": "set_policy",
            "delivery_mode": "critical_only",
            "notice_key": _key("unexpected"),
        },
        {"operation": "dismiss_notice", "delivery_mode": ""},
        {
            "operation": "dismiss_notice",
            "delivery_mode": "standard",
            "notice_key": _key("notice"),
        },
        {
            "operation": "restore_notice",
            "delivery_mode": "",
            "allowed_notice_kinds": ["design_delta"],
            "notice_key": _key("notice"),
        },
        {
            "operation": "reset",
            "delivery_mode": "",
            "notice_key": _key("notice"),
        },
        {"control_source": "agent_inference"},
        {"control_evidence_ref": ""},
    ),
)
def test_command_operation_matrix_rejects_ambiguous_or_inferred_controls(
    updates: dict[str, object],
) -> None:
    with pytest.raises(AssistDomainError):
        TaskAttentionCommand.from_dict(_command(**updates))


def test_command_rejects_unknown_missing_and_non_array_fields() -> None:
    unknown = _command()
    unknown["legacy_mute"] = True
    with pytest.raises(AssistDomainError, match="fields_invalid"):
        TaskAttentionCommand.from_dict(unknown)

    missing = _command()
    missing.pop("control_evidence_ref")
    with pytest.raises(AssistDomainError, match="fields_invalid"):
        TaskAttentionCommand.from_dict(missing)

    malformed = _command(allowed_notice_kinds="design_delta")
    with pytest.raises(AssistDomainError):
        TaskAttentionCommand.from_dict(malformed)
