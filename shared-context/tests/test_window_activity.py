from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import threading

import pytest

from shared_context.contracts.models import ContextEvent, LocalPolicies
from shared_context.plugin.event_definitions import prepare_event_payload
from shared_context.plugin.events import ContextEventDispatcher
from shared_context.plugin.lease_heartbeat import LeaseLostError
from shared_context.plugin.route_registry import RouteRegistry
from shared_context.plugin.sidecar import (
    LocalSidecar,
    background_silence_repeat_interval_seconds,
    background_silence_threshold_seconds,
)
from shared_context.plugin.hook_adapter import normalize_agent_hook
from shared_context.plugin.state import LocalState
from shared_context.plugin.window_activity import (
    WINDOW_ACTIVE_OPERATION_LEASE_SECONDS,
    WindowActivityTracker,
)


def test_long_silence_defaults_are_deliberately_low_frequency(monkeypatch) -> None:
    monkeypatch.delenv("SHARED_CONTEXT_LONG_SILENCE_SECONDS", raising=False)
    monkeypatch.delenv(
        "SHARED_CONTEXT_LONG_SILENCE_REPEAT_SECONDS",
        raising=False,
    )

    assert background_silence_threshold_seconds() == 1800
    assert background_silence_repeat_interval_seconds() == 21600


def test_window_activity_tracks_operations_without_coupling_to_a_route(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)

    started = tracker.record(
        workspace,
        {
            "window_id_hash": "window-a",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "PreToolUse",
            "observed_at": "2026-07-14T10:00:00+00:00",
        },
    )
    assert started["active_operation_count"] == 1

    ordinary = tracker.record(
        workspace,
        {
            "window_id_hash": "window-a",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": "2026-07-14T10:01:00+00:00",
        },
    )
    assert ordinary["active_operation_count"] == 1

    other_window = tracker.record(
        workspace,
        {
            "window_id_hash": "window-b",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "beforeSubmitPrompt",
            "observed_at": "2026-07-14T10:02:00+00:00",
        },
    )
    assert other_window["active_operation_count"] == 1

    other_finished = tracker.record(
        workspace,
        {
            "window_id_hash": "window-b",
            "window_identity_reliable": True,
            "agent_name": "cursor",
            "native_hook_event": "afterAgentResponse",
            "observed_at": "2026-07-14T10:02:30+00:00",
        },
    )
    assert other_finished["active_operation_count"] == 0

    finished = tracker.record(
        workspace,
        {
            "window_id_hash": "window-a",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "PostToolUse",
            "observed_at": "2026-07-14T10:03:00+00:00",
        },
    )
    assert finished["active_operation_count"] == 0
    assert finished["last_activity_at"] == "2026-07-14T10:03:00+00:00"


def test_sidecar_suppresses_silence_during_operation_and_restarts_after_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = LocalSidecar(tmp_path / "local", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = sidecar.state.enable_workspace(root)
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_SECONDS", "60")
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_REPEAT_SECONDS", "3600")
    now = 2_000_000_000

    def observed_at(epoch: int) -> str:
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat()

    sidecar._record_window_activity(
        workspace,
        {
            "window_id_hash": "window-active",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "BeforeShellExecution",
            "observed_at": observed_at(now - 600),
        },
    )
    emitted: list[dict] = []

    def dispatch(*_args, **kwargs):
        emitted.append(dict(kwargs.get("payload", {})))
        return {"status": "ok"}

    monkeypatch.setattr(sidecar, "_dispatch_context_event", dispatch)
    monkeypatch.setattr("shared_context.plugin.sidecar.time.time", lambda: now)
    assert sidecar._emit_long_silence_events(identity) == []

    sidecar._record_window_activity(
        workspace,
        {
            "window_id_hash": "window-active",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": observed_at(now),
        },
    )
    active = sidecar.window_activity.get_window("window-active")
    assert active is not None
    assert active["active_operation_count"] == 1

    sidecar._record_window_activity(
        workspace,
        {
            "window_id_hash": "window-active",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "AfterShellExecution",
            "observed_at": observed_at(now + 1),
        },
    )
    monkeypatch.setattr("shared_context.plugin.sidecar.time.time", lambda: now + 60)
    assert sidecar._emit_long_silence_events(identity) == []
    monkeypatch.setattr("shared_context.plugin.sidecar.time.time", lambda: now + 61)
    assert len(sidecar._emit_long_silence_events(identity)) == 1
    assert emitted[0]["window_id_hash"] == "window-active"
    assert emitted[0]["active_operation_count"] == 0


def test_silence_claim_is_cancelled_when_hook_starts_before_dispatch(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-race",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": "2026-07-14T10:00:00+00:00",
        },
    )
    due = int(datetime(2026, 7, 14, 10, 10, tzinfo=timezone.utc).timestamp())
    claims = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=due,
        lease_owner="worker-a",
    )
    assert len(claims) == 1

    tracker.record(
        workspace,
        {
            "window_id_hash": "window-race",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": "2026-07-14T10:10:01+00:00",
        },
    )
    claim = claims[0]
    admission = tracker.begin_silence_dispatch(
        claim["claim_id"],
        claim["lease_token"],
        lease_owner="worker-a",
        now_epoch=due + 1,
    )
    assert admission["status"] == "cancelled"
    window = tracker.get_window("window-race")
    stored_claim = tracker.get_claim(claim["claim_id"])
    assert window is not None and window["active_operation_count"] == 1
    assert stored_claim is not None and stored_claim["status"] == "cancelled"


def test_inbox_checkpoint_is_monotonic_and_frozen_into_window_episode(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    base_epoch = 2_000_000_000
    tracked = tracker.record(
        workspace,
        {
            "window_id_hash": "window-checkpoint",
            "window_identity_reliable": True,
            "session_id_hash": "session-checkpoint",
            "session_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Stop",
            "observed_at": datetime.fromtimestamp(
                base_epoch,
                timezone.utc,
            ).isoformat(),
        },
    )
    generation = tracked["activity_generation"]

    recorded = tracker.record_inbox_checkpoint(
        workspace.workspace_id,
        "window-checkpoint",
        "inbox-checkpoint",
        12,
    )
    assert recorded == {
        "status": "updated",
        "updated": True,
        "workspace_id": workspace.workspace_id,
        "window_id_hash": "window-checkpoint",
        "inbox_ref_id": "inbox-checkpoint",
        "inbox_high_watermark": 12,
        "activity_generation": generation,
        "activity_generation_changed": False,
    }
    assert tracker.record_inbox_checkpoint(
        workspace.workspace_id,
        "window-checkpoint",
        "inbox-checkpoint",
        9,
    )["status"] == "unchanged"
    assert tracker.record_inbox_checkpoint(
        workspace.workspace_id,
        "window-checkpoint",
        "different-inbox",
        13,
    )["status"] == "inbox_checkpoint_identity_conflict"
    assert tracker.get_window("window-checkpoint")[
        "activity_generation"
    ] == generation

    claim = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=base_epoch + 60,
        lease_owner="worker-checkpoint",
        limit=1,
    )[0]
    assert claim["inbox_ref_id"] == "inbox-checkpoint"
    assert claim["inbox_high_watermark"] == 12
    assert claim["conversation_slice_available"] is True
    assert claim["window_episode_id"].startswith("window_episode_")
    admission = tracker.begin_silence_dispatch(
        claim["claim_id"],
        claim["lease_token"],
        lease_owner="worker-checkpoint",
        now_epoch=base_epoch + 60,
    )
    assert admission["authority"].facts["window_episode_id"] == (
        claim["window_episode_id"]
    )
    assert admission["authority"].facts["inbox_high_watermark"] == 12


def test_sibling_activity_does_not_block_or_cancel_silent_window_authority(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    base_epoch = 2_000_000_000
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-silent",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Stop",
            "observed_at": datetime.fromtimestamp(
                base_epoch,
                timezone.utc,
            ).isoformat(),
            "observed_order": 1,
        },
    )
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-active",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": datetime.fromtimestamp(
                base_epoch + 1,
                timezone.utc,
            ).isoformat(),
            "observed_order": 2,
        },
    )

    claims = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=base_epoch + 60,
        lease_owner="worker-silent",
    )
    assert [item["window_id_hash"] for item in claims] == [
        "window-silent"
    ]
    admission = tracker.begin_silence_dispatch(
        claims[0]["claim_id"],
        claims[0]["lease_token"],
        lease_owner="worker-silent",
        now_epoch=base_epoch + 60,
    )
    assert admission["status"] == "claimed"

    tracker.record(
        workspace,
        {
            "window_id_hash": "window-active",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": datetime.fromtimestamp(
                base_epoch + 61,
                timezone.utc,
            ).isoformat(),
            "observed_order": 3,
        },
    )
    assert tracker.renew_silence_dispatch(
        admission["authority"],
        now_epoch=base_epoch + 61,
    ) is True
    assert tracker.blocked_origin_window_ids(
        workspace.workspace_id
    ) == ["window-active"]
    assert tracker.durable_work_admission(
        workspace.workspace_id,
        origin_window_id_hash="window-silent",
        now_epoch=base_epoch + 61,
    )["allowed"] is True
    assert tracker.durable_work_admission(
        workspace.workspace_id,
        origin_window_id_hash="window-active",
        now_epoch=base_epoch + 61,
    )["allowed"] is False
    assert tracker.durable_work_admission(
        workspace.workspace_id,
        now_epoch=base_epoch + 61,
    )["allowed"] is False
    assert tracker.durable_detached_work_admission(
        workspace.workspace_id,
        now_epoch=base_epoch + 61,
    )["allowed"] is True

    tracker.record(
        workspace,
        {
            "window_id_hash": "window-silent",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": datetime.fromtimestamp(
                base_epoch + 62,
                timezone.utc,
            ).isoformat(),
            "observed_order": 4,
        },
    )
    assert tracker.renew_silence_dispatch(
        admission["authority"],
        now_epoch=base_epoch + 62,
    ) is False
    assert tracker.get_claim(claims[0]["claim_id"])["status"] == (
        "cancelled"
    )


def test_two_workers_can_claim_a_silence_period_only_once(tmp_path: Path) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    first = WindowActivityTracker(state)
    second = WindowActivityTracker(state)
    first.record(
        workspace,
        {
            "window_id_hash": "window-once",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": "2026-07-14T10:00:00+00:00",
        },
    )
    due = int(datetime(2026, 7, 14, 10, 10, tzinfo=timezone.utc).timestamp())
    claimed = first.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=due,
        lease_owner="worker-a",
    )
    duplicate = second.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=due,
        lease_owner="worker-b",
    )
    assert len(claimed) == 1
    assert duplicate == []


def test_unreliable_fallback_window_identity_is_durably_fail_closed(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-reliable-existing",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": "2026-07-14T09:00:00+00:00",
        },
    )
    result = tracker.record(
        workspace,
        {
            "window_id_hash": "window-default-fallback",
            "window_identity_reliable": False,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": "2026-07-14T10:00:00+00:00",
        },
    )
    assert result["tracked"] is False
    assert tracker.get_window("window-default-fallback") is None
    reset = tracker.record(
        workspace,
        {
            "window_id_hash": "window-default-fallback",
            "window_identity_reliable": False,
            "agent_name": "codex",
            "native_hook_event": "afterAgentResponse",
            "observed_at": "2026-07-14T10:01:00+00:00",
        },
    )
    assert reset["tracked"] is False
    assert reset["operation_liveness"] == "recent_activity"
    admission = tracker.background_admission(
        workspace.workspace_id,
        now_epoch=int(
            datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc).timestamp()
        ),
    )
    assert admission["allowed"] is False
    assert admission["reason"] == "operation_liveness_unknown"
    assert tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=int(
            datetime(2026, 7, 14, 11, 0, tzinfo=timezone.utc).timestamp()
        ),
        lease_owner="worker-a",
    ) == []


def test_missing_window_reliability_is_not_inferred_from_hash(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)

    result = tracker.record(
        workspace,
        {
            "window_id_hash": "unattested-window",
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": "2026-07-14T10:00:00+00:00",
        },
    )

    assert result["tracked"] is False
    assert tracker.get_window("unattested-window") is None


def test_string_reliability_flags_are_not_treated_as_attestation(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)

    window = tracker.record(
        workspace,
        {
            "window_id_hash": "string-window",
            "window_identity_reliable": "true",
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": "2026-07-14T10:00:00+00:00",
        },
    )
    assert window["tracked"] is False
    assert tracker.get_window("string-window") is None

    session = tracker.record(
        workspace,
        {
            "window_id_hash": "strict-window",
            "window_identity_reliable": True,
            "session_id_hash": "unattested-session",
            "session_identity_reliable": "false",
            "agent_name": "codex",
            "native_hook_event": "SessionStart",
            "observed_at": "2026-07-14T10:01:00+00:00",
        },
    )
    assert session["tracked"] is True
    assert session["session_identity_reliable"] is False


def test_stale_active_operation_remains_unknown_after_two_hours_and_blocks_maintenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = LocalSidecar(tmp_path / "local", tmp_path / "team")
    sidecar.state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = sidecar.state.enable_workspace(root)
    started_epoch = int(
        datetime(2026, 7, 14, 10, 0, tzinfo=timezone.utc).timestamp()
    )
    sidecar.window_activity.record(
        workspace,
        {
            "window_id_hash": "window-long-operation",
            "session_id_hash": "session-long-operation",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": datetime.fromtimestamp(
                started_epoch, timezone.utc
            ).isoformat(),
        },
    )
    after_lease = started_epoch + WINDOW_ACTIVE_OPERATION_LEASE_SECONDS + 1
    first = sidecar.window_activity.background_admission(
        workspace.workspace_id,
        now_epoch=after_lease,
    )
    much_later = sidecar.window_activity.background_admission(
        workspace.workspace_id,
        now_epoch=after_lease + (8 * 60 * 60),
    )
    assert first["allowed"] is False
    assert first["reason"] == "operation_liveness_unknown"
    assert first["newly_unknown_stale_operation_count"] == 1
    assert much_later["allowed"] is False
    assert much_later["reason"] == "operation_liveness_unknown"
    assert sidecar.window_activity.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=after_lease,
        lease_owner="worker-a",
    ) == []

    monkeypatch.setattr(
        "shared_context.plugin.window_activity.time.time",
        lambda: after_lease,
    )
    maintenance = sidecar._run_context_trigger_for_workspace(
        workspace,
        trigger_name="service_reconcile",
        min_interval_seconds=3600,
        force=False,
    )
    assert maintenance["status"] == "skipped"
    assert maintenance["reason"] == "operation_liveness_unknown"


@pytest.mark.parametrize(
    ("terminal_event", "expected_lifecycle"),
    [
        ("Stop", "active"),
        ("afterAgentResponse", "active"),
        ("SessionEnd", "closed"),
    ],
)
def test_reliable_terminal_resolves_operation_liveness_unknown(
    tmp_path: Path,
    terminal_event: str,
    expected_lifecycle: str,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    started_epoch = int(
        datetime(2026, 7, 14, 10, 0, tzinfo=timezone.utc).timestamp()
    )
    base = {
        "window_id_hash": "window-terminal",
        "session_id_hash": "session-terminal",
        "window_identity_reliable": True,
        "agent_name": "codex",
    }
    tracker.record(
        workspace,
        {
            **base,
            "native_hook_event": "UserPromptSubmit",
            "observed_at": datetime.fromtimestamp(
                started_epoch, timezone.utc
            ).isoformat(),
        },
    )
    after_lease = started_epoch + WINDOW_ACTIVE_OPERATION_LEASE_SECONDS + 1
    assert tracker.background_admission(
        workspace.workspace_id,
        now_epoch=after_lease,
    )["reason"] == "operation_liveness_unknown"

    resolved = tracker.record(
        workspace,
        {
            **base,
            "native_hook_event": terminal_event,
            "observed_at": datetime.fromtimestamp(
                after_lease + 1, timezone.utc
            ).isoformat(),
        },
    )
    assert resolved["operation_liveness"] == "idle"
    assert resolved["active_operation_count"] == 0
    assert resolved["lifecycle_status"] == expected_lifecycle
    assert tracker.background_admission(
        workspace.workspace_id,
        now_epoch=after_lease + 2,
    )["allowed"] is True


def test_reliable_session_start_supersedes_same_agent_session_unknown(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    started_epoch = int(
        datetime(2026, 7, 14, 10, 0, tzinfo=timezone.utc).timestamp()
    )
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-old",
            "session_id_hash": "session-shared",
            "session_identity_reliable": True,
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": datetime.fromtimestamp(
                started_epoch, timezone.utc
            ).isoformat(),
        },
    )
    after_lease = started_epoch + WINDOW_ACTIVE_OPERATION_LEASE_SECONDS + 1
    assert tracker.background_admission(
        workspace.workspace_id,
        now_epoch=after_lease,
    )["allowed"] is False

    started = tracker.record(
        workspace,
        {
            "window_id_hash": "window-new",
            "session_id_hash": "session-shared",
            "session_identity_reliable": True,
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "SessionStart",
            "observed_at": datetime.fromtimestamp(
                after_lease + 1, timezone.utc
            ).isoformat(),
        },
    )
    old = tracker.get_window("window-old")
    assert old is not None
    assert old["lifecycle_status"] == "closed"
    assert old["last_operation_transition"] == "session_start_superseded_unknown"
    assert started["operation_liveness"] == "idle"
    assert tracker.background_admission(
        workspace.workspace_id,
        now_epoch=after_lease + 2,
    )["allowed"] is True


def test_native_session_identity_crosses_cwd_and_terminal_closes_same_operation(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    first_root = tmp_path / "workspace-a"
    second_root = tmp_path / "workspace-b"
    first_root.mkdir()
    second_root.mkdir()
    first_workspace = state.enable_workspace(first_root, workspace_id="workspace-a")
    second_workspace = state.enable_workspace(second_root, workspace_id="workspace-b")
    tracker = WindowActivityTracker(state)
    payload = {"session_id": "native-session-cross-cwd", "prompt": "work"}
    started = normalize_agent_hook(
        "codex", "UserPromptSubmit", payload, str(first_root)
    )[0]
    stopped = normalize_agent_hook(
        "codex", "Stop", payload, str(second_root)
    )[0]
    assert started.payload["window_id_hash"] == stopped.payload["window_id_hash"]
    assert started.payload["session_id_hash"] == stopped.payload["session_id_hash"]

    tracker.record(first_workspace, started.payload)
    terminal = tracker.record(second_workspace, stopped.payload)
    window = tracker.get_window(started.payload["window_id_hash"])
    assert window is not None
    assert terminal["active_operation_count"] == 0
    assert terminal["operation_liveness"] == "idle"
    assert window["workspace_ids"] == ["workspace-a", "workspace-b"]


def test_delayed_old_stop_cannot_overwrite_newer_start_and_links_workspace_conservatively(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    first_root = tmp_path / "workspace-a"
    second_root = tmp_path / "workspace-b"
    first_root.mkdir()
    second_root.mkdir()
    first_workspace = state.enable_workspace(first_root, workspace_id="workspace-a")
    second_workspace = state.enable_workspace(second_root, workspace_id="workspace-b")
    tracker = WindowActivityTracker(state)
    native = {"session_id": "native-session-ordered", "prompt": "work"}

    delayed_stop = normalize_agent_hook(
        "codex", "Stop", native, str(second_root)
    )[0]
    newer_start = normalize_agent_hook(
        "codex", "UserPromptSubmit", native, str(first_root)
    )[0]
    assert (
        delayed_stop.payload["observed_order"]
        < newer_start.payload["observed_order"]
    )
    tracker.record(first_workspace, newer_start.payload)
    ignored = tracker.record(second_workspace, delayed_stop.payload)

    window = tracker.get_window(newer_start.payload["window_id_hash"])
    assert window is not None
    assert ignored["observation_applied"] is False
    assert ignored["reason"] == "stale_observed_order"
    assert window["active_operation_count"] == 1
    assert window["operation_liveness"] == "active"
    assert window["last_operation_transition"] == "start"
    assert window["workspace_ids"] == ["workspace-a", "workspace-b"]
    assert tracker.background_admission("workspace-b")["allowed"] is False


def test_delayed_start_after_newer_idle_activity_blocks_new_workspace(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    first_root = tmp_path / "workspace-a"
    second_root = tmp_path / "workspace-b"
    first_root.mkdir()
    second_root.mkdir()
    first = state.enable_workspace(first_root, workspace_id="workspace-a")
    second = state.enable_workspace(second_root, workspace_id="workspace-b")
    tracker = WindowActivityTracker(state)
    tracker.record(
        first,
        {
            "window_id_hash": "shared-window",
            "window_identity_reliable": True,
            "session_id_hash": "shared-session",
            "session_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": "2026-07-14T10:01:00+00:00",
            "observed_order": 200,
        },
    )
    ignored = tracker.record(
        second,
        {
            "window_id_hash": "shared-window",
            "window_identity_reliable": True,
            "session_id_hash": "shared-session",
            "session_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": "2026-07-14T10:00:00+00:00",
            "observed_order": 100,
        },
    )

    assert ignored["observation_applied"] is False
    assert ignored["operation_liveness"] == "unknown"
    assert ignored["last_operation_transition"] == (
        "stale_start_liveness_unknown"
    )
    assert tracker.background_admission(second.workspace_id)[
        "reason"
    ] == "operation_liveness_unknown"


def test_unreliable_non_operation_activity_has_bounded_suppression(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    observed_epoch = int(
        datetime.fromisoformat("2026-07-14T10:00:00+00:00").timestamp()
    )

    result = tracker.record(
        workspace,
        {
            "window_id_hash": "fallback-window",
            "window_identity_reliable": False,
            "agent_name": "cursor",
            "native_hook_event": "workspaceOpen",
            "observed_at": "2026-07-14T10:00:00+00:00",
            "observed_order": 100,
        },
    )

    assert result["operation_liveness"] == "recent_activity"
    assert tracker.background_admission(
        workspace.workspace_id,
        now_epoch=observed_epoch + 1,
    )["reason"] == "recent_unreliable_activity"
    admitted = tracker.background_admission(
        workspace.workspace_id,
        now_epoch=observed_epoch + 4 * 60 * 60,
    )
    assert admitted["allowed"] is True
    assert admitted["reason"] == "background_admitted"


def test_bounded_unreliable_activity_blocks_discovery_not_durable_work(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    observed_epoch = int(
        datetime.fromisoformat("2026-07-14T10:00:00+00:00").timestamp()
    )

    tracker.record(
        workspace,
        {
            "window_id_hash": "fallback-window",
            "window_identity_reliable": False,
            "agent_name": "codex",
            "native_hook_event": "Stop",
            "observed_at": "2026-07-14T10:00:00+00:00",
            "observed_order": 100,
        },
    )

    discovery = tracker.background_admission(
        workspace.workspace_id,
        now_epoch=observed_epoch + 1,
    )
    durable = tracker.durable_work_admission(
        workspace.workspace_id,
        now_epoch=observed_epoch + 1,
    )
    assert discovery["allowed"] is False
    assert discovery["reason"] == "recent_unreliable_activity"
    assert durable["allowed"] is True
    assert durable["reason"] == "background_admitted"
    assert durable["recent_unreliable_activity_count"] == 1
    assert durable["recent_unreliable_activity_blocks"] is False
    assert tracker.durable_detached_work_admission(
        workspace.workspace_id,
        now_epoch=observed_epoch + 1,
    )["allowed"] is True


def test_durable_work_still_fails_closed_for_anonymous_operation_start(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)

    tracker.record(
        workspace,
        {
            "window_id_hash": "fallback-window",
            "window_identity_reliable": False,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_order": 100,
        },
    )

    durable = tracker.durable_work_admission(workspace.workspace_id)
    assert durable["allowed"] is False
    assert durable["reason"] == "operation_liveness_unknown"
    detached = tracker.durable_detached_work_admission(
        workspace.workspace_id
    )
    assert detached["allowed"] is False
    assert detached["reason"] == "anonymous_operation_liveness_unknown"
    assert tracker.blocked_origin_window_ids(workspace.workspace_id) == []


def test_reliable_new_session_on_same_native_window_resolves_stale_unknown(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    started_epoch = int(
        datetime.fromisoformat("2026-07-14T10:00:00+00:00").timestamp()
    )
    tracker.record(
        workspace,
        {
            "window_id_hash": "native-window",
            "window_identity_reliable": True,
            "session_id_hash": "old-session",
            "session_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": "2026-07-14T10:00:00+00:00",
            "observed_order": 100,
        },
    )
    stale = tracker.background_admission(
        workspace.workspace_id,
        now_epoch=(
            started_epoch + WINDOW_ACTIVE_OPERATION_LEASE_SECONDS + 1
        ),
    )
    assert stale["reason"] == "operation_liveness_unknown"

    recovered = tracker.record(
        workspace,
        {
            "window_id_hash": "native-window",
            "window_identity_reliable": True,
            "session_id_hash": "new-session",
            "session_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "SessionStart",
            "observed_at": "2026-07-14T13:00:00+00:00",
            "observed_order": 200,
        },
    )

    assert recovered["session_id_hash"] == "new-session"
    assert recovered["operation_liveness"] == "idle"
    assert recovered["last_operation_transition"] == "session_start"
    assert tracker.background_admission(workspace.workspace_id)[
        "allowed"
    ] is True


def test_terminal_for_known_window_does_not_clear_anonymous_unknown_guard(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    tracker.record(
        workspace,
        {
            "window_id_hash": "fallback-window",
            "window_identity_reliable": False,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_order": 100,
        },
    )
    tracker.record(
        workspace,
        {
            "window_id_hash": "known-window",
            "session_id_hash": "known-session",
            "session_identity_reliable": True,
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Stop",
            "observed_order": 200,
        },
    )
    admission = tracker.background_admission(workspace.workspace_id)
    assert admission["allowed"] is False
    assert admission["reason"] == "operation_liveness_unknown"
    assert admission["unknown_guard_count"] == 1


def test_terminal_for_one_known_window_does_not_clear_other_window_unknown(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    started_epoch = int(
        datetime(2026, 7, 14, 10, 0, tzinfo=timezone.utc).timestamp()
    )
    for index, window_id in enumerate(("window-a", "window-b"), start=1):
        tracker.record(
            workspace,
            {
                "window_id_hash": window_id,
                "session_id_hash": f"session-{index}",
                "session_identity_reliable": True,
                "window_identity_reliable": True,
                "agent_name": "codex",
                "native_hook_event": "UserPromptSubmit",
                "observed_at": datetime.fromtimestamp(
                    started_epoch, timezone.utc
                ).isoformat(),
                "observed_order": index,
            },
        )
    after_lease = started_epoch + WINDOW_ACTIVE_OPERATION_LEASE_SECONDS + 1
    assert tracker.background_admission(
        workspace.workspace_id,
        now_epoch=after_lease,
    )["operation_liveness_unknown_count"] == 2

    tracker.record(
        workspace,
        {
            "window_id_hash": "window-a",
            "session_id_hash": "session-1",
            "session_identity_reliable": True,
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Stop",
            "observed_at": datetime.fromtimestamp(
                after_lease + 1, timezone.utc
            ).isoformat(),
            "observed_order": 3,
        },
    )
    admission = tracker.background_admission(
        workspace.workspace_id,
        now_epoch=after_lease + 2,
    )
    assert admission["allowed"] is False
    assert admission["unknown_window_count"] == 1
    other = tracker.get_window("window-b")
    assert other is not None
    assert other["operation_liveness"] == "unknown"


def test_fallback_session_start_cannot_supersede_reliable_session_unknown(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    started_epoch = int(
        datetime(2026, 7, 14, 10, 0, tzinfo=timezone.utc).timestamp()
    )
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-old",
            "session_id_hash": "session-shared",
            "session_identity_reliable": True,
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": datetime.fromtimestamp(
                started_epoch, timezone.utc
            ).isoformat(),
            "observed_order": 1,
        },
    )
    after_lease = started_epoch + WINDOW_ACTIVE_OPERATION_LEASE_SECONDS + 1
    tracker.background_admission(workspace.workspace_id, now_epoch=after_lease)
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-new",
            "session_id_hash": "session-shared",
            "session_identity_reliable": False,
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "SessionStart",
            "observed_order": 2,
        },
    )
    old = tracker.get_window("window-old")
    assert old is not None
    assert old["operation_liveness"] == "unknown"
    assert tracker.background_admission(
        workspace.workspace_id,
        now_epoch=after_lease + 1,
    )["allowed"] is False


def test_one_window_produces_independent_silence_claims_for_each_workspace(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    first_root = tmp_path / "workspace-a"
    second_root = tmp_path / "workspace-b"
    first_root.mkdir()
    second_root.mkdir()
    first_workspace = state.enable_workspace(first_root, workspace_id="workspace-a")
    second_workspace = state.enable_workspace(second_root, workspace_id="workspace-b")
    tracker = WindowActivityTracker(state)
    payload = {
        "window_id_hash": "window-multi-workspace",
        "session_id_hash": "session-multi-workspace",
        "window_identity_reliable": True,
        "agent_name": "codex",
        "native_hook_event": "Notification",
        "observed_at": "2026-07-14T10:00:00+00:00",
    }
    tracker.record(first_workspace, payload)
    tracker.record(second_workspace, payload)
    window = tracker.get_window("window-multi-workspace")
    assert window is not None
    assert window["workspace_ids"] == ["workspace-a", "workspace-b"]

    claims = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=int(
            datetime(2026, 7, 14, 10, 10, tzinfo=timezone.utc).timestamp()
        ),
        lease_owner="worker-a",
    )
    assert {claim["workspace_id"] for claim in claims} == {
        "workspace-a",
        "workspace-b",
    }


def test_failed_silence_dispatch_remains_durable_and_retryable(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-retry",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": "2026-07-14T10:00:00+00:00",
        },
    )
    due = int(datetime(2026, 7, 14, 10, 10, tzinfo=timezone.utc).timestamp())
    first = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=due,
        lease_owner="worker-a",
    )[0]
    admission = tracker.begin_silence_dispatch(
        first["claim_id"],
        first["lease_token"],
        lease_owner="worker-a",
        now_epoch=due,
    )
    assert admission["status"] == "claimed"
    failed = tracker.finish_silence_dispatch(
        admission["authority"],
        success=False,
        now_epoch=due,
        error="temporary_dispatch_failure",
    )
    assert failed["status"] == "retryable"
    assert tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=failed["retry_at"] - 1,
        lease_owner="worker-b",
    ) == []
    retried = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=failed["retry_at"],
        lease_owner="worker-b",
    )
    assert len(retried) == 1
    assert retried[0]["claim_id"] == first["claim_id"]
    assert retried[0]["attempt_count"] == 2
    assert retried[0]["window_episode_id"] == first["window_episode_id"]


def test_claim_scan_reaches_window_after_hundred_completed_periods(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    observed_at = "2026-07-14T10:00:00+00:00"
    due = int(datetime(2026, 7, 14, 10, 10, tzinfo=timezone.utc).timestamp())

    for index in range(101):
        tracker.record(
            workspace,
            {
                "window_id_hash": f"window-{index:03d}",
                "window_identity_reliable": True,
                "agent_name": "codex",
                "native_hook_event": "Notification",
                "observed_at": observed_at,
            },
        )

    first_hundred = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=due,
        lease_owner="worker-a",
        limit=100,
    )
    assert len(first_hundred) == 100
    assert [claim["window_id_hash"] for claim in first_hundred] == [
        f"window-{index:03d}" for index in range(100)
    ]
    for claim in first_hundred:
        admission = tracker.begin_silence_dispatch(
            claim["claim_id"],
            claim["lease_token"],
            lease_owner="worker-a",
            now_epoch=due,
        )
        assert admission["status"] == "claimed"
        assert tracker.finish_silence_dispatch(
            admission["authority"],
            success=True,
            now_epoch=due,
        )["status"] == "completed"

    reopened = WindowActivityTracker(state)
    remaining = reopened.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=due,
        lease_owner="worker-b",
        limit=100,
    )
    assert [claim["window_id_hash"] for claim in remaining] == ["window-100"]


def test_claim_limit_is_an_output_limit_independent_of_scan_budget(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)

    for index in range(25):
        tracker.record(
            workspace,
            {
                "window_id_hash": f"limited-window-{index:03d}",
                "window_identity_reliable": True,
                "agent_name": "codex",
                "native_hook_event": "Notification",
                "observed_at": "2026-07-14T10:00:00+00:00",
            },
        )

    claims = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=int(
            datetime(2026, 7, 14, 10, 10, tzinfo=timezone.utc).timestamp()
        ),
        lease_owner="worker-a",
        limit=7,
    )
    assert len(claims) == 7
    assert len({claim["window_id_hash"] for claim in claims}) == 7


def test_session_end_closes_window_and_cancels_outstanding_claim(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-closed",
            "window_identity_reliable": True,
            "session_id_hash": "session-closed",
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": "2026-07-14T10:00:00+00:00",
        },
    )
    due = int(datetime(2026, 7, 14, 10, 10, tzinfo=timezone.utc).timestamp())
    claim = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=due,
        lease_owner="worker-a",
    )[0]

    closed = tracker.record(
        workspace,
        {
            "window_id_hash": "window-closed",
            "window_identity_reliable": True,
            "session_id_hash": "session-closed",
            "agent_name": "codex",
            "native_hook_event": "SessionEnd",
            "observed_at": "2026-07-14T10:10:01+00:00",
        },
    )
    assert closed["lifecycle_status"] == "closed"
    assert closed["active_operation_count"] == 0
    stored_claim = tracker.get_claim(claim["claim_id"])
    assert stored_claim is not None and stored_claim["status"] == "cancelled"
    assert tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=due + 3600,
        lease_owner="worker-b",
    ) == []


def test_dispatch_heartbeat_prevents_takeover_after_original_lease_time(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    first = WindowActivityTracker(state)
    second = WindowActivityTracker(state)
    first.record(
        workspace,
        {
            "window_id_hash": "window-heartbeat",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": "2026-07-14T10:00:00+00:00",
        },
    )
    due = int(datetime(2026, 7, 14, 10, 10, tzinfo=timezone.utc).timestamp())
    claim = first.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=due,
        lease_owner="worker-a",
        lease_seconds=30,
    )[0]
    admission = first.begin_silence_dispatch(
        claim["claim_id"],
        claim["lease_token"],
        lease_owner="worker-a",
        now_epoch=due,
        lease_seconds=30,
    )
    assert admission["status"] == "claimed"
    assert first.renew_silence_dispatch(
        admission["authority"],
        now_epoch=due + 29,
        lease_seconds=60,
    ) is True
    assert second.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=due + 31,
        lease_owner="worker-b",
        lease_seconds=30,
    ) == []


def test_two_trackers_can_initialize_same_sqlite_database_concurrently(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    barrier = threading.Barrier(8)

    def initialize(_: int) -> str:
        barrier.wait(timeout=5)
        return str(WindowActivityTracker(state).db_path)

    with ThreadPoolExecutor(max_workers=8) as pool:
        paths = list(pool.map(initialize, range(8)))
    assert len(set(paths)) == 1


def test_window_older_than_silence_max_age_is_not_claimed(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-too-old",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": "2026-07-14T10:00:00+00:00",
        },
    )
    observed_epoch = int(
        datetime(2026, 7, 14, 10, 0, tzinfo=timezone.utc).timestamp()
    )
    assert tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=observed_epoch + (24 * 60 * 60) + 1,
        lease_owner="worker-a",
    ) == []


def test_hook_activity_is_durable_before_blocking_conversation_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = LocalSidecar(tmp_path / "local", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    sidecar.state.enable_workspace(root)
    capture_entered = threading.Event()
    release_capture = threading.Event()
    errors: list[BaseException] = []
    original_capture = sidecar.conversation_inbox.capture

    def blocking_capture(*args, **kwargs):
        capture_entered.set()
        assert release_capture.wait(timeout=5)
        return original_capture(*args, **kwargs)

    monkeypatch.setattr(sidecar.conversation_inbox, "capture", blocking_capture)
    monkeypatch.setattr(
        sidecar,
        "_dispatch_context_event",
        lambda *_args, **_kwargs: {"status": "ok"},
    )

    def emit_hook() -> None:
        try:
            sidecar.emit_agent_hook_events(
                "codex",
                "UserPromptSubmit",
                {"prompt": "work", "session_id": "session-blocked"},
                str(root),
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    worker = threading.Thread(target=emit_hook)
    worker.start()
    assert capture_entered.wait(timeout=5)
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.time",
        lambda: int(datetime.now(timezone.utc).timestamp()) + 3600,
    )
    assert sidecar._emit_long_silence_events(identity) == []
    release_capture.set()
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert errors == []


def test_sidecar_keeps_each_window_dispatch_result_independent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = LocalSidecar(tmp_path / "local", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = sidecar.state.enable_workspace(root)
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_SECONDS", "60")
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_REPEAT_SECONDS", "86400")
    now = int(datetime(2026, 7, 14, 10, 10, tzinfo=timezone.utc).timestamp())
    for window_id in ("window-a", "window-b"):
        sidecar.window_activity.record(
            workspace,
            {
                "window_id_hash": window_id,
                "window_identity_reliable": True,
                "agent_name": "codex",
                "native_hook_event": "Notification",
                "observed_at": "2026-07-14T10:00:00+00:00",
            },
        )
    clock = {"now": now}
    seen_claim_ids: list[str] = []

    def dispatch(*_args, **kwargs):
        seen_claim_ids.append(
            str(kwargs["producer_execution_authority"].facts["claim_id"])
        )
        if len(seen_claim_ids) == 1:
            clock["now"] += 300
            return {"status": "retryable", "reason": "slow_failure"}
        return {"status": "ok"}

    monkeypatch.setattr("shared_context.plugin.sidecar.time.time", lambda: clock["now"])
    monkeypatch.setattr(sidecar, "_dispatch_context_event", dispatch)
    results = sidecar._emit_long_silence_events(identity)

    assert len(results) == 2
    assert results[0]["claim_status"]["status"] == "retryable"
    assert results[0]["claim_status"]["retry_at"] == clock["now"] + 30
    assert results[1]["claim_status"]["status"] == "completed"
    failed_claim = sidecar.window_activity.get_claim(seen_claim_ids[0])
    assert failed_claim is not None
    assert failed_claim["status"] == "retryable"
    assert failed_claim["retry_at"] == clock["now"] + 30


def test_two_sidecars_dispatch_different_silent_windows_in_parallel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "local"
    team = tmp_path / "team"
    first = LocalSidecar(home, team)
    identity = first.state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = first.state.enable_workspace(root, workspace_id="workspace-a")
    second = LocalSidecar(home, team)
    base_epoch = 2_000_000_000
    for index in range(2):
        first.window_activity.record(
            workspace,
            {
                "window_id_hash": f"window-{index}",
                "window_identity_reliable": True,
                "session_id_hash": f"session-{index}",
                "session_identity_reliable": True,
                "agent_name": "codex",
                "native_hook_event": "Stop",
                "observed_at": datetime.fromtimestamp(
                    base_epoch,
                    timezone.utc,
                ).isoformat(),
                "observed_order": index + 1,
            },
        )
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_SECONDS", "60")
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_REPEAT_SECONDS", "3600")
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.time",
        lambda: base_epoch + 60,
    )
    both_dispatches_started = threading.Event()
    release_dispatch = threading.Event()
    call_lock = threading.Lock()
    calls = 0

    def slow_dispatch(*_args, **kwargs):
        nonlocal calls
        kwargs["execution_guard"]()
        with call_lock:
            calls += 1
            if calls == 2:
                both_dispatches_started.set()
        assert release_dispatch.wait(timeout=5)
        kwargs["execution_guard"]()
        return {"status": "ok"}

    first._dispatch_context_event = slow_dispatch  # type: ignore[method-assign]
    second._dispatch_context_event = slow_dispatch  # type: ignore[method-assign]
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(first._emit_long_silence_events, identity)
        second_future = pool.submit(second._emit_long_silence_events, identity)
        assert both_dispatches_started.wait(timeout=5)
        release_dispatch.set()
        first_results = first_future.result(timeout=5)
        second_results = second_future.result(timeout=5)

    assert calls == 2
    assert len(first_results) == 1
    assert len(second_results) == 1
    assert {
        item["window_id_hash"]
        for item in [*first_results, *second_results]
    } == {"window-0", "window-1"}
    assert all(
        item["claim_status"]["status"] == "completed"
        for item in [*first_results, *second_results]
    )


def test_expired_window_silence_dispatch_is_recovered_with_new_authority(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    base_epoch = 2_000_000_000
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-crash",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Stop",
            "observed_at": datetime.fromtimestamp(
                base_epoch,
                timezone.utc,
            ).isoformat(),
        },
    )
    first_claim = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=base_epoch + 60,
        lease_owner="crashed-worker",
        lease_seconds=60,
        limit=1,
    )[0]
    first = tracker.begin_silence_dispatch(
        str(first_claim["claim_id"]),
        str(first_claim["lease_token"]),
        lease_owner="crashed-worker",
        now_epoch=base_epoch + 60,
        lease_seconds=60,
    )

    retry_claim = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=base_epoch + 121,
        lease_owner="recovery-worker",
        lease_seconds=60,
        limit=1,
    )[0]
    recovered = tracker.begin_silence_dispatch(
        str(retry_claim["claim_id"]),
        str(retry_claim["lease_token"]),
        lease_owner="recovery-worker",
        now_epoch=base_epoch + 121,
        lease_seconds=60,
    )

    assert recovered["status"] == "claimed"
    assert recovered["generation"] == first["generation"] + 1
    with pytest.raises(LeaseLostError):
        tracker.assert_event_execution_authority(
            ContextEvent(
                "gz1001",
                "agent_window_long_silence_observed",
                "sidecar_window_activity_tracker",
                payload={},
            ),
            workspace,
            first["authority"],
            now_epoch=base_epoch + 121,
        )


def test_generic_emit_cannot_forge_producer_owned_long_silence(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "local", tmp_path / "team")
    sidecar.state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = sidecar.state.enable_workspace(root)

    result = sidecar.emit_context_event(
        workspace.root_path,
        event_name="agent_window_long_silence_observed",
        source="sidecar_window_activity_tracker",
        activation="observed_context",
        payload={
            "workspace_id": workspace.workspace_id,
            "window_id_hash": "forged-window",
            "window_identity_reliable": True,
            "window_episode_id": "forged-episode",
            "inbox_ref_id": "",
            "inbox_high_watermark": 0,
            "conversation_slice_available": False,
            "silence_seconds": 600,
            "threshold_seconds": 600,
            "repeat_interval_seconds": 3600,
            "silence_period_id_hash": "forged-period",
            "repeat_index": 0,
            "activity_generation": 1,
            "active_operation_count": 0,
        },
    )

    assert result["status"] == "rejected"
    assert result["reason"] == "producer_execution_authority_required"
    assert result["routes_executed"] == 0


@pytest.mark.parametrize("authority_change", ["activity", "claim"])
def test_producer_authority_change_fences_route_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authority_change: str,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    base_epoch = 2_000_000_000
    tracker.record(
        workspace,
        {
            "window_id_hash": "window-authority",
            "window_identity_reliable": True,
            "session_id_hash": "session-authority",
            "session_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Stop",
            "observed_at": datetime.fromtimestamp(
                base_epoch,
                timezone.utc,
            ).isoformat(),
            "observed_order": 1,
        },
    )
    claim = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=base_epoch + 60,
        lease_owner="producer-a",
        limit=1,
    )[0]
    admission = tracker.begin_silence_dispatch(
        str(claim["claim_id"]),
        str(claim["lease_token"]),
        lease_owner="producer-a",
        now_epoch=base_epoch + 60,
    )
    authority = admission["authority"]
    monkeypatch.setattr(
        "shared_context.plugin.window_activity.time.time",
        lambda: base_epoch + 60,
    )
    committed = False

    class FencedRoute:
        route_scope = "fenced_route"
        subscriptions = frozenset({"agent_window_long_silence_observed"})

        def accepts(self, event):
            return event.action in self.subscriptions

        def run_event(self, *_args, execution_guard, **_kwargs):
            nonlocal committed
            execution_guard()
            if authority_change == "activity":
                tracker.record(
                    workspace,
                    {
                        "window_id_hash": "window-authority",
                        "window_identity_reliable": True,
                        "session_id_hash": "session-authority",
                        "session_identity_reliable": True,
                        "agent_name": "codex",
                        "native_hook_event": "UserPromptSubmit",
                        "observed_at": datetime.fromtimestamp(
                            base_epoch + 61,
                            timezone.utc,
                        ).isoformat(),
                        "observed_order": 2,
                    },
                )
            else:
                tracker.finish_silence_dispatch(
                    authority,
                    success=False,
                    now_epoch=base_epoch + 60,
                    error="claim_changed",
                )
            execution_guard()
            committed = True
            return {"status": "ok", "route_scope": self.route_scope}

    event = ContextEvent(
        identity.user_id,
        "agent_window_long_silence_observed",
        "sidecar_window_activity_tracker",
        workspace_path=workspace.root_path,
        activation="observed_context",
        payload=prepare_event_payload(
            "agent_window_long_silence_observed",
            {
                    "workspace_id": workspace.workspace_id,
                    "window_id_hash": str(claim["window_id_hash"]),
                    "window_identity_reliable": True,
                    "window_episode_id": str(claim["window_episode_id"]),
                    "inbox_ref_id": str(claim["inbox_ref_id"]),
                    "inbox_high_watermark": int(
                        claim["inbox_high_watermark"]
                    ),
                    "conversation_slice_available": bool(
                        claim["conversation_slice_available"]
                    ),
                "silence_seconds": int(claim["silence_seconds"]),
                "threshold_seconds": int(claim["threshold_seconds"]),
                "repeat_interval_seconds": int(
                    claim["repeat_interval_seconds"]
                ),
                "silence_period_id_hash": str(
                    claim["silence_period_id_hash"]
                ),
                "repeat_index": int(claim["repeat_index"]),
                "activity_generation": int(claim["activity_generation"]),
                "active_operation_count": 0,
            },
        ),
    )
    dispatcher = ContextEventDispatcher(
        RouteRegistry([FencedRoute()]),
        producer_authority_verifier=tracker.assert_event_execution_authority,
    )

    with pytest.raises(LeaseLostError):
        dispatcher.dispatch(
            event,
            identity,
            workspace,
            LocalPolicies(),
            producer_execution_authority=authority,
        )
    assert committed is False


def test_explicit_background_recovery_only_resolves_exact_unknown_targets(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    tracker = WindowActivityTracker(state)
    base_epoch = 2_000_000_000
    tracker.record(
        workspace,
        {
            "window_id_hash": "unknown-window",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": datetime.fromtimestamp(
                base_epoch,
                timezone.utc,
            ).isoformat(),
            "observed_order": 1,
        },
    )
    tracker.background_admission(
        workspace.workspace_id,
        now_epoch=base_epoch + WINDOW_ACTIVE_OPERATION_LEASE_SECONDS + 1,
    )

    listed = tracker.list_background_recovery_targets(
        workspace.workspace_id
    )
    assert listed["reliable_unknown_windows"] == [
        {
            "window_id_hash": "unknown-window",
            "agent_name": "codex",
            "unknown_since_at": listed["reliable_unknown_windows"][0][
                "unknown_since_at"
            ],
            "generation": 2,
        }
    ]
    assert listed["raw_text_included"] is False

    recovered = tracker.confirm_background_recovery(
        workspace.workspace_id,
        window_id_hash="unknown-window",
        confirmed_by="gz1001",
        reason="native window was verified closed",
        expected_generation=listed["reliable_unknown_windows"][0][
            "generation"
        ],
    )
    window = tracker.get_window("unknown-window")
    assert recovered["status"] == "recovered"
    assert recovered["known_active_was_not_modified"] is True
    assert window is not None
    assert window["lifecycle_status"] == "closed"
    assert window["operation_liveness"] == "idle"
    assert window["active_operation_count"] == 0

    tracker.record(
        workspace,
        {
            "window_id_hash": "active-window",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": datetime.fromtimestamp(
                base_epoch + 10,
                timezone.utc,
            ).isoformat(),
            "observed_order": 2,
        },
    )
    rejected = tracker.confirm_background_recovery(
        workspace.workspace_id,
        window_id_hash="active-window",
        confirmed_by="gz1001",
        reason="must not override known active",
        expected_generation=tracker.get_window("active-window")[
            "activity_generation"
        ],
    )
    assert rejected == {
        "status": "rejected",
        "reason": "known_active_window_cannot_be_recovered",
    }

    tracker.record(
        workspace,
        {
            "window_id_hash": "anonymous",
            "window_identity_reliable": False,
            "agent_name": "cursor",
            "native_hook_event": "UserPromptSubmit",
            "observed_at": datetime.fromtimestamp(
                base_epoch + 20,
                timezone.utc,
            ).isoformat(),
            "observed_order": 3,
        },
    )
    guard_targets = tracker.list_background_recovery_targets(
        workspace.workspace_id
    )
    assert guard_targets["permanent_anonymous_unknown_guards"][0][
        "agent_name"
    ] == "cursor"
    guard_recovery = tracker.confirm_background_recovery(
        workspace.workspace_id,
        agent_name="cursor",
        guard_kind="operation_liveness_unknown",
        confirmed_by="gz1001",
        reason="native operation was verified terminated",
        expected_generation=guard_targets[
            "permanent_anonymous_unknown_guards"
        ][0]["generation"],
    )
    assert guard_recovery["status"] == "recovered"
    assert guard_recovery["recovery_kind"] == (
        "permanent_anonymous_unknown_guard_removed"
    )


def test_silence_horizon_archives_only_inactive_windows_without_live_claims(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001")
    root = tmp_path / "workspace"
    root.mkdir()
    workspace = state.enable_workspace(root)
    unknown_root = tmp_path / "unknown-workspace"
    unknown_root.mkdir()
    unknown_workspace = state.enable_workspace(unknown_root)
    tracker = WindowActivityTracker(state)
    base_epoch = 2_000_000_000
    for target_workspace, window_id, event_name in (
        (workspace, "idle-old", "Stop"),
        (unknown_workspace, "unknown-old", "UserPromptSubmit"),
    ):
        tracker.record(
            target_workspace,
            {
                "window_id_hash": window_id,
                "window_identity_reliable": True,
                "agent_name": "codex",
                "native_hook_event": event_name,
                "observed_at": datetime.fromtimestamp(
                    base_epoch,
                    timezone.utc,
                ).isoformat(),
            },
        )
    initial_claim = tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=base_epoch + 60,
        lease_owner="worker-a",
        limit=1,
    )
    assert len(initial_claim) == 1

    after_horizon = base_epoch + (24 * 60 * 60) + 61
    assert tracker.claim_due_silences(
        threshold_seconds=60,
        repeat_interval_seconds=3600,
        now_epoch=after_horizon,
        lease_owner="worker-b",
    ) == []
    archived = tracker.get_window("idle-old")
    assert archived is not None
    assert archived["lifecycle_status"] == "archived"
    assert tracker.durable_work_admission(
        workspace.workspace_id,
        now_epoch=after_horizon,
        origin_window_id_hash="idle-old",
    )["allowed"] is True
    unknown = tracker.get_window("unknown-old")
    assert unknown is not None
    assert unknown["operation_liveness"] == "unknown"
    assert unknown["lifecycle_status"] == "active"
