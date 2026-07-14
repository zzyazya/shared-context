from __future__ import annotations

from typing import Any

import pytest

from helpers import make_project
from shared_context.contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from shared_context.plugin.event_definitions import (
    EVENT_DEFINITIONS,
    EventDefinitionError,
    hook_event_intervals,
    prepare_event_payload,
)
from shared_context.plugin.events import ContextEventDispatcher
from shared_context.plugin.hook_adapter import EVENT_MIN_INTERVAL_SECONDS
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
    ) -> dict[str, Any]:
        return {
            "status": "ok",
            "route_scope": self.route_scope,
            "route_action": "fake_refresh",
            "source_event": event.action,
            "runtime_summary": {"handled": True},
        }


def test_hook_intervals_come_from_event_definition_registry() -> None:
    assert EVENT_MIN_INTERVAL_SECONDS == hook_event_intervals()
    assert len(EVENT_MIN_INTERVAL_SECONDS) == 32
    assert EVENT_DEFINITIONS.get("agent_user_input_observed") is not None
    assert EVENT_DEFINITIONS.get("workspace_enabled") is not None


def test_event_registry_rejects_unknown_events_and_route_fields() -> None:
    with pytest.raises(EventDefinitionError, match="unknown_context_event"):
        prepare_event_payload("route_specific_unknown", {})
    with pytest.raises(EventDefinitionError, match="route_fields_forbidden"):
        prepare_event_payload("workspace_opened", {"route_scope": "fake_route"})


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


def test_workspace_enabled_fact_is_emitted_when_initial_route_processing_is_disabled(tmp_path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        index_project_context=False,
    )

    assert result["status"] == "ready"
    assert result["index"]["event"]["action"] == "workspace_enabled"
    assert result["index"]["event"]["payload"]["initial_route_processing_requested"] is False
    assert result["index"]["routes_executed"] == 1
    by_scope = {item["route_scope"]: item for item in result["index"]["route_results"]}
    assert by_scope["project_context_assets"]["status"] == "skipped"
    assert by_scope["project_context_assets"]["reason"] == "initial_route_processing_not_requested"
    assert by_scope["design_thinking"]["status"] == "ok"
    assert by_scope["design_thinking"]["queued_task_ids"]
