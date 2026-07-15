from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import pytest

from shared_context.central.artifact_registry import (
    AuthenticatedArtifactPrincipal,
    CentralArtifactRegistry,
)
from shared_context.contracts.governance import GovernedScopeDirectory, GovernedScopeProjector
from shared_context.contracts.models import ContextEvent, LocalPolicies, ProjectMaintainer, ProjectRecord
from shared_context.plugin.artifact_registry import (
    ArtifactHandle,
    ArtifactPrincipal,
    LocalArtifactRegistry,
)
from shared_context.plugin.extraction.effects import EffectApplier
from shared_context.plugin.extraction.engine import ProjectContextAssetExtractionEngine
from shared_context.plugin.lease_heartbeat import LeaseLostError
from shared_context.plugin.window_activity import WindowActivityTracker
from shared_context.plugin.plugin_llm import LocalExtractionHints
from shared_context.plugin.state import LocalState


def deterministic_hints(**_kwargs) -> LocalExtractionHints:
    return LocalExtractionHints(
        summary="Project rules",
        tags=["project-rule"],
        intents=["follow project rules"],
        examples=["How should this project be changed?"],
        project_context_role="project_rule",
        project_binding_evidence=["root AGENTS.md"],
    )


def route1_engine(state: LocalState, identity, workspace) -> ProjectContextAssetExtractionEngine:
    directory = GovernedScopeDirectory(state.paths)
    GovernedScopeProjector(directory).project_project_record(
        ProjectRecord(
            project_id=workspace.workspace_id,
            display_name=workspace.display_name or workspace.workspace_id,
            workspace_ids=[workspace.workspace_id],
            maintainers=[ProjectMaintainer(user_id=identity.user_id)],
            member_user_ids=[identity.user_id],
            created_by=identity.user_id,
            visibility="public",
        )
    )
    return ProjectContextAssetExtractionEngine(state, scope_directory=directory)


def test_route1_uses_registry_command_and_never_calls_generic_publish(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        deterministic_hints,
    )
    project = tmp_path / "project"
    project.mkdir()
    source = project / "AGENTS.md"
    source.write_text("# Rules\nAlways test.", encoding="utf-8")
    home = tmp_path / "home"
    state = LocalState(home, tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    event = ContextEvent(
        actor_user_id=identity.user_id,
        action="workspace_enabled",
        source="test",
        workspace_path=str(project),
        payload={},
    )

    result = engine.run_event(event, identity, workspace, LocalPolicies())
    artifact_id = result["local_artifact_ids"][0]
    command_id = result["artifact_command_ids"][0]
    registry = LocalArtifactRegistry(home)
    record = registry.get_record(artifact_id)
    command = registry.get_command(command_id)
    resource = state.find_resource(artifact_id)

    assert result["status"] == "ok"
    assert artifact_id.startswith("lart_")
    assert "grant_count" not in result
    with sqlite3.connect(registry.db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM artifact_scope_grants").fetchone()[0] == 0
    assert not (home / "queue" / "central-publish" / "project_context_assets.jsonl").exists()
    assert record is not None
    assert record["route_claims"]["project_context_assets"]["claim_type"] == "project_rule"
    assert command is not None
    assert command["operation"] == "publish_manifest"
    assert command["payload"]["full_content_digest"] == record["source_version"]["full_content_digest"]
    assert command["payload"]["bytes_hashed"] == command["payload"]["file_size"] == source.stat().st_size
    assert "locator" not in json.dumps(command["payload"]["manifest"], ensure_ascii=False)
    assert resource is not None
    assert resource.resource_id == artifact_id
    assert resource.source.locator == str(source.resolve())
    assert resource.source.metadata["identity_kind"] == "local_artifact"
    projection_text = (home / "resources.local.json").read_text(encoding="utf-8")
    assert str(source.resolve()) not in projection_text
    assert "locator" not in json.loads(projection_text)["resources"][0]["source"]

    repeated = engine.run_event(event, identity, workspace, LocalPolicies())
    assert repeated["local_artifact_ids"] == [artifact_id]
    assert repeated["artifact_command_ids"] == [command_id]


def test_route1_keeps_identity_when_full_version_changes(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        deterministic_hints,
    )
    project = tmp_path / "project"
    project.mkdir()
    source = project / "AGENTS.md"
    source.write_bytes(b"# Rules\n" + b"x" * (1024 * 1024) + b"A")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    policies = LocalPolicies(max_read_bytes=128)
    state.save_policies(policies)
    engine = route1_engine(state, identity, workspace)
    event = ContextEvent(identity.user_id, "index_workspace", "test", workspace_path=str(project))

    first = engine.run_event(event, identity, workspace, policies)
    first_id = first["local_artifact_ids"][0]
    first_command = first["artifact_command_ids"][0]
    source.write_bytes(b"# Rules\n" + b"x" * (1024 * 1024) + b"B")
    second = engine.run_event(event, identity, workspace, policies)

    assert second["local_artifact_ids"] == [first_id]
    assert second["artifact_command_ids"][0] != first_command
    assert len(LocalArtifactRegistry(tmp_path / "home").list_records()["items"]) == 1


def test_route1_rename_converges_through_pending_publish_move_and_republish(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        deterministic_hints,
    )
    monkeypatch.setenv(
        "SHARED_CONTEXT_ROUTE_OPPORTUNITY_COALESCE_SECONDS",
        "0",
    )
    project = tmp_path / "project"
    project.mkdir()
    source = project / "AGENTS.md"
    source.write_text("# Rules\nAlways test.", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    event = ContextEvent(
        identity.user_id,
        "explicit_refresh",
        "test",
        workspace_path=str(project),
        payload={"forced": True},
    )

    first = engine.run_event(event, identity, workspace, LocalPolicies())
    artifact_id = first["local_artifact_ids"][0]
    renamed = project / "CLAUDE.md"
    source.rename(renamed)
    moved = engine.run_event(event, identity, workspace, LocalPolicies())
    repeated = engine.run_event(event, identity, workspace, LocalPolicies())

    local = LocalArtifactRegistry(state.paths.root)
    commands = local.list_commands()
    assert [item["operation"] for item in commands] == [
        "publish_manifest",
        "move_binding",
        "publish_manifest",
    ]
    assert moved["local_artifact_ids"] == [artifact_id]
    assert repeated["local_artifact_ids"] == [artifact_id]
    assert commands[1]["payload"]["binding_display"] == "CLAUDE.md"
    assert commands[2]["payload"]["canonical_key"] == commands[0][
        "payload"
    ]["canonical_key"]
    assert commands[2]["payload"]["manifest"]["binding_display"] == (
        "CLAUDE.md"
    )
    assert len(local.list_records()["items"]) == 1

    scope_ref = str(commands[0]["payload"]["scope_ref"])
    owner_scope = f"owner:{identity.user_id}"
    actor = AuthenticatedArtifactPrincipal(
        identity.user_id,
        identity.local_device_id,
        frozenset({scope_ref, owner_scope}),
        frozenset({scope_ref}),
        False,
        {scope_ref: 1, owner_scope: 1},
        {scope_ref: 1, owner_scope: 1},
    )
    central = CentralArtifactRegistry(tmp_path / "central")
    projections: list[str] = []
    for command in commands:
        central.submit_command(
            command["command_id"],
            command["command_payload_hash"],
            command["operation"],
            command["payload"],
            actor,
        )
        receipt = central.process_submitted_command(
            command["command_id"],
            actor,
        )
        if receipt.get("status") == "review_required":
            receipt = central.resolve_review(
                command["command_id"],
                "accept",
                actor,
            )
        applied = local.apply_terminal_receipt(receipt)
        projections.append(str(applied["local_projection_status"]))

    catalog = central.catalog_reconcile(actor)["items"]
    local_record = local.get_record(artifact_id)

    assert projections == [
        "skipped_superseded",
        "applied",
        "applied",
    ]
    assert len(catalog) == 1
    assert catalog[0]["source_bindings"][0]["binding_status"] == "active"
    assert catalog[0]["views"][0]["manifest"]["binding_display"] == (
        "CLAUDE.md"
    )
    assert local_record is not None
    assert local_record["canonical_binding"]["canonical_resource_id"] == (
        catalog[0]["canonical_resource_id"]
    )
    assert local.resolve_locator(
        artifact_id,
        local_record["bindings"][0]["binding_id"],
    ) == str(renamed.resolve())


def test_route1_complete_inventory_unregisters_deleted_context_asset(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        deterministic_hints,
    )
    monkeypatch.setenv("SHARED_CONTEXT_ROUTE_OPPORTUNITY_COALESCE_SECONDS", "0")
    project = tmp_path / "project"
    project.mkdir()
    source = project / "AGENTS.md"
    source.write_text("# Rules\nAlways test.", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)

    indexed = engine.run_event(
        ContextEvent(
            identity.user_id,
            "index_workspace",
            "test",
            workspace_path=str(project),
        ),
        identity,
        workspace,
        LocalPolicies(),
    )
    artifact_id = indexed["local_artifact_ids"][0]
    source.unlink()
    reconciled = engine.run_event(
        ContextEvent(
            identity.user_id,
            "explicit_refresh",
            "test",
            workspace_path=str(project),
            payload={"forced": True},
        ),
        identity,
        workspace,
        LocalPolicies(),
    )

    assert reconciled["inventory_reconciliation"]["missing_count"] == 1
    assert reconciled["inventory_reconciliation"]["local_artifact_ids"] == [
        artifact_id
    ]
    registry = LocalArtifactRegistry(state.paths.root)
    record = registry.get_record(artifact_id)
    assert record is not None and record["lifecycle_status"] == "missing"
    command_id = reconciled["inventory_reconciliation"]["artifact_command_ids"][0]
    command = registry.get_command(command_id)
    assert command is not None and command["operation"] == "unregister_binding"
    projection = state.find_resource(artifact_id)
    assert projection is not None and projection.status == "deprecated"
    assert projection.source.metadata["binding_status"] == "missing"
    route_hints = (
        state.paths.queue / "route-hints" / "project_context_assets.jsonl"
    ).read_text(encoding="utf-8")
    assert '"status":"source_missing"' in route_hints


def test_route1_missing_transition_and_unregister_are_atomic_and_replayable(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        deterministic_hints,
    )
    monkeypatch.setenv(
        "SHARED_CONTEXT_ROUTE_OPPORTUNITY_COALESCE_SECONDS",
        "0",
    )
    project = tmp_path / "project"
    project.mkdir()
    source = project / "AGENTS.md"
    source.write_text("# Rules\nAlways test.", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    indexed = route1_engine(state, identity, workspace).run_event(
        ContextEvent(
            identity.user_id,
            "index_workspace",
            "test",
            workspace_path=str(project),
        ),
        identity,
        workspace,
        LocalPolicies(),
    )
    artifact_id = indexed["local_artifact_ids"][0]
    source.unlink()

    applier = EffectApplier(state)
    record = applier.artifacts.get_record(artifact_id)
    assert record is not None
    binding = record["bindings"][0]
    handle = ArtifactHandle(
        artifact_id,
        record["record_revision"],
        binding["binding_id"],
        record["source_version"]["full_content_digest"],
    )
    principal = ArtifactPrincipal(
        identity.user_id,
        identity.local_device_id,
    )
    original_enqueue = applier.artifacts._enqueue_command_in_transaction

    def fail_after_missing_write(*_args, **_kwargs):
        raise RuntimeError("injected_before_unregister_insert")

    with monkeypatch.context() as scoped:
        scoped.setattr(
            applier.artifacts,
            "_enqueue_command_in_transaction",
            fail_after_missing_write,
        )
        with pytest.raises(RuntimeError, match="injected_before_unregister"):
            applier.artifacts.ensure_missing_with_unregister(
                handle,
                principal,
                {
                    "operation": "unregister_binding",
                    "binding_display": "AGENTS.md",
                    "reason": "test",
                    "does_not_include_raw_text": True,
                },
            )
    assert original_enqueue is not None
    rolled_back = applier.artifacts.get_record(artifact_id)
    assert rolled_back is not None
    assert rolled_back["lifecycle_status"] == "active"
    assert [
        item
        for item in applier.artifacts.list_commands()
        if item["operation"] == "unregister_binding"
    ] == []

    crash_after_registry = EffectApplier(state)
    with monkeypatch.context() as scoped:
        scoped.setattr(
            state,
            "deprecate_resource_projection",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("injected_after_registry_commit")
            ),
        )
        with pytest.raises(RuntimeError, match="after_registry_commit"):
            crash_after_registry.reconcile_missing_project_context_assets(
                workspace,
                identity,
                set(),
            )

    committed = crash_after_registry.artifacts.get_record(artifact_id)
    assert committed is not None
    assert committed["lifecycle_status"] == "missing"
    unregisters = [
        item
        for item in crash_after_registry.artifacts.list_commands()
        if item["operation"] == "unregister_binding"
    ]
    assert len(unregisters) == 1

    replayed = EffectApplier(state).reconcile_missing_project_context_assets(
        workspace,
        identity,
        set(),
    )
    assert replayed["artifact_command_ids"] == [unregisters[0]["command_id"]]
    assert len(
        [
            item
            for item in LocalArtifactRegistry(state.paths.root).list_commands()
            if item["operation"] == "unregister_binding"
        ]
    ) == 1
    projection = state.find_resource(artifact_id)
    assert projection is not None
    assert projection.status == "deprecated"
    assert projection.source.metadata["binding_status"] == "missing"


def test_route1_incomplete_inventory_never_unregisters_existing_binding(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        deterministic_hints,
    )
    monkeypatch.setenv(
        "SHARED_CONTEXT_ROUTE_OPPORTUNITY_COALESCE_SECONDS",
        "0",
    )
    project = tmp_path / "project"
    project.mkdir()
    source = project / "AGENTS.md"
    source.write_text("# Rules", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    indexed = engine.run_event(
        ContextEvent(
            identity.user_id,
            "index_workspace",
            "test",
            workspace_path=str(project),
        ),
        identity,
        workspace,
        LocalPolicies(),
    )
    artifact_id = indexed["local_artifact_ids"][0]

    def inaccessible_walk(_root, *, onerror=None, **_kwargs):
        assert onerror is not None
        onerror(PermissionError("workspace temporarily inaccessible"))
        return iter(())

    monkeypatch.setattr(
        "shared_context.plugin.source_reader.os.walk",
        inaccessible_walk,
    )
    result = engine.run_event(
        ContextEvent(
            identity.user_id,
            "explicit_refresh",
            "test",
            workspace_path=str(project),
            payload={"forced": True},
        ),
        identity,
        workspace,
        LocalPolicies(),
    )

    assert result["source_scan"]["inventory_complete"] is False
    assert result["source_scan"]["cursor_committed"] is False
    assert result["inventory_reconciliation"] == {
        "missing_count": 0,
        "local_artifact_ids": [],
        "artifact_command_ids": [],
        "inventory_complete": False,
        "reason": "source_inventory_incomplete",
        "inventory_error_codes": ["walk:PermissionError"],
    }
    registry = LocalArtifactRegistry(state.paths.root)
    record = registry.get_record(artifact_id)
    assert record is not None
    assert record["lifecycle_status"] == "active"
    assert not any(
        item["operation"] == "unregister_binding"
        for item in registry.list_commands()
    )


def test_route1_does_not_enqueue_command_when_upload_policy_is_off(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        deterministic_hints,
    )
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("# Rules", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    policies = LocalPolicies(upload_enabled=False)
    state.save_policies(policies)

    result = route1_engine(state, identity, workspace).run_event(
        ContextEvent(identity.user_id, "index_workspace", "test", workspace_path=str(project)),
        identity,
        workspace,
        policies,
    )

    assert result["local_artifact_ids"]
    assert result["artifact_command_ids"] == []
    assert LocalArtifactRegistry(tmp_path / "home").list_commands() == []


def test_route1_reuses_exact_extraction_cache_until_content_or_contract_changes(
    monkeypatch,
    tmp_path: Path,
) -> None:
    calls: list[dict] = []
    contract = {"value": "sha256:contract-a"}

    def hints(**kwargs) -> LocalExtractionHints:
        calls.append(dict(kwargs))
        return LocalExtractionHints(
            summary=f"summary-{len(calls)}",
            tags=["project-rule"],
            intents=["follow-rules"],
            project_context_role="project_rule",
            project_binding_evidence=["path:AGENTS.md"],
            status="plugin_llm_applied",
            source="plugin_llm",
        )

    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        hints,
    )
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.local_extraction_contract_id",
        lambda **_kwargs: contract["value"],
    )
    project = tmp_path / "project"
    project.mkdir()
    source = project / "AGENTS.md"
    source.write_text("# Rules\nAlways test.", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    event = ContextEvent(
        identity.user_id,
        "index_workspace",
        "test",
        workspace_path=str(project),
    )

    first = engine.run_event(event, identity, workspace, LocalPolicies())
    second = engine.run_event(event, identity, workspace, LocalPolicies())
    assert len(calls) == 1
    assert second["extraction_cache_hits"] == 1
    assert second["artifact_command_ids"] == first["artifact_command_ids"]

    source.write_text("# Rules\nAlways test twice.", encoding="utf-8")
    third = engine.run_event(event, identity, workspace, LocalPolicies())
    assert len(calls) == 2
    assert third["extraction_cache_hits"] == 0

    contract["value"] = "sha256:contract-b"
    fourth = engine.run_event(event, identity, workspace, LocalPolicies())
    assert len(calls) == 3
    assert fourth["extraction_cache_hits"] == 0


def test_route1_provider_failure_uses_batch_circuit_and_persistent_backoff(
    monkeypatch,
    tmp_path: Path,
) -> None:
    provider_attempts = 0

    def failing_hints(**kwargs) -> LocalExtractionHints:
        nonlocal provider_attempts
        if kwargs.get("allow_llm", True):
            provider_attempts += 1
            return LocalExtractionHints(
                summary="fallback",
                project_context_role="project_rule",
                status="plugin_llm_failed_fallback",
                source="deterministic",
                reason="PluginLLMError:provider_unreachable",
            )
        return LocalExtractionHints(
            summary="backoff",
            project_context_role="project_rule",
            status="plugin_llm_backoff_fallback",
            source="deterministic",
            reason=str(kwargs.get("llm_skip_reason", "")),
        )

    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        failing_hints,
    )
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.local_extraction_contract_id",
        lambda **_kwargs: "sha256:failing-contract",
    )
    project = tmp_path / "project"
    (project / ".cursor" / "rules").mkdir(parents=True)
    (project / "AGENTS.md").write_text("# Rules", encoding="utf-8")
    (project / ".cursor" / "rules" / "one.mdc").write_text(
        "# More rules",
        encoding="utf-8",
    )
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    policies = LocalPolicies()
    index_event = ContextEvent(
        identity.user_id,
        "index_workspace",
        "test",
        workspace_path=str(project),
    )

    first = engine.run_event(index_event, identity, workspace, policies)
    second = engine.run_event(index_event, identity, workspace, policies)
    assert provider_attempts == 1
    assert first["extraction_provider_circuit_skips"] >= 1
    assert second["extraction_llm_attempts"] == 0

    refresh = ContextEvent(
        identity.user_id,
        "explicit_refresh",
        "test",
        workspace_path=str(project),
        payload={"forced": True},
    )
    engine.run_event(refresh, identity, workspace, policies)
    assert provider_attempts == 2


def test_route1_coalesces_background_opportunities_by_workspace_action(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(
        "SHARED_CONTEXT_ROUTE_OPPORTUNITY_COALESCE_SECONDS",
        "300",
    )
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        deterministic_hints,
    )
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("# Rules", encoding="utf-8")
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    policies = LocalPolicies()

    events = [
        ContextEvent(
            identity.user_id,
            "service_reconcile",
            "test",
            workspace_path=str(project),
        ),
        ContextEvent(
            identity.user_id,
            "service_reconcile",
            "test",
            workspace_path=str(project),
        ),
        ContextEvent(
            identity.user_id,
            "service_reconcile",
            "test",
            workspace_path=str(project),
        ),
    ]
    results = [engine.run_event(item, identity, workspace, policies) for item in events]
    assert [item["status"] for item in results] == ["ok", "skipped", "skipped"]
    assert results[1]["reason"] == "coalesced_recent"
    assert results[2]["reason"] == "coalesced_recent"


def test_route1_dirty_generation_runs_one_followup_pass(
    monkeypatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    passes = 0
    seen_source_events: list[str] = []

    def run_pass(route_event, *_args, **_kwargs):
        nonlocal passes
        passes += 1
        seen_source_events.append(
            str(route_event.payload.get("source_event", {}).get("action", ""))
        )
        if passes == 1:
            coalesced = engine.opportunity_gate.claim(
                route_scope=engine.route_scope,
                workspace_id=workspace.workspace_id,
                refresh_action="refresh_project_context_assets",
                source_event="explicit_refresh",
                forced=True,
                coalesce_seconds=300,
                lease_seconds=600,
            )
            assert coalesced["status"] == "coalesced_running"
        return {
            "status": "ok",
            "route_scope": engine.route_scope,
            "route_action": "refresh_project_context_assets",
            "artifact_command_ids": [],
            "signals_detected": 0,
            "indexed_resources": 0,
        }

    monkeypatch.setattr(engine, "_run_route_action", run_pass)
    result = engine.run_event(
        ContextEvent(
            identity.user_id,
            "agent_window_long_silence_observed",
            "test",
            workspace_path=str(project),
        ),
        identity,
        workspace,
        LocalPolicies(),
    )
    assert result["status"] == "ok"
    assert passes == 2
    assert seen_source_events == [
        "agent_window_long_silence_observed",
        "explicit_refresh",
    ]
    assert result["opportunity_gate"]["passes"] == 2


@pytest.mark.parametrize(
    (
        "initial_source",
        "initial_forced",
        "coalesced_source",
        "coalesced_forced",
        "expected_modes",
        "expected_admission_source",
    ),
    [
        (
            "service_reconcile",
            False,
            "explicit_refresh",
            True,
            ["background", "live_explicit"],
            "service_reconcile",
        ),
        (
            "explicit_refresh",
            True,
            "service_reconcile",
            False,
            ["live_explicit", "background"],
            "service_reconcile",
        ),
    ],
)
def test_route1_coalesced_rerun_recomputes_execution_mode_and_admission(
    monkeypatch,
    tmp_path: Path,
    initial_source: str,
    initial_forced: bool,
    coalesced_source: str,
    coalesced_forced: bool,
    expected_modes: list[str],
    expected_admission_source: str,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    seen_sources: list[str] = []
    seen_modes: list[str] = []
    admitted_sources: list[str] = []

    def allow_background(*_args, **_kwargs) -> None:
        admitted_sources.append(seen_sources[-1])

    def run_pass(route_event, *_args, lease_check, **_kwargs):
        source = str(route_event.payload["source_event"]["action"])
        seen_sources.append(source)
        seen_modes.append(str(route_event.payload["execution_mode"]))
        lease_check()
        if len(seen_sources) == 1:
            coalesced = engine.opportunity_gate.claim(
                route_scope=engine.route_scope,
                workspace_id=workspace.workspace_id,
                refresh_action="refresh_project_context_assets",
                source_event=coalesced_source,
                forced=coalesced_forced,
                coalesce_seconds=300,
                lease_seconds=600,
            )
            assert coalesced["status"] == "coalesced_running"
        return {
            "status": "ok",
            "route_scope": engine.route_scope,
            "route_action": "refresh_project_context_assets",
            "artifact_command_ids": [],
            "signals_detected": 0,
            "indexed_resources": 0,
        }

    monkeypatch.setattr(
        engine._background_admission,
        "assert_allowed",
        allow_background,
    )
    monkeypatch.setattr(engine, "_run_route_action", run_pass)
    result = engine.run_event(
        ContextEvent(
            identity.user_id,
            initial_source,
            "test",
            workspace_path=str(project),
            payload={"forced": initial_forced},
        ),
        identity,
        workspace,
        LocalPolicies(),
    )

    assert result["status"] == "ok"
    assert seen_sources == [initial_source, coalesced_source]
    assert seen_modes == expected_modes
    assert admitted_sources == [expected_admission_source]
    assert result["opportunity_gate"]["passes"] == 2


def test_route1_hot_loop_throttles_expensive_runtime_authority_checks(
    monkeypatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    outer_guard_calls = 0

    def outer_guard() -> None:
        nonlocal outer_guard_calls
        outer_guard_calls += 1

    def run_pass(_event, *_args, lease_check, commit_check, **_kwargs):
        for _ in range(10_000):
            lease_check()
        commit_check()
        return {
            "status": "ok",
            "route_scope": engine.route_scope,
            "route_action": "refresh_project_context_assets",
            "artifact_command_ids": [],
            "signals_detected": 0,
            "indexed_resources": 0,
        }

    monkeypatch.setattr(engine, "_run_route_action", run_pass)
    monkeypatch.setattr(
        "shared_context.plugin.extraction.engine.time.monotonic",
        lambda: 100.0,
    )
    result = engine.run_event(
        ContextEvent(
            identity.user_id,
            "service_reconcile",
            "test",
            workspace_path=str(project),
        ),
        identity,
        workspace,
        LocalPolicies(),
        execution_guard=outer_guard,
    )

    assert result["status"] == "ok"
    assert outer_guard_calls <= 4


def test_route1_policy_revocation_fences_effect_and_cursor_commit(
    monkeypatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    committed = False

    def run_pass(_event, *_args, lease_check, commit_check, **_kwargs):
        nonlocal committed
        lease_check()
        revoked = state.get_policies()
        revoked.route_enabled = False
        state.save_policies(revoked)
        commit_check()
        committed = True
        return {
            "status": "ok",
            "route_scope": engine.route_scope,
            "route_action": "refresh_project_context_assets",
            "artifact_command_ids": [],
            "signals_detected": 0,
            "indexed_resources": 0,
        }

    monkeypatch.setattr(engine, "_run_route_action", run_pass)
    with pytest.raises(
        LeaseLostError,
        match="route_policy_changed_during_route",
    ):
        engine.run_event(
            ContextEvent(
                identity.user_id,
                "explicit_refresh",
                "test",
                workspace_path=str(project),
                payload={"forced": True},
            ),
            identity,
            workspace,
            LocalPolicies(),
            execution_guard=lambda: None,
        )

    assert committed is False


def test_service_pass_can_follow_up_coalesced_silence_without_fake_claim(
    monkeypatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    passes = 0
    seen_sources: list[str] = []

    def run_pass(route_event, *_args, lease_check, **_kwargs):
        nonlocal passes
        passes += 1
        lease_check()
        seen_sources.append(
            str(route_event.payload["source_event"]["action"])
        )
        if passes == 1:
            coalesced = engine.opportunity_gate.claim(
                route_scope=engine.route_scope,
                workspace_id=workspace.workspace_id,
                refresh_action="refresh_project_context_assets",
                source_event="agent_window_long_silence_observed",
                forced=False,
                coalesce_seconds=300,
                lease_seconds=600,
            )
            assert coalesced["status"] == "coalesced_running"
        return {
            "status": "ok",
            "route_scope": engine.route_scope,
            "route_action": "refresh_project_context_assets",
            "artifact_command_ids": [],
            "signals_detected": 0,
            "indexed_resources": 0,
        }

    monkeypatch.setattr(engine, "_run_route_action", run_pass)
    result = engine.run_event(
        ContextEvent(
            identity.user_id,
            "service_reconcile",
            "test",
            workspace_path=str(project),
        ),
        identity,
        workspace,
        LocalPolicies(),
    )

    assert result["status"] == "ok"
    assert passes == 2
    assert seen_sources == [
        "service_reconcile",
        "agent_window_long_silence_observed",
    ]


def test_background_recovery_of_old_explicit_work_still_obeys_activity_fence(
    monkeypatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    engine = route1_engine(state, identity, workspace)
    original = engine.opportunity_gate.claim(
        route_scope=engine.route_scope,
        workspace_id=workspace.workspace_id,
        refresh_action="refresh_project_context_assets",
        source_event="explicit_refresh",
        forced=True,
        coalesce_seconds=300,
        lease_seconds=600,
    )
    engine.opportunity_gate.complete(
        route_scope=engine.route_scope,
        workspace_id=workspace.workspace_id,
        refresh_action="refresh_project_context_assets",
        lease_token=str(original["lease_token"]),
        success=False,
        error="injected_initial_failure",
    )
    WindowActivityTracker(state).record(
        workspace,
        {
            "window_id_hash": "active-window",
            "window_identity_reliable": True,
            "session_id_hash": "active-session",
            "session_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "UserPromptSubmit",
        },
    )
    committed = False

    def run_pass(_event, *_args, lease_check, **_kwargs):
        nonlocal committed
        lease_check()
        committed = True
        return {
            "status": "ok",
            "route_scope": engine.route_scope,
            "route_action": "refresh_project_context_assets",
            "artifact_command_ids": [],
            "signals_detected": 0,
            "indexed_resources": 0,
        }

    monkeypatch.setattr(engine, "_run_route_action", run_pass)
    with pytest.raises(LeaseLostError, match="window_operation_active"):
        engine.run_event(
            ContextEvent(
                identity.user_id,
                "service_reconcile",
                "test",
                workspace_path=str(project),
            ),
            identity,
            workspace,
            LocalPolicies(),
        )

    assert committed is False


def test_workspace_opened_self_activity_is_allowed_but_new_prompt_cancels_commit(
    monkeypatch,
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    tracker = WindowActivityTracker(state)
    tracker.record(
        workspace,
        {
            "window_id_hash": "cursor-fallback",
            "window_identity_reliable": False,
            "agent_name": "cursor",
            "native_hook_event": "workspaceOpen",
            "observed_at": "2026-07-14T10:00:00+00:00",
            "observed_order": 100,
        },
    )
    engine = route1_engine(state, identity, workspace)
    committed = False

    def run_pass(_event, *_args, lease_check, commit_check, **_kwargs):
        nonlocal committed
        lease_check()
        tracker.record(
            workspace,
            {
                "window_id_hash": "cursor-fallback",
                "window_identity_reliable": False,
                "agent_name": "cursor",
                "native_hook_event": "beforeSubmitPrompt",
                "observed_at": "2026-07-14T10:01:00+00:00",
                "observed_order": 200,
            },
        )
        commit_check()
        committed = True
        return {
            "status": "ok",
            "route_scope": engine.route_scope,
            "route_action": "refresh_project_context_assets",
            "artifact_command_ids": [],
            "signals_detected": 0,
            "indexed_resources": 0,
        }

    monkeypatch.setattr(engine, "_run_route_action", run_pass)
    with pytest.raises(LeaseLostError, match="operation_liveness_unknown"):
        engine.run_event(
            ContextEvent(
                identity.user_id,
                "workspace_opened",
                "cursor_hook",
                workspace_path=str(project),
                payload={
                    "agent_name": "cursor",
                    "observed_order": 100,
                },
            ),
            identity,
            workspace,
            LocalPolicies(),
        )

    assert committed is False
