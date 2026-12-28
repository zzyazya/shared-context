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
def test_unity_cli_switch_preserves_http_settings_and_central_follows_cli(tmp_path, monkeypatch, cli_model):
    from shared_context.central.steward_llm import (
        central_steward_json,
        llm_doctor,
        load_llm_config,
    )

    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(tmp_path))
    monkeypatch.setenv("SHARED_CONTEXT_ENV_FILE", str(tmp_path / "member.env"))
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE", "member")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_FAST_MODEL", "central-http-fast")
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

    central_cli = load_llm_config()
    assert central_cli.api_protocol == "codex_cli"
    assert central_cli.endpoint == ""
    assert central_cli.model == cli_model
    assert central_cli.model_for("fast") == cli_model
    assert central_cli.model_for("main") == cli_model
    assert not central_cli.has_api_key
    doctor = llm_doctor()
    assert doctor["status"] == "ready"
    assert doctor["api_protocol"] == "codex_cli"
    assert doctor["request_url"] == "codex://exec"
    assert doctor["structured_outputs"] == "codex_cli_output_schema"

    captured: dict[str, object] = {}

    def fake_codex_cli(**kwargs):
        captured.update(kwargs)
        return {
            "schema_version": "central_steward.v2",
            "summary": "cli ok",
            "tags": ["cli"],
            "intents": ["测试"],
            "examples": ["示例"],
            "view_route": "capabilities",
            "reason": "ok",
            "recommend_reason": "ok",
            "applicability": [],
            "anti_applicability": [],
            "risk_flags": [],
            "confidence": 0.9,
            "maintenance_actions": [],
            "duplicate_hint": {"resource_ids": [], "confidence": 0.0, "reason": ""},
        }

    monkeypatch.setattr(
        "shared_context.central.steward_llm.invoke_codex_cli_structured_json",
        fake_codex_cli,
    )
    response = central_steward_json("classify_resource", {"resource": {"resource_id": "r1"}})
    assert response["summary"] == "cli ok"
    assert captured["side"] == "central"
    assert captured["tier"] == "fast"
    assert captured["model"] == cli_model
    assert captured["task"] == "central_classify_resource"

    member_settings.save_member_settings(tmp_path, {**api, "api_key": ""})
    restored = load_plugin_llm_config()
    assert restored.model == "http-model" and restored.api_key == "host-test-key"
    assert restored.model_for("fast") == "http-fast" and restored.model_for("deep") == "http-deep"
    restored_central = load_llm_config()
    assert restored_central.api_protocol == "chat_completions"
    assert restored_central.endpoint == "https://llm.example.test/api"
    assert restored_central.model == "http-model"
    assert restored_central.api_key == "host-test-key"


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


def test_central_follows_host_personal_api_modes_without_copying_keys(tmp_path, monkeypatch):
    from shared_context.central.steward_llm import central_steward_json, llm_doctor, load_llm_config

    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(tmp_path))
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", "old-central-key")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_FAST_MODEL", "central-deepseek-flash")
    monkeypatch.setenv(member_settings.API_KEY_NAME, "stale-plugin-key")
    member_settings.save_member_settings(tmp_path, {
        "endpoint": "https://llm.example.test/api/chat/completions",
        "model": "local-model", "api_key": "first-member-key",
    })
    assert load_llm_config().api_key == "old-central-key"

    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE", "member")
    config = load_llm_config()
    assert config.api_protocol == "chat_completions"
    assert config.api_key == "first-member-key"
    assert config.model == "local-model"
    assert config.endpoint == "https://llm.example.test/api/chat/completions"
    status = llm_doctor()
    assert status["key_source"] == "member"
    assert status["api_protocol"] == "chat_completions"
    assert status["api_key_present"]
    assert "first-member-key" not in repr(config) + json.dumps(status)
    assert os.environ[member_settings.API_KEY_NAME] == "stale-plugin-key"

    # Switching personal API to another endpoint & Responses protocol follows immediately
    # and never leaks the old central fast model across providers.
    member_settings.save_member_settings(tmp_path, {
        "api_protocol": "responses",
        "endpoint": "http://127.0.0.1:15721/v1",
        "model": "gpt-personal-responses",
        "api_key": "responses-member-key",
    })
    resp_cfg = load_llm_config()
    assert resp_cfg.api_protocol == "responses"
    assert resp_cfg.endpoint == "http://127.0.0.1:15721/v1"
    assert resp_cfg.model == "gpt-personal-responses"
    assert resp_cfg.model_for("fast") == "gpt-personal-responses"
    assert resp_cfg.api_key == "responses-member-key"
    resp_doctor = llm_doctor()
    assert resp_doctor["status"] == "ready"
    assert resp_doctor["api_protocol"] == "responses"
    assert resp_doctor["request_url"] == "http://127.0.0.1:15721/v1/responses"
    assert resp_doctor["structured_outputs"] == "responses_json_schema_strict_required"

    captured_http: dict[str, object] = {}

    def fake_request_structured(req, body, timeout, **kwargs):
        captured_http["url"] = req.full_url
        captured_http["auth"] = req.headers.get("Authorization")
        captured_http["body"] = body
        captured_http["kwargs"] = kwargs
        return {
            "schema_version": "central_steward.v2",
            "summary": "responses ok",
            "tags": [],
            "intents": [],
            "examples": [],
            "view_route": "capabilities",
            "reason": "ok",
            "recommend_reason": "ok",
            "applicability": [],
            "anti_applicability": [],
            "risk_flags": [],
            "confidence": 0.9,
            "maintenance_actions": [],
            "duplicate_hint": {"resource_ids": [], "confidence": 0.0, "reason": ""},
        }

    monkeypatch.setattr(
        "shared_context.central.steward_llm.request_structured_json",
        fake_request_structured,
    )
    assert central_steward_json("classify_resource", {"resource": {"resource_id": "r2"}})["summary"] == "responses ok"
    assert captured_http["url"] == "http://127.0.0.1:15721/v1/responses"
    assert captured_http["auth"] == "Bearer responses-member-key"
    assert "input" in captured_http["body"] and "text" in captured_http["body"]
    assert captured_http["kwargs"]["transport"] == "responses"

    member_settings.save_member_settings(tmp_path, {"api_key": "second-member-key"})
    assert load_llm_config().api_key == "second-member-key"
    member_settings.save_member_settings(tmp_path, {"clear_api_key": True})
    assert llm_doctor(check_connection=True)["connection"]["status"] == "skipped"


def test_central_member_mode_never_falls_back_to_env_key_or_cross_provider_model(tmp_path, monkeypatch):
    from shared_context.central.steward_llm import (
        CentralStewardLLMUnavailable,
        llm_doctor,
        load_llm_config,
        require_llm_configuration,
    )

    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(tmp_path))
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE", "member")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", "old-central-key")
    monkeypatch.setenv(member_settings.API_KEY_NAME, "stale-plugin-key")

    # Missing member.env must never fall back to central/plugin env keys.
    assert not load_llm_config().has_api_key

    # Switching endpoint without specifying a model must not reuse the old endpoint's model.
    member_settings.save_member_settings(tmp_path, {
        "endpoint": "https://other.example.test/api",
        "api_key": "member-key",
    })
    cfg = load_llm_config()
    assert cfg.endpoint == "https://other.example.test/api"
    assert cfg.model == ""
    assert llm_doctor(check_connection=True)["status"] == "missing_configuration"
    with pytest.raises(CentralStewardLLMUnavailable, match="endpoint_or_model_missing"):
        require_llm_configuration(cfg)


def test_central_codex_cli_covers_all_extraction_paths_and_doctor(tmp_path, monkeypatch):
    from shared_context.central import steward_llm

    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(tmp_path))
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE", "member")
    monkeypatch.setattr(member_settings, "codex_cli_status", lambda: {"status": "ok"})
    member_settings.save_member_settings(tmp_path, {
        "api_protocol": "codex_cli",
        "cli_model": "gpt-cli-central",
        "enabled": "auto",
    })

    seen_calls: list[dict[str, object]] = []

    def fake_cli(**kwargs):
        seen_calls.append(kwargs)
        task = str(kwargs["task"])
        if task == "central_doctor_ping":
            return {
                "schema_version": "central_steward.v2",
                "summary": "ok",
                "tags": [],
                "intents": [],
                "examples": [],
                "view_route": "capabilities",
                "reason": "ok",
                "recommend_reason": "ok",
                "applicability": [],
                "anti_applicability": [],
                "risk_flags": [],
                "confidence": 0.9,
                "maintenance_actions": [],
                "duplicate_hint": {"resource_ids": [], "confidence": 0.0, "reason": ""},
            }
        if task == "central_design_canonical":
            return {
                "decision": "new",
                "target_candidate_id": "",
                "merged_content": "# 方案\n\n## 当前摘要\nok\n\n## 演进过程\n### 默认\n- a｜b → c｜d",
                "normalized": {
                    "title": "方案",
                    "description": "描述",
                    "summary": "摘要",
                    "tags": [],
                    "intents": [],
                    "object_aliases": [],
                    "module_terms": [],
                    "evolution_excerpt": "演进",
                },
                "search_projection": {
                    "subject": "方案",
                    "summary": "摘要",
                    "evolution_excerpt": "演进",
                    "module_terms": [],
                    "tags": [],
                    "intents": [],
                    "question_types": [],
                },
                "stale_base_action": "review",
                "reason": "new",
            }
        if task == "central_user_knowledge":
            return {
                "reuse_review": {
                    "alternate_task": "另一项评审任务",
                    "changed_action": "先检查边界再合并",
                    "boundary": "仅用于跨模块变更",
                },
                "decision": "new",
                "route_classification": "person_knowledge",
                "candidate_canonical_resource_id": "",
                "canonical_content": "# 个人方法\n内容",
                "canonical_projection": {
                    "title": "个人方法",
                    "summary": "摘要",
                    "person_specific_delta": "坚持先核对边界和失败条件再动手",
                    "domain_tags": ["评审"],
                    "transferable_application_contexts": ["代码评审"],
                    "origin_examples": ["示例"],
                    "problem_types": ["风险控制"],
                    "question_types": ["如何评审"],
                    "future_use_questions": ["评审时先查什么"],
                },
                "reason": "ok",
            }
        return {"resource_ids": ["r1"], "reason": "relevant"}

    monkeypatch.setattr(steward_llm, "invoke_codex_cli_structured_json", fake_cli)

    doctor = steward_llm.llm_doctor(check_connection=True, timeout=20.0)
    assert doctor["status"] == "ready"
    assert doctor["connection"]["status"] == "ok"
    assert doctor["api_protocol"] == "codex_cli"
    assert doctor["model"] == "gpt-cli-central"

    assert steward_llm.central_steward_input_upper_bound("classify_resource", {"resource": {}}) > 0
    assert steward_llm.central_user_knowledge_input_upper_bound({"proposal": {}}) > 0
    assert steward_llm.central_design_canonical_json({"proposal": {}})["decision"] == "new"
    assert steward_llm.central_user_knowledge_json({"proposal": {}})["decision"] == "new"
    assert steward_llm.central_search_rerank_json("测试查询", {}, [{"resource_id": "r1"}])["resource_ids"] == ["r1"]
    assert [c["task"] for c in seen_calls] == [
        "central_doctor_ping",
        "central_design_canonical",
        "central_user_knowledge",
        "central_search_rerank",
    ]
    assert all(c["side"] == "central" and c["model"] == "gpt-cli-central" for c in seen_calls)

    # Bounded CLI error code is preserved cleanly when Codex CLI fails.
    def fail_cli(**_kwargs):
        raise RuntimeError("codex_cli_auth_failed")

    monkeypatch.setattr(steward_llm, "invoke_codex_cli_structured_json", fail_cli)
    failed_doctor = steward_llm.llm_doctor(check_connection=True, timeout=20.0)
    assert failed_doctor["status"] == "unreachable"
    assert failed_doctor["connection"]["status"] == "failed"
    assert "codex_cli_auth_failed" in failed_doctor["connection"]["reason"]


def test_codemaker_hub_is_default_keyless_protocol_for_plugin_and_central(tmp_path, monkeypatch):
    from shared_context.central import steward_llm
    from shared_context.plugin.plugin_llm import plugin_llm_doctor

    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(tmp_path))
    monkeypatch.setenv("SHARED_CONTEXT_ENV_FILE", str(tmp_path / "member.env"))
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE", "member")
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_MODEL", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", raising=False)

    # Fresh install defaults to codemaker_hub without creating files
    fresh = member_settings.member_settings_status(tmp_path)
    assert fresh["api_protocol"] == "codemaker_hub"
    assert fresh["endpoint_defaults"]["codemaker_hub"] == "http://127.0.0.1:15721/v1"
    assert fresh["model_defaults"]["codemaker_hub"] == "deepseek-flash"

    # Switching from a keyed OpenAI endpoint to codemaker_hub succeeds without requiring a new API key
    member_settings.save_member_settings(tmp_path, {
        "api_protocol": "chat_completions",
        "endpoint": "https://api.deepseek.com",
        "model": "deepseek-v4-pro",
        "api_key": "old-deepseek-key",
    })
    switched = member_settings.save_member_settings(tmp_path, {
        "api_protocol": "codemaker_hub",
    })
    assert switched["status"] == "ok"
    assert switched["api_protocol"] == "codemaker_hub"
    assert switched["endpoint"] == "http://127.0.0.1:15721/v1"
    assert switched["model"] == "deepseek-flash"

    plugin_cfg = load_plugin_llm_config()
    assert plugin_cfg.api_protocol == "codemaker_hub"
    assert plugin_cfg.endpoint == "http://127.0.0.1:15721/v1"
    assert plugin_cfg.model == "deepseek-flash"
    assert plugin_cfg.api_key == ""
    assert plugin_cfg.should_try
    p_doc = plugin_llm_doctor()
    assert p_doc["status"] == "ready"
    assert p_doc["structured_outputs"] == "json_object_schema_validated"
    assert p_doc["request_url"] == "http://127.0.0.1:15721/v1/chat/completions"

    central_cfg = steward_llm.load_llm_config()
    assert central_cfg.api_protocol == "codemaker_hub"
    assert central_cfg.endpoint == "http://127.0.0.1:15721/v1"
    assert central_cfg.model == "deepseek-flash"
    assert central_cfg.api_key == ""
    steward_llm.require_llm_configuration(central_cfg)
    c_doc = steward_llm.llm_doctor()
    assert c_doc["status"] == "ready"
    assert c_doc["structured_outputs"] == "json_object_schema_validated"
    assert c_doc["request_url"] == "http://127.0.0.1:15721/v1/chat/completions"

    # Central request sends no Authorization header and passes expected_schema
    captured: dict[str, object] = {}

    def fake_request_structured(req, body, timeout, **kwargs):
        captured["url"] = req.full_url
        captured["auth"] = req.headers.get("Authorization")
        captured["body"] = body
        captured["kwargs"] = kwargs
        return {
            "schema_version": "central_steward.v2",
            "summary": "hub ok",
            "tags": [],
            "intents": [],
            "examples": [],
            "view_route": "capabilities",
            "reason": "ok",
            "recommend_reason": "ok",
            "applicability": [],
            "anti_applicability": [],
            "risk_flags": [],
            "confidence": 0.9,
            "maintenance_actions": [],
            "duplicate_hint": {"resource_ids": [], "confidence": 0.0, "reason": ""},
        }

    monkeypatch.setattr(steward_llm, "request_structured_json", fake_request_structured)
    res = steward_llm.central_steward_json("classify_resource", {"resource": {"resource_id": "r1"}})
    assert res["summary"] == "hub ok"
    assert captured["url"] == "http://127.0.0.1:15721/v1/chat/completions"
    assert captured["auth"] is None
    assert captured["body"]["response_format"] == {"type": "json_object"}
    assert captured["kwargs"]["transport"] == "codemaker_hub"
    assert isinstance(captured["kwargs"]["expected_schema"], dict)

