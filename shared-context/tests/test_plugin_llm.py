from __future__ import annotations

from pathlib import Path

from shared_context.plugin import source_reader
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
from shared_context.plugin.sidecar import progressive_read_claim_guard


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


def test_long_source_is_addressable_beyond_one_response_budget(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    source = project / "long-design.md"
    source_lines = [
        f"line-{index:04d} reusable design context"
        + (" LATE_TARGET" if index == 1500 else "")
        for index in range(1, 2201)
    ]
    source.write_text("\n".join(source_lines), encoding="utf-8")
    workspace = WorkspaceRecord(
        workspace_id="ws_long",
        root_path=str(project),
        display_name="project",
    )
    manifest = ResourceManifest(
        resource_id="res_long_design",
        resource_type="design_artifact",
        title="Long design",
        owner_user_id="gz1270",
        space="workspace",
        workspace_id=workspace.workspace_id,
        visibility="workspace",
        source=ResourceSource(
            source_type="local_artifact",
            locator=str(source),
            relative_path="long-design.md",
        ),
        content_strategy=ContentStrategy(
            mode="source_read",
            max_bytes=32768,
            allowed_load_modes=[
                "summary",
                "search",
                "line_range",
                "full_text",
            ],
        ),
        access=AccessPolicy(
            discover=["workspace:ws_long"],
            read=["workspace:ws_long"],
        ),
        content_index=ContentIndex(summary="Long design"),
    )
    reader = LocalSourceReader(LocalPolicies(max_read_bytes=32768))

    first = reader.read_source_resource_slice(
        manifest,
        workspace,
        operation="full_text",
        start_line=1,
        line_count=500,
    )
    assert first["status"] == "readable_now"
    assert first["content_complete"] is False
    assert first["at_source_end"] is False
    assert first["next_start_line"] == first["end_line"] + 1
    assert first["returned_bytes"] <= 32768
    assert "LATE_TARGET" not in first["content"]

    searched = reader.read_source_resource_slice(
        manifest,
        workspace,
        operation="search",
        query="LATE_TARGET",
    )
    assert searched["search_complete"] is True
    assert searched["matches"] == [
        {
            "line_number": 1500,
            "text": source_lines[1499],
        }
    ]
    assert searched["total_match_count"] == 1

    ranged = reader.read_source_resource_slice(
        manifest,
        workspace,
        operation="line_range",
        start_line=1498,
        line_count=5,
    )
    assert ranged["range_complete"] is True
    assert ranged["lines"][2] == {
        "line_number": 1500,
        "text": source_lines[1499],
    }

    pages = []
    start_line = 1
    while start_line:
        page = reader.read_source_resource_slice(
            manifest,
            workspace,
            operation="full_text",
            start_line=start_line,
            line_count=500,
        )
        pages.extend(page["content"].splitlines())
        start_line = int(page["next_start_line"])
    assert pages == source_lines
    assert page["at_source_end"] is True
    assert page["content_complete"] is False

    first_guard = progressive_read_claim_guard(first, "full_text")
    assert first_guard["completion_contract"]["continuation_required"] is True
    assert "不得据此声称已完整读取" in first_guard["must_not_claim"][0]
    final_guard = progressive_read_claim_guard(page, "full_text")
    assert final_guard["completion_contract"]["at_source_end"] is True
    assert final_guard["completion_contract"][
        "source_file_fully_read_in_this_response"
    ] is False
    assert any(
        "从第 1 行连续读取" in item
        for item in final_guard["must_not_claim"]
    )


def test_large_text_pages_reuse_parsing_and_check_changed_content(monkeypatch, tmp_path: Path) -> None:
    source = tmp_path / "large-source.lua"
    line = b"-- evidence " + b"a" * 1000 + b"\n"
    line_count = 18_000
    source.write_bytes(line * line_count + b"return 'last line'\n")
    manifest = ResourceManifest(
        resource_id="large-source",
        resource_type="design_artifact",
        title="Large source",
        owner_user_id="gz1270",
        space="personal",
        visibility="private",
        source=ResourceSource(source_type="local_artifact", locator=str(source)),
        content_strategy=ContentStrategy(),
        access=AccessPolicy(),
        content_index=ContentIndex(),
    )
    reader = LocalSourceReader(LocalPolicies(allowed_text_extensions=[".lua"]))
    checks = []
    original = source_reader.contains_secret

    def record_scan(text: str) -> bool:
        checks.append(len(text))
        return original(text)

    monkeypatch.setattr(source_reader, "contains_secret", record_scan)
    first = reader.read_source_resource_slice(manifest, None, "full_text", line_count=20)
    assert first["status"] == "readable_now"
    assert first["source_total_bytes"] > 16 * 1024 * 1024
    last = reader.read_source_resource_slice(
        manifest, None, "line_range", start_line=line_count + 1, line_count=1,
    )
    assert last["at_source_end"]
    assert last["lines"][0]["text"] == "return 'last line'"
    assert last["content_hash"] == first["content_hash"]
    assert len(checks) == 1

    with source.open("ab") as stream:
        stream.write(b"token = 'test-fixture-value-0123456789'\n")
    changed = reader.read_source_resource_slice(manifest, None, "full_text", line_count=1)
    assert changed["reason"] == "sensitive_content_detected"
    assert len(checks) == 2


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


def test_batch_extraction_does_not_recursively_split_on_timeout(monkeypatch) -> None:
    from shared_context.plugin.plugin_llm import (
        PluginLLMError,
        build_local_extraction_hints_batch,
        route1_llm_batch_size,
    )

    monkeypatch.delenv("SHARED_CONTEXT_ROUTE1_LLM_BATCH_SIZE", raising=False)
    assert route1_llm_batch_size() == 6

    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "fake-key")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "true")
    calls = 0

    def fake_timeout(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise PluginLLMError("timed out after 4.0s")

    monkeypatch.setattr(
        "shared_context.plugin.plugin_llm.plugin_extraction_batch_json",
        fake_timeout,
    )
    items = [
        {
            "item_id": f"item-{i}",
            "title": f"Rule {i}",
            "text": f"Rule body {i} without frontmatter description.",
            "resource_type": "cursor_rule",
            "source_display": f".cursor/rules/r{i}.mdc",
            "deterministic_tags": ["cursor-rule"],
            "deterministic_intents": ["项目规则"],
        }
        for i in range(6)
    ]
    results = build_local_extraction_hints_batch(items, llm_timeout_seconds=15.0)
    assert calls == 1
    assert len(results) == 6
    assert all(r.status == "plugin_llm_failed_fallback" for r in results)
