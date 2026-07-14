from __future__ import annotations

import json
import threading
from pathlib import Path

from helpers import make_nested_project, make_project, start_broker, stop_server, write_runtime_config
from shared_context.hook_adapter import hook_diagnostic_payload, parse_stdin_json
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.http_server import wait_for_background_maintenance


def test_setup_does_not_require_separate_confirmation(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.setup_workspace(str(project), user_id="gz1270")

    assert result["status"] == "ready"
    assert result["requires_user_confirmation"] is False


def test_workspace_enable_writes_cross_process_background_wake_signal(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.setup_workspace(str(project), user_id="gz1270")

    wake_path = sidecar.paths.runtime / "background-maintenance-wake.json"
    wake = json.loads(wake_path.read_text(encoding="utf-8"))
    assert result["index"]["background_wake"]["durable_cross_process_signal"] is True
    assert wake["reason"] == "workspace_enabled"
    assert wake["pending_task_count"] >= 1
    assert wake["raw_text_included"] is False
    consumed = sidecar.consume_background_maintenance_request()
    assert consumed["status"] == "consumed"
    assert not wake_path.exists()


def test_background_worker_consumes_durable_wake_without_waiting_for_periodic_interval(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.request_background_maintenance("workspace_enabled", pending_task_count=3)

    wake = wait_for_background_maintenance(sidecar, threading.Event(), interval_seconds=300, wake_poll_seconds=1)

    assert wake["status"] == "consumed"
    assert wake["wake_source"] == "durable_signal"
    assert wake["pending_task_count"] == 3


def test_setup_indexes_current_opened_directory_not_vcs_root(tmp_path: Path) -> None:
    monorepo, sub = make_nested_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.setup_workspace(str(sub), user_id="gz1270", confirmed_by_user=True)

    assert result["status"] == "ready"
    assert result["workspace"]["root_path"] == str(sub.resolve())
    assert result["workspace"]["vcs_root"] == str(monorepo.resolve())
    assert result["workspace"]["boundary_policy"] == "opened_directory"
    assert result["index"]["event"]["action"] == "workspace_enabled"
    assert result["index"]["event_dispatcher_does_not_encode_route_behavior"] is True
    route = result["index"]["route_results"][0]
    assert route["indexed_resources"] == 1
    assert route["source_event"]["action"] == "workspace_enabled"
    assert route["route_action"] == "workspace_enabled"
    assert route["route_scope"] == "project_context_assets"
    assert "SourceCollector" in route["pipeline"]
    assert "ExtractionRouteRule" in route["pipeline"]
    assert "EffectApplier" in route["pipeline"]
    assert "project_context_asset_to_local_manifest" in route["route_rules"]
    assert route["does_not_cache_raw_text"] is True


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

    route = result["index"]["route_results"][0]
    assert route["detectors"] == ["ProjectContextAssetDetector", "ProjectContextUncertaintyDetector", "ProjectIdentityHintDetector"]
    assert runtime_detectors.exists()
    assert runtime_policies.exists()
    assert runtime_abilities.exists()
    assert route_hint_queue.exists()
    assert central_publish_queue.exists()
    assert source_fingerprints.exists()
    assert route["effects_applied"]["source_fingerprint_cache_count"] >= 1
    assert route["effects_applied"]["central_publish_resource_ids"]
    assert route["central_publish"]["status"] == "skipped"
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

    first = sidecar.emit_context_event(str(project), event_name="index_workspace", source="test")
    route_hint_queue = tmp_path / "home" / "queue" / "route-hints" / "project_context_assets.jsonl"
    route_hints = [json.loads(line) for line in route_hint_queue.read_text(encoding="utf-8").splitlines() if line.strip()]
    route_hint_ids = [item["hint_id"] for item in route_hints]

    assert first["status"] == "ok"
    assert first["event"]["action"] == "index_workspace"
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
    assert result["routes_executed"] == 2
    assert result["results"][0]["event_name"] == "explicit_refresh"
    assert result["results"][0]["dispatch_result"]["event"]["action"] == "explicit_refresh"
    assert result["results"][0]["dispatch_result"]["route_results"][0]["source_event"]["action"] == "explicit_refresh"
    assert result["results"][0]["dispatch_result"]["route_results"][0]["route_action"] == "refresh_project_context_assets"
    assert result["results"][0]["dispatch_result"]["route_results"][1]["route_scope"] == "design_thinking"
    assert runtime["schema_version"] == "context_triggers.v1"
    assert runtime["does_not_cache_raw_text"] is True


def test_window_long_silence_event_runs_project_context_route(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = sidecar.emit_context_event(
        str(project),
        event_name="agent_window_long_silence_observed",
        source="test_window_activity_tracker",
        activation="observed_context",
        payload={
            "schema_version": "agent_window_long_silence_observed.v1",
            "window_id_hash": "sha256:window",
            "silence_seconds": 600,
            "threshold_seconds": 600,
            "silence_period_id_hash": "sha256:period",
            "repeat_index": 0,
            "active_operation_count": 0,
            "raw_text_included": False,
        },
    )

    assert result["status"] == "ok"
    assert result["event"]["action"] == "agent_window_long_silence_observed"
    assert result["routes_executed"] == 2
    assert result["route_results"][0]["source_event"]["action"] == "agent_window_long_silence_observed"
    assert result["route_results"][0]["route_action"] == "refresh_project_context_assets"


def test_agent_user_input_hook_event_is_workspace_throttled_without_raw_text(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    home = tmp_path / "home"
    sidecar = LocalSidecar(home, tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    first = sidecar.emit_agent_hook_events(
        "codex",
        "UserPromptSubmit",
        {"prompt": "SECRET_RAW_PROMPT", "attachments": ["note"]},
        str(project),
    )
    second = sidecar.emit_agent_hook_events(
        "codex",
        "UserPromptSubmit",
        {"prompt": "SECRET_RAW_PROMPT"},
        str(project),
    )
    runtime_text = (home / "runtime" / "context_events.json").read_text(encoding="utf-8")
    runtime = json.loads(runtime_text)
    inbox_index = json.loads((home / "runtime" / "conversation-inbox" / "index.json").read_text(encoding="utf-8"))
    inbox_ref_id = first["hook_inbox"]["inbox_ref_id"]
    inbox_text = (home / "queue" / "conversation-inbox" / f"{inbox_ref_id}.jsonl").read_text(encoding="utf-8")

    assert first["status"] == "ok"
    assert first["normalized_event_count"] == 1
    assert first["emitted_count"] == 1
    assert first["results"][0]["event_name"] == "agent_user_input_observed"
    assert first["results"][0]["dispatch_result"]["routes_executed"] == 2
    event_payload = first["results"][0]["dispatch_result"]["event"]["payload"]
    assert event_payload["input_length_bucket"] == "short"
    assert event_payload["attachment_count"] == 1
    assert event_payload["raw_text_included"] is False
    assert second["emitted_count"] == 0
    assert second["skipped_count"] == 1
    assert second["results"][0]["reason"] == "min_interval_not_elapsed"
    assert runtime["schema_version"] == "context_events.v1"
    assert runtime["does_not_cache_raw_text"] is True
    assert "agent_user_input_observed" in runtime["workspaces"][first["results"][0]["workspace_id"]]["events"]
    assert "SECRET_RAW_PROMPT" not in json.dumps(first, ensure_ascii=False)
    assert "SECRET_RAW_PROMPT" not in runtime_text
    assert inbox_index["windows"][inbox_ref_id]["high_watermark"] == 1
    assert "SECRET_RAW_PROMPT" in inbox_text


def test_hook_capture_precedes_event_throttle_and_keeps_only_new_cursor(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    home = tmp_path / "home"
    sidecar = LocalSidecar(home, tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    first = sidecar.emit_agent_hook_events(
        "cursor",
        "beforeSubmitPrompt",
        {"prompt": "第一条当前聊天", "session_id": "session-a", "turn_id": "turn-1"},
        str(project),
    )
    second = sidecar.emit_agent_hook_events(
        "cursor",
        "beforeSubmitPrompt",
        {"prompt": "第二条当前聊天", "session_id": "session-a", "turn_id": "turn-2"},
        str(project),
    )
    repeated = sidecar.emit_agent_hook_events(
        "cursor",
        "beforeSubmitPrompt",
        {"prompt": "第二条当前聊天", "session_id": "session-a", "turn_id": "turn-2"},
        str(project),
    )

    assert first["emitted_count"] == 1
    assert second["emitted_count"] == 0
    assert second["results"][0]["reason"] == "min_interval_not_elapsed"
    assert second["hook_inbox"]["captured_count"] == 1
    assert second["hook_inbox"]["inbox_high_watermark"] == 2
    assert repeated["hook_inbox"]["captured_count"] == 0
    assert repeated["hook_inbox"]["inbox_capture_status"] == "duplicate"
    inbox_ref_id = first["hook_inbox"]["inbox_ref_id"]
    records = [
        json.loads(line)
        for line in (home / "queue" / "conversation-inbox" / f"{inbox_ref_id}.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [item["cursor"] for item in records] == [1, 2]
    assert [item["text"] for item in records] == ["第一条当前聊天", "第二条当前聊天"]


def test_codex_stop_reads_only_current_transcript_delta_from_hook_baseline(tmp_path: Path, monkeypatch) -> None:
    project = make_project(tmp_path)
    home = tmp_path / "home"
    codex_root = tmp_path / "codex-sessions"
    transcript = codex_root / "session.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps({"timestamp": "2026-07-13T10:00:00+08:00", "type": "session_meta", "payload": {"cwd": str(project)}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SHARED_CONTEXT_CODEX_SESSIONS_ROOT", str(codex_root))
    sidecar = LocalSidecar(home, tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    submitted = sidecar.emit_agent_hook_events(
        "codex",
        "UserPromptSubmit",
        {
            "prompt": "当前用户问题",
            "session_id": "session-a",
            "turn_id": "turn-1",
            "transcript_path": str(transcript),
        },
        str(project),
    )
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "timestamp": "2026-07-13T10:01:00+08:00",
                    "type": "event_msg",
                    "payload": {"type": "agent_message", "message": "过程播报"},
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        handle.write(
            json.dumps(
                {
                    "timestamp": "2026-07-13T10:02:00+08:00",
                    "type": "event_msg",
                    "payload": {"type": "task_complete", "last_agent_message": "当前最终回答"},
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    stopped = sidecar.emit_agent_hook_events(
        "codex",
        "Stop",
        {"session_id": "session-a", "turn_id": "turn-1", "transcript_path": str(transcript)},
        str(project),
    )

    inbox_ref_id = submitted["hook_inbox"]["inbox_ref_id"]
    records = [
        json.loads(line)
        for line in (home / "queue" / "conversation-inbox" / f"{inbox_ref_id}.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert stopped["hook_inbox"]["transcript_capture_status"] == "transcript_captured"
    assert [item["role"] for item in records] == ["user", "assistant"]
    assert [item["text"] for item in records] == ["当前用户问题", "当前最终回答"]
    assert "过程播报" not in json.dumps(records, ensure_ascii=False)


def test_claude_stop_reads_only_current_transcript_delta_from_hook_baseline(tmp_path: Path, monkeypatch) -> None:
    project = make_project(tmp_path)
    home = tmp_path / "home"
    claude_root = tmp_path / "claude-projects"
    transcript = claude_root / "project" / "session.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("", encoding="utf-8")
    monkeypatch.setenv("SHARED_CONTEXT_CLAUDE_PROJECTS_ROOT", str(claude_root))
    sidecar = LocalSidecar(home, tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    submitted = sidecar.emit_agent_hook_events(
        "claude-code",
        "UserPromptSubmit",
        {
            "prompt": "Claude 当前问题",
            "session_id": "session-a",
            "turn_id": "turn-1",
            "transcript_path": str(transcript),
        },
        str(project),
    )
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "timestamp": "2026-07-13T10:02:00+08:00",
                    "type": "assistant",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "Claude 最终回答"}]},
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    stopped = sidecar.emit_agent_hook_events(
        "claude-code",
        "Stop",
        {"session_id": "session-a", "turn_id": "turn-1", "transcript_path": str(transcript)},
        str(project),
    )

    inbox_ref_id = submitted["hook_inbox"]["inbox_ref_id"]
    records = [
        json.loads(line)
        for line in (home / "queue" / "conversation-inbox" / f"{inbox_ref_id}.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert stopped["hook_inbox"]["transcript_capture_status"] == "transcript_captured"
    assert [item["text"] for item in records] == ["Claude 当前问题", "Claude 最终回答"]


def test_hook_diagnostic_payload_does_not_include_raw_text() -> None:
    diagnostic = hook_diagnostic_payload(
        "codex",
        "UserPromptSubmit",
        "",
        '{"prompt":"SECRET_RAW_PROMPT"}',
        {"prompt": "SECRET_RAW_PROMPT", "cwd": "D:/project"},
        {
            "status": "ok",
            "normalized_event_count": 1,
            "emitted_count": 1,
            "skipped_count": 0,
            "results": [
                {
                    "event_name": "agent_user_input_observed",
                    "workspace_id": "workspace_x",
                    "workspace_path": "D:/project",
                }
            ],
        },
    )
    text = json.dumps(diagnostic, ensure_ascii=False)

    assert diagnostic["payload_keys"] == ["cwd", "prompt"]
    assert diagnostic["stdin_length"] > 0
    assert diagnostic["event_names"] == ["agent_user_input_observed"]
    assert diagnostic["does_not_cache_raw_text"] is True
    assert "SECRET_RAW_PROMPT" not in text


def test_hook_adapter_parses_cursor_windows_temp_file_payload(tmp_path: Path) -> None:
    temp_payload = tmp_path / "cursor-hook-input.json"
    temp_payload.write_text(
        json.dumps({"cwd": "D:/project", "prompt": "SECRET_RAW_PROMPT"}, ensure_ascii=False),
        encoding="utf-8",
    )

    payload = parse_stdin_json(str(temp_payload))

    assert payload["cwd"] == "D:/project"
    assert payload["prompt"] == "SECRET_RAW_PROMPT"
    assert payload["stdin_file_path_used"] is True


def test_agent_hook_event_can_target_existing_workspace_from_payload_cwd(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = sidecar.emit_agent_hook_events(
        "codex",
        "UserPromptSubmit",
        {"cwd": str(project), "prompt": "SECRET_RAW_PROMPT"},
        "",
    )

    assert result["status"] == "ok"
    assert result["emitted_count"] == 1
    assert result["results"][0]["workspace_path"] == str(project.resolve())
    assert result["results"][0]["dispatch_result"]["routes_executed"] == 2
    assert "SECRET_RAW_PROMPT" not in json.dumps(result, ensure_ascii=False)


def test_agent_hook_event_skips_before_normalize_when_observation_disabled(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    home = tmp_path / "home"
    sidecar = LocalSidecar(home, tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    policies = sidecar.state.get_policies()
    policies.hook_observation_enabled = False
    sidecar.state.save_policies(policies)

    result = sidecar.emit_agent_hook_events(
        "codex",
        "UserPromptSubmit",
        {"prompt": "SECRET_RAW_PROMPT"},
        str(project),
    )

    assert result["status"] == "skipped"
    assert result["reason"] == "hook_observation_disabled"
    assert result["early_skipped"] is True
    assert result["normalized_event_count"] == 0
    assert not (home / "runtime" / "context_events.json").exists()
    assert "SECRET_RAW_PROMPT" not in json.dumps(result, ensure_ascii=False)


def test_agent_hook_event_skips_unenabled_workspace_before_normalize(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270")

    result = sidecar.emit_agent_hook_events(
        "cursor",
        "beforeSubmitPrompt",
        {"prompt": "SECRET_RAW_PROMPT"},
        str(project),
    )

    assert result["status"] == "skipped"
    assert result["reason"] == "workspace_not_enabled"
    assert result["early_skipped"] is True
    assert result["normalized_event_count"] == 0
    assert "SECRET_RAW_PROMPT" not in json.dumps(result, ensure_ascii=False)


def test_markdown_file_edit_hook_emits_document_candidate_event(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    home = tmp_path / "home"
    sidecar = LocalSidecar(home, tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = sidecar.emit_agent_hook_events(
        "cursor",
        "afterFileEdit",
        {
            "file_path": str(project / "docs" / "draft.md"),
            "edits": [{"new_text": "SECRET_DOC_TEXT"}],
        },
        str(project),
    )
    by_event = {item["event_name"]: item for item in result["results"]}
    runtime_text = (home / "runtime" / "context_events.json").read_text(encoding="utf-8")
    runtime = json.loads(runtime_text)
    workspace_events = runtime["workspaces"][result["results"][0]["workspace_id"]]["events"]

    assert result["status"] == "ok"
    assert result["normalized_event_count"] == 2
    assert sorted(by_event) == ["agent_document_candidate_changed", "agent_file_edit_observed"]
    assert by_event["agent_file_edit_observed"]["dispatch_result"]["routes_executed"] == 0
    assert by_event["agent_document_candidate_changed"]["dispatch_result"]["routes_executed"] == 2
    assert by_event["agent_document_candidate_changed"]["dispatch_result"]["route_results"][0]["source_event"]["action"] == "agent_document_candidate_changed"
    assert by_event["agent_document_candidate_changed"]["dispatch_result"]["route_results"][0]["route_action"] == "refresh_project_context_assets"
    assert workspace_events["agent_document_candidate_changed"]["min_interval_seconds"] == 300
    assert workspace_events["agent_file_edit_observed"]["routes_executed"] == 0
    assert "SECRET_DOC_TEXT" not in json.dumps(result, ensure_ascii=False)
    assert "SECRET_DOC_TEXT" not in runtime_text


def test_service_reconcile_trigger_runs_all_enabled_workspaces(tmp_path: Path) -> None:
    project = make_project(tmp_path, "project-a")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = sidecar.run_context_triggers(trigger_name="service_reconcile", all_workspaces=True, force=True)

    assert result["status"] == "ok"
    assert result["trigger_name"] == "service_reconcile"
    assert result["all_workspaces"] is True
    assert result["workspace_count"] == 1
    assert result["routes_executed"] == 2
    assert result["results"][0]["event_name"] == "service_reconcile"
    assert result["results"][0]["dispatch_result"]["route_results"][0]["source_event"]["action"] == "service_reconcile"
    assert result["results"][0]["dispatch_result"]["route_results"][0]["route_action"] == "refresh_project_context_assets"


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
    route = result["index"]["route_results"][0]
    central_publish = route["central_publish"]

    assert central_publish["status"] == "skipped"
    assert central_publish["reason"] == "central_broker_unavailable"
    assert central_publish["fast_failed"] is True
    assert central_publish["central_status"]["url"] == "http://127.0.0.1:8766"
    assert fake_team.publish_calls == 0
    assert len(central_publish["skipped"]) == len(route["effects_applied"]["central_publish_resource_ids"])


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
    route = result["index"]["route_results"][0]
    resource_id = route["effects_applied"]["central_publish_resource_ids"][0]
    resource = sidecar.state.find_resource(resource_id)

    assert route["central_publish"]["status"] == "skipped"
    assert resource is not None
    assert resource.source.metadata["route_auto_publish_status"] == "broker_unavailable"
    assert "route_auto_published_hash" not in resource.source.metadata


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

    route = result["index"]["route_results"][0]
    central_publish = route["central_publish"]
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

    route = result["index"]["route_results"][0]
    assert route["indexed_resources"] == 0
    assert route["effects_applied"]["review_hint_count"] >= 1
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
