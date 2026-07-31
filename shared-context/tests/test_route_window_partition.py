from __future__ import annotations

import pytest

from shared_context.plugin.route_window_partition import (
    bind_origin_window_guard,
    durable_origin_window_id,
    partition_durable_work_by_origin,
)


def test_generation_zero_history_is_detached_from_live_window_authority() -> None:
    item = {
        "activity_generation": 0,
        "origin_window_id_hash": "same-as-current-window",
    }

    assert durable_origin_window_id(item) == ""


def test_live_window_requires_an_exact_origin_and_binds_both_guards() -> None:
    calls: list[str] = []

    def guard(*, origin_window_id_hash: str = "") -> None:
        calls.append(origin_window_id_hash)

    bound = bind_origin_window_guard(
        guard,
        {
            "activity_generation": 3,
            "origin_window_id_hash": "window-a",
        },
    )
    bound()

    assert calls == ["", "window-a"]
    with pytest.raises(ValueError, match="durable_origin_window_id_hash_required"):
        durable_origin_window_id({"activity_generation": 1})


def test_durable_work_is_partitioned_by_live_origin_and_detached_history() -> None:
    items = [
        {"id": "a1", "activity_generation": 1, "origin_window_id_hash": "a"},
        {"id": "b1", "activity_generation": 2, "origin_window_id_hash": "b"},
        {"id": "a2", "activity_generation": 1, "origin_window_id_hash": "a"},
        {"id": "history", "activity_generation": 0, "origin_window_id_hash": "a"},
    ]

    assert [
        [item["id"] for item in group]
        for group in partition_durable_work_by_origin(items)
    ] == [["a1", "a2"], ["b1"], ["history"]]
