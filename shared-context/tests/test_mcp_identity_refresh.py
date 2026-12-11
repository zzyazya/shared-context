from __future__ import annotations

from pathlib import Path

import pytest

from helpers import make_project, start_broker, stop_server, write_runtime_config
import shared_context.mcp.server as mcp_server
from shared_context.plugin.sidecar import LocalSidecar


def test_workspace_setup_binds_local_transport_identity_without_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    write_runtime_config(home, "http://127.0.0.1:1", owner_token="owner-token")
    sidecar = LocalSidecar(home, tmp_path / "team")
    project = make_project(tmp_path)

    def reject_network(*_args, **_kwargs):
        raise AssertionError("workspace setup must not make a network request")

    monkeypatch.setattr(sidecar.team, "_authenticated_post", reject_network)
    assert sidecar.team.endpoint_id == ""

    result = sidecar.setup_workspace(
        str(project),
        user_id="gz1001",
        confirmed_by_user=True,
    )

    assert result["status"] == "ready"
    assert result["central_convergence_status"] == "pending_background"
    assert sidecar.team.endpoint_id == sidecar.state.require_identity().local_device_id
    assert sidecar.team.authenticated_user_id == "gz1001"
    assert sidecar.team.endpoint_secret == "owner-token"


def test_cached_mcp_binds_identity_created_by_another_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    server = start_broker(team)
    write_runtime_config(
        home,
        f"http://127.0.0.1:{server.server_port}",
        owner_token="owner-token",
    )
    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(home))
    monkeypatch.setenv("SHARED_CONTEXT_TEAM_HOME", str(team))
    mcp_server._sidecar_for_runtime_roots.cache_clear()
    try:
        cached = mcp_server.sidecar()
        assert cached.team.endpoint_id == ""
        other = LocalSidecar(home, team)
        initialized = other.setup_identity("gz1001")
        assert initialized["status"] == "ready", initialized

        refreshed = mcp_server.sidecar()

        assert refreshed is cached
        assert refreshed.team.authenticated_user_id == "gz1001"
        result = refreshed.team.llm_doctor(check_connection=False)
        assert result["execution"] == "broker_process", result
        assert result["status"] in {"ok", "warning"}
    finally:
        mcp_server._sidecar_for_runtime_roots.cache_clear()
        stop_server(server)


def test_first_workspace_without_rules_completes_its_actual_index_workflow(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    project = tmp_path / "empty-project"
    project.mkdir()
    server = start_broker(team)
    write_runtime_config(
        home,
        f"http://127.0.0.1:{server.server_port}",
        owner_token="owner-token",
    )
    try:
        sidecar = LocalSidecar(home, team)
        sidecar.setup_workspace(
            str(project),
            user_id="gz1001",
            confirmed_by_user=True,
        )

        result = sidecar.run_explicit_route1_workflow(str(project))

        assert result["status"] == "ok", result
        assert result["local_index_completed"] is True
        assert result["central_convergence_status"] == "converged"
        assert result["artifact_convergence"]["target_count"] == 0
        assert result["retry_required"] is False
    finally:
        stop_server(server)


def test_throttled_background_reconcile_remains_healthy(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    project = tmp_path / "empty-project"
    project.mkdir()
    server = start_broker(team)
    write_runtime_config(
        home,
        f"http://127.0.0.1:{server.server_port}",
        owner_token="owner-token",
    )
    try:
        sidecar = LocalSidecar(home, team)
        sidecar.setup_workspace(
            str(project),
            user_id="gz1001",
            confirmed_by_user=True,
        )
        first = sidecar.run_context_triggers(
            workspace_path=str(project),
            trigger_name="service_reconcile",
            min_interval_seconds=3600,
        )
        assert first["status"] == "ok", first

        second = sidecar.run_context_triggers(
            workspace_path=str(project),
            trigger_name="service_reconcile",
            min_interval_seconds=3600,
        )

        assert second["status"] == "ok", second
        assert second["routes_executed"] == 0
        assert second["results"][0]["reason"] == "min_interval_not_elapsed"
        assert second["governance_sync"]["reason"] == "route_work_not_run"
        assert second["central_convergence_status"] == "converged"
    finally:
        stop_server(server)
