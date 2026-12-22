from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

from shared_context import member_settings
from shared_context.plugin.plugin_llm import load_plugin_llm_config


def test_member_settings_stay_local_and_status_never_returns_key(tmp_path):
    secret = "test-local-only-key"
    result = member_settings.save_member_settings(tmp_path, {
        "endpoint": "https://model.example.test/api/",
        "model": "个人模型",
        "api_key": secret,
    })
    assert result["status"] == "ok" and result["changed"]
    assert result["endpoint"] == "https://model.example.test/api"
    assert result["model"] == "个人模型"
    assert result["api_key_present"]
    assert secret not in json.dumps(result)
    status = member_settings.member_settings_status(tmp_path)
    assert secret not in json.dumps(status)
    assert status["api_key_present"]
    path = tmp_path / "member.env"
    assert member_settings.read_member_env(path)[member_settings.API_KEY_NAME] == secret
    assert not list(tmp_path.glob("*.bak*"))
    assert not list(tmp_path.glob(".member-env-*"))


def test_empty_key_keeps_existing_key_and_repeated_save_does_not_write(tmp_path):
    member_settings.save_member_settings(tmp_path, {"api_key": "existing-test-key"})
    path = tmp_path / "member.env"
    content, timestamp = path.read_bytes(), path.stat().st_mtime_ns
    result = member_settings.save_member_settings(tmp_path, {"api_key": ""})
    assert not result["changed"]
    assert result["api_key_present"]
    assert path.read_bytes() == content
    assert path.stat().st_mtime_ns == timestamp
    result = member_settings.save_member_settings(tmp_path, {"api_key": "existing-test-key"})
    assert not result["changed"]
    assert path.stat().st_mtime_ns == timestamp


def test_protocol_switch_is_local_immediate_and_preserves_the_credential(tmp_path, monkeypatch):
    path = tmp_path / "member.env"
    monkeypatch.setenv("SHARED_CONTEXT_ENV_FILE", str(path))
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL", "chat_completions")
    result = member_settings.save_member_settings(tmp_path, {
        "endpoint": "http://127.0.0.1:15721/v1",
        "model": "test-model", "api_key": "test-local-token",
        "api_protocol": "responses",
    })
    assert result["api_protocol"] == "responses"
    assert load_plugin_llm_config().api_protocol == "responses"
    assert load_plugin_llm_config().api_key == "test-local-token"
    assert "test-local-token" not in json.dumps(result)
    switched = member_settings.save_member_settings(tmp_path, {"api_protocol": "chat_completions"})
    assert switched["api_key_present"]
    assert load_plugin_llm_config().api_protocol == "chat_completions"
    assert load_plugin_llm_config().api_key == "test-local-token"


def test_legacy_member_settings_keep_chat_completions_protocol(tmp_path):
    member_settings.save_member_settings(tmp_path, {"api_key": "existing-test-key"})
    assert member_settings.member_settings_status(tmp_path)["api_protocol"] == "chat_completions"


@pytest.mark.parametrize("cli_model", ["", "gpt-5-codex"])
def test_unity_cli_switch_preserves_http_settings_and_host_key(tmp_path, monkeypatch, cli_model):
    from shared_context.central.steward_llm import load_llm_config

    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(tmp_path))
    monkeypatch.setenv("SHARED_CONTEXT_ENV_FILE", str(tmp_path / "member.env"))
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE", "member")
    monkeypatch.setattr(member_settings, "codex_cli_status", lambda: {"status": "ok"})
    api = {"api_protocol": "chat_completions", "endpoint": "https://llm.example.test/api", "model": "http-model"}
    member_settings.save_member_settings(tmp_path, {**api, "api_key": "host-test-key"})
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_FAST_MODEL", "http-fast")
    monkeypatch.setenv("SHARED_CONTEXT_USER_DISTILLATION_DEEP_MODEL", "http-deep")
    result = member_settings.save_member_settings(tmp_path, {
        "api_protocol": "codex_cli", "cli_model": cli_model, "enabled": "auto",
    })
    assert result["cli_supported"] and result["http_protocol"] == api["api_protocol"]
    assert result["model"] == api["model"] and result["cli_model"] == cli_model
    assert "host-test-key" not in json.dumps(result)
    cli = load_plugin_llm_config()
    assert cli.should_try and not cli.has_api_key and not cli.endpoint
    assert all(cli.model_for(tier) == cli_model for tier in ("fast", "main", "deep"))
    assert load_llm_config().api_key == "host-test-key"
    member_settings.save_member_settings(tmp_path, {**api, "api_key": ""})
    restored = load_plugin_llm_config()
    assert restored.model == "http-model" and restored.api_key == "host-test-key"
    assert restored.model_for("fast") == "http-fast" and restored.model_for("deep") == "http-deep"


def test_cli_inference_probe_uses_draft_without_saving_or_returning_raw_errors(tmp_path, monkeypatch, capsys):
    from shared_context.contracts import llm_transport

    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("SHARED_CONTEXT_CODEX_CLI_BIN", "codex")
    monkeypatch.setenv("SHARED_CONTEXT_CLI_SANDBOX_DIR", str(tmp_path / "sandbox"))
    monkeypatch.setattr(member_settings, "codex_cli_status", lambda: {
        "status": "ok", "provider": "openai", "default_model": "default-model",
    })

    def run(command, **kwargs):
        assert command[command.index("--model") + 1] == "draft-model"
        assert "17 + 25" in kwargs["input"]
        return llm_transport.subprocess.CompletedProcess(command, 1, "", "401 Unauthorized private-test-value")

    monkeypatch.setattr(llm_transport.subprocess, "run", run)
    monkeypatch.setattr("sys.stdin", io.StringIO('{"cli_model":"draft-model"}'))
    assert member_settings.main(["test-cli"]) == 1
    assert json.loads(capsys.readouterr().out) == {"status": "error", "reason": "codex_cli_auth_failed"}
    assert not (tmp_path / "member.env").exists()


def test_unavailable_cli_or_invalid_selection_leaves_settings_unchanged(tmp_path, monkeypatch, capsys):
    member_settings.save_member_settings(tmp_path, {"api_key": "existing-key"})
    path = tmp_path / "member.env"
    before = path.read_bytes()
    failed = {"status": "error", "reason": "codex_cli_login_required"}
    monkeypatch.setattr(member_settings, "codex_cli_status", lambda: failed)
    for action in ("check-cli", "set"):
        monkeypatch.setattr("sys.stdin", io.StringIO('{"api_protocol":" codex_cli "}'))
        assert member_settings.main([action, "--home", str(tmp_path)]) == 1
        assert json.loads(capsys.readouterr().out) == failed
    for invalid in ({"cli_model": "--help"}, {"api_key": "extra-key"}, {"endpoint": "https://another.test"}):
        with pytest.raises(ValueError):
            member_settings.save_member_settings(tmp_path, {"api_protocol": "codex_cli", **invalid})
    assert path.read_bytes() == before


def test_live_plugin_configuration_rotates_and_clears_without_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("SHARED_CONTEXT_AUTOLOAD_ENV_FILES", "0")
    monkeypatch.setenv("SHARED_CONTEXT_ENV_FILE", str(tmp_path / "member.env"))
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "stale-inherited-key")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT", "https://old.example.test/api")
    member_settings.save_member_settings(tmp_path, {
        "api_key": 'new-test-key-with-\\-and-"',
        "endpoint": "https://new.example.test/api",
        "model": "updated-model",
    })
    configured = load_plugin_llm_config()
    assert configured.api_key == 'new-test-key-with-\\-and-"'
    assert configured.endpoint == "https://new.example.test/api"
    assert configured.model == "updated-model"
    assert configured.should_try
    result = member_settings.save_member_settings(tmp_path, {"clear_api_key": True})
    assert not result["api_key_present"]
    cleared = load_plugin_llm_config()
    assert cleared.api_key == ""
    assert not cleared.should_try
    assert "stale-inherited-key" not in (tmp_path / "member.env").read_text(encoding="utf-8")


def test_settings_preserve_unrelated_values_and_replace_legacy_key(tmp_path):
    path = tmp_path / "member.env"
    path.write_text(
        "# local settings\n"
        "SHARED_CONTEXT_PLUGIN_LLM_API_KEY_ENV=LEGACY_PLUGIN_KEY\n"
        "LEGACY_PLUGIN_KEY=legacy-test-key\n"
        "SHARED_CONTEXT_CENTRAL_LLM_API_KEY=central-test-key\n"
        "SHARED_CONTEXT_DESIGN_LLM_TIMEOUT_SECONDS=12\n",
        encoding="utf-8",
    )
    member_settings.save_member_settings(tmp_path, {"api_key": "replacement-test-key"})
    values = member_settings.read_member_env(path)
    assert values[member_settings.API_KEY_NAME] == "replacement-test-key"
    assert "LEGACY_PLUGIN_KEY" not in values
    assert values["SHARED_CONTEXT_CENTRAL_LLM_API_KEY"] == "central-test-key"
    assert values["SHARED_CONTEXT_DESIGN_LLM_TIMEOUT_SECONDS"] == "12"
    assert "# local settings" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("payload", [
    {"api_key": "test-key\nSHARED_CONTEXT_CENTRAL_LLM_API_KEY=injected"},
    {"api_key": None},
    {"endpoint": "https://user:secret@example.test"},
    {"endpoint": "https://example.test?api_key=secret"},
    {"endpoint": "file:///tmp/config"},
    {"model": ""},
    {"enabled": "unsupported"},
    {"api_protocol": "auto"},
    {"clear_api_key": "true"},
    {"api_key": "test-key", "clear_api_key": True},
    {"SHARED_CONTEXT_CENTRAL_LLM_API_KEY": "must-not-write"},
    [],
])
def test_invalid_settings_cannot_modify_files(tmp_path, payload):
    with pytest.raises(ValueError):
        member_settings.save_member_settings(tmp_path, payload)
    assert not (tmp_path / "member.env").exists()


def test_atomic_save_failure_keeps_original_and_removes_temporary(tmp_path, monkeypatch):
    member_settings.save_member_settings(tmp_path, {"api_key": "existing-test-key"})
    path = tmp_path / "member.env"
    original = path.read_bytes()

    def reject_replace(*_args):
        raise OSError("cannot replace configuration")

    monkeypatch.setattr(member_settings.os, "replace", reject_replace)
    with pytest.raises(OSError):
        member_settings.save_member_settings(tmp_path, {"api_key": "replacement-test-key"})
    assert path.read_bytes() == original
    assert not list(tmp_path.glob(".member-env-*"))


def test_stdin_settings_command_redacts_success_and_validation_errors(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"api_key": "cli-test-only-key"})))
    assert member_settings.main(["set", "--home", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert json.loads(output)["api_key_present"]
    assert "cli-test-only-key" not in output
    monkeypatch.setattr("sys.stdin", io.StringIO('{"api_key": "secret-in-bad-json"'))
    assert member_settings.main(["set", "--home", str(tmp_path)]) == 1
    output = capsys.readouterr().out
    assert json.loads(output)["reason"] == "invalid_settings_json"
    assert "secret-in-bad-json" not in output


def test_settings_show_does_not_create_a_state_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT")
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_MODEL")
    home = tmp_path / "not-created"
    result = member_settings.member_settings_status(home)
    assert result["status"] == "ok"
    assert result["endpoint"] == result["model"] == ""
    assert not home.exists()


def test_plugin_with_key_but_without_endpoint_or_model_does_not_call_provider(
    monkeypatch,
):
    from shared_context.plugin.plugin_llm import PluginLLMError, plugin_extraction_json, plugin_llm_doctor

    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT")
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_MODEL")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "test-key-only")
    config = load_plugin_llm_config()
    assert config.endpoint == config.model == ""
    assert not config.should_try
    assert plugin_llm_doctor(check_connection=True)["status"] == "missing_configuration"
    with pytest.raises(PluginLLMError, match="endpoint_or_model_missing"):
        plugin_extraction_json("test", {})


def test_central_has_no_implicit_provider_and_skips_incomplete_configuration(
    monkeypatch,
):
    from shared_context.central.steward_llm import (
        CentralStewardLLMUnavailable, llm_doctor, load_llm_config, require_llm_configuration,
    )

    monkeypatch.delenv("SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT")
    monkeypatch.delenv("SHARED_CONTEXT_CENTRAL_LLM_MODEL")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", "test-key-only")
    config = load_llm_config()
    assert config.endpoint == config.model == ""
    status = llm_doctor(check_connection=True)
    assert status["status"] == "missing_configuration"
    assert status["connection"]["status"] == "skipped"
    with pytest.raises(CentralStewardLLMUnavailable, match="endpoint_or_model_missing"):
        require_llm_configuration(config)


def test_central_can_follow_host_key_without_copying_or_changing_model(tmp_path, monkeypatch):
    from shared_context.central.steward_llm import llm_doctor, load_llm_config

    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(tmp_path))
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", "old-central-key")
    monkeypatch.setenv(member_settings.API_KEY_NAME, "stale-plugin-key")
    member_settings.save_member_settings(tmp_path, {
        "endpoint": "https://llm.example.test/api/chat/completions",
        "model": "local-model", "api_key": "first-member-key",
    })
    assert load_llm_config().api_key == "old-central-key"

    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE", "member")
    config = load_llm_config()
    assert config.api_key == "first-member-key"
    assert config.model == "test-model"
    assert config.endpoint == "https://llm.example.test/api"
    status = llm_doctor()
    assert status["key_source"] == "member"
    assert status["api_key_present"]
    assert "first-member-key" not in repr(config) + json.dumps(status)
    assert os.environ[member_settings.API_KEY_NAME] == "stale-plugin-key"
    member_settings.save_member_settings(tmp_path, {"api_key": "second-member-key"})
    assert load_llm_config().api_key == "second-member-key"
    member_settings.save_member_settings(tmp_path, {"clear_api_key": True})
    assert llm_doctor(check_connection=True)["connection"]["status"] == "skipped"


@pytest.mark.parametrize("settings", [
    None,
    {"endpoint": "https://other.example.test/api"},
    {"endpoint": "https://llm.example.test/other"},
    {"endpoint": "https://llm.example.test/api", "api_protocol": "responses"},
])
def test_central_member_key_never_falls_back_or_crosses_endpoints(tmp_path, monkeypatch, settings):
    from shared_context.central.steward_llm import load_llm_config

    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(tmp_path))
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE", "member")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", "old-central-key")
    monkeypatch.setenv(member_settings.API_KEY_NAME, "stale-plugin-key")
    if settings is not None:
        member_settings.save_member_settings(tmp_path, {**settings, "api_key": "member-key"})
    assert not load_llm_config().has_api_key
