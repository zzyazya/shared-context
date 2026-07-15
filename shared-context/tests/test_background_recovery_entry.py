from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import threading

from shared_context.contracts.http_client import post_json
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.sidecar import LocalSidecar


def recovery_fixture(tmp_path: Path):
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = sidecar.state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    return sidecar, workspace, workspace_root


def test_background_recovery_requires_inspection_and_explicit_confirmation(
    tmp_path: Path,
) -> None:
    sidecar, workspace, workspace_root = recovery_fixture(tmp_path)
    sidecar.window_activity.record(
        workspace,
        {
            "agent_name": "cursor",
            "native_hook_event": "beforeSubmitPrompt",
            "window_identity_reliable": False,
            "observed_order": 100,
        },
    )

    inspected = sidecar.inspect_background_recovery(str(workspace_root))
    target = inspected["targets"]["permanent_anonymous_unknown_guards"][0]
    preview = sidecar.confirm_background_recovery(
        str(workspace_root),
        reason="Cursor process was closed after a crash",
        agent_name=target["agent_name"],
        guard_kind=target["guard_kind"],
    )

    assert inspected["target_count"] == 1
    assert preview["status"] == "confirmation_required"
    assert sidecar.window_activity.background_admission(workspace.workspace_id)[
        "allowed"
    ] is False


def test_confirmed_background_recovery_is_exact_and_audited(tmp_path: Path) -> None:
    sidecar, workspace, workspace_root = recovery_fixture(tmp_path)
    sidecar.window_activity.record(
        workspace,
        {
            "agent_name": "cursor",
            "native_hook_event": "beforeSubmitPrompt",
            "window_identity_reliable": False,
            "observed_order": 100,
        },
    )
    target = sidecar.inspect_background_recovery(str(workspace_root))["targets"][
        "permanent_anonymous_unknown_guards"
    ][0]

    recovered = sidecar.confirm_background_recovery(
        str(workspace_root),
        reason="User confirmed the crashed Cursor turn ended",
        agent_name=target["agent_name"],
        guard_kind=target["guard_kind"],
        expected_generation=target["generation"],
        confirmed_by_user=True,
    )

    assert recovered["status"] == "recovered"
    assert recovered["background_admission"]["allowed"] is True
    assert recovered["remaining_targets"][
        "permanent_anonymous_unknown_guards"
    ] == []
    receipt = sidecar.window_activity.get_background_recovery_receipt(
        recovered["recovery_id"]
    )
    assert receipt is not None
    assert receipt["expected_generation"] == target["generation"]
    assert receipt["confirmed_by"] == "gz1270"
    replay = sidecar.confirm_background_recovery(
        str(workspace_root),
        reason="User confirmed the crashed Cursor turn ended",
        agent_name=target["agent_name"],
        guard_kind=target["guard_kind"],
        expected_generation=target["generation"],
        confirmed_by_user=True,
    )
    status = sidecar.get_background_recovery_status(
        recovered["recovery_id"]
    )
    assert replay["status"] == "recovered"
    assert replay["replayed"] is True
    assert replay["recovery_id"] == recovered["recovery_id"]
    assert status["receipt"]["recovery_id"] == recovered["recovery_id"]
    audit_rows = [
        json.loads(line)
        for line in (tmp_path / "home" / "logs" / "audit.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert audit_rows[-1]["event_type"] == "window_background_recovery"
    assert audit_rows[-1]["decision"] == "allow"


def test_stale_background_recovery_confirmation_cannot_clear_new_generation(
    tmp_path: Path,
) -> None:
    sidecar, workspace, workspace_root = recovery_fixture(tmp_path)
    for observed_order in (100, 200):
        sidecar.window_activity.record(
            workspace,
            {
                "agent_name": "cursor",
                "native_hook_event": "beforeSubmitPrompt",
                "window_identity_reliable": False,
                "observed_order": observed_order,
            },
        )
        if observed_order == 100:
            stale = sidecar.inspect_background_recovery(str(workspace_root))[
                "targets"
            ]["permanent_anonymous_unknown_guards"][0]

    rejected = sidecar.confirm_background_recovery(
        str(workspace_root),
        reason="Old confirmation",
        agent_name=stale["agent_name"],
        guard_kind=stale["guard_kind"],
        expected_generation=stale["generation"],
        confirmed_by_user=True,
    )

    assert rejected["status"] == "rejected"
    assert rejected["reason"] == "guard_recovery_generation_conflict"
    assert sidecar.window_activity.background_admission(workspace.workspace_id)[
        "allowed"
    ] is False


def test_first_recovery_inspection_materializes_stale_window_target(
    tmp_path: Path,
) -> None:
    sidecar, workspace, workspace_root = recovery_fixture(tmp_path)
    old = datetime.now(timezone.utc) - timedelta(hours=3)
    sidecar.window_activity.record(
        workspace,
        {
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
            "window_id_hash": "opaque-window",
            "session_id_hash": "opaque-session",
            "window_identity_reliable": True,
            "session_identity_reliable": True,
            "observed_at": old.isoformat(),
            "observed_order": 100,
        },
    )

    inspected = sidecar.inspect_background_recovery(str(workspace_root))

    assert inspected["target_count"] == 1
    assert inspected["targets"]["reliable_unknown_windows"][0][
        "window_id_hash"
    ] == "opaque-window"
    assert inspected["background_admission"]["allowed"] is False


def test_http_string_false_does_not_confirm_background_recovery(
    tmp_path: Path,
) -> None:
    sidecar, workspace, workspace_root = recovery_fixture(tmp_path)
    sidecar.window_activity.record(
        workspace,
        {
            "agent_name": "cursor",
            "native_hook_event": "beforeSubmitPrompt",
            "window_identity_reliable": False,
            "observed_order": 100,
        },
    )
    target = sidecar.inspect_background_recovery(str(workspace_root))["targets"][
        "permanent_anonymous_unknown_guards"
    ][0]
    server = make_sidecar_server(
        "127.0.0.1",
        0,
        tmp_path / "home",
        tmp_path / "team",
        token="secret",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = post_json(
            f"http://127.0.0.1:{server.server_port}/background-recovery/confirm",
            {
                "workspace_path": str(workspace_root),
                "reason": "must remain a preview",
                "agent_name": target["agent_name"],
                "guard_kind": target["guard_kind"],
                "expected_generation": target["generation"],
                "confirmed_by_user": "false",
            },
            token="secret",
        )
        assert result == {
            "status": "invalid_request",
            "reason": "json_boolean_required:confirmed_by_user",
        }
        assert sidecar.window_activity.background_admission(
            workspace.workspace_id
        )["allowed"] is False
    finally:
        server.shutdown()
        server.server_close()


def test_http_string_false_does_not_expand_trigger_to_all_workspaces(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    sidecar = LocalSidecar(home, team)
    sidecar.state.register_identity("gz1270")
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    sidecar.state.enable_workspace(first, workspace_id="first")
    sidecar.state.enable_workspace(second, workspace_id="second")
    server = make_sidecar_server(
        "127.0.0.1",
        0,
        home,
        team,
        token="secret",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = post_json(
            f"http://127.0.0.1:{server.server_port}/triggers/run",
            {
                "workspace_path": str(first),
                "event": "service_reconcile",
                "all_workspaces": "false",
                "force": "false",
            },
            token="secret",
            timeout=30,
        )
        assert result == {
            "status": "invalid_request",
            "reason": "json_boolean_required:force",
        }
    finally:
        server.shutdown()
        server.server_close()
