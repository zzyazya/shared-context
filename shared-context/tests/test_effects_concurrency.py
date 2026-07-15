from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading

from shared_context.plugin.extraction.effects import EffectApplier
from shared_context.plugin.extraction.models import ContextEffect
from shared_context.plugin.state import LocalState


def test_concurrent_workspace_effects_preserve_every_workspace_projection(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    applier = EffectApplier(state)
    count = 16
    barrier = threading.Barrier(count)

    def apply_workspace(index: int) -> None:
        workspace_id = f"workspace-{index:02d}"
        barrier.wait(timeout=10)
        applier.apply(
            [
                ContextEffect(
                    "AppendRouteHint",
                    workspace_id,
                    workspace_id,
                    {"hint": {"hint_id": f"route-{index:02d}", "workspace_id": workspace_id}},
                ),
                ContextEffect(
                    "AppendReviewHint",
                    workspace_id,
                    workspace_id,
                    {"hint": {"hint_id": f"review-{index:02d}", "workspace_id": workspace_id}},
                ),
                ContextEffect(
                    "WriteWorkspaceMatchHint",
                    workspace_id,
                    workspace_id,
                    {"hint": {"workspace_id": workspace_id, "score": index}},
                ),
                ContextEffect(
                    "WriteNegativeCache",
                    workspace_id,
                    workspace_id,
                    {"cache_key": f"negative-{index:02d}", "workspace_id": workspace_id},
                ),
                ContextEffect(
                    "UpsertSourceFingerprintCache",
                    workspace_id,
                    workspace_id,
                    {
                        "source_key": f"source-{index:02d}",
                        "workspace_id": workspace_id,
                        "content_hash": f"digest-{index:02d}",
                    },
                ),
                ContextEffect(
                    "UpdateDetectorRuntime",
                    workspace_id,
                    workspace_id,
                    {"runtime_key": workspace_id, "last_status": "ok"},
                ),
                ContextEffect(
                    "AppendEventLog",
                    workspace_id,
                    workspace_id,
                    {"workspace_id": workspace_id, "event_id": f"event-{index:02d}"},
                ),
            ]
        )

    with ThreadPoolExecutor(max_workers=count) as pool:
        list(pool.map(apply_workspace, range(count)))

    route_lines = [
        json.loads(line)
        for line in (
            state.paths.queue / "route-hints" / "project_context_assets.jsonl"
        ).read_text(encoding="utf-8").splitlines()
    ]
    review_lines = [
        json.loads(line)
        for line in (
            state.paths.queue / "review-hints" / "project_context_assets.jsonl"
        ).read_text(encoding="utf-8").splitlines()
    ]
    event_lines = [
        json.loads(line)
        for line in (state.paths.logs / "extraction-events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    workspace_hints = state.store.read_json(
        state.paths.cache / "indexes" / "workspace-match-hints.json",
        {},
    )["hints"]
    negative_items = state.store.read_json(
        state.paths.cache / "negative_cache.json",
        {},
    )["items"]
    fingerprints = state.store.read_json(
        state.paths.cache / "hashes" / "source_fingerprints.json",
        {},
    )["items"]
    detector_runtime = state.store.read_json(state.paths.runtime_detectors, {})

    assert {item["hint_id"] for item in route_lines} == {
        f"route-{index:02d}" for index in range(count)
    }
    assert {item["hint_id"] for item in review_lines} == {
        f"review-{index:02d}" for index in range(count)
    }
    assert {item["workspace_id"] for item in workspace_hints} == {
        f"workspace-{index:02d}" for index in range(count)
    }
    assert {item["cache_key"] for item in negative_items} == {
        f"negative-{index:02d}" for index in range(count)
    }
    assert set(fingerprints) == {f"source-{index:02d}" for index in range(count)}
    assert set(detector_runtime) == {
        f"workspace-{index:02d}" for index in range(count)
    }
    assert {item["event_id"] for item in event_lines} == {
        f"event-{index:02d}" for index in range(count)
    }
