from __future__ import annotations

from bisect import bisect_right
from pathlib import Path

from shared_context.plugin.extraction.sources import (
    WorkspaceSourceCollector,
    source_order_key,
)
from shared_context.plugin.source_reader import discover_context_inventory
from shared_context.plugin.state import LocalState


def _workspace_with_many_context_assets(tmp_path: Path, count: int = 305):
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1001")
    root = tmp_path / "workspace"
    rules = root / ".agents" / "rules"
    rules.mkdir(parents=True)
    for index in range(count):
        (rules / f"rule-{index:03d}.md").write_text(
            f"# Rule {index}\n",
            encoding="utf-8",
        )
    workspace = state.enable_workspace(root, workspace_id="workspace-many")
    return state, identity, workspace


def test_route1_source_cursor_eventually_covers_assets_beyond_first_batch(
    tmp_path: Path,
) -> None:
    state, identity, workspace = _workspace_with_many_context_assets(tmp_path)
    policies = state.get_policies()

    first_collector = WorkspaceSourceCollector(state, policies)
    first = first_collector.collect(workspace, identity, limit=300)
    assert len(first) == 300
    assert first_collector.coverage["has_more_in_cycle"] is True
    first_collector.commit()

    second_collector = WorkspaceSourceCollector(state, policies)
    second = second_collector.collect(workspace, identity, limit=300)
    assert len(second) == 5
    assert second_collector.coverage["has_more_in_cycle"] is False
    assert {item.source_display for item in first}.isdisjoint(
        {item.source_display for item in second}
    )
    assert len(
        {item.source_display for item in first}
        | {item.source_display for item in second}
    ) == 305
    second_collector.commit()

    wrapped_collector = WorkspaceSourceCollector(state, policies)
    wrapped = wrapped_collector.collect(workspace, identity, limit=300)
    assert len(wrapped) == 300
    assert wrapped_collector.coverage["wrapped_to_new_cycle"] is True


def test_uncommitted_source_batch_is_replayed_after_crash(tmp_path: Path) -> None:
    state, identity, workspace = _workspace_with_many_context_assets(tmp_path)
    policies = state.get_policies()
    interrupted = WorkspaceSourceCollector(state, policies).collect(
        workspace,
        identity,
        limit=300,
    )
    replayed = WorkspaceSourceCollector(state, policies).collect(
        workspace,
        identity,
        limit=300,
    )
    assert [item.source_display for item in replayed] == [
        item.source_display for item in interrupted
    ]


def test_source_cursor_order_distinguishes_case_only_names() -> None:
    displays = sorted(
        [".agents/rules/A.mdc", ".agents/rules/a.mdc"],
        key=source_order_key,
    )
    keys = [source_order_key(item) for item in displays]
    assert bisect_right(keys, source_order_key(displays[0])) == 1


def test_nonexistent_workspace_root_is_not_a_complete_empty_inventory(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    inventory = discover_context_inventory(
        tmp_path / "unmounted-workspace",
        state.get_policies(),
        limit=0,
    )

    assert inventory.paths == ()
    assert inventory.complete is False
    assert inventory.error_count == 1
    assert inventory.error_codes == ("root_stat:FileNotFoundError",)
