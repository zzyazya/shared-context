from __future__ import annotations

from typing import Any

import pytest

from helpers import make_project
from shared_context.contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from shared_context.plugin.event_definitions import (
    EVENT_DEFINITIONS,
    EventDefinitionError,
    hook_event_intervals,
    is_hook_observation_event,
    prepare_event_payload,
)
from shared_context.plugin.events import ContextEventDispatcher, summarize_route_results
from shared_context.plugin.route_registry import RouteRegistry
from shared_context.plugin.sidecar import LocalSidecar


class FakeRoute:
    route_scope = "fake_route"
    subscriptions = frozenset({"workspace_opened"})

    def accepts(self, event: ContextEvent) -> bool:
        return event.action in self.subscriptions

    def run_event(
        self,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard,
    ) -> dict[str, Any]:
        execution_guard()
        return {
            "status": "ok",
            "route_scope": self.route_scope,
            "route_action": "fake_refresh",
            "source_event": event.action,
            "runtime_summary": {"handled": True},
        }


def test_hook_intervals_come_from_event_definition_registry() -> None:
    intervals = hook_event_intervals()
    assert len(intervals) == 32
    assert intervals["agent_user_input_observed"] == 1800
    assert EVENT_DEFINITIONS.get("agent_user_input_observed") is not None
    assert EVENT_DEFINITIONS.get("workspace_enabled") is not None


def test_hook_observation_policy_classification_excludes_window_runtime_events() -> None:
    assert is_hook_observation_event("agent_user_input_observed") is True
    assert is_hook_observation_event("agent_document_candidate_changed") is True
    assert is_hook_observation_event("agent_window_long_silence_observed") is False
    assert is_hook_observation_event("service_reconcile") is False


def test_event_registry_rejects_unknown_events_and_route_fields() -> None:
    with pytest.raises(EventDefinitionError, match="unknown_context_event"):
        prepare_event_payload("route_specific_unknown", {})
    with pytest.raises(EventDefinitionError, match="route_fields_forbidden"):
        prepare_event_payload("workspace_opened", {"route_scope": "fake_route"})


def test_long_silence_v4_requires_repeat_interval_before_dispatch() -> None:
    payload = {
        "workspace_id": "workspace-test",
        "window_id_hash": "window-test",
        "window_identity_reliable": True,
        "window_episode_id": "window-episode-test",
        "inbox_ref_id": "",
        "inbox_high_watermark": 0,
        "conversation_slice_available": False,
        "silence_seconds": 600,
        "threshold_seconds": 600,
        "silence_period_id_hash": "period-test",
        "repeat_index": 0,
        "active_operation_count": 0,
        "activity_generation": 1,
    }
    with pytest.raises(
        EventDefinitionError,
        match="event_payload_fields_missing:agent_window_long_silence_observed:repeat_interval_seconds",
    ):
        prepare_event_payload(
            "agent_window_long_silence_observed",
            payload,
        )


def test_dispatcher_accepts_registered_route_without_concrete_route_import() -> None:
    registry = RouteRegistry([FakeRoute()])
    dispatcher = ContextEventDispatcher(registry)
    event = ContextEvent(
        actor_user_id="gz1270",
        action="workspace_opened",
        source="test",
        workspace_path="D:/project",
        payload=prepare_event_payload("workspace_opened", {}),
    )
    result = dispatcher.dispatch(
        event,
        Identity(user_id="gz1270", local_device_id="device-test"),
        WorkspaceRecord(workspace_id="workspace-test", root_path="D:/project", display_name="project"),
        LocalPolicies(),
    )

    assert result["routes_considered"] == ["fake_route"]
    assert result["routes_executed"] == 1
    assert result["route_results"][0]["source_event"] == "workspace_opened"


def test_dispatcher_route_selection_is_out_of_band_and_does_not_change_event() -> None:
    class OtherRoute(FakeRoute):
        route_scope = "other_route"

    dispatcher = ContextEventDispatcher(RouteRegistry([FakeRoute(), OtherRoute()]))
    event = ContextEvent(
        actor_user_id="gz1270",
        action="workspace_opened",
        source="explicit_product_command",
        workspace_path="D:/project",
        payload=prepare_event_payload("workspace_opened", {}),
    )

    result = dispatcher.dispatch(
        event,
        Identity(user_id="gz1270", local_device_id="device-test"),
        WorkspaceRecord(
            workspace_id="workspace-test",
            root_path="D:/project",
            display_name="project",
        ),
        LocalPolicies(),
        target_route_scopes=frozenset({"fake_route"}),
    )

    assert result["status"] == "ok"
    assert result["routes_considered"] == ["fake_route"]
    assert result["routes_executed"] == 1
    assert result["route_selection_is_out_of_band"] is True
    assert result["event"]["payload"]["schema_version"] == (
        "workspace_opened.v1"
    )
    assert result["event"]["payload"]["raw_text_included"] is False
    assert "route_scope" not in result["event"]["payload"]


def test_dispatcher_reports_durable_route_defer_as_partial() -> None:
    class DeferredRoute(FakeRoute):
        def run_event(self, *args, execution_guard, **kwargs):
            result = super().run_event(
                *args,
                execution_guard=execution_guard,
                **kwargs,
            )
            result["runtime_summary"] = {
                "projections_processed": 0,
                "projections_deferred": 2,
            }
            return result

    dispatcher = ContextEventDispatcher(RouteRegistry([DeferredRoute()]))
    result = dispatcher.dispatch(
        ContextEvent(
            actor_user_id="gz1270",
            action="workspace_opened",
            source="test",
            workspace_path="D:/project",
        ),
        Identity(user_id="gz1270", local_device_id="device-test"),
        WorkspaceRecord(
            workspace_id="workspace-test",
            root_path="D:/project",
            display_name="project",
        ),
        LocalPolicies(),
    )

    assert result["status"] == "partial"
    assert result["routes_executed"] == 1
    assert result["routes_failed"] == 0
    assert result["routes_deferred"] == 1


def test_dispatcher_isolates_route_failure_and_continues_following_route() -> None:
    calls: list[str] = []

    class FailingRoute(FakeRoute):
        route_scope = "failing_route"

        def run_event(self, *args, execution_guard, **kwargs):
            del args, kwargs
            execution_guard()
            calls.append(self.route_scope)
            raise RuntimeError("injected_route_failure")

    class FollowingRoute(FakeRoute):
        route_scope = "following_route"

        def run_event(self, *args, execution_guard, **kwargs):
            calls.append(self.route_scope)
            return super().run_event(
                *args,
                execution_guard=execution_guard,
                **kwargs,
            )

    dispatcher = ContextEventDispatcher(
        RouteRegistry([FailingRoute(), FollowingRoute()])
    )
    result = dispatcher.dispatch(
        ContextEvent(
            actor_user_id="gz1270",
            action="workspace_opened",
            source="test",
            workspace_path="D:/project",
        ),
        Identity(user_id="gz1270", local_device_id="device-test"),
        WorkspaceRecord(
            workspace_id="workspace-test",
            root_path="D:/project",
            display_name="project",
        ),
        LocalPolicies(),
    )

    assert calls == ["failing_route", "following_route"]
    assert result["status"] == "partial"
    assert result["routes_failed"] == 1
    assert result["routes_executed"] == 1
    assert result["route_results"][0]["retry_required"] is False


def test_dispatcher_retries_transient_route_timeout() -> None:
    class TimeoutRoute(FakeRoute):
        def run_event(self, *args, execution_guard, **kwargs):
            del args, kwargs
            execution_guard()
            raise TimeoutError("temporary_route_timeout")

    result = ContextEventDispatcher(RouteRegistry([TimeoutRoute()])).dispatch(
        ContextEvent(
            actor_user_id="gz1270",
            action="workspace_opened",
            source="test",
            workspace_path="D:/project",
        ),
        Identity(user_id="gz1270", local_device_id="device-test"),
        WorkspaceRecord(
            workspace_id="workspace-test",
            root_path="D:/project",
            display_name="project",
        ),
        LocalPolicies(),
    )

    assert result["route_results"][0]["retry_required"] is True


def test_route_result_summary_keeps_failure_diagnostics() -> None:
    summaries = summarize_route_results(
        [
            {
                "status": "error",
                "route_scope": "design_thinking",
                "reason": "ValueError:conversation_projection_contains_locator",
                "retry_required": True,
            }
        ]
    )

    assert summaries == [
        {
            "route_scope": "design_thinking",
            "status": "error",
            "route_action": "",
            "reason": "ValueError:conversation_projection_contains_locator",
            "retry_required": True,
            "summary": {},
        }
    ]


def test_route_registry_rejects_unknown_event_subscription() -> None:
    route = FakeRoute()
    route.subscriptions = frozenset({"unknown_route_event"})  # type: ignore[assignment]

    with pytest.raises(ValueError, match="route_subscribes_unknown_events"):
        RouteRegistry([route])


def test_sidecar_rejects_unregistered_dispatch_event(tmp_path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270")

    result = sidecar.emit_context_event(str(project), event_name="unknown_route_event")

    assert result["status"] == "invalid_event"
    assert result["reason"] == "unknown_context_event:unknown_route_event"


def test_workspace_enabled_fact_reaches_all_subscribed_routes(tmp_path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    setup = sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
    )
    delivery = sidecar.drain_context_event_outbox_once(
        include_route_details=True,
    )
    result = delivery["results"][0]["dispatch_result"]

    assert setup["status"] == "ready"
    assert setup["route_results"] is None
    assert result["event"]["action"] == "workspace_enabled"
    assert result["routes_executed"] == 3
    by_scope = {item["route_scope"]: item for item in result["route_results"]}
    assert by_scope["project_context_assets"]["status"] == "ok"
    assert by_scope["design_thinking"]["status"] == "ok"
    assert by_scope["design_thinking"]["adoption"]["status"] in {"created", "current"}
    assert by_scope["design_thinking"]["marker"]["status"] == "recorded"
    assert by_scope["design_thinking"]["conversation_control_owned_by_shared_runtime"] is True
    assert by_scope["public_project_work_progress"]["status"] == "ok"
    assert by_scope["public_project_work_progress"]["route_action"] == (
        "register_progress_marker"
    )
