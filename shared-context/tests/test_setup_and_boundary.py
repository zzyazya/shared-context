from __future__ import annotations

import json
from pathlib import Path

from helpers import make_nested_project, make_project, start_broker, stop_server, write_runtime_config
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
    assert result["index"]["route_scope"] == "project_context_assets"
    assert "SourceCollector" in result["index"]["pipeline"]
    assert "ExtractionRouteRule" in result["index"]["pipeline"]
    assert "EffectApplier" in result["index"]["pipeline"]
    assert "project_context_asset_to_local_manifest" in result["index"]["route_rules"]
    assert result["index"]["does_not_cache_raw_text"] is True


def test_workspace_route1_writes_runtime_and_route_hints_without_raw_text(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    home = tmp_path / "home"
    runtime_detectors = home / "runtime" / "detectors.json"
    runtime_policies = home / "runtime" / "policies.json"
    runtime_abilities = home / "runtime" / "abilities.json"
    route_hint_queue = home / "queue" / "route-hints" / "project_context_assets.jsonl"
    central_publish_queue = home / "queue" / "central-publish" / "project_context_assets.jsonl"
    source_fingerprints = home / "cache" / "hashes" / "source_fingerprints.json"
    route_hint_text = route_hint_queue.read_text(encoding="utf-8")
    central_publish_text = central_publish_queue.read_text(encoding="utf-8")
    source_fingerprint_text = source_fingerprints.read_text(encoding="utf-8")

    assert result["index"]["detectors"] == ["ProjectContextAssetDetector", "ProjectContextUncertaintyDetector", "ProjectIdentityHintDetector"]
    assert runtime_detectors.exists()
    assert runtime_policies.exists()
    assert runtime_abilities.exists()
    assert route_hint_queue.exists()
    assert central_publish_queue.exists()
    assert source_fingerprints.exists()
    assert result["index"]["effects_applied"]["source_fingerprint_cache_count"] >= 1
    assert result["index"]["effects_applied"]["central_publish_resource_ids"]
    assert result["index"]["central_publish"]["status"] == "skipped"
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in route_hint_text
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in central_publish_text
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in source_fingerprint_text
    assert "does_not_include_raw_text" in route_hint_text
    assert "does_not_include_raw_text" in central_publish_text
    assert "does_not_cache_raw_text" in source_fingerprint_text


def test_workspace_route1_route_hints_are_deduped_on_reindex(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    first = sidecar.index_workspace_assets(str(project))
    route_hint_queue = tmp_path / "home" / "queue" / "route-hints" / "project_context_assets.jsonl"
    route_hints = [json.loads(line) for line in route_hint_queue.read_text(encoding="utf-8").splitlines() if line.strip()]
    route_hint_ids = [item["hint_id"] for item in route_hints]

    assert first["status"] == "ok"
    assert len(route_hint_ids) == len(set(route_hint_ids))


def test_explicit_refresh_trigger_runs_project_context_route(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    home = tmp_path / "home"
    sidecar = LocalSidecar(home, tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = sidecar.route_shared_context_command("@shared-context 刷新当前项目上下文", str(project))
    runtime = json.loads((home / "runtime" / "context_triggers.json").read_text(encoding="utf-8"))

    assert result["status"] == "ok"
    assert result["trigger_name"] == "explicit_refresh"
    assert result["routes_executed"] == 1
    assert result["results"][0]["route_event"] == "refresh_project_context_assets"
    assert runtime["schema_version"] == "context_triggers.v1"
    assert runtime["does_not_cache_raw_text"] is True


def test_idle_tick_trigger_requires_idle_threshold_and_throttles(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    too_soon = sidecar.run_context_triggers(workspace_path=str(project), trigger_name="idle_tick", idle_seconds=300)
    first = sidecar.run_context_triggers(workspace_path=str(project), trigger_name="idle_tick", idle_seconds=600)
    second = sidecar.run_context_triggers(workspace_path=str(project), trigger_name="idle_tick", idle_seconds=600)

    assert too_soon["status"] == "ok"
    assert too_soon["routes_executed"] == 0
    assert too_soon["results"][0]["status"] == "skipped"
    assert too_soon["results"][0]["reason"] == "idle_threshold_not_met"
    assert first["routes_executed"] == 1
    assert second["routes_executed"] == 0
    assert second["routes_skipped"] == 1
    assert second["results"][0]["reason"] == "min_interval_not_elapsed"


def test_service_reconcile_trigger_runs_all_enabled_workspaces(tmp_path: Path) -> None:
    project = make_project(tmp_path, "project-a")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = sidecar.run_context_triggers(trigger_name="service_reconcile", all_workspaces=True, force=True)

    assert result["status"] == "ok"
    assert result["trigger_name"] == "service_reconcile"
    assert result["all_workspaces"] is True
    assert result["workspace_count"] == 1
    assert result["routes_executed"] == 1
    assert result["results"][0]["route_event"] == "refresh_project_context_assets"


def test_auto_publish_fast_fails_when_central_broker_health_is_unavailable(tmp_path: Path) -> None:
    class HealthUnavailableTeam:
        publish_calls = 0

        def health(self):
            return {"status": "broker_unavailable", "reason": "connection_refused", "url": "http://127.0.0.1:8766"}

        def register_owner_endpoint(self, *_args, **_kwargs):
            return None

        def publish_resource(self, *_args, **_kwargs):
            self.publish_calls += 1
            raise AssertionError("publish_resource should not be called when broker health fails")

    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    fake_team = HealthUnavailableTeam()
    sidecar.team = fake_team  # type: ignore[assignment]

    result = sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    central_publish = result["index"]["central_publish"]

    assert central_publish["status"] == "skipped"
    assert central_publish["reason"] == "central_broker_unavailable"
    assert central_publish["fast_failed"] is True
    assert central_publish["central_status"]["url"] == "http://127.0.0.1:8766"
    assert fake_team.publish_calls == 0
    assert len(central_publish["skipped"]) == len(result["index"]["effects_applied"]["central_publish_resource_ids"])


def test_failed_auto_publish_does_not_mark_source_hash_as_published(tmp_path: Path) -> None:
    class PublishFailingTeam:
        def health(self):
            return {"status": "ok"}

        def register_owner_endpoint(self, *_args, **_kwargs):
            return None

        def publish_resource(self, resource, *_args, **_kwargs):
            return {"status": "broker_unavailable", "reason": "boom", "resource_id": resource.resource_id}

    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.team = PublishFailingTeam()  # type: ignore[assignment]

    result = sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    resource_id = result["index"]["effects_applied"]["central_publish_resource_ids"][0]
    resource = sidecar.state.find_resource(resource_id)

    assert result["index"]["central_publish"]["status"] == "skipped"
    assert resource is not None
    assert resource.source.metadata["route1_auto_publish_status"] == "broker_unavailable"
    assert "route1_auto_published_hash" not in resource.source.metadata


def test_project_context_assets_auto_publish_manifest_only_to_central(tmp_path: Path) -> None:
    team = tmp_path / "team"
    home = tmp_path / "home"
    broker = start_broker(team)
    project = make_project(tmp_path)
    try:
        write_runtime_config(home, f"http://127.0.0.1:{broker.server_port}")
        sidecar = LocalSidecar(home, team)
        result = sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    finally:
        stop_server(broker)

    central_publish = result["index"]["central_publish"]
    resource_files = list((team / "resources").glob("*.json"))
    assert central_publish["status"] in {"ok", "partial"}
    assert central_publish["published"]
    assert resource_files
    central_text = "\n".join(path.read_text(encoding="utf-8") for path in resource_files)
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in central_text
    assert "manifest_only_publish" in central_text


def test_uncertain_project_context_goes_to_review_hint_not_manifest(monkeypatch, tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    monkeypatch.setenv("CHAT_API_KEY", "fake-key")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "true")

    def uncertain_llm(*_args, **_kwargs):
        return {
            "summary": "证据不足，不能稳定判断为项目上下文资产。",
            "tags": ["uncertain"],
            "intents": ["待确认"],
            "project_context_role": "uncertain_project_context",
            "project_binding_evidence": ["llm_says_uncertain"],
        }

    monkeypatch.setattr("shared_context.plugin.plugin_llm.plugin_extraction_json", uncertain_llm)

    result = sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    review_hint_queue = tmp_path / "home" / "queue" / "review-hints" / "project_context_assets.jsonl"
    central_publish_queue = tmp_path / "home" / "queue" / "central-publish" / "project_context_assets.jsonl"

    assert result["index"]["indexed_resources"] == 0
    assert result["index"]["effects_applied"]["review_hint_count"] >= 1
    assert review_hint_queue.exists()
    assert "pending_review" in review_hint_queue.read_text(encoding="utf-8")
    assert not central_publish_queue.exists()


def test_child_workspace_reports_containing_workspace_without_loading_parent(tmp_path: Path) -> None:
    monorepo, sub = make_nested_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(monorepo), user_id="gz1270", confirmed_by_user=True, force=True)

    ready = sidecar.ensure_workspace_ready(str(sub), user_id_hint="gz1270")

    assert ready["status"] == "setup_required"
    assert ready["workspace"]["containing_workspace_id"]
    assert ready["requires_user_confirmation"] is False
