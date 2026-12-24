from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

from shared_context import maintenance, service_manager
from shared_context.contracts.paths import ContextPaths
from shared_context.plugin.state import LocalState


def fixture_state(tmp_path):
    paths = ContextPaths(tmp_path / "state", tmp_path / "state/team-broker")
    paths.root.mkdir()
    paths.team_root.mkdir()
    for relative in (
        "identity.json", "device.json",
        "cache/entry", "runtime/derived/index.db", "queue/pending", "logs/old.txt",
        "resources/derived", "registry/derived", "resources.local.json",
    ):
        path = paths.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("derived")
    paths.workspaces.write_text(
        json.dumps({"workspaces": [{"workspace_id": "old-workspace", "enabled": True}]}),
        encoding="utf-8",
    )
    preserved = [
        paths.root / name for name in (
            "auth.json", "config.json",
            "member.env", "policies.local.json", "user-file.txt",
        )
    ]
    preserved += [
        paths.root / "runtime/services/broker.json",
        paths.root / "logs/services/broker.log",
        paths.team_root / "central-data.txt",
    ]
    for path in preserved:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("preserve-" + path.name)
    return paths, {path: path.read_bytes() for path in preserved}


@pytest.fixture
def stopped_services(monkeypatch):
    calls = []

    def stop(mode, **_kwargs):
        calls.append(mode)
        return {"status": "stopped"}

    monkeypatch.setattr(service_manager, "stop_service", stop)
    monkeypatch.setattr(service_manager, "service_status", lambda *_args: {"status": "stopped"})
    return calls


def test_preview_only_reads_targets_and_does_not_stop_or_change_state(tmp_path, monkeypatch):
    paths, _ = fixture_state(tmp_path)
    before = {path: path.read_bytes() for path in paths.root.rglob("*") if path.is_file()}
    monkeypatch.setattr(service_manager, "stop_service", lambda *_args, **_kwargs: pytest.fail("must not stop"))
    plan = maintenance.cleanup_plan(paths, "local")
    assert plan["status"] == "ok" and len(plan["plan_digest"]) == 64
    assert str(paths.runtime / "services") not in plan["targets"]
    assert str(paths.logs / "services") not in plan["targets"]
    assert {path: path.read_bytes() for path in paths.root.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize(("confirmed", "digest"), [(False, ""), (True, ""), (True, "stale-plan")])
def test_unconfirmed_or_changed_plan_cannot_stop_services_or_delete(tmp_path, monkeypatch, confirmed, digest):
    paths, _ = fixture_state(tmp_path)
    monkeypatch.setattr(service_manager, "stop_service", lambda *_args, **_kwargs: pytest.fail("must not stop"))
    result = maintenance.execute_cleanup(paths, "local", expected_digest=digest, confirmed=confirmed)
    assert result["status"] == "blocked"
    assert (paths.cache / "entry").is_file()


def test_local_cleanup_resets_workspaces_and_preserves_broker_identity_and_key(
    tmp_path, stopped_services
):
    paths, preserved = fixture_state(tmp_path)
    plan = maintenance.cleanup_plan(paths, "local")
    result = maintenance.execute_cleanup(paths, "local", expected_digest=plan["plan_digest"], confirmed=True)
    assert result["status"] == "ok", result
    assert stopped_services == ["sidecar"]
    assert result["services_remain_stopped"]
    assert not (paths.cache / "entry").exists()
    assert not (paths.runtime / "derived").exists()
    assert not (paths.queue / "pending").exists()
    assert not (paths.logs / "old.txt").exists()
    assert not paths.workspaces.exists()
    assert not paths.identity.exists()
    assert not paths.device.exists()
    assert "identity" in plan["clears"] and "device" in plan["clears"]
    assert "identity" not in plan["preserved"] and "device" not in plan["preserved"]
    assert "enabled_workspaces" in plan["clears"]
    assert "enabled_workspaces" not in plan["preserved"]
    assert plan["workspace_reset"]["enabled_workspace_ids"] == ["old-workspace"]
    assert {path: path.read_bytes() for path in preserved} == preserved


def test_central_cleanup_revokes_prior_endpoints_and_blocks_stale_reconnect(
    tmp_path, stopped_services
):
    from shared_context.contracts.governance import (
        EndpointCredentialError,
        EndpointCredentialRegistry,
    )

    paths, _ = fixture_state(tmp_path)
    creds = EndpointCredentialRegistry(paths)
    creds.register(
        endpoint_id="device_stale_month_old",
        user_id="gz0002",
        team_id="default-team",
        endpoint_secret="secret-old-0002",
    )
    creds.register(
        endpoint_id="device_host_before_reset",
        user_id="gz0001",
        team_id="default-team",
        endpoint_secret="secret-host-0001",
    )
    plan = maintenance.cleanup_plan(paths, "central")
    result = maintenance.execute_cleanup(
        paths,
        "central",
        expected_digest=plan["plan_digest"],
        confirmed=True,
    )
    assert result["status"] == "ok", result
    assert not paths.identity.exists()
    assert not paths.device.exists()
    assert set(result["revoked_endpoint_ids"]) == {
        "device_stale_month_old",
        "device_host_before_reset",
    }

    reloaded = EndpointCredentialRegistry(paths)
    with pytest.raises(EndpointCredentialError, match="endpoint_revoked_reset_required"):
        reloaded.authenticate("device_stale_month_old", "secret-old-0002")
    with pytest.raises(EndpointCredentialError, match="endpoint_revoked_reset_required"):
        reloaded.register(
            endpoint_id="device_stale_month_old",
            user_id="gz0002",
            team_id="default-team",
            endpoint_secret="secret-old-0002",
        )

    # Fresh identity on the cleaned host gets a brand-new device_id and registers cleanly.
    fresh_state = LocalState(paths.root, paths.team_root)
    fresh_identity = fresh_state.register_identity("gz0001", team_id="default-team")
    assert fresh_identity.local_device_id != "device_host_before_reset"
    principal = reloaded.register(
        endpoint_id=fresh_identity.local_device_id,
        user_id=fresh_identity.user_id,
        team_id=fresh_identity.team_id,
        endpoint_secret="secret-host-new",
    )
    assert principal.user_id == "gz0001"


def test_central_cleanup_clears_exact_team_directory_and_keeps_local_state_and_credentials(
    tmp_path, stopped_services
):
    paths, preserved = fixture_state(tmp_path)
    plan = maintenance.cleanup_plan(paths, "central")
    assert str(paths.team_root) in plan["targets"]
    assert str(paths.workspaces) in plan["targets"]
    result = maintenance.execute_cleanup(paths, "central", expected_digest=plan["plan_digest"], confirmed=True)
    assert result["status"] == "ok", result
    assert stopped_services == ["broker", "sidecar"]
    assert paths.team_root.is_dir() and not list(paths.team_root.iterdir())
    assert not (paths.cache / "entry").exists()
    assert not paths.workspaces.exists()
    assert {path: path.read_bytes() for path in preserved if not path.is_relative_to(paths.team_root)} == {
        path: content for path, content in preserved.items() if not path.is_relative_to(paths.team_root)
    }


@pytest.mark.parametrize("scope", ["local", "central"])
def test_cleanup_restart_does_not_restore_old_workspace_registrations(
    tmp_path, stopped_services, scope
):
    paths = ContextPaths(tmp_path / "state", tmp_path / "state/team-broker")
    state = LocalState(paths.root, paths.team_root)
    for name in ("old-first", "old-second"):
        root = tmp_path / name
        root.mkdir()
        state.enable_workspace(root)
    plan = maintenance.cleanup_plan(paths, scope)
    result = maintenance.execute_cleanup(
        paths, scope, expected_digest=plan["plan_digest"], confirmed=True,
    )
    assert result["status"] == "ok"
    restarted = LocalState(paths.root, paths.team_root)
    assert restarted.list_workspaces() == []
    new_root = tmp_path / "new-workspace"
    new_root.mkdir()
    restarted.enable_workspace(new_root, workspace_id="new-workspace")
    assert [item.workspace_id for item in restarted.list_workspaces()] == ["new-workspace"]


def test_changed_workspace_registry_invalidates_cleanup_confirmation(tmp_path, stopped_services):
    paths, _ = fixture_state(tmp_path)
    plan = maintenance.cleanup_plan(paths, "local")
    paths.workspaces.write_text('{"workspaces": []}', encoding="utf-8")
    result = maintenance.execute_cleanup(
        paths, "local", expected_digest=plan["plan_digest"], confirmed=True,
    )
    assert result["reason"] == "cleanup_confirmation_or_plan_mismatch"
    assert stopped_services == []
    assert (paths.cache / "entry").exists()


def test_workspace_change_during_service_stop_is_rechecked_before_deletion(
    tmp_path, monkeypatch
):
    paths, _ = fixture_state(tmp_path)
    plan = maintenance.cleanup_plan(paths, "local")

    def stop(*_args, **_kwargs):
        paths.workspaces.write_text('{"workspaces": []}', encoding="utf-8")
        return {"status": "stopped"}

    monkeypatch.setattr(service_manager, "stop_service", stop)
    monkeypatch.setattr(service_manager, "service_status", lambda *_args: {"status": "stopped"})
    result = maintenance.execute_cleanup(
        paths, "local", expected_digest=plan["plan_digest"], confirmed=True,
    )
    assert result["reason"] == "cleanup_confirmation_or_plan_mismatch"
    assert result["removed_paths"] == []
    assert (paths.cache / "entry").exists()


def test_service_stop_initialization_does_not_invalidate_workspace_reset_plan(
    tmp_path, monkeypatch
):
    paths, _ = fixture_state(tmp_path)
    plan = maintenance.cleanup_plan(paths, "local")

    def stop(*_args, **_kwargs):
        housekeeping = paths.runtime / "design-thinking"
        housekeeping.mkdir()
        (housekeeping / "empty-state.json").write_text("{}", encoding="utf-8")
        return {"status": "stopped"}

    monkeypatch.setattr(service_manager, "stop_service", stop)
    monkeypatch.setattr(service_manager, "service_status", lambda *_args: {"status": "stopped"})
    result = maintenance.execute_cleanup(
        paths, "local", expected_digest=plan["plan_digest"], confirmed=True,
    )
    assert result["status"] == "ok", result
    assert not (paths.runtime / "design-thinking").exists()
    assert not paths.workspaces.exists()


def test_background_derived_files_do_not_invalidate_confirmed_reset_scope(
    tmp_path, stopped_services
):
    paths, _ = fixture_state(tmp_path)
    plan = maintenance.cleanup_plan(paths, "local")
    new_log = paths.logs / "background-new.log"
    new_log.write_text("background", encoding="utf-8")
    fresh = maintenance.cleanup_plan(paths, "local")
    assert plan["targets"] != fresh["targets"]
    assert plan["plan_digest"] == fresh["plan_digest"]
    result = maintenance.execute_cleanup(
        paths, "local", expected_digest=plan["plan_digest"], confirmed=True,
    )
    assert result["status"] == "ok", result
    assert not new_log.exists()
    assert not paths.workspaces.exists()


def test_empty_workspace_file_initialization_does_not_change_reset_authorization(
    tmp_path, stopped_services
):
    paths, _ = fixture_state(tmp_path)
    paths.workspaces.unlink()
    plan = maintenance.cleanup_plan(paths, "local")
    paths.workspaces.write_text('{"workspaces": []}', encoding="utf-8")
    assert maintenance.cleanup_plan(paths, "local")["plan_digest"] == plan["plan_digest"]
    result = maintenance.execute_cleanup(
        paths, "local", expected_digest=plan["plan_digest"], confirmed=True,
    )
    assert result["status"] == "ok", result
    assert not paths.workspaces.exists()


@pytest.mark.parametrize("scope", ["local", "central"])
def test_unverified_stop_prevents_all_deletion(tmp_path, monkeypatch, scope):
    paths, _ = fixture_state(tmp_path)
    before = {path: path.read_bytes() for path in paths.root.rglob("*") if path.is_file()}
    plan = maintenance.cleanup_plan(paths, scope)
    monkeypatch.setattr(service_manager, "stop_service", lambda *_args, **_kwargs: {"status": "unverified"})
    result = maintenance.execute_cleanup(paths, scope, expected_digest=plan["plan_digest"], confirmed=True)
    assert result["reason"] == "cleanup_service_stop_unverified"
    assert result["removed_paths"] == []
    assert all(path.read_bytes() == content for path, content in before.items())


def test_local_cleanup_cannot_delete_central_home_inside_a_local_target(tmp_path):
    paths = ContextPaths(tmp_path / "state", tmp_path / "state/cache/central")
    paths.team_root.mkdir(parents=True)
    with pytest.raises(ValueError, match="cleanup_unsafe_local_target"):
        maintenance.cleanup_plan(paths, "local")


def test_central_cleanup_cannot_target_state_root_or_its_parent(tmp_path):
    paths = ContextPaths(tmp_path / "state", tmp_path)
    with pytest.raises(ValueError, match="cleanup_unsafe_central_home"):
        maintenance.cleanup_plan(paths, "central")


def test_linked_target_does_not_delete_outside_state(tmp_path, stopped_services):
    paths, _ = fixture_state(tmp_path)
    external = tmp_path / "outside"
    external.mkdir()
    (external / "keep").write_text("keep")
    linked = paths.cache / "external"
    try:
        linked.symlink_to(external, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("symlinks unavailable")
        link_literal = str(linked).replace("'", "''")
        target_literal = str(external).replace("'", "''")
        created = subprocess.run([
            "powershell", "-NoProfile", "-Command",
            f"New-Item -ItemType Junction -Path '{link_literal}' -Target '{target_literal}' | Out-Null",
        ], capture_output=True, text=True)
        if created.returncode != 0:
            pytest.skip("symlinks and junctions unavailable")
    plan = maintenance.cleanup_plan(paths, "local")
    with pytest.raises(ValueError, match="cleanup_link_target_refused"):
        maintenance.execute_cleanup(paths, "local", expected_digest=plan["plan_digest"], confirmed=True)
    assert (external / "keep").read_text() == "keep"


def test_files_in_use_report_partial_progress_without_claiming_success(tmp_path, stopped_services, monkeypatch):
    paths, _ = fixture_state(tmp_path)
    original = maintenance.shutil.rmtree

    def locked(path):
        if Path(path) == paths.cache:
            raise PermissionError("locked")
        original(path)

    monkeypatch.setattr(maintenance.shutil, "rmtree", locked)
    plan = maintenance.cleanup_plan(paths, "local")
    result = maintenance.execute_cleanup(paths, "local", expected_digest=plan["plan_digest"], confirmed=True)
    assert result["status"] == "blocked"
    assert result["reason"] == "cleanup_files_in_use_or_unwritable"
    assert (paths.cache / "entry").exists()
    assert result["services_remain_stopped"]


@pytest.mark.skipif(
    not (Path(__file__).parents[1] / "dist/shared-context-client/shared-context-client.exe").is_file(),
    reason="build the member distribution first",
)
def test_native_member_preview_and_cleanup_are_limited_to_local_state(tmp_path):
    paths, preserved = fixture_state(tmp_path)
    (paths.runtime / "services/broker.json").unlink()
    preserved.pop(paths.runtime / "services/broker.json")
    executable = Path(__file__).parents[1] / "dist/shared-context-client/shared-context-client.exe"

    def run(action, payload=None):
        completed = subprocess.run(
            [str(executable), "cleanup", action, "--home", str(paths.root), "--team-home", str(paths.team_root)],
            input=json.dumps(payload) if payload is not None else None,
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        return json.loads(completed.stdout)

    plan = run("preview")
    result = run("apply", {"confirmed": True, "plan_digest": plan["plan_digest"]})
    assert result["status"] == "ok"
    assert not (paths.cache / "entry").exists()
    assert not paths.workspaces.exists()
    assert {path: path.read_bytes() for path in preserved} == preserved
