from __future__ import annotations

from pathlib import Path
import time

from helpers import make_project
from shared_context.plugin.sidecar import LocalSidecar


def test_setup_only_persists_workspace_fact_and_event(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    dispatched: list[str] = []

    def forbidden_synchronous_dispatch(*_args, **_kwargs):
        dispatched.append("called")
        raise AssertionError("setup_must_not_dispatch_routes")

    monkeypatch.setattr(
        sidecar.event_dispatcher,
        "dispatch",
        forbidden_synchronous_dispatch,
    )
    started = time.monotonic()
    result = sidecar.setup_workspace(str(project), user_id="gz1270")
    elapsed = time.monotonic() - started

    assert result["status"] == "ready"
    assert result["workspace_enable_completed"] is True
    assert result["route_processing"] == "background"
    assert result["route_results"] is None
    assert result["event_delivery"]["publication_status"] == "published"
    assert result["event_delivery"]["delivery_status"] == "pending"
    assert dispatched == []
    assert elapsed < 1.0
    stored = sidecar.event_outbox.get(result["event_delivery"]["event_id"])
    assert stored is not None
    assert stored["event_action"] == "workspace_enabled"
    assert stored["delivery_status"] == "pending"


def test_background_worker_delivers_workspace_event_to_subscribers(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    setup = sidecar.setup_workspace(str(project), user_id="gz1270")
    observed: list[dict] = []

    def dispatch(event, _identity, _workspace, _policies, **kwargs):
        observed.append(
            {
                "action": event.action,
                "target_route_scopes": kwargs.get("target_route_scopes"),
            }
        )
        return {
            "status": "ok",
            "routes_considered": ["route-a", "route-b"],
            "routes_executed": 2,
            "routes_failed": 0,
            "routes_deferred": 0,
            "routes_skipped": 0,
            "route_results": [
                {"status": "ok", "route_scope": "route-a"},
                {"status": "ok", "route_scope": "route-b"},
            ],
            "skipped_routes": [],
        }

    monkeypatch.setattr(sidecar.event_dispatcher, "dispatch", dispatch)
    drained = sidecar.drain_context_event_outbox_once()

    assert drained["status"] == "ok"
    assert drained["claimed_count"] == 1
    assert observed == [
        {"action": "workspace_enabled", "target_route_scopes": None}
    ]
    stored = sidecar.event_outbox.get(setup["event_delivery"]["event_id"])
    assert stored is not None
    assert stored["delivery_status"] == "completed"
    assert {
        item["route_scope"]: item["delivery_status"]
        for item in stored["route_receipts"]
    } == {"route-a": "delivered", "route-b": "delivered"}


def test_active_window_does_not_block_workspace_event_delivery(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    setup = sidecar.setup_workspace(str(project), user_id="gz1270")
    workspace = sidecar.state.find_workspace(workspace_path=project, exact=True)
    assert workspace is not None
    sidecar.window_activity.record(
        workspace,
        {
            "window_id_hash": "active-window",
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "PreToolUse",
            "observed_at": "2026-07-27T10:00:00+00:00",
        },
    )
    assert sidecar.window_activity.background_admission(
        workspace.workspace_id
    )["allowed"] is False
    observed = []

    monkeypatch.setattr(
        sidecar.event_dispatcher,
        "dispatch",
        lambda event, *_args, **_kwargs: (
            observed.append(event.action)
            or {
                "status": "ok",
                "routes_considered": [],
                "routes_executed": 0,
                "routes_failed": 0,
                "routes_deferred": 0,
                "routes_skipped": 0,
                "route_results": [],
                "skipped_routes": [],
            }
        ),
    )

    drained = sidecar.drain_context_event_outbox_once()
    stored = sidecar.event_outbox.get(setup["event_delivery"]["event_id"])

    assert drained["status"] == "ok"
    assert observed == ["workspace_enabled"]
    assert stored is not None
    assert stored["delivery_status"] == "completed"


def test_route_failure_is_retried_without_rolling_back_workspace(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    setup = sidecar.setup_workspace(str(project), user_id="gz1270")

    monkeypatch.setattr(
        sidecar.event_dispatcher,
        "dispatch",
        lambda *_args, **_kwargs: {
            "status": "partial",
            "routes_considered": ["route-a"],
            "routes_executed": 0,
            "routes_failed": 1,
            "routes_deferred": 0,
            "routes_skipped": 0,
            "route_results": [
                {
                    "status": "error",
                    "route_scope": "route-a",
                    "reason": "temporary",
                    "retry_required": True,
                }
            ],
            "skipped_routes": [],
        },
    )
    drained = sidecar.drain_context_event_outbox_once()

    workspace = sidecar.state.find_workspace(
        workspace_path=project,
        exact=True,
    )
    stored = sidecar.event_outbox.get(setup["event_delivery"]["event_id"])
    assert drained["status"] == "partial"
    assert drained["results"][0]["status"] == "retryable"
    assert workspace is not None and workspace.enabled is True
    assert stored is not None
    assert stored["delivery_status"] == "retryable"
    assert stored["pending_route_scopes"] == ["route-a"]


def test_deterministic_route_failure_is_recorded_without_event_replay(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    setup = sidecar.setup_workspace(str(project), user_id="gz1270")
    monkeypatch.setattr(
        sidecar.event_dispatcher,
        "dispatch",
        lambda *_args, **_kwargs: {
            "status": "partial",
            "routes_considered": ["route-a"],
            "routes_executed": 0,
            "routes_failed": 1,
            "routes_deferred": 0,
            "routes_skipped": 0,
            "route_results": [
                {
                    "status": "error",
                    "route_scope": "route-a",
                    "reason": "ValueError:invalid_contract",
                    "retry_required": False,
                }
            ],
            "skipped_routes": [],
        },
    )

    drained = sidecar.drain_context_event_outbox_once()
    stored = sidecar.event_outbox.get(setup["event_delivery"]["event_id"])

    assert drained["status"] == "ok"
    assert stored is not None
    assert stored["delivery_status"] == "completed"
    assert stored["route_receipts"][0]["delivery_status"] == "failed"


def test_same_enable_generation_is_idempotent_and_force_creates_new_event(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    first = sidecar.setup_workspace(str(project), user_id="gz1270")
    repeated = sidecar.setup_workspace(str(project), user_id="gz1270")
    forced = sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        force=True,
    )

    assert repeated["already_enabled"] is True
    assert repeated["event_delivery"]["publication_status"] == (
        "already_published"
    )
    assert repeated["event_delivery"]["event_id"] == (
        first["event_delivery"]["event_id"]
    )
    assert forced["already_enabled"] is False
    assert forced["workspace"]["enable_generation"] == 2
    assert forced["event_delivery"]["event_id"] != (
        first["event_delivery"]["event_id"]
    )


def test_real_routes_consume_workspace_enabled_only_during_background_drain(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    setup = sidecar.setup_workspace(str(project), user_id="gz1270")
    assert not (tmp_path / "home" / "runtime" / "route1_source_cursors.json").exists()

    drained = sidecar.drain_context_event_outbox_once(
        include_route_details=True,
    )
    dispatch = drained["results"][0]["dispatch_result"]
    by_scope = {
        item["route_scope"]: item for item in dispatch["route_results"]
    }

    assert setup["status"] == "ready"
    assert dispatch["event"]["action"] == "workspace_enabled"
    assert by_scope["project_context_assets"]["status"] == "ok"
    assert by_scope["design_thinking"]["status"] == "ok"
    assert (tmp_path / "home" / "runtime" / "route1_source_cursors.json").exists()


def test_expired_event_lease_is_reclaimed_after_worker_crash(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    setup = sidecar.setup_workspace(str(project), user_id="gz1270")

    first = sidecar.event_outbox.claim_due(
        now_epoch=100,
        lease_seconds=60,
    )
    before_expiry = sidecar.event_outbox.claim_due(now_epoch=159)
    recovered = sidecar.event_outbox.claim_due(now_epoch=160)

    assert first[0]["event_id"] == setup["event_delivery"]["event_id"]
    assert before_expiry == []
    assert recovered[0]["event_id"] == first[0]["event_id"]
    assert recovered[0]["attempt_count"] == 2
    assert recovered[0]["lease_token"] != first[0]["lease_token"]


def test_retry_delivery_targets_only_failed_route_scope(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    setup = sidecar.setup_workspace(str(project), user_id="gz1270")
    first = sidecar.event_outbox.claim_due(now_epoch=100)[0]
    first_completion = sidecar.event_outbox.complete_delivery(
        event_id=first["event_id"],
        lease_token=first["lease_token"],
        retry_delay_seconds=1,
        dispatch_result={
            "status": "partial",
            "routes_considered": ["route-a", "route-b"],
            "routes_executed": 1,
            "routes_failed": 1,
            "routes_deferred": 0,
            "routes_skipped": 0,
            "route_results": [
                {"status": "ok", "route_scope": "route-a"},
                {
                    "status": "error",
                    "route_scope": "route-b",
                    "retry_required": True,
                },
            ],
            "skipped_routes": [],
        },
    )
    retry = sidecar.event_outbox.claim_due(
        now_epoch=first_completion["retry_after_epoch"]
    )[0]
    second_completion = sidecar.event_outbox.complete_delivery(
        event_id=retry["event_id"],
        lease_token=retry["lease_token"],
        dispatch_result={
            "status": "ok",
            "routes_considered": ["route-b"],
            "routes_executed": 1,
            "routes_failed": 0,
            "routes_deferred": 0,
            "routes_skipped": 0,
            "route_results": [
                {"status": "ok", "route_scope": "route-b"}
            ],
            "skipped_routes": [],
        },
    )
    stored = sidecar.event_outbox.get(setup["event_delivery"]["event_id"])

    assert first_completion["pending_route_scopes"] == ["route-b"]
    assert retry["pending_route_scopes"] == ["route-b"]
    assert second_completion["status"] == "completed"
    assert stored is not None
    assert {
        item["route_scope"]: item["delivery_status"]
        for item in stored["route_receipts"]
    } == {"route-a": "delivered", "route-b": "delivered"}
