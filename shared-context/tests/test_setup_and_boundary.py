from __future__ import annotations

from io import BytesIO, TextIOWrapper
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from helpers import (
    make_nested_project,
    make_project,
    start_broker,
    stop_server,
    write_runtime_config,
)
from shared_context.hook_adapter import (
    configure_utf8_stdio,
    hook_diagnostic_payload,
    parse_stdin_json,
)
from shared_context.contracts.governance import GovernedScopeProjector
from shared_context.contracts.http_client import current_request_budget
from shared_context.contracts.models import ProjectMaintainer, ProjectRecord
from shared_context.contracts.public_project_work import (
    PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
    public_project_work_payload_hash,
)
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.central_client import HttpTeamBrokerClient
from shared_context.plugin.sidecar import (
    LocalSidecar,
    central_route_convergence_status,
)
from shared_context.plugin.artifact_registry import (
    LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY,
    LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX,
    LocalArtifactRegistry,
)


def drain_workspace_enabled(sidecar: LocalSidecar) -> dict:
    delivery = sidecar.drain_context_event_outbox_once(
        include_route_details=True,
    )
    assert delivery["claimed_count"] == 1
    return delivery["results"][0]["dispatch_result"]


def converged_governance_sync() -> dict:
    return {
        "status": "ok",
        "generated": {
            route_scope: {
                "converged": True,
                "pending_count": 0,
                "terminal_failure_count": 0,
            }
            for route_scope in (
                "design_thinking",
                "public_project_work_progress",
                "user_distillation",
            )
        },
    }


def test_generated_proposals_are_part_of_central_convergence() -> None:
    base = {
        "team": object(),
        "registration": {"status": "ok"},
        "project_scopes": [{"result": {"status": "ok"}}],
        "scope_sync": {"status": "ok"},
    }
    pending_sync = converged_governance_sync()
    pending_sync["generated"]["user_distillation"] = {
        "converged": False,
        "pending_count": 1,
        "terminal_failure_count": 0,
    }
    assert central_route_convergence_status(
        **base,
        governance_sync=pending_sync,
    ) == "generated_proposals_pending"
    assert central_route_convergence_status(
        **base,
        governance_sync=pending_sync,
        artifact_convergence={"closed": True, "status": "converged"},
    ) == "generated_proposals_pending"

    failed_sync = converged_governance_sync()
    failed_sync["generated"]["design_thinking"] = {
        "converged": False,
        "pending_count": 1,
        "terminal_failure_count": 1,
    }
    assert central_route_convergence_status(
        **base,
        governance_sync=failed_sync,
    ) == "generated_proposals_failed"


def test_artifact_only_convergence_does_not_require_unrelated_generated_routes() -> None:
    observed = {
        "team": object(),
        "registration": {"status": "ok"},
        "project_scopes": [{"result": {"status": "ok"}}],
        "scope_sync": {"status": "ok"},
        "governance_sync": {"status": "ok"},
        "artifact_convergence": {"closed": True},
    }

    assert central_route_convergence_status(**observed) == "generated_convergence_unknown"
    assert central_route_convergence_status(
        **observed,
        require_generated_convergence=False,
    ) == "converged"
    observed["artifact_convergence"] = {
        "closed": False,
        "reason": "artifact_targets_pending",
    }
    assert central_route_convergence_status(
        **observed,
        require_generated_convergence=False,
    ) == "artifact_targets_pending"


def test_local_identity_owner_and_team_binding_are_immutable(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    original = sidecar.state.register_identity("gz1270", team_id="team-a")

    with pytest.raises(ValueError, match="local_identity_owner_is_immutable"):
        sidecar.state.register_identity("gz1271", team_id="team-a")
    with pytest.raises(ValueError, match="local_identity_team_is_immutable"):
        sidecar.state.register_identity("gz1270", team_id="team-b")

    current = sidecar.state.require_identity()
    assert current.user_id == original.user_id
    assert current.team_id == original.team_id
    assert current.local_device_id == original.local_device_id


def test_enabling_another_workspace_inherits_existing_identity_team(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_identity("gz1270", team_id="team-a")
    first = make_project(tmp_path, "first")
    second = make_project(tmp_path, "second")

    assert sidecar.setup_workspace(str(first), user_id="gz1270")["status"] == "ready"
    assert sidecar.setup_workspace(str(second), user_id="gz1270")["status"] == "ready"
    assert sidecar.state.require_identity().team_id == "team-a"


def test_setup_rejects_rebinding_existing_local_identity(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_identity("gz1270", team_id="team-a")

    result = sidecar.setup_identity("gz1271", team_id="team-a")

    assert result["status"] == "conflict"
    assert result["reason"] == "local_identity_owner_is_immutable"
    assert result["allowed_next_actions"] == ["use_separate_local_state"]


def test_repeated_identity_setup_inherits_existing_team_when_omitted(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    assert sidecar.setup_identity("gz1270", team_id="team-a")["status"] == "ready"

    repeated = sidecar.setup_identity("gz1270", display_name="New name", job_title="程序")

    assert repeated["status"] == "ready"
    assert repeated["identity"]["team_id"] == "team-a"
    assert repeated["identity"]["display_name"] == "New name"
    assert repeated["identity"]["job_title"] == "程序"
    saved = sidecar.setup_identity("gz1270", job_title="策划")["identity"]
    assert saved["display_name"] == "New name"
    assert saved["job_title"] == "策划"
    assert saved["local_device_id"] == repeated["identity"]["local_device_id"]


def test_already_enabled_workspace_does_not_hide_identity_rebind_attempt(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    assert sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        team_id="team-a",
    )["status"] == "ready"

    owner_change = sidecar.setup_workspace(str(project), user_id="gz1271")
    team_change = sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        team_id="team-b",
    )

    assert owner_change["reason"] == "local_identity_owner_is_immutable"
    assert team_change["reason"] == "local_identity_team_is_immutable"


def test_blank_team_id_normalizes_to_default_before_identity_is_frozen(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    created = sidecar.setup_identity("gz1270", team_id="   ")

    assert created["status"] == "ready"
    assert created["identity"]["team_id"] == "default-team"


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
    dispatch = drain_workspace_enabled(sidecar)
    assert dispatch["event"]["action"] == "workspace_enabled"
    assert dispatch["event_dispatcher_does_not_encode_route_behavior"] is True
    route = dispatch["route_results"][0]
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

    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    dispatch = drain_workspace_enabled(sidecar)

    home = tmp_path / "home"
    runtime_detectors = home / "runtime" / "detectors.json"
    runtime_policies = home / "runtime" / "policies.json"
    runtime_abilities = home / "runtime" / "abilities.json"
    route_hint_queue = home / "queue" / "route-hints" / "project_context_assets.jsonl"
    source_fingerprints = home / "cache" / "hashes" / "source_fingerprints.json"
    route_hint_text = route_hint_queue.read_text(encoding="utf-8")
    source_fingerprint_text = source_fingerprints.read_text(encoding="utf-8")

    route = dispatch["route_results"][0]
    assert route["detectors"] == ["ProjectContextAssetDetector", "ProjectContextUncertaintyDetector", "ProjectIdentityHintDetector"]
    assert runtime_detectors.exists()
    assert runtime_policies.exists()
    assert runtime_abilities.exists()
    assert route_hint_queue.exists()
    assert (home / "registry" / "artifacts.db").exists()
    assert source_fingerprints.exists()
    assert route["effects_applied"]["source_fingerprint_cache_count"] >= 1
    assert route["effects_applied"]["local_artifact_ids"]
    command_ids = route["effects_applied"]["artifact_command_ids"]
    commands = LocalArtifactRegistry(home).list_commands()
    assert route["publication_status"] == "project_scope_required"
    assert route["project_scope_required"] is True
    assert route["effects_applied"]["project_scope_required_count"] >= 1
    assert command_ids == []
    assert commands == []
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in route_hint_text
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in source_fingerprint_text
    assert "does_not_include_raw_text" in route_hint_text
    assert "does_not_cache_raw_text" in source_fingerprint_text


def test_runtime_reset_replays_workspace_fact_without_setup_calling_route1(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    home = tmp_path / "home"
    sidecar = LocalSidecar(home, tmp_path / "team")
    first = sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    drain_workspace_enabled(sidecar)
    baseline = home / "runtime" / "route1_source_cursors.json"
    assert first["status"] == "ready"
    assert baseline.exists()

    shutil.rmtree(home / "runtime")
    with (project / "AGENTS.md").open("a", encoding="utf-8") as handle:
        handle.write("\nRebuild after reset.\n")

    recovered_sidecar = LocalSidecar(home, tmp_path / "team")
    recovered = recovered_sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )

    assert recovered["status"] == "ready"
    assert recovered["already_enabled"] is True
    assert recovered["route_results"] is None
    assert baseline.exists() is False
    dispatch = drain_workspace_enabled(recovered_sidecar)
    recovered_route = dispatch["route_results"][0]
    assert recovered_route["artifact_command_ids"] == []
    assert recovered_route["publication_status"] == "project_scope_required"
    assert baseline.exists()


def test_central_recovery_publishes_only_the_automatic_private_project_view(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    home = tmp_path / "home"
    local_team = tmp_path / "local-team"
    central_team = tmp_path / "central-team"
    sidecar = LocalSidecar(home, local_team)
    first = sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        team_id="team-a",
        confirmed_by_user=True,
    )
    first_dispatch = drain_workspace_enabled(sidecar)
    assert first["status"] == "ready"
    assert first["capability_mode"] == "local_only"
    first_route = first_dispatch["route_results"][0]
    assert first_route["publication_status"] == "project_scope_required"
    assert first_route["artifact_command_ids"] == []
    assert sidecar.local_artifact_registry.list_commands() == []
    assert all(
        item["canonical_binding"]["status"] == "unbound"
        for item in sidecar.local_artifact_registry.list_records()["items"]
    )
    local_records = sidecar.local_artifact_registry.list_records()["items"]
    assert all(len(item["route_views"]) == 1 for item in local_records)
    for item in local_records:
        local_view = next(iter(item["route_views"].values()))
        metadata = local_view["projection"]["source"]["metadata"]
        assert local_view["scope_ref"].startswith(
            LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX
        )
        assert metadata["artifact_view_authority"] == (
            LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY
        )
        assert metadata["grant_scope_ref"] == ""
        assert metadata["grant_acl_version"] == 0

    broker = start_broker(central_team)
    try:
        write_runtime_config(
            home,
            f"http://127.0.0.1:{broker.server_port}",
            owner_token="endpoint-secret-a",
        )
        recovered_sidecar = LocalSidecar(home, local_team)
        recovered = recovered_sidecar.setup_workspace(
            str(project),
            user_id="gz1270",
            team_id="team-a",
            confirmed_by_user=True,
        )
        reconcile = recovered_sidecar.run_context_triggers(
            trigger_name="service_reconcile",
            all_workspaces=True,
            force=True,
        )
        identity = recovered_sidecar.state.require_identity()
        workspace = recovered_sidecar.state.find_workspace(
            workspace_path=project,
            exact=True,
        )
        assert workspace is not None
        central = broker.governance_control_plane
        principal = (
            central.endpoint_credentials.principal_for_registered_endpoint(
                identity.local_device_id
            )
        )
        project_scope = (
            central.scope_directory.resolve_workspace_project_scope(
                principal,
                workspace.workspace_id,
            )
        )
        sync_results = []
        for _ in range(30):
            sync_results.append(
                recovered_sidecar.governance_sync.sync_once(identity)
            )
            if all(
                item["canonical_binding"]["status"] == "bound"
                for item in recovered_sidecar.local_artifact_registry.list_records()[
                    "items"
                ]
            ):
                break
            time.sleep(0.1)
        catalog = central.artifact_registry.catalog_reconcile(
            central.artifact_principal(principal)
        )["items"]
    finally:
        stop_server(broker)

    assert recovered["status"] == "ready"
    assert recovered["already_enabled"] is True
    assert recovered["route_results"] is None
    assert recovered["central_convergence_status"] == "pending_background"
    assert reconcile["central_convergence_status"] == "converged"
    assert {item["status"] for item in sync_results} == {"ok"}
    commands = recovered_sidecar.local_artifact_registry.list_commands()
    assert commands
    assert all(item["payload"]["visibility"] == "project" for item in commands)
    assert all(item["payload"]["scope_ref"] == project_scope.scope_ref for item in commands)
    records = recovered_sidecar.local_artifact_registry.list_records()["items"]
    assert all(len(item["route_views"]) == 1 for item in records)
    assert all(
        next(iter(item["route_views"].values()))["scope_ref"]
        == project_scope.scope_ref
        for item in records
    )
    assert catalog
    assert all(len(item["views"]) == 1 for item in catalog)
    assert all(item["views"][0]["visibility"] == "project" for item in catalog)
    assert all(
        item["views"][0]["governed_scope_ref"] == project_scope.scope_ref
        for item in catalog
    )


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


def test_doctor_reports_artifacts_separately_from_generic_search(
    tmp_path: Path,
) -> None:
    class DoctorTeam:
        def search_meta(self, *_args, **_kwargs):
            return {"status": "ok", "resource_count": 0}

        def artifact_catalog(self, *_args, **_kwargs):
            return {
                "items": [
                    {"canonical_resource_id": "cart-a", "views": [{"id": "cview-a"}]},
                    {"canonical_resource_id": "cart-b", "views": [{"id": "cview-b"}]},
                ],
                "has_more": False,
            }

    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270")
    sidecar.team = DoctorTeam()  # type: ignore[assignment]

    result = sidecar.doctor_context(str(project))
    checks = {item["name"]: item for item in result["checks"]}

    assert checks["central_search_registry"]["detail"] == (
        "0 visible generic search resources"
    )
    assert checks["central_artifact_registry"] == {
        "name": "central_artifact_registry",
        "status": "ok",
        "detail": "2 visible canonical artifacts / 2 views",
    }


def test_explicit_refresh_trigger_runs_project_context_route(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    home = tmp_path / "home"
    sidecar = LocalSidecar(home, tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = sidecar.route_shared_context_command("@shared-context 刷新当前项目上下文", str(project))

    assert result["status"] == "ok"
    assert result["trigger_intent"] == "refresh_project_context"
    assert result["event_name"] == "index_workspace"
    assert result["routes_executed"] == 1
    assert result["index"]["event"]["action"] == "index_workspace"
    assert result["index"]["route_results"][0]["source_event"]["action"] == (
        "index_workspace"
    )
    assert result["index"]["route_results"][0]["route_action"] == (
        "index_workspace"
    )
    assert result["index"]["route_results"][0]["route_scope"] == (
        "project_context_assets"
    )
    assert {
        item["route_scope"] for item in result["index"]["skipped_routes"]
    } == {
        "design_thinking",
        "public_project_work_progress",
        "user_distillation",
    }


def test_explicit_route1_workflow_uses_targeted_convergence_order(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    sidecar.state.enable_workspace(project, workspace_id="project")
    calls: list[str] = []

    monkeypatch.setattr(
        sidecar,
        "_register_owner_endpoint",
        lambda observed: (
            calls.append("registration")
            or {"status": "ok", "user_id": observed.user_id}
        ),
    )
    monkeypatch.setattr(
        sidecar,
        "_ensure_project_scope",
        lambda observed, workspace, *, central_ready: (
            calls.append("project_scope")
            or {
                "status": "ok",
                "user_id": observed.user_id,
                "workspace_id": workspace.workspace_id,
                "central_ready": central_ready,
            }
        ),
    )
    monkeypatch.setattr(
        sidecar,
        "_sync_scopes_after_registration",
        lambda observed, *, central_ready: (
            calls.append("scope_sync")
            or {
                "status": "ok",
                "user_id": observed.user_id,
                "central_ready": central_ready,
            }
        ),
    )
    monkeypatch.setattr(
        sidecar,
        "emit_context_event",
        lambda *_args, **_kwargs: (
            calls.append("route1_index")
            or {
                "status": "ok",
                "routes_executed": 1,
                "route_results": [
                    {
                        "route_scope": "project_context_assets",
                        "status": "ok",
                        "artifact_command_ids": [],
                    }
                ],
            }
        ),
    )
    result = sidecar.run_explicit_route1_workflow(
        str(project),
        source="test",
    )

    assert identity.user_id == "gz1270"
    assert result["status"] == "ok"
    assert calls == [
        "registration",
        "project_scope",
        "scope_sync",
        "route1_index",
    ]
    assert result["artifact_convergence"] == {
        "status": "not_configured",
        "reason": "central_not_configured",
        "closed": True,
        "target_count": 0,
        "pending_count": 0,
        "completed_count": 0,
        "terminal_failure_count": 0,
        "grant_failure_count": 0,
        "attempts": 0,
    }


def test_explicit_route1_reports_local_success_and_central_degradation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270")
    sidecar.state.enable_workspace(project, workspace_id="project")
    sidecar.team = object()  # type: ignore[assignment]
    monkeypatch.setattr(
        sidecar,
        "_prepare_governance_prerequisites",
        lambda *_args, **_kwargs: {
            "central_registration": {
                "status": "broker_unavailable",
                "reason": "offline",
            },
            "central_ready": False,
            "project_scopes": [
                {
                    "workspace_id": "project",
                    "result": {
                        "status": "not_run",
                        "reason": "central_endpoint_not_ready",
                    },
                }
            ],
            "scope_sync": None,
        },
    )
    monkeypatch.setattr(
        sidecar,
        "emit_context_event",
        lambda *_args, **_kwargs: {
            "status": "ok",
            "routes_executed": 1,
            "route_results": [
                {
                    "route_scope": "project_context_assets",
                    "status": "ok",
                    "artifact_command_ids": [],
                }
            ],
        },
    )
    monkeypatch.setattr(
        sidecar,
        "_sync_after_route_execution",
        lambda *_args, **_kwargs: {
            "status": "not_run",
            "reason": "central_endpoint_not_ready",
        },
    )

    result = sidecar.run_explicit_route1_workflow(str(project))

    assert result["status"] == "partial"
    assert result["local_index_completed"] is True
    assert result["central_convergence_status"] == "registration_failed"
    assert result["capability_mode"] == "team_degraded"
    assert result["retry_required"] is True


def test_explicit_route1_coalesced_result_never_reports_converged(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270")
    sidecar.state.enable_workspace(project, workspace_id="project")
    sidecar.team = object()  # type: ignore[assignment]
    monkeypatch.setattr(
        sidecar,
        "_prepare_governance_prerequisites",
        lambda *_args, **_kwargs: {
            "central_registration": {"status": "ok"},
            "central_ready": True,
            "project_scopes": [
                {
                    "workspace_id": "project",
                    "result": {"status": "ok"},
                }
            ],
            "scope_sync": {"status": "ok"},
        },
    )
    monkeypatch.setattr(
        sidecar,
        "emit_context_event",
        lambda *_args, **_kwargs: {
            "status": "ok",
            "routes_executed": 0,
            "route_results": [
                {
                    "route_scope": "project_context_assets",
                    "status": "skipped",
                    "reason": "coalesced_running",
                }
            ],
        },
    )

    result = sidecar.run_explicit_route1_workflow(str(project))

    assert result["status"] == "partial"
    assert result["reason"] == "coalesced_running"
    assert result["local_index_completed"] is False
    assert (
        result["central_convergence_status"]
        == "converged"
    )
    assert result["retry_required"] is True


def test_route1_artifact_barrier_closes_after_async_target_completion(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    commands = {"target": {"command_id": "target", "status": "queued"}}

    class Registry:
        def get_command(self, command_id: str):
            return dict(commands[command_id])

    class Sync:
        attempts = 0

        def sync_artifact_commands_once(self, observed, command_ids):
            assert observed.user_id == identity.user_id
            assert tuple(command_ids) == ("target",)
            self.attempts += 1
            if self.attempts == 2:
                commands["target"]["status"] = "completed"
            return {"status": "ok", "artifact": {"pending_count": 0}}

    sidecar.local_artifact_registry = Registry()  # type: ignore[assignment]
    sidecar.governance_sync = Sync()  # type: ignore[assignment]

    result = sidecar._await_route1_artifact_convergence(
        identity,
        ["target"],
        timeout_seconds=0.2,
        poll_seconds=0.001,
    )

    assert result["closed"] is True
    assert result["completed_count"] == 1
    assert result["pending_count"] == 0
    assert result["terminal_failure_count"] == 0
    assert result["attempts"] == 2


def test_route1_artifact_barrier_deadline_and_terminal_failure_fail_closed(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    command = {"command_id": "target", "status": "queued"}

    class Registry:
        def get_command(self, _command_id: str):
            return dict(command)

    class Sync:
        def sync_artifact_commands_once(self, _identity, command_ids):
            assert tuple(command_ids) == ("target",)
            return {"status": "ok", "artifact": {"pending_count": 1}}

    sidecar.local_artifact_registry = Registry()  # type: ignore[assignment]
    sidecar.governance_sync = Sync()  # type: ignore[assignment]
    timed_out = sidecar._await_route1_artifact_convergence(
        identity,
        ["target"],
        timeout_seconds=0.005,
        poll_seconds=0.001,
    )
    assert timed_out["status"] == "deadline_exceeded"
    assert timed_out["closed"] is False
    assert timed_out["pending_count"] == 1
    assert timed_out["attempts"] >= 2

    for terminal_status in ("conflict", "rejected", "cancelled"):
        command["status"] = terminal_status
        failed = sidecar._await_route1_artifact_convergence(
            identity,
            ["target"],
            timeout_seconds=0.2,
            poll_seconds=0.001,
        )
        assert failed["status"] == "terminal_failure"
        assert failed["closed"] is False
        assert failed["terminal_failure_count"] == 1

    command["status"] = "completed"

    class GrantFailSync:
        def sync_artifact_commands_once(self, _identity, _command_ids):
            return {
                "status": "ok",
                "artifact": {
                    "pending_count": 0,
                    "grant_directives": {
                        "items": [{"status": "retryable"}]
                    },
                },
            }

    sidecar.governance_sync = GrantFailSync()  # type: ignore[assignment]
    grant_failed = sidecar._await_route1_artifact_convergence(
        identity,
        ["target"],
        timeout_seconds=0.2,
        poll_seconds=0.001,
    )
    assert grant_failed["status"] == "sync_failed"
    assert grant_failed["reason"] == "artifact_target_grant_sync_failed"
    assert grant_failed["closed"] is False
    assert grant_failed["grant_failure_count"] == 1


def test_route1_artifact_barrier_propagates_one_absolute_request_budget(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")

    class Registry:
        def get_command(self, _command_id: str):
            return {"command_id": "target", "status": "queued"}

    class Sync:
        def sync_artifact_commands_once(self, _identity, _command_ids):
            budget = current_request_budget()
            assert budget is not None
            while budget.remaining_seconds() > 0:
                time.sleep(0.001)
            budget.raise_if_exhausted()
            raise AssertionError("deadline must stop target sync")

    sidecar.local_artifact_registry = Registry()  # type: ignore[assignment]
    sidecar.governance_sync = Sync()  # type: ignore[assignment]
    started = time.monotonic()

    result = sidecar._await_route1_artifact_convergence(
        identity,
        ["target"],
        timeout_seconds=0.02,
        poll_seconds=0.001,
    )

    assert result["status"] == "deadline_exceeded"
    assert result["reason"] == (
        "artifact_target_convergence_deadline_exceeded"
    )
    assert result["closed"] is False
    assert time.monotonic() - started < 0.2


def test_route1_artifact_barrier_ignores_unrelated_pending_command(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    commands = {
        "target": {"command_id": "target", "status": "completed"},
        "other-workspace": {
            "command_id": "other-workspace",
            "status": "queued",
        },
    }

    class Registry:
        def get_command(self, command_id: str):
            return dict(commands[command_id])

    class Sync:
        def sync_artifact_commands_once(self, _identity, command_ids):
            assert tuple(command_ids) == ("target",)
            return {"status": "ok", "artifact": {"pending_count": 0}}

    sidecar.local_artifact_registry = Registry()  # type: ignore[assignment]
    sidecar.governance_sync = Sync()  # type: ignore[assignment]
    result = sidecar._await_route1_artifact_convergence(
        identity,
        ["target"],
        timeout_seconds=0.2,
        poll_seconds=0.001,
    )

    assert result["closed"] is True
    assert result["target_count"] == 1
    assert result["pending_count"] == 0
    assert commands["other-workspace"]["status"] == "queued"


@pytest.mark.parametrize(
    ("timeout_seconds", "poll_seconds", "reason"),
    [
        (float("nan"), 0.1, "route1_artifact_convergence_timeout_invalid"),
        (float("inf"), 0.1, "route1_artifact_convergence_timeout_invalid"),
        (0.0, 0.1, "route1_artifact_convergence_timeout_invalid"),
        (1.0, float("nan"), "route1_artifact_convergence_poll_invalid"),
        (1.0, 0.0, "route1_artifact_convergence_poll_invalid"),
    ],
)
def test_route1_artifact_barrier_rejects_non_finite_timing_contract(
    tmp_path: Path,
    timeout_seconds: float,
    poll_seconds: float,
    reason: str,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270")
    with pytest.raises(ValueError, match=reason):
        sidecar._await_route1_artifact_convergence(
            identity,
            [],
            timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds,
        )


def test_load_project_context_preserves_route1_barrier_partial(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    barrier = {
        "status": "deadline_exceeded",
        "reason": "artifact_target_convergence_deadline_exceeded",
        "closed": False,
        "target_count": 1,
        "pending_count": 1,
        "completed_count": 0,
        "terminal_failure_count": 0,
        "grant_failure_count": 0,
        "attempts": 3,
    }
    monkeypatch.setattr(
        sidecar,
        "run_explicit_route1_workflow",
        lambda *_args, **_kwargs: {
            "status": "partial",
            "reason": "artifact_target_convergence_deadline_exceeded",
            "index": {"status": "ok", "routes_executed": 1},
            "governance_sync": {"status": "partial"},
            "central_registration": {"status": "ok"},
            "project_scope": {"status": "ok"},
            "scope_sync": {"status": "ok"},
            "artifact_convergence": barrier,
            "central_convergence_status": (
                "artifact_target_convergence_deadline_exceeded"
            ),
            "capability_mode": "team_degraded",
            "retry_required": True,
        },
    )
    monkeypatch.setattr(
        sidecar,
        "recommend_context_resources",
        lambda **_kwargs: {
            "status": "ok",
            "reason": "",
            "resources": [{"resource_id": "aview_local"}],
        },
    )
    monkeypatch.setattr(
        sidecar,
        "get_context_pack",
        lambda *_args, **_kwargs: {
            "loaded_resources": [],
            "local_file_references": [],
            "skipped_resources": [],
        },
    )

    result = sidecar.route_shared_context_command(
        "@shared-context 加载当前项目规则",
        str(tmp_path),
    )

    assert result["status"] == "partial"
    assert result["reason"] == barrier["reason"]
    assert result["artifact_convergence"] == barrier
    assert result["central_convergence_status"] == barrier["reason"]
    assert result["capability_mode"] == "team_degraded"
    assert result["retry_required"] is True
    assert result["resources"] == [{"resource_id": "aview_local"}]


def test_design_command_targets_design_route_without_running_other_routes(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )

    result = sidecar.route_shared_context_command(
        "@shared-context 记录这次方案调整",
        str(project),
    )

    assert result["trigger_intent"] == "record_design_change"
    assert result["target_route_scopes"] == ["design_thinking"]
    dispatch = result["results"][0]["dispatch_result"]
    assert dispatch["routes_considered"] == ["design_thinking"]
    assert dispatch["route_selection_is_out_of_band"] is True
    assert {
        item["route_scope"] for item in dispatch["route_results"]
    } == {"design_thinking"}
    assert "route_scope" not in dispatch["event"]["payload"]


def test_window_long_silence_event_runs_project_context_route(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_ROUTE_OPPORTUNITY_COALESCE_SECONDS", "0")
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_SECONDS", "60")
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    added = project / ".agents" / "silence-context.md"
    added.parent.mkdir(parents=True, exist_ok=True)
    added.write_text("# Context copied after setup", encoding="utf-8")
    workspace = sidecar.state.find_workspace(
        workspace_path=project,
        exact=True,
    )
    assert workspace is not None
    base_epoch = 2_000_000_000
    sidecar._record_window_activity(
        workspace,
        {
            "window_id_hash": "sha256:window",
            "window_identity_reliable": True,
            "session_id_hash": "sha256:session",
            "session_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Stop",
            "observed_at": datetime.fromtimestamp(
                base_epoch,
                timezone.utc,
            ).isoformat(),
        },
    )
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.time",
        lambda: base_epoch + 60,
    )
    emitted = sidecar._emit_long_silence_events(
        sidecar.state.require_identity()
    )
    assert len(emitted) == 1
    result = emitted[0]["dispatch_result"]

    assert result["status"] == "ok"
    assert result["event"]["action"] == "agent_window_long_silence_observed"
    assert result["routes_executed"] == 3
    assert result["route_results"][0]["source_event"]["action"] == "agent_window_long_silence_observed"
    assert result["route_results"][0]["route_action"] == "refresh_project_context_assets"
    records = LocalArtifactRegistry(tmp_path / "home").list_records()[
        "items"
    ]
    assert any(
        item["bindings"][0]["binding_display"]
        == ".agents/silence-context.md"
        for item in records
    )


def test_window_long_silence_runs_prerequisites_route_then_sync(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_SECONDS", "60")
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270")
    workspace = sidecar.state.find_workspace(workspace_path=project, exact=True)
    assert workspace is not None
    base_epoch = 2_000_000_000
    sidecar._record_window_activity(
        workspace,
        {
            "window_id_hash": "sha256:ordered-window",
            "window_identity_reliable": True,
            "session_id_hash": "sha256:ordered-session",
            "session_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Stop",
            "observed_at": datetime.fromtimestamp(
                base_epoch,
                timezone.utc,
            ).isoformat(),
        },
    )
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.time",
        lambda: base_epoch + 60,
    )
    sidecar.team = object()  # type: ignore[assignment]
    calls: list[str] = []

    def prepare(_identity, workspaces):
        calls.append("prerequisites")
        return {
            "central_registration": {"status": "ok"},
            "central_ready": True,
            "project_scopes": [
                {
                    "workspace_id": item.workspace_id,
                    "result": {"status": "ok"},
                }
                for item in workspaces
            ],
            "scope_sync": {"status": "ok"},
        }

    monkeypatch.setattr(sidecar, "_prepare_governance_prerequisites", prepare)
    monkeypatch.setattr(
        sidecar,
        "_dispatch_context_event",
        lambda *_args, **_kwargs: calls.append("route")
        or {
            "status": "ok",
            "route_results": [{"route_scope": "project_context_assets"}],
        },
    )
    monkeypatch.setattr(
        sidecar.governance_sync,
        "sync_once",
        lambda _identity: calls.append("sync")
        or converged_governance_sync(),
    )

    emitted = sidecar._emit_long_silence_events(
        sidecar.state.require_identity()
    )

    assert calls == ["prerequisites", "route", "sync"]
    assert emitted[0]["central_convergence_status"] == "converged"
    assert emitted[0]["governance_sync"]["status"] == "ok"


def test_durable_route_work_runs_prerequisites_before_route_and_sync_after(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270")
    sidecar.team = object()  # type: ignore[assignment]
    calls: list[str] = []

    class DurableRoute:
        route_scope = "project_context_assets"

        def drain_due_work(self, *_args, **_kwargs):
            calls.append("route")
            return {"status": "ok", "processed_count": 1}

    monkeypatch.setattr(
        sidecar.route_registry,
        "durable_work_routes",
        lambda: [DurableRoute()],
    )
    monkeypatch.setattr(
        sidecar.window_activity,
        "background_admission",
        lambda _workspace_id: {"allowed": True, "reason": "idle"},
    )

    def prepare(_identity, workspaces):
        calls.append("prerequisites")
        return {
            "central_registration": {"status": "ok"},
            "central_ready": True,
            "project_scopes": [
                {
                    "workspace_id": item.workspace_id,
                    "result": {"status": "ok"},
                }
                for item in workspaces
            ],
            "scope_sync": {"status": "ok"},
        }

    monkeypatch.setattr(sidecar, "_prepare_governance_prerequisites", prepare)
    monkeypatch.setattr(
        sidecar.governance_sync,
        "sync_once",
        lambda _identity: calls.append("sync")
        or converged_governance_sync(),
    )

    result = sidecar._drain_due_route_work(
        sidecar.state.require_identity(),
        maintenance_deadline=time.monotonic() + 30,
    )

    assert calls == ["prerequisites", "route", "sync"]
    assert result["status"] == "ok"
    assert result["central_convergence_status"] == "converged"


def test_design_only_trigger_syncs_proposals_after_route(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270")
    sidecar.team = object()  # type: ignore[assignment]
    calls: list[str] = []

    def prepare(_identity, workspaces):
        calls.append("prerequisites")
        return {
            "central_registration": {"status": "ok"},
            "central_ready": True,
            "project_scopes": [
                {
                    "workspace_id": item.workspace_id,
                    "result": {"status": "ok"},
                }
                for item in workspaces
            ],
            "scope_sync": {"status": "ok"},
        }

    monkeypatch.setattr(sidecar, "_prepare_governance_prerequisites", prepare)

    def run_route(*_args, target_route_scopes, **_kwargs):
        calls.append("design_route")
        assert target_route_scopes == frozenset({"design_thinking"})
        return {
            "status": "ok",
            "dispatch_result": {
                "status": "ok",
                "routes_executed": 1,
                "route_results": [
                    {
                        "route_scope": "design_thinking",
                        "generated_proposal_ids": ["proposal-a"],
                    }
                ],
            },
        }

    monkeypatch.setattr(sidecar, "_run_context_trigger_for_workspace", run_route)
    monkeypatch.setattr(
        sidecar.governance_sync,
        "sync_once",
        lambda _identity: calls.append("proposal_sync")
        or converged_governance_sync(),
    )

    result = sidecar.run_context_triggers(
        workspace_path=str(project),
        trigger_name="explicit_refresh",
        force=True,
        target_route_scopes=frozenset({"design_thinking"}),
    )

    assert calls == ["prerequisites", "design_route", "proposal_sync"]
    assert result["status"] == "ok"
    assert result["governance_sync"]["status"] == "ok"


def test_workspace_opened_rescans_route1_without_running_llm(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(
        "SHARED_CONTEXT_ROUTE_OPPORTUNITY_COALESCE_SECONDS",
        "0",
    )
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    added = project / ".agents" / "new-context.md"
    added.parent.mkdir(parents=True, exist_ok=True)
    added.write_text("# Newly copied context", encoding="utf-8")
    llm_calls = 0

    def count_llm(*_args, **_kwargs):
        nonlocal llm_calls
        llm_calls += 1
        raise AssertionError("workspace_opened_must_not_call_llm")

    monkeypatch.setattr(
        "shared_context.plugin.plugin_llm.plugin_extraction_json",
        count_llm,
    )
    result = sidecar.emit_context_event(
        str(project),
        event_name="workspace_opened",
        source="test_agent_session_start",
        activation="observed_context",
        payload={
            "workspace_id": "project",
            "workspace_root_count": 1,
            "raw_text_included": False,
        },
    )

    route = next(
        item
        for item in result["route_results"]
        if item["route_scope"] == "project_context_assets"
    )
    assert route["status"] == "ok"
    assert route["source_event"]["action"] == "workspace_opened"
    assert route["extraction_llm_attempts"] == 0
    assert llm_calls == 0
    records = LocalArtifactRegistry(tmp_path / "home").list_records()[
        "items"
    ]
    assert any(
        item["bindings"][0]["binding_display"]
        == ".agents/new-context.md"
        for item in records
    )


def test_unidentified_cursor_workspace_open_allows_only_its_own_startup_scan(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(
        "SHARED_CONTEXT_ROUTE_OPPORTUNITY_COALESCE_SECONDS",
        "0",
    )
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    added = project / ".agents" / "cursor-startup.md"
    added.parent.mkdir(parents=True, exist_ok=True)
    added.write_text("# Cursor startup context", encoding="utf-8")
    monkeypatch.setattr(
        "shared_context.plugin.plugin_llm.plugin_extraction_json",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("workspace_opened_must_not_call_llm")
        ),
    )

    result = sidecar.emit_agent_hook_events(
        "cursor",
        "workspaceOpen",
        {"workspace_roots": [str(project)]},
        str(project),
    )

    emitted = next(
        item
        for item in result["results"]
        if item["event_name"] == "workspace_opened"
    )
    route = next(
        item
        for item in emitted["dispatch_result"]["route_results"]
        if item["route_scope"] == "project_context_assets"
    )
    assert route["status"] == "ok"
    assert route["extraction_llm_attempts"] == 0
    assert any(
        item["bindings"][0]["binding_display"]
        == ".agents/cursor-startup.md"
        for item in LocalArtifactRegistry(
            tmp_path / "home"
        ).list_records()["items"]
    )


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
    input_dispatch = first["results"][0]["dispatch_result"]
    assert input_dispatch["routes_executed"] == 1
    route_results = {
        item["route_scope"]: item for item in input_dispatch["route_results"]
    }
    assert route_results["design_thinking"]["status"] == "ok"
    assert route_results["user_distillation"]["status"] == "skipped"
    assert route_results["user_distillation"]["reason"] == "distill_disabled"
    skipped_routes = {
        item["route_scope"]: item["reason"]
        for item in input_dispatch["skipped_routes"]
    }
    assert skipped_routes["project_context_assets"] == "event_not_subscribed"
    assert (
        skipped_routes["public_project_work_progress"]
        == "event_not_subscribed"
    )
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
            "status": "local_contract_injected",
            "lifecycle": "turn_start",
            "host_delivery": "injected_local_contract",
            "endpoint_source": "not_contacted",
            "admission_state": "cold",
            "admission_reason": "no_shared_context_signal",
        },
    )
    text = json.dumps(diagnostic, ensure_ascii=False)

    assert diagnostic["payload_keys"] == ["cwd", "prompt"]
    assert diagnostic["stdin_length"] > 0
    assert diagnostic["schema_version"] == "hook_adapter_diagnostic.v4"
    assert diagnostic["lifecycle"] == "turn_start"
    assert diagnostic["endpoint_source"] == "not_contacted"
    assert diagnostic["admission_state"] == "cold"
    assert diagnostic["does_not_cache_raw_text"] is True
    assert "SECRET_RAW_PROMPT" not in text


def test_hook_diagnostic_payload_keeps_adapter_error_reason() -> None:
    diagnostic = hook_diagnostic_payload(
        "codex",
        "UserPromptSubmit",
        "",
        "{}",
        {},
        {
            "status": "hook_adapter_error",
            "error_type": "ValueError",
            "error": "conversation_projection_contains_locator",
        },
    )

    assert diagnostic["result_reason"] == "conversation_projection_contains_locator"
    assert diagnostic["error_type"] == "ValueError"


def test_hook_adapter_rejects_non_json_file_path_wire(tmp_path: Path) -> None:
    temp_payload = tmp_path / "cursor-hook-input.json"
    temp_payload.write_text(
        json.dumps({"cwd": "D:/project", "prompt": "SECRET_RAW_PROMPT"}, ensure_ascii=False),
        encoding="utf-8",
    )

    payload = parse_stdin_json(str(temp_payload))

    assert payload["stdin_parse_error"] == "invalid_json"
    assert "cwd" not in payload
    assert "prompt" not in payload


def test_hook_adapter_reads_utf8_json_independently_of_windows_code_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = {
        "cwd": r"D:\aiapp\共享上下文能力推荐插件",
        "prompt": "gz1270 已完成任务路由的编码修复，下一步验证负责人视图。",
    }
    stdin = TextIOWrapper(
        BytesIO(json.dumps(expected, ensure_ascii=False).encode("utf-8")),
        encoding="gbk",
        errors="replace",
    )
    stdout = TextIOWrapper(BytesIO(), encoding="gbk", errors="replace")
    stderr = TextIOWrapper(BytesIO(), encoding="gbk", errors="replace")
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    configure_utf8_stdio()

    assert parse_stdin_json(sys.stdin.read()) == expected


def test_hook_adapter_replaces_unpaired_surrogate_before_dispatch() -> None:
    payload = parse_stdin_json(
        '{"cwd":"D:/project","last_assistant_message":"valid\\udcbaend"}'
    )

    assert payload["last_assistant_message"] == "valid?end"
    assert payload["last_assistant_message"].encode("utf-8") == b"valid?end"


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
    input_dispatch = result["results"][0]["dispatch_result"]
    assert input_dispatch["routes_executed"] == 1
    route_results = {
        item["route_scope"]: item for item in input_dispatch["route_results"]
    }
    assert route_results["design_thinking"]["status"] == "ok"
    assert route_results["user_distillation"]["status"] == "skipped"
    assert route_results["user_distillation"]["reason"] == "distill_disabled"
    skipped_routes = {
        item["route_scope"]: item["reason"]
        for item in input_dispatch["skipped_routes"]
    }
    assert skipped_routes["project_context_assets"] == "event_not_subscribed"
    assert (
        skipped_routes["public_project_work_progress"]
        == "event_not_subscribed"
    )
    assert "SECRET_RAW_PROMPT" not in json.dumps(result, ensure_ascii=False)


def test_agent_hook_event_recovers_unique_enabled_workspace_from_windows_ansi_mojibake(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path, "共享上下文能力推荐插件")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    mojibake_cwd = (
        str(project.resolve())
        .encode("utf-8")
        .decode("gbk", errors="replace")
        .replace("\ufffd", "?")
    )

    result = sidecar.emit_agent_hook_events(
        "codex",
        "UserPromptSubmit",
        {"cwd": mojibake_cwd, "prompt": "SECRET_RAW_PROMPT"},
        "",
    )

    assert result["status"] == "ok"
    assert result["emitted_count"] == 1
    assert result["results"][0]["workspace_path"] == str(project.resolve())
    assert "SECRET_RAW_PROMPT" not in json.dumps(result, ensure_ascii=False)


def test_agent_hook_event_records_activity_before_chat_observation_policy(tmp_path: Path) -> None:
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
    assert result["normalized_event_count"] == 1
    assert result["activity_recorded"] is True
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
    document_dispatch = by_event["agent_document_candidate_changed"][
        "dispatch_result"
    ]
    assert document_dispatch["routes_executed"] == 2
    assert all(
        item.get("route_scope") != "project_context_assets"
        for item in document_dispatch["route_results"]
    )
    assert workspace_events["agent_document_candidate_changed"]["min_interval_seconds"] == 300
    assert workspace_events["agent_file_edit_observed"]["routes_executed"] == 0
    assert "SECRET_DOC_TEXT" not in json.dumps(result, ensure_ascii=False)
    assert "SECRET_DOC_TEXT" not in runtime_text


def test_service_reconcile_trigger_runs_all_enabled_workspaces(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(
        "SHARED_CONTEXT_ROUTE_OPPORTUNITY_COALESCE_SECONDS",
        "0",
    )
    project = make_project(tmp_path, "project-a")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = sidecar.run_context_triggers(trigger_name="service_reconcile", all_workspaces=True, force=True)

    assert result["status"] == "ok"
    assert result["trigger_name"] == "service_reconcile"
    assert result["all_workspaces"] is True
    assert result["workspace_count"] == 1
    assert result["routes_executed"] == 3
    assert result["results"][0]["event_name"] == "service_reconcile"
    assert result["results"][0]["dispatch_result"]["route_results"][0]["source_event"]["action"] == "service_reconcile"
    assert result["results"][0]["dispatch_result"]["route_results"][0]["route_action"] == "refresh_project_context_assets"


def test_all_workspace_reconcile_isolates_failure_and_avoids_starvation(
    monkeypatch,
    tmp_path: Path,
) -> None:
    project_a = make_project(tmp_path, "project-a")
    project_b = make_project(tmp_path, "project-b")
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project_a),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    sidecar.setup_workspace(
        str(project_b),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    calls: list[str] = []

    def run_one(workspace, **_kwargs):
        calls.append(workspace.workspace_id)
        if workspace.root_path == str(project_a.resolve()):
            raise PermissionError("workspace-a-unavailable")
        return {
            "status": "ok",
            "workspace_id": workspace.workspace_id,
            "dispatch_result": {"status": "ok", "routes_executed": 1},
        }

    monkeypatch.setattr(
        sidecar,
        "_run_context_trigger_for_workspace",
        run_one,
    )
    result = sidecar.run_context_triggers(
        trigger_name="service_reconcile",
        all_workspaces=True,
    )

    assert len(calls) == 2
    assert result["status"] == "partial"
    assert result["workspaces_failed"] == 1
    assert result["routes_executed"] == 1
    assert sorted(item["status"] for item in result["results"]) == [
        "error",
        "ok",
    ]


def test_background_maintenance_runs_local_jobs_when_owner_control_fails(
    monkeypatch,
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    sidecar.team = object()
    calls: list[str] = []
    monkeypatch.setattr(
        sidecar,
        "_register_owner_endpoint",
        lambda _identity: converged_governance_sync(),
    )
    monkeypatch.setattr(
        sidecar,
        "_process_owner_purge_directives",
        lambda _identity: {"status": "ok"},
    )
    monkeypatch.setattr(
        sidecar.governance_sync,
        "sync_once",
        lambda _identity: {"status": "ok"},
    )
    monkeypatch.setattr(
        sidecar,
        "_prepare_governance_prerequisites",
        lambda _identity, workspaces: {
            "central_registration": {"status": "ok"},
            "central_ready": True,
            "project_scopes": [
                {
                    "workspace_id": workspace.workspace_id,
                    "result": {"status": "ok"},
                }
                for workspace in workspaces
            ],
            "scope_sync": {"status": "ok"},
        },
    )

    def broken_owner_control(_principal):
        raise RuntimeError("bad_durable_owner_command")

    monkeypatch.setattr(
        sidecar.user_knowledge_commands,
        "reconcile_pending",
        broken_owner_control,
    )
    monkeypatch.setattr(
        sidecar,
        "_drain_due_route_work",
        lambda *_args, **_kwargs: calls.append("durable")
        or {
            "status": "ok",
            "continuous_drain_recommended": False,
            "next_due_at_epoch": 0,
        },
    )
    monkeypatch.setattr(
        sidecar,
        "_emit_long_silence_events",
        lambda _identity: calls.append("silence") or [],
    )
    monkeypatch.setattr(
        sidecar,
        "run_context_triggers",
        lambda **_kwargs: calls.append("reconcile")
        or {"status": "ok", "results": []},
    )

    result = sidecar.run_background_maintenance_once()

    assert calls == ["durable", "silence", "reconcile"]
    assert result["status"] == "partial"
    assert result["owner_controls"]["stage"] == "owner_controls"
    assert result["stage_failures"] == [result["owner_controls"]]


def test_partial_route_delivery_still_advances_service_interval(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    dispatches = 0

    class PartialDispatcher:
        def dispatch(self, event, *_args, **_kwargs):
            nonlocal dispatches
            dispatches += 1
            return {
                "status": "partial",
                "event": {"action": event.action},
                "routes_executed": 2,
                "routes_failed": 1,
                "route_results": [
                    {
                        "status": "error",
                        "route_scope": "failing_route",
                        "retry_required": True,
                    }
                ],
                "routes_considered": ["failing_route"],
            }

    sidecar.event_dispatcher = PartialDispatcher()
    first = sidecar.run_context_triggers(
        trigger_name="service_reconcile",
        all_workspaces=True,
    )
    second = sidecar.run_context_triggers(
        trigger_name="service_reconcile",
        all_workspaces=True,
    )

    assert first["status"] == "partial"
    assert first["results"][0]["event_admission"]["completion"][
        "status"
    ] == "completed"
    assert second["results"][0]["status"] == "skipped"
    assert second["results"][0]["reason"] == "min_interval_not_elapsed"
    assert dispatches == 1


def test_successful_silence_consumption_covers_same_tick_service_reconcile(
    monkeypatch,
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    workspace = sidecar.state.find_workspace(
        workspace_path=project,
        exact=True,
    )
    assert workspace is not None
    monkeypatch.setattr(
        sidecar,
        "_emit_long_silence_events",
        lambda _identity: [
            {
                "workspace_id": workspace.workspace_id,
                "window_id_hash": "window-a",
                "claim_status": {"status": "completed"},
                "dispatch_result": {"status": "ok"},
            }
        ],
    )

    result = sidecar.run_background_maintenance_once()

    assert result["status"] == "ok"
    assert result["silence_maintenance_coverage"] == [
        {
            "workspace_id": workspace.workspace_id,
            "status": "covered_by_window_long_silence",
            "completion": {"status": "completed"},
        }
    ]
    assert result["reconcile"]["routes_executed"] == 0
    assert result["reconcile"]["results"][0]["status"] == "skipped"
    assert result["reconcile"]["results"][0]["reason"] == (
        "min_interval_not_elapsed"
    )


def test_context_trigger_rejects_old_aliases_instead_of_normalizing_them(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270")

    result = sidecar.run_context_triggers(
        workspace_path=str(project),
        trigger_name="refresh",
    )

    assert result["status"] == "invalid_request"
    assert result["reason"] == "unknown_context_trigger"


def test_public_project_work_real_client_list_failure_is_broker_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1270", team_id="team-a")
    sidecar.state.enable_workspace(project, workspace_id="workspace-a")
    team = HttpTeamBrokerClient("http://central.test", "broker-token")

    def list_projects_offline(*_args, **_kwargs):
        raise RuntimeError("list_projects_offline")

    monkeypatch.setattr(
        team, "_authenticated_post", list_projects_offline
    )
    sidecar.team = team
    monkeypatch.setattr(
        sidecar,
        "_register_owner_endpoint",
        lambda current_identity: (
            {"status": "ok"}
            if current_identity == identity
            else {"status": "identity_mismatch"}
        ),
    )

    context_result = sidecar.get_public_project_work_context(
        workspace_path=str(project),
    )
    assert context_result["status"] == "broker_unavailable"
    assert "list_projects_offline" in context_result["reason"]
    assert context_result["workspace_id"] == "workspace-a"

    submit_result = sidecar.apply_public_project_work_catalog(
        workspace_path=str(project),
        expected_catalog_revision=0,
        confirmed_by_user=True,
        workstream_creates=[
            {
                "client_ref": "workstream-a",
                "title": "AIMC2 development",
                "goal_and_boundary": "Group delivery work.",
                "business_lifecycle": "active",
            }
        ],
    )
    assert submit_result["status"] == "broker_unavailable"
    assert "list_projects_offline" in submit_result["reason"]
    assert submit_result["workspace_id"] == "workspace-a"


def test_new_setup_reports_configured_central_failure_and_keeps_route1_unpublished(tmp_path: Path) -> None:
    class HealthUnavailableTeam:
        publish_calls = 0

        def health(self):
            return {"status": "broker_unavailable", "reason": "connection_refused", "url": "http://127.0.0.1:8766"}

        def register_owner_endpoint(self, *_args, **_kwargs):
            return {
                "status": "endpoint_registration_failed",
                "reason": "test_broker_unavailable",
            }

        def publish_resource(self, *_args, **_kwargs):
            self.publish_calls += 1
            raise AssertionError("publish_resource should not be called when broker health fails")

    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    fake_team = HealthUnavailableTeam()
    sidecar.team = fake_team  # type: ignore[assignment]

    result = sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    delivery = sidecar.drain_context_event_outbox_once(
        include_route_details=True,
    )
    route = delivery["results"][0]["dispatch_result"]["route_results"][0]

    assert "central_publish" not in route
    assert fake_team.publish_calls == 0
    command_ids = route["effects_applied"]["artifact_command_ids"]
    commands = LocalArtifactRegistry(tmp_path / "home").list_commands()
    assert result["status"] == "ready"
    assert result["capability_mode"] == "team_pending"
    assert result["central_convergence_status"] == "pending_background"
    assert result["retry_required"] is False
    assert delivery["results"][0]["central_registration"]["status"] == (
        "endpoint_registration_failed"
    )
    assert route["publication_status"] == "project_scope_required"
    assert command_ids == []
    assert commands == []


def test_already_enabled_setup_reports_configured_central_failure_as_degraded(
    tmp_path: Path,
) -> None:
    class ConfiguredUnavailableTeam:
        def register_owner_endpoint(self, *_args, **_kwargs):
            return {
                "status": "endpoint_registration_failed",
                "reason": "configured_broker_unavailable",
            }

    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    first = sidecar.setup_workspace(str(project), user_id="gz1270")
    assert first["status"] == "ready"
    assert first["capability_mode"] == "local_only"
    sidecar.team = ConfiguredUnavailableTeam()  # type: ignore[assignment]

    result = sidecar.setup_workspace(str(project), user_id="gz1270")

    assert result["status"] == "ready"
    assert result["already_enabled"] is True
    assert result["route_results"] is None
    assert result["capability_mode"] == "team_pending"
    assert result["central_convergence_status"] == "pending_background"
    assert result["retry_required"] is False


def test_identity_setup_reports_configured_central_failure_as_degraded(
    tmp_path: Path,
) -> None:
    class ConfiguredUnavailableTeam:
        def register_owner_endpoint(self, *_args, **_kwargs):
            return {
                "status": "endpoint_registration_failed",
                "reason": "configured_broker_unavailable",
            }

    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.team = ConfiguredUnavailableTeam()  # type: ignore[assignment]

    result = sidecar.setup_identity("gz1270", team_id="team-a")

    assert result["status"] == "partial"
    assert result["workspace"]["enabled"] is False
    assert result["capability_mode"] == "team_degraded"
    assert result["central_convergence_status"] == "registration_failed"
    assert result["retry_required"] is True


def test_route1_does_not_write_obsolete_auto_publish_command_or_metadata(tmp_path: Path) -> None:
    class PublishFailingTeam:
        def health(self):
            return {"status": "ok"}

        def register_owner_endpoint(self, *_args, **_kwargs):
            return {
                "status": "endpoint_registration_failed",
                "reason": "test_publish_unavailable",
            }

        def publish_resource(self, resource, *_args, **_kwargs):
            return {"status": "broker_unavailable", "reason": "boom", "resource_id": resource.resource_id}

    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.team = PublishFailingTeam()  # type: ignore[assignment]

    result = sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)
    delivery = sidecar.drain_context_event_outbox_once(
        include_route_details=True,
    )
    route = delivery["results"][0]["dispatch_result"]["route_results"][0]
    resource_id = route["effects_applied"]["local_artifact_ids"][0]
    resource = sidecar.state.find_resource(resource_id)

    assert "central_publish" not in route
    command_ids = route["effects_applied"]["artifact_command_ids"]
    commands = LocalArtifactRegistry(tmp_path / "home").list_commands()
    assert result["status"] == "ready"
    assert result["capability_mode"] == "team_pending"
    assert result["retry_required"] is False
    assert route["publication_status"] == "project_scope_required"
    assert command_ids == []
    assert commands == []
    assert resource is not None
    assert "route_auto_publish_status" not in resource.source.metadata
    assert "route_auto_published_hash" not in resource.source.metadata


def test_project_context_assets_only_enqueue_manifest_command(tmp_path: Path) -> None:
    team = tmp_path / "team"
    home = tmp_path / "home"
    project = make_project(tmp_path)
    sidecar = LocalSidecar(home, team)
    identity = sidecar.state.register_identity("gz1270")
    workspace = sidecar.state.enable_workspace(project)
    GovernedScopeProjector(sidecar.scope_directory).project_project_record(
        ProjectRecord(
            project_id=workspace.workspace_id,
            display_name=workspace.display_name,
            workspace_ids=[workspace.workspace_id],
            maintainers=[ProjectMaintainer(user_id=identity.user_id)],
            member_user_ids=[identity.user_id],
            access_principals=[f"team:{identity.team_id}"],
            created_by=identity.user_id,
        )
    )
    result = sidecar.emit_context_event(
        str(project),
        event_name="workspace_enabled",
        source="test",
    )

    route = result["route_results"][0]
    commands = LocalArtifactRegistry(home).list_commands()
    assert route["effects_applied"]["artifact_command_ids"]
    assert commands
    assert all(item["operation"] == "publish_manifest" for item in commands)
    assert all("locator" not in json.dumps(item["payload"]["manifest"], ensure_ascii=False) for item in commands)
    assert not list((team / "resources").glob("*.json"))


def test_generic_resource_commands_reject_artifacts_without_mutating_projection(
    tmp_path: Path,
) -> None:
    class GenericPlaneMustNotRun:
        def publish_resource(self, *_args, **_kwargs):
            raise AssertionError("Artifact publish must use the Artifact command plane")

        def revoke_resource(self, *_args, **_kwargs):
            raise AssertionError("Artifact revoke must use the Artifact command plane")

    home = tmp_path / "home"
    sidecar = LocalSidecar(home, tmp_path / "team")
    result = sidecar.setup_workspace(
        str(make_project(tmp_path)),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    dispatch = drain_workspace_enabled(sidecar)
    artifact_id = dispatch["route_results"][0]["effects_applied"][
        "local_artifact_ids"
    ][0]
    before_projection = sidecar.state.find_resource(artifact_id)
    before_record = LocalArtifactRegistry(home).get_record(artifact_id)
    assert before_projection is not None
    assert before_record is not None
    sidecar.team = GenericPlaneMustNotRun()  # type: ignore[assignment]

    published = sidecar.submit_context_resource(
        artifact_id,
        confirmed_by_user=True,
    )
    revoked = sidecar.revoke_context_resource(artifact_id)

    assert published == {
        "status": "rejected",
        "resource_id": artifact_id,
        "reason": "artifact_registry_command_required",
    }
    assert revoked == published
    after_projection = sidecar.state.find_resource(artifact_id)
    after_record = LocalArtifactRegistry(home).get_record(artifact_id)
    assert after_projection is not None
    assert after_projection.status == before_projection.status
    assert after_projection.access.publish_state == before_projection.access.publish_state
    assert after_record == before_record


def test_uncertain_project_context_goes_to_review_hint_not_manifest(monkeypatch, tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "fake-key")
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

    calls = 0

    def counted_uncertain_llm(*args, **kwargs):
        nonlocal calls
        calls += 1
        return uncertain_llm(*args, **kwargs)

    def uncertain_batch(items, **kwargs):
        return {"results": [
            {"item_id": item["item_id"], **counted_uncertain_llm(item, **kwargs)}
            for item in items
        ]}

    monkeypatch.setattr("shared_context.plugin.plugin_llm.plugin_extraction_batch_json", uncertain_batch)
    monkeypatch.setattr(
        "shared_context.plugin.plugin_llm.plugin_extraction_json",
        counted_uncertain_llm,
    )
    setup = sidecar.setup_workspace(
        str(project),
        user_id="gz1270",
        confirmed_by_user=True,
    )
    assert setup["status"] == "ready"
    assert calls == 0
    before_commands = LocalArtifactRegistry(
        tmp_path / "home"
    ).list_commands()
    (project / "AGENTS.md").write_text(
        "# Changed rules\nNeeds classification.",
        encoding="utf-8",
    )
    result = sidecar.run_context_triggers(
        workspace_path=str(project),
        trigger_name="explicit_refresh",
        force=True,
    )
    review_hint_queue = tmp_path / "home" / "queue" / "review-hints" / "project_context_assets.jsonl"

    route = result["results"][0]["dispatch_result"]["route_results"][0]
    assert calls >= 1
    assert route["effects_applied"]["review_hint_count"] >= 1
    assert review_hint_queue.exists()
    assert "pending_review" in review_hint_queue.read_text(encoding="utf-8")
    assert LocalArtifactRegistry(tmp_path / "home").list_commands() == before_commands


def test_child_workspace_reports_containing_workspace_without_loading_parent(tmp_path: Path) -> None:
    monorepo, sub = make_nested_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(monorepo), user_id="gz1270", confirmed_by_user=True, force=True)

    ready = sidecar.ensure_workspace_ready(str(sub), user_id_hint="gz1270")

    assert ready["status"] == "setup_required"
    assert ready["workspace"]["containing_workspace_id"]
    assert ready["requires_user_confirmation"] is False
