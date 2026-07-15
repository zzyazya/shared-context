from pathlib import Path

from shared_context.plugin.route_opportunity import DurableRouteOpportunityGate


def test_running_route_opportunity_preserves_dirty_forced_generation(
    tmp_path: Path,
) -> None:
    gate = DurableRouteOpportunityGate(tmp_path)
    first = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="agent_window_long_silence_observed",
        forced=False,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1000,
    )
    assert first["status"] == "claimed"

    dirty = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="explicit_refresh",
        forced=True,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1001,
    )
    assert dirty["status"] == "coalesced_running"
    assert dirty["forced_preserved"] is True
    later_background = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="service_reconcile",
        forced=False,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1001,
    )
    assert later_background["status"] == "coalesced_running"
    assert later_background["forced_preserved"] is True
    assert later_background["effective_source_event"] == "explicit_refresh"

    completed = gate.complete(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        lease_token=first["lease_token"],
        success=True,
        now_epoch=1002,
    )
    assert completed["rerun_required"] is True
    assert completed["rerun_forced"] is True
    assert completed["rerun_source_event"] == "explicit_refresh"

    rerun = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event=completed["rerun_source_event"],
        forced=completed["rerun_forced"],
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1003,
    )
    assert rerun["status"] == "claimed"
    stable = gate.complete(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        lease_token=rerun["lease_token"],
        success=True,
        now_epoch=1004,
    )
    assert stable["rerun_required"] is False


def test_recent_background_opportunity_coalesces_but_explicit_does_not(
    tmp_path: Path,
) -> None:
    gate = DurableRouteOpportunityGate(tmp_path)
    first = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="service_reconcile",
        forced=False,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1000,
    )
    gate.complete(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        lease_token=first["lease_token"],
        success=True,
        now_epoch=1001,
    )
    recent = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="agent_window_long_silence_observed",
        forced=False,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1002,
    )
    explicit = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="explicit_refresh",
        forced=True,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1003,
    )
    assert recent["status"] == "coalesced_recent"
    assert explicit["status"] == "claimed"


def test_pending_dirty_opportunity_survives_crash_and_beats_recent_coalesce(
    tmp_path: Path,
) -> None:
    gate = DurableRouteOpportunityGate(tmp_path)
    first = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="agent_window_long_silence_observed",
        forced=False,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1000,
    )
    dirty = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="explicit_refresh",
        forced=True,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1001,
    )
    assert dirty["status"] == "coalesced_running"
    completed = gate.complete(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        lease_token=first["lease_token"],
        success=True,
        now_epoch=1002,
    )
    assert completed["rerun_required"] is True
    persisted = gate.get(
        "project_context_assets",
        "workspace-a",
        "refresh_project_context_assets",
    )
    assert persisted is not None
    assert persisted["status"] == "pending"
    assert persisted["dirty_forced"] == 1
    assert persisted["dirty_source_event"] == "explicit_refresh"

    # This is a new process/cycle arriving inside the ordinary coalesce window.
    # It must recover the durable explicit opportunity, not turn it idle.
    recovered = DurableRouteOpportunityGate(tmp_path).claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="service_reconcile",
        forced=False,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1003,
    )
    assert recovered["status"] == "claimed"
    assert recovered["recovered_pending"] is True
    assert recovered["effective_forced"] is True
    assert recovered["effective_source_event"] == "explicit_refresh"


def test_explicit_dirty_source_has_higher_priority_than_other_forced_sources(
    tmp_path: Path,
) -> None:
    gate = DurableRouteOpportunityGate(tmp_path)
    gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="agent_window_long_silence_observed",
        forced=False,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1000,
    )
    explicit = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="explicit_refresh",
        forced=True,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1001,
    )
    assert explicit["effective_source_event"] == "explicit_refresh"
    later_direct = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="workspace_enabled",
        forced=True,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1002,
    )
    assert later_direct["forced_preserved"] is True
    assert later_direct["effective_source_event"] == "explicit_refresh"


def test_expired_running_takeover_preserves_higher_priority_dirty_opportunity(
    tmp_path: Path,
) -> None:
    gate = DurableRouteOpportunityGate(tmp_path)
    gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="agent_window_long_silence_observed",
        forced=False,
        coalesce_seconds=300,
        lease_seconds=60,
        now_epoch=1000,
    )
    dirty = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="explicit_refresh",
        forced=True,
        coalesce_seconds=300,
        lease_seconds=60,
        now_epoch=1001,
    )
    assert dirty["effective_source_event"] == "explicit_refresh"

    takeover = DurableRouteOpportunityGate(tmp_path).claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="service_reconcile",
        forced=False,
        coalesce_seconds=300,
        lease_seconds=60,
        now_epoch=1060,
    )
    assert takeover["status"] == "claimed"
    assert takeover["recovered_expired"] is True
    assert takeover["effective_source_event"] == "explicit_refresh"
    assert takeover["effective_forced"] is True


def test_failed_opportunity_stays_pending_and_is_recovered_by_next_event(
    tmp_path: Path,
) -> None:
    gate = DurableRouteOpportunityGate(tmp_path)
    first = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="service_reconcile",
        forced=False,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1000,
    )
    failed = gate.complete(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        lease_token=first["lease_token"],
        success=False,
        error="temporary_failure",
        now_epoch=1001,
    )
    assert failed["rerun_required"] is False
    assert failed["pending_retry"] is True
    persisted = gate.get(
        "project_context_assets",
        "workspace-a",
        "refresh_project_context_assets",
    )
    assert persisted is not None and persisted["status"] == "pending"

    recovered = gate.claim(
        route_scope="project_context_assets",
        workspace_id="workspace-a",
        refresh_action="refresh_project_context_assets",
        source_event="service_reconcile",
        forced=False,
        coalesce_seconds=300,
        lease_seconds=600,
        now_epoch=1002,
    )
    assert recovered["status"] == "claimed"
    assert recovered["recovered_pending"] is True
    assert recovered["effective_source_event"] == "service_reconcile"
