from __future__ import annotations

import json
from pathlib import Path

from helpers import make_nested_project, make_project
from shared_context.plugin.sidecar import LocalSidecar


def test_setup_does_not_require_separate_confirmation(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.setup_workspace(str(project), user_id="gz1270")

    assert result["status"] == "ready"
    assert result["requires_user_confirmation"] is False


def test_setup_indexes_current_opened_directory_not_vcs_root(tmp_path: Path) -> None:
    monorepo, sub = make_nested_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.setup_workspace(str(sub), user_id="gz1270", confirmed_by_user=True)

    assert result["status"] == "ready"
    assert result["workspace"]["root_path"] == str(sub.resolve())
    assert result["workspace"]["vcs_root"] == str(monorepo.resolve())
    assert result["workspace"]["boundary_policy"] == "opened_directory"
    assert result["index"]["indexed_resources"] == 1
    assert result["index"]["event_type"] == "workspace_enabled"
    assert result["index"]["route_scope"] == "workspace_enabled_route1"
    assert "SourceCollector" in result["index"]["pipeline"]
    assert "ExtractionRouteRule" in result["index"]["pipeline"]
    assert "EffectApplier" in result["index"]["pipeline"]
    assert "workspace_context_to_local_manifest" in result["index"]["route_rules"]
    assert result["index"]["does_not_cache_raw_text"] is True


def test_workspace_route1_writes_runtime_and_route_hints_without_raw_text(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    home = tmp_path / "home"
    runtime_detectors = home / "runtime" / "detectors.json"
    runtime_policies = home / "runtime" / "policies.json"
    runtime_abilities = home / "runtime" / "abilities.json"
    route_hint_queue = home / "queue" / "route-hints" / "workspace_enabled.jsonl"
    source_fingerprints = home / "cache" / "hashes" / "source_fingerprints.json"
    route_hint_text = route_hint_queue.read_text(encoding="utf-8")
    source_fingerprint_text = source_fingerprints.read_text(encoding="utf-8")

    assert result["index"]["detectors"] == ["WorkspaceContextDetector", "WorkspaceIdentityHintDetector"]
    assert runtime_detectors.exists()
    assert runtime_policies.exists()
    assert runtime_abilities.exists()
    assert route_hint_queue.exists()
    assert source_fingerprints.exists()
    assert result["index"]["effects_applied"]["source_fingerprint_cache_count"] >= 1
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in route_hint_text
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in source_fingerprint_text
    assert "does_not_include_raw_text" in route_hint_text
    assert "does_not_cache_raw_text" in source_fingerprint_text


def test_workspace_route1_route_hints_are_deduped_on_reindex(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    first = sidecar.index_workspace_assets(str(project))
    route_hint_queue = tmp_path / "home" / "queue" / "route-hints" / "workspace_enabled.jsonl"
    route_hints = [json.loads(line) for line in route_hint_queue.read_text(encoding="utf-8").splitlines() if line.strip()]
    route_hint_ids = [item["hint_id"] for item in route_hints]

    assert first["status"] == "ok"
    assert len(route_hint_ids) == len(set(route_hint_ids))


def test_child_workspace_reports_containing_workspace_without_loading_parent(tmp_path: Path) -> None:
    monorepo, sub = make_nested_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(monorepo), user_id="gz1270", confirmed_by_user=True, force=True)

    ready = sidecar.ensure_workspace_ready(str(sub), user_id_hint="gz1270")

    assert ready["status"] == "setup_required"
    assert ready["workspace"]["containing_workspace_id"]
    assert ready["requires_user_confirmation"] is False
