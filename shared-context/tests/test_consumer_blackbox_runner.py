from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import pytest

from scripts.consumer_blackbox.runner import (
    PROFILE_MANIFEST,
    TURN_CONFIRMATION,
    ProfileSpec,
    RunSpec,
    SafeRunnerError,
    _load_profile,
    build_app_server_command,
    prepare_profile,
    run_blackbox,
)


def _prepared_profile(tmp_path: Path) -> dict[str, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    shared_context = workspace / "shared-context"
    shared_context.mkdir()
    (shared_context / ".env").write_text("", encoding="utf-8")
    (shared_context / "shared-context.team.env").write_text("", encoding="utf-8")
    runtime_home = tmp_path / "shared-context-runtime"
    (runtime_home / "team-broker").mkdir(parents=True)
    real_home = tmp_path / "real-codex-home"
    real_home.mkdir()
    (real_home / "auth.json").write_text("opaque-real-auth\n", encoding="utf-8")
    (real_home / "config.toml").write_text("model = 'real'\n", encoding="utf-8")
    (real_home / "sessions").mkdir()
    codex_home = tmp_path / "isolated-codex-home"
    sqlite_home = tmp_path / "isolated-sqlite-home"
    prepare_profile(
        ProfileSpec(
            codex_home=codex_home,
            sqlite_home=sqlite_home,
            protected_real_codex_home=real_home,
            workspace=workspace,
            runtime_home=runtime_home,
            hook_python=Path(sys.executable),
            model="test-model",
            provider_name="test_provider",
            provider_base_url="https://example.invalid/api",
        )
    )
    return {
        "workspace": workspace,
        "runtime_home": runtime_home,
        "real_home": real_home,
        "codex_home": codex_home,
        "sqlite_home": sqlite_home,
    }


def _run_spec(paths: dict[str, Path], tmp_path: Path, **overrides: object) -> RunSpec:
    values: dict[str, object] = {
        "codex_command": (sys.executable, str(_fake_app_server(tmp_path))),
        "codex_home": paths["codex_home"],
        "sqlite_home": paths["sqlite_home"],
        "protected_real_codex_home": paths["real_home"],
        "workspace": paths["workspace"],
        "output_dir": tmp_path / "evidence",
        "timeout_seconds": 20.0,
    }
    values.update(overrides)
    return RunSpec(**values)  # type: ignore[arg-type]


def _fake_app_server(tmp_path: Path) -> Path:
    script = tmp_path / "fake_app_server.py"
    if script.exists():
        return script
    script.write_text(
        """
import json
import os
import sys

THREAD_ID = "thr_fake_ephemeral_123"
turn_number = 0

assert "CODEX_HOME" in os.environ
assert "CODEX_SQLITE_HOME" in os.environ
assert "OPENAI_API_KEY" not in os.environ
assert "CODEX_ACCESS_TOKEN" not in os.environ

def emit(value):
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")), flush=True)

for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        emit({"id": request_id, "result": {"userAgent": "fake"}})
    elif method == "initialized":
        pass
    elif method == "account/read":
        assert message["params"]["refreshToken"] is False
        emit({"id": request_id, "result": {"account": None, "requiresOpenaiAuth": False}})
    elif method == "thread/start":
        assert message["params"]["ephemeral"] is True
        assert message["params"]["approvalPolicy"] == "never"
        assert message["params"]["sandbox"] == "read-only"
        thread = {"id": THREAD_ID, "ephemeral": True, "turns": []}
        emit({"id": request_id, "result": {"thread": thread}})
        emit({"method": "thread/started", "params": {"thread": thread}})
    elif method == "turn/start":
        turn_number += 1
        assert message["params"]["threadId"] == THREAD_ID
        assert message["params"]["approvalPolicy"] == "never"
        assert message["params"]["sandboxPolicy"]["type"] == "readOnly"
        turn_id = f"turn_fake_{turn_number}"
        turn = {"id": turn_id, "status": "inProgress", "items": [], "error": None}
        emit({"id": request_id, "result": {"turn": turn}})
        emit({"method": "turn/started", "params": {"turn": turn}})
        emit({
            "method": "item/completed",
            "params": {
                "threadId": THREAD_ID,
                "turnId": turn_id,
                "item": {
                    "type": "agentMessage",
                    "phase": "final_answer",
                    "text": f"fake answer {turn_number}",
                },
            },
        })
        emit({
            "method": "turn/completed",
            "params": {
                "threadId": THREAD_ID,
                "turn": {"id": turn_id, "status": "completed", "items": [], "error": None},
            },
        })
""".lstrip(),
        encoding="utf-8",
    )
    return script


def test_prepare_creates_only_generated_non_secret_profile(tmp_path: Path) -> None:
    paths = _prepared_profile(tmp_path)
    codex_home = paths["codex_home"]
    manifest = json.loads((codex_home / PROFILE_MANIFEST).read_text(encoding="utf-8"))
    config = (codex_home / "config.toml").read_text(encoding="utf-8")

    assert manifest["provenance"] == "generated_from_explicit_non_secret_arguments"
    assert manifest["config_copied"] is False
    assert manifest["auth_copied"] is False
    assert manifest["credential_created_or_read"] is False
    assert not (codex_home / "auth.json").exists()
    assert 'cli_auth_credentials_store = "file"' in config
    assert "mcp_servers" not in config
    assert "sqlite_home" not in config


@pytest.mark.parametrize("bad_layout", ("real", "under_real", "sqlite_inside", "inside_workspace"))
def test_prepare_rejects_non_independent_layout(tmp_path: Path, bad_layout: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    isolated = tmp_path / "isolated"
    sqlite = tmp_path / "sqlite"
    if bad_layout == "real":
        isolated = real
    elif bad_layout == "under_real":
        isolated = real / "test"
    elif bad_layout == "sqlite_inside":
        sqlite = isolated / "sqlite"
    elif bad_layout == "inside_workspace":
        isolated = workspace / "profile"

    with pytest.raises(SafeRunnerError):
        prepare_profile(
            ProfileSpec(
                codex_home=isolated,
                sqlite_home=sqlite,
                protected_real_codex_home=real,
                workspace=workspace,
                runtime_home=runtime,
                hook_python=Path(sys.executable),
                model="model",
                provider_name="provider",
                provider_base_url="https://example.invalid",
            )
        )


def test_profile_rejects_config_tampering_and_workspace_runtime_surfaces(tmp_path: Path) -> None:
    paths = _prepared_profile(tmp_path)
    spec = _run_spec(paths, tmp_path)
    config = paths["codex_home"] / "config.toml"
    config.write_text(config.read_text(encoding="utf-8") + "mcp_servers = {}\n", encoding="utf-8")
    with pytest.raises(SafeRunnerError, match="isolated_config_changed_or_copied"):
        _load_profile(spec)

    paths = _prepared_profile(tmp_path / "second")
    (paths["workspace"] / ".codex").mkdir()
    (paths["workspace"] / ".codex" / "hooks.json").write_text("{}\n", encoding="utf-8")
    with pytest.raises(SafeRunnerError, match="workspace_hooks_not_allowed"):
        _load_profile(_run_spec(paths, tmp_path / "second"))


def test_profile_rejects_linked_auth_file(tmp_path: Path) -> None:
    paths = _prepared_profile(tmp_path)
    source = tmp_path / "independent-source-auth.json"
    source.write_text("opaque\n", encoding="utf-8")
    try:
        os.link(source, paths["codex_home"] / "auth.json")
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    with pytest.raises(SafeRunnerError, match="isolated_codex_home_contains_hardlink"):
        _load_profile(_run_spec(paths, tmp_path))


def test_command_has_only_app_server_and_process_local_mcp(tmp_path: Path) -> None:
    paths = _prepared_profile(tmp_path)
    disabled = _run_spec(paths, tmp_path)
    manifest = _load_profile(disabled)
    command = build_app_server_command(disabled, manifest)
    tail = command[len(disabled.codex_command) :]

    assert "app-server" in tail
    assert "exec" not in tail
    assert "resume" not in tail
    assert "--last" not in tail
    assert "--ephemeral" not in tail
    assert "mcp_servers={}" in tail

    enabled = _run_spec(
        paths,
        tmp_path,
        mcp_mode="shared-context",
        enabled_tools=("assist_checkpoint_tool",),
    )
    enabled_command = build_app_server_command(enabled, manifest)
    override = enabled_command[enabled_command.index("-c", 1) + 3]
    assert "mcp_servers={shared-context={" in override
    assert "required=true" in override
    assert 'enabled_tools=["assist_checkpoint_tool"]' in override

    unsafe = _run_spec(
        paths,
        tmp_path,
        mcp_mode="shared-context",
        enabled_tools=("submit_public_project_work_catalog_tool",),
    )
    with pytest.raises(SafeRunnerError, match="unsafe_or_unknown_mcp_tools"):
        build_app_server_command(unsafe, manifest)


def test_no_turn_fake_app_server_proves_ephemeral_and_host_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _prepared_profile(tmp_path)
    private_host_name = "thr_private_real_host_session_987.jsonl"
    (paths["real_home"] / "sessions" / private_host_name).write_text(
        "opaque-real-session\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-forwarded")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "must-not-be-forwarded")
    evidence = run_blackbox(_run_spec(paths, tmp_path))

    assert evidence["accepted"] is True
    assert evidence["mode"] == "no_turn"
    assert evidence["protocol"]["turn_request_count"] == 0
    assert evidence["protocol"]["ephemeral_observed"] is True
    assert evidence["host_protection"]["unchanged"] is True
    assert evidence["host_protection"]["file_contents_read"] is False
    assert evidence["host_protection"]["credential_contents_read"] is False
    assert evidence["isolated_profile"]["no_turn_auth_unchanged"] is True
    assert evidence["thread"]["persistence"]["absent_from_isolated_persistent_state"] is True
    transcript = (tmp_path / "evidence" / "protocol-events.json").read_text(encoding="utf-8")
    assert "thr_fake_ephemeral_123" not in transcript
    assert "thread_1" in transcript
    persisted_evidence = (tmp_path / "evidence" / "run.json").read_text(encoding="utf-8")
    assert str(paths["real_home"]) not in persisted_evidence
    assert paths["real_home"].name not in persisted_evidence
    assert private_host_name not in persisted_evidence
    assert "protected_real_codex_home" not in evidence["host_protection"]


def test_fake_multi_turn_reuses_one_ephemeral_thread_in_one_process(tmp_path: Path) -> None:
    paths = _prepared_profile(tmp_path)
    prompts = []
    for index in range(2):
        path = paths["workspace"] / f"prompt-{index}.txt"
        path.write_text(f"prompt {index}", encoding="utf-8")
        prompts.append(path)
    evidence = run_blackbox(
        _run_spec(
            paths,
            tmp_path,
            prompts=tuple(prompts),
            allow_model_turns=True,
            turn_confirmation=TURN_CONFIRMATION,
        )
    )

    assert evidence["accepted"] is True
    assert evidence["mode"] == "multi_turn"
    assert evidence["protocol"]["turn_request_count"] == 2
    assert evidence["protocol"]["same_process_same_thread"] is True
    assert [turn["answer"] for turn in evidence["turns"]] == ["fake answer 1", "fake answer 2"]
    assert evidence["command"]["contains_resume"] is False
    assert evidence["command"]["contains_persistent_session"] is False


def test_prompt_cannot_start_process_without_explicit_double_gate(tmp_path: Path) -> None:
    paths = _prepared_profile(tmp_path)
    prompt = paths["workspace"] / "prompt.txt"
    prompt.write_text("must not be sent", encoding="utf-8")
    started = False

    def forbidden_process(*_args: object, **_kwargs: object):
        nonlocal started
        started = True
        raise AssertionError("process must not start")

    with pytest.raises(SafeRunnerError, match="explicit_model_turn_authorization_required"):
        run_blackbox(
            _run_spec(paths, tmp_path, prompts=(prompt,)),
            process_factory=forbidden_process,  # type: ignore[arg-type]
        )
    assert started is False

    with pytest.raises(SafeRunnerError, match="prompt_file_must_live_in_workspace"):
        run_blackbox(
            _run_spec(
                paths,
                tmp_path,
                prompts=(paths["real_home"] / "auth.json",),
                allow_model_turns=True,
                turn_confirmation=TURN_CONFIRMATION,
            ),
            process_factory=forbidden_process,  # type: ignore[arg-type]
        )
    assert started is False
