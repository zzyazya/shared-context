from __future__ import annotations

from pathlib import Path

from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    LocalPolicies,
    ResourceManifest,
    ResourceSource,
    WorkspaceRecord,
)
from shared_context.plugin.plugin_llm import (
    build_local_extraction_hints,
    load_plugin_llm_config,
)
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
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "fake-key")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "true")

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("plugin llm should not be called when description exists")

    monkeypatch.setattr("shared_context.plugin.plugin_llm.plugin_extraction_json", fail_if_called)

    hints = build_local_extraction_hints(
        title="Deploy Check",
        text=skill_file.read_text(encoding="utf-8"),
        resource_type="cursor_skill",
        source_display=".cursor/skills/deploy-check/SKILL.md",
        deterministic_tags=["cursor-skill"],
        deterministic_intents=["能力复用"],
    )

    assert hints.summary == "用于当前项目发布前检查服务、配置和回滚步骤。"
    assert hints.status == "existing_description_applied"
    assert hints.project_context_role == "project_skill"


def test_local_source_reader_rejects_legacy_and_unknown_operations(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    source = project / "AGENTS.md"
    source.write_text("# Rules\nneedle\n", encoding="utf-8")
    reader = LocalSourceReader(LocalPolicies())
    workspace = WorkspaceRecord(
        workspace_id="ws_project",
        root_path=str(project),
        display_name="project",
    )
    manifest = ResourceManifest(
        resource_id="res_local_read_test",
        resource_type="project_rule",
        title="Rules",
        owner_user_id="gz1270",
        space="workspace",
        workspace_id=workspace.workspace_id,
        visibility="workspace",
        source=ResourceSource(
            source_type="local_artifact",
            locator=str(source),
            relative_path="AGENTS.md",
            metadata={"identity_kind": "local_artifact"},
        ),
        content_strategy=ContentStrategy(
            mode="source_read",
            allowed_load_modes=["summary", "full_text"],
        ),
        access=AccessPolicy(
            discover=[f"workspace:{workspace.workspace_id}"],
            read=[f"workspace:{workspace.workspace_id}"],
        ),
        content_index=ContentIndex(summary="Rules"),
    )

    for operation in (
        "lines",
        "range",
        "grep",
        "find",
        "full",
        "unknown",
        "SUMMARY",
        " summary ",
        "",
    ):
        result = reader.read_source_resource_slice(
            manifest,
            workspace,
            operation=operation,
            query="needle",
        )
        assert result == {
            "status": "forbidden",
            "resource_id": manifest.resource_id,
            "operation": operation,
            "reason": "unsupported_read_operation",
            "does_not_expose_path": True,
        }

    assert reader.read_source_resource_slice(
        manifest,
        workspace,
        operation="summary",
    )["status"] == "readable_now"
    assert reader.read_source_resource_slice(
        manifest,
        workspace,
        operation="line_range",
    )["loaded_mode"] == "line_range"
    assert reader.read_source_resource_slice(
        manifest,
        workspace,
        operation="search",
        query="needle",
    )["loaded_mode"] == "search"
    assert reader.read_source_resource_slice(
        manifest,
        workspace,
        operation="full_text",
    )["loaded_mode"] == "full_text"


def test_plugin_llm_loads_explicit_shared_context_env_file(monkeypatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT=https://llm.example.test/api\n"
        "SHARED_CONTEXT_PLUGIN_LLM_MODEL=test-model\n"
        "SHARED_CONTEXT_PLUGIN_LLM_API_KEY=test-key\n",
        encoding="utf-8",
    )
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
        "SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT=https://team.example.test/api\n"
        "SHARED_CONTEXT_PLUGIN_LLM_MODEL=team-model\n"
        "SHARED_CONTEXT_PLUGIN_LLM_API_KEY=team-key\n",
        encoding="utf-8",
    )
    private_env.write_text(
        "SHARED_CONTEXT_PLUGIN_LLM_MODEL=private-model\n",
        encoding="utf-8",
    )
    for key in [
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
        "SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT=https://your-openai-compatible-endpoint.example/api\n"
        "SHARED_CONTEXT_PLUGIN_LLM_API_KEY=replace-with-your-api-key\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", raising=False)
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
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "fake-key")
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

    hints = build_local_extraction_hints(
        title="Backend Rule",
        text=rule_file.read_text(encoding="utf-8"),
        resource_type="cursor_rule",
        source_display=".cursor/rules/backend.mdc",
        deterministic_tags=["cursor-rule"],
        deterministic_intents=["项目规则"],
    )

    assert hints.summary == "约束当前项目后端改动必须遵守服务边界。"
    assert "backend" in hints.tags
    assert "后端改动" in hints.intents
    assert hints.examples == ["修改服务前先加载后端规则"]
    assert hints.status == "plugin_llm_applied"
    assert hints.project_context_role == "project_rule"


def test_route_budget_caps_provider_timeout(monkeypatch) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "fake-key")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "true")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_TIMEOUT_SECONDS", "60")
    observed_timeout = 0.0

    def fake_llm(_task, _payload, timeout=None):
        nonlocal observed_timeout
        observed_timeout = float(timeout)
        return {
            "summary": "summary",
            "tags": ["rule"],
            "intents": ["work"],
            "examples": [],
            "project_context_role": "project_rule",
            "project_binding_evidence": ["path:AGENTS.md"],
        }

    monkeypatch.setattr(
        "shared_context.plugin.plugin_llm.plugin_extraction_json",
        fake_llm,
    )
    result = build_local_extraction_hints(
        title="Rules",
        text="No declared description is present here.",
        resource_type="project_rule",
        source_display="AGENTS.md",
        deterministic_tags=["project-rule"],
        deterministic_intents=["work"],
        llm_timeout_seconds=0.25,
    )

    assert result.status == "plugin_llm_applied"
    assert observed_timeout == 0.25
