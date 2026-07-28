from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

import shared_context.hook_adapter as hook_entry
from shared_context.plugin.hook_adapter import normalize_agent_hook
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.state import LocalState
from shared_context.plugin.window_activity import WindowActivityTracker


def _enabled_state(tmp_path: Path):
    home = tmp_path / "home"
    team = tmp_path / "team"
    root = tmp_path / "workspace"
    root.mkdir()
    state = LocalState(home, team)
    state.register_identity("gz1001")
    workspace = state.enable_workspace(root)
    return state, home, team, root, workspace


def test_hook_entry_records_activity_before_full_sidecar_construction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state, home, team, root, workspace = _enabled_state(tmp_path)
    payload = {"prompt": "work", "session_id": "session-before-sidecar"}
    normalized = normalize_agent_hook(
        "codex",
        "UserPromptSubmit",
        payload,
        workspace.root_path,
    )[0]

    def fail_sidecar(*_args, **_kwargs):
        raise RuntimeError("unrelated_route_runtime_failed")

    monkeypatch.setattr(hook_entry, "LocalSidecar", fail_sidecar)
    monkeypatch.setattr(hook_entry.sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hook_entry.main(
        [
            "--agent",
            "codex",
            "--event",
            "UserPromptSubmit",
            "--workspace-path",
            str(root),
            "--home",
            str(home),
            "--team-home",
            str(team),
        ]
    ) == 0
    capsys.readouterr()

    window = WindowActivityTracker(state).get_window(
        normalized.payload["window_id_hash"]
    )
    assert window is not None
    assert window["active_operation_count"] == 1
    assert window["activity_generation"] == 1


def test_full_sidecar_does_not_record_early_activity_twice(tmp_path: Path) -> None:
    state, home, team, root, workspace = _enabled_state(tmp_path)
    payload = {"prompt": "work", "session_id": "session-once"}
    early = hook_entry.record_hook_activity_early(
        home=home,
        team_home=team,
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        payload=payload,
        workspace_path=str(root),
    )
    assert early["pre_recorded"] is True
    sidecar = LocalSidecar(home, team)
    sidecar.emit_agent_hook_events(
        "codex",
        "UserPromptSubmit",
        payload,
        str(root),
        window_activity_pre_recorded=True,
    )
    normalized = normalize_agent_hook(
        "codex",
        "UserPromptSubmit",
        payload,
        workspace.root_path,
    )[0]
    window = sidecar.window_activity.get_window(normalized.payload["window_id_hash"])
    assert window is not None
    assert window["active_operation_count"] == 1
    assert window["activity_generation"] == 1


def test_hook_entry_records_early_activity_for_windows_ansi_mojibake_cwd(
    tmp_path: Path,
) -> None:
    state, home, team, _root, _workspace = _enabled_state(tmp_path)
    unicode_root = tmp_path / "共享上下文能力推荐插件"
    unicode_root.mkdir()
    workspace = state.enable_workspace(unicode_root)
    mojibake_cwd = (
        str(unicode_root.resolve())
        .encode("utf-8")
        .decode("gbk", errors="replace")
        .replace("\ufffd", "?")
    )
    payload = {
        "cwd": mojibake_cwd,
        "prompt": "work",
        "session_id": "session-mojibake",
    }

    early = hook_entry.record_hook_activity_early(
        home=home,
        team_home=team,
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        payload=payload,
        workspace_path="",
    )

    assert early["pre_recorded"] is True
    normalized = normalize_agent_hook(
        "codex",
        "UserPromptSubmit",
        payload,
        workspace.root_path,
    )[0]
    window = WindowActivityTracker(state).get_window(
        normalized.payload["window_id_hash"]
    )
    assert window is not None
    assert window["workspace_ids"] == [workspace.workspace_id]
