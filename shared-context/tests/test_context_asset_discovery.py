from __future__ import annotations

from pathlib import Path

import pytest

from shared_context.contracts.models import LocalPolicies
from shared_context.plugin.extraction.sources import WorkspaceSourceCollector
from shared_context.plugin.source_reader import (
    DEFAULT_CONTEXT_PATTERNS,
    discover_context_inventory,
    is_context_asset,
    resource_type_for_path,
)
from shared_context.plugin.state import LocalState


@pytest.mark.parametrize(
    ("relative", "resource_type", "material_type"),
    [
        (".agents/rules/project.mdc", "project_rule", "project_rule_candidate"),
        (".agents/skills/review/SKILL.md", "project_skill", "project_skill_candidate"),
        (".agents/superpowers/method.md", "agent_asset", "project_agent_asset_candidate"),
        (
            ".agents/superpowers/skills/review/references/check.md",
            "project_skill",
            "project_skill_candidate",
        ),
        (".codemaker/rules/project.md", "project_rule", "project_rule_candidate"),
        (".codemaker/skills/review/SKILL.md", "project_skill", "project_skill_candidate"),
        (".codemaker/context.md", "agent_asset", "project_agent_asset_candidate"),
        ("tools/editor/.codemaker/context.md", "agent_asset", "project_agent_asset_candidate"),
        ("tools/editor/.agents/rules/project.md", "project_rule", "project_rule_candidate"),
        ("rules/project.md", "project_rule", "project_rule_candidate"),
        ("rule/project.md", "project_rule", "project_rule_candidate"),
        ("skills/review/SKILL.md", "project_skill", "project_skill_candidate"),
        ("skill/review/SKILL.md", "project_skill", "project_skill_candidate"),
        ("aaaa/rules/project.md", "project_rule", "project_rule_candidate"),
        ("aaaa/rule/project.md", "project_rule", "project_rule_candidate"),
        ("aaaa/skills/review/references/check.md", "project_skill", "project_skill_candidate"),
        ("aaaa/skill/review/SKILL.md", "project_skill", "project_skill_candidate"),
        ("workflows/deploy.md", "workflow", "project_workflow_candidate"),
        ("aaaa/workflow/deploy.md", "workflow", "project_workflow_candidate"),
        (".cursor/rules/project.mdc", "cursor_rule", "project_rule_candidate"),
        (".cursor/skills/review/SKILL.md", "cursor_skill", "project_skill_candidate"),
        (".codex/skills/review/SKILL.md", "codex_skill", "project_skill_candidate"),
        (".claude/commands/review.md", "claude_command", "project_agent_asset_candidate"),
        (".github/copilot-instructions.md", "project_rule", "project_rule_candidate"),
        ("tools/AGENTS.md", "project_rule", "project_rule_candidate"),
        ("CLAUDE.md", "project_rule", "project_rule_candidate"),
        (".AgEnTs/RuLeS/project.MDC", "project_rule", "project_rule_candidate"),
        (".CodeMaker/SKILLS/review/SKILL.md", "project_skill", "project_skill_candidate"),
        ("aaaa/Skills/review/SKILL.md", "project_skill", "project_skill_candidate"),
    ],
)
def test_context_asset_discovery_preserves_source_roles(
    tmp_path: Path,
    relative: str,
    resource_type: str,
    material_type: str,
) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1001")
    root = tmp_path / "workspace"
    source = root / relative
    source.parent.mkdir(parents=True)
    source.write_text("# Project context\n", encoding="utf-8")
    workspace = state.enable_workspace(root, workspace_id="workspace-assets")

    collector = WorkspaceSourceCollector(state, state.get_policies())
    refs = collector.collect(workspace, identity)

    assert len(refs) == 1
    assert refs[0].source_display == relative
    assert refs[0].metadata["resource_type"] == resource_type
    assert refs[0].metadata["material_type"] == material_type
    assert collector.coverage["inventory_complete"] is True


@pytest.mark.parametrize(
    "relative",
    [
        "src/game/rules/validation.md",
        "src/game/skills/combat.md",
        "src/game/skill/combat.md",
        "src/game/workflows/jobs.md",
        "docs/project.md",
        "docs/skills.md",
        "docs/rules.md",
        "docs/skill-guide/notes.md",
        "docs/.agents",
        "docs/.codemaker",
    ],
)
def test_ordinary_or_deeper_directories_are_not_context_assets(relative: str) -> None:
    assert not is_context_asset(relative, DEFAULT_CONTEXT_PATTERNS)


@pytest.mark.parametrize(
    "relative",
    [
        ".git/.agents/rules/project.md",
        ".svn/.codemaker/context.md",
        "node_modules/library/skills/review/SKILL.md",
        "Library/.agents/rules/project.md",
        "dist/.codemaker/context.md",
        ".private/.agents/rules/project.md",
        ".agents/node_modules/skills/review/SKILL.md",
        ".codemaker/.env",
        ".agents/skills/review/cache.pyc",
    ],
)
def test_context_discovery_keeps_directory_and_extension_exclusions(
    tmp_path: Path, relative: str
) -> None:
    source = tmp_path / relative
    source.parent.mkdir(parents=True)
    source.write_text("# Excluded\n", encoding="utf-8")

    inventory = discover_context_inventory(tmp_path, LocalPolicies(), limit=0)

    assert inventory.paths == ()
    assert inventory.complete is True


def test_new_context_directories_share_stable_inventory_and_limits(tmp_path: Path) -> None:
    relatives = [
        ".codemaker/context.md",
        "aaaa/skills/review/SKILL.md",
        ".agents/rules/project.md",
        "rules/style.md",
    ]
    for relative in relatives:
        source = tmp_path / relative
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("# Context\n", encoding="utf-8")

    complete = discover_context_inventory(tmp_path, LocalPolicies(), limit=0)
    limited = discover_context_inventory(tmp_path, LocalPolicies(), limit=2)
    expected = sorted(relatives, key=lambda value: (value.casefold(), value))

    assert [path.relative_to(tmp_path).as_posix() for path in complete.paths] == expected
    assert limited.paths == complete.paths[:2]
    assert complete.complete and limited.complete


def test_directory_names_are_not_inferred_from_file_names() -> None:
    relative = ".agents/docs/skills"

    assert resource_type_for_path(Path(relative), relative) == "agent_asset"
