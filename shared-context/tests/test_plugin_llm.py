from __future__ import annotations

from pathlib import Path

from shared_context.contracts.models import Identity, LocalPolicies, WorkspaceRecord
from shared_context.plugin.plugin_llm import load_plugin_llm_config
from shared_context.plugin.source_reader import LocalSourceReader


def test_declared_description_skips_plugin_llm(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    skill_dir = project / ".cursor" / "skills" / "deploy-check"
    skill_dir.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        "---\n"
        "name: deploy-check\n"
        "description: 用于当前项目发布前检查服务、配置和回滚步骤。\n"
        "---\n\n"
        "# Deploy Check\n\n"
        "发布前确认服务状态。\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CHAT_API_KEY", "fake-key")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "true")

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("plugin llm should not be called when description exists")

    monkeypatch.setattr("shared_context.plugin.plugin_llm.plugin_extraction_json", fail_if_called)

    manifest = LocalSourceReader(LocalPolicies()).manifest_for_file(
        skill_file,
        project,
        Identity(user_id="gz1270", local_device_id="device1"),
        WorkspaceRecord(workspace_id="ws_project", root_path=str(project), display_name="project"),
        space="workspace",
    )

    assert manifest.content_index.summary == "用于当前项目发布前检查服务、配置和回滚步骤。"
    assert manifest.description == manifest.content_index.summary
    assert manifest.source.metadata["local_preprocess"]["status"] == "existing_description_applied"
    assert manifest.source.metadata["project_context_role"] == "project_skill"


def test_plugin_llm_loads_explicit_shared_context_env_file(monkeypatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "CHAT_ENDPOINT=https://llm.example.test/api\n"
        "CHAT_MODEL=test-model\n"
        "CHAT_API_KEY=test-key\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("CHAT_ENDPOINT", raising=False)
    monkeypatch.delenv("CHAT_MODEL", raising=False)
    monkeypatch.delenv("CHAT_API_KEY", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_MODEL", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", raising=False)
    monkeypatch.setenv("SHARED_CONTEXT_ENV_FILE", str(env_file))

    config = load_plugin_llm_config()

    assert config.endpoint == "https://llm.example.test/api"
    assert config.model == "test-model"
    assert config.api_key == "test-key"


def test_plugin_llm_loads_team_env_and_private_env_can_override(monkeypatch, tmp_path: Path) -> None:
    team_env = tmp_path / "shared-context.team.env"
    private_env = tmp_path / ".env"
    team_env.write_text(
        "CHAT_ENDPOINT=https://team.example.test/api\n"
        "CHAT_MODEL=team-model\n"
        "CHAT_API_KEY=team-key\n",
        encoding="utf-8",
    )
    private_env.write_text("CHAT_MODEL=private-model\n", encoding="utf-8")
    for key in [
        "CHAT_ENDPOINT",
        "CHAT_MODEL",
        "CHAT_API_KEY",
        "SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT",
        "SHARED_CONTEXT_PLUGIN_LLM_MODEL",
        "SHARED_CONTEXT_PLUGIN_LLM_API_KEY",
    ]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SHARED_CONTEXT_TEAM_ENV_FILE", str(team_env))
    monkeypatch.setenv("SHARED_CONTEXT_ENV_FILE", str(private_env))

    config = load_plugin_llm_config()

    assert config.endpoint == "https://team.example.test/api"
    assert config.model == "private-model"
    assert config.api_key == "team-key"


def test_plugin_llm_ignores_example_placeholders(monkeypatch, tmp_path: Path) -> None:
    team_env = tmp_path / "shared-context.team.env"
    team_env.write_text(
        "CHAT_ENDPOINT=https://your-openai-compatible-endpoint.example/api\n"
        "CHAT_API_KEY=replace-with-your-api-key\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("CHAT_ENDPOINT", raising=False)
    monkeypatch.delenv("CHAT_API_KEY", raising=False)
    monkeypatch.setenv("SHARED_CONTEXT_TEAM_ENV_FILE", str(team_env))

    config = load_plugin_llm_config()

    assert config.endpoint != "https://your-openai-compatible-endpoint.example/api"
    assert config.api_key == ""


def test_plugin_llm_enriches_manifest_when_description_missing(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    rules_dir = project / ".cursor" / "rules"
    rules_dir.mkdir(parents=True)
    rule_file = rules_dir / "backend.mdc"
    rule_file.write_text("# Backend Rule\n\nAlways use service boundary.\n", encoding="utf-8")
    monkeypatch.setenv("CHAT_API_KEY", "fake-key")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "true")

    def fake_llm(*_args, **_kwargs):
        return {
            "summary": "约束当前项目后端改动必须遵守服务边界。",
            "tags": ["backend", "project-rule"],
            "intents": ["项目规则", "后端改动"],
            "examples": ["修改服务前先加载后端规则"],
            "project_context_role": "project_rule",
            "project_binding_evidence": ["path:.cursor/rules/backend.mdc"],
        }

    monkeypatch.setattr("shared_context.plugin.plugin_llm.plugin_extraction_json", fake_llm)

    manifest = LocalSourceReader(LocalPolicies()).manifest_for_file(
        rule_file,
        project,
        Identity(user_id="gz1270", local_device_id="device1"),
        WorkspaceRecord(workspace_id="ws_project", root_path=str(project), display_name="project"),
        space="workspace",
    )

    assert manifest.content_index.summary == "约束当前项目后端改动必须遵守服务边界。"
    assert "backend" in manifest.content_index.tags
    assert "后端改动" in manifest.content_index.intents
    assert manifest.content_index.examples == ["修改服务前先加载后端规则"]
    assert manifest.source.metadata["local_preprocess"]["status"] == "plugin_llm_applied"
    assert manifest.source.metadata["project_context_role"] == "project_rule"
