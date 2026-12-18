from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from helpers import (
    start_broker,
    stop_server,
    write_runtime_config,
)
from shared_context.hook_wire import (
    NATIVE_HOOK_WIRE_RESULT_SCHEMA,
    NATIVE_HOOK_WIRE_SCHEMA,
)
from shared_context.contracts.http_client import get_json
from shared_context.contracts.handbook import (
    LOCAL_USER_HANDBOOK_INDEX_VERSION,
    USER_HANDBOOK_READ_SELECTOR_VERSION,
)
from shared_context.contracts.design_member import (
    DESIGN_MEMBER_READ_CONTRACT_VERSION,
)
from shared_context.contracts.generated_read import (
    CANONICAL_GENERATED_EXACT_READ_RESPONSE_VERSION,
)
from shared_context.contracts.governance import (
    USER_OWNER_SYNC_CONTRACT,
    EndpointCredentialRegistry,
)
from shared_context.contracts.assist_public_work import (
    ASSIST_PUBLIC_PROJECT_WORK_DELTA_REQUEST_SCHEMA,
    ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA,
    PUBLIC_WORK_CONTINUATION_SCHEMA,
    WORK_VIEW_TOKEN_SCHEMA,
)
from shared_context.contracts.sidecar_runtime import (
    SIDECAR_SCHEMA_VERSIONS,
    sidecar_build_contract_payload,
)
from shared_context.contracts.service_identity import SERVICE_INSTANCE_ID_ENV
from shared_context.contracts.service_control import (
    SERVICE_SHUTDOWN_REQUEST_SCHEMA,
    SERVICE_SHUTDOWN_RESPONSE_SCHEMA,
)
from shared_context.plugin.http_server import (
    background_maintenance_next_delay_seconds,
    context_event_delivery_should_wake_durable_work,
    make_sidecar_server,
)
from shared_context.plugin.assist_runtime.adapters.catalog_composer_local_authority import (
    COMPOSER_SOURCE_AUTHORITY_SCHEMA,
)
from shared_context.plugin.assist_runtime.adapters.catalog_source_collector import (
    WORK_CATALOG_SOURCE_COLLECTION_RESULT_SCHEMA,
    WORK_CATALOG_SOURCE_COLLECTION_SCHEMA,
)
from shared_context.plugin.assist_runtime.adapters.persistence.sqlite_task_store import (
    ASSIST_RUNTIME_SCHEMA_VERSION,
)
from shared_context.plugin.assist_runtime.application.assist_orchestrator import (
    ATTENTION_CONTROL_RESULT_SCHEMA,
    CHECKPOINT_RESULT_SCHEMA,
)
from shared_context.plugin.assist_runtime.application.attention_contracts import (
    ATTENTION_COMMAND_SCHEMA,
)
from shared_context.plugin.assist_runtime.application.contracts import (
    CHECKPOINT_SCHEMA,
    TEAM_METHOD_FOCUS_SCHEMA,
)
from shared_context.plugin.assist_runtime.domain.interaction_guidance import (
    INTERACTION_GUIDANCE_SCHEMA,
)
from shared_context.plugin.assist_runtime.composer.contracts import (
    COMPOSITION_REQUEST_SCHEMA,
    COMPOSITION_RESULT_SCHEMA,
)
from shared_context.plugin.assist_runtime.composer.store import (
    COMPOSITION_STORE_SCHEMA,
)
from shared_context.plugin.design_thinking.artifacts import (
    DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION,
)
from shared_context.plugin.event_admission import EVENT_ADMISSION_SCHEMA
from shared_context.plugin.llm_budget import LLM_BUDGET_SCHEMA_VERSION
from shared_context.plugin.owner_endpoint import OWNER_READ_CAPABILITY_SCHEMA
from shared_context.plugin.hook_ingress import HOOK_GOVERNANCE_INGRESS_SCHEMA
from shared_context.plugin.hook_runtime import HOST_CAPABILITY_SCHEMA
from shared_context.plugin.public_project_work_progress.storage import (
    LOCAL_PROGRESS_SCHEMA_VERSION,
)
from shared_context.plugin.sidecar import LocalSidecar, earliest_route_due_epoch


def test_user_id_is_normalized_and_validated(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    identity = sidecar.state.register_identity("GZ1270")

    assert identity.user_id == "gz1270"
    with pytest.raises(ValueError):
        sidecar.state.register_identity("gz12ab")


def test_http_sidecar_requires_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_instance_id = "S" * 43
    monkeypatch.setenv(SERVICE_INSTANCE_ID_ENV, service_instance_id)
    server = make_sidecar_server(
        "127.0.0.1",
        0,
        tmp_path / "home",
        tmp_path / "team",
        token="secret",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/health"
    try:
        with pytest.raises(HTTPError) as exc:
            urlopen(Request(url, method="GET"), timeout=5)
        assert exc.value.code == 401
        ok = get_json(url, token="secret")
        assert ok["status"] == "ok"
        assert ok["service_instance_id"] == service_instance_id
        assert ok["service_pid"] > 0
        expected = sidecar_build_contract_payload()
        assert {
            field: ok[field]
            for field in expected
        } == expected
        assert ASSIST_RUNTIME_SCHEMA_VERSION == "assist_runtime_local.v13"
        assert CHECKPOINT_RESULT_SCHEMA == "assist_checkpoint_result.v5"
        assert INTERACTION_GUIDANCE_SCHEMA == "assist_interaction_guidance.v1"
        assert SIDECAR_SCHEMA_VERSIONS == {
            "local_artifact_registry": "local_artifact_registry.v11",
            "conversation_governance": "conversation_governance.v8",
            "conversation_inbox": "conversation_inbox.v3",
            "user_distillation": "user_distillation.v17",
            "route_semantic_leases": "route_semantic_leases.v2",
            "user_handbook_read_selector": (
                USER_HANDBOOK_READ_SELECTOR_VERSION
            ),
            "local_user_handbook": LOCAL_USER_HANDBOOK_INDEX_VERSION,
            "context_events": "context_events.v1",
            "context_event_outbox": "context_event_outbox.v1",
            "workspace_record": "workspace_record.v2",
            "window_activity": "window_activity.v11",
            "exact_resource_selector": "exact_resource_selector.v1",
            "design_member_read": DESIGN_MEMBER_READ_CONTRACT_VERSION,
            "canonical_generated_exact_read_response": (
                CANONICAL_GENERATED_EXACT_READ_RESPONSE_VERSION
            ),
            "endpoint_llm_budget": LLM_BUDGET_SCHEMA_VERSION,
            "design_artifact_members": (
                DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION
            ),
            "event_admission": EVENT_ADMISSION_SCHEMA,
            "owner_read_capability": OWNER_READ_CAPABILITY_SCHEMA,
            "authenticated_endpoints": EndpointCredentialRegistry.SCHEMA,
            "user_owner_sync": USER_OWNER_SYNC_CONTRACT,
            "public_project_work_progress": LOCAL_PROGRESS_SCHEMA_VERSION,
            "work_intent": "work_intent.v1",
            # The durable SQLite authority is v13.  The Sidecar runtime
            # contract is v14 because it also covers the public process wire;
            # the two layers remain independently versioned.
            "assist_runtime": "assist_runtime_local.v14",
            "assist_task_aggregate": "assist_task_aggregate.v8",
            "assist_evidence_binding": "assist_evidence_binding.v6",
            "assist_evidence_subject_coverage": "assist_evidence_subject_coverage.v2",
            "assist_binding_applicability_scope": "assist_binding_applicability_scope.v2",
            "assist_binding_source_applicability": "assist_binding_source_applicability.v1",
            "assist_context_lease": "assist_context_lease.v5",
            "hook_governance_ingress": HOOK_GOVERNANCE_INGRESS_SCHEMA,
            "assist_composer_source_authority": (
                COMPOSER_SOURCE_AUTHORITY_SCHEMA
            ),
            "assist_catalog_composition_store": COMPOSITION_STORE_SCHEMA,
            "assist_native_hook_wire": NATIVE_HOOK_WIRE_SCHEMA,
            "assist_native_hook_wire_result": NATIVE_HOOK_WIRE_RESULT_SCHEMA,
            "assist_host_capability": HOST_CAPABILITY_SCHEMA,
            "assist_checkpoint": CHECKPOINT_SCHEMA,
            "assist_team_method_focus": TEAM_METHOD_FOCUS_SCHEMA,
            "assist_required_subject": "assist_required_subject.v1",
            "assist_checkpoint_result": CHECKPOINT_RESULT_SCHEMA,
            "assist_interaction_guidance": INTERACTION_GUIDANCE_SCHEMA,
            "assist_task_attention_command": ATTENTION_COMMAND_SCHEMA,
            "assist_task_attention_result": ATTENTION_CONTROL_RESULT_SCHEMA,
            "assist_work_catalog_source_collection": (
                WORK_CATALOG_SOURCE_COLLECTION_SCHEMA
            ),
            "assist_work_catalog_source_collection_result": (
                WORK_CATALOG_SOURCE_COLLECTION_RESULT_SCHEMA
            ),
            "assist_work_catalog_composition": COMPOSITION_REQUEST_SCHEMA,
            "assist_work_catalog_composition_result": (
                COMPOSITION_RESULT_SCHEMA
            ),
            "assist_public_project_work_delta_request": (
                ASSIST_PUBLIC_PROJECT_WORK_DELTA_REQUEST_SCHEMA
            ),
            "assist_public_project_work_delta_response": (
                ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA
            ),
            "work_view_token": WORK_VIEW_TOKEN_SCHEMA,
            "public_work_continuation": PUBLIC_WORK_CONTINUATION_SCHEMA,
            "service_shutdown_request": SERVICE_SHUTDOWN_REQUEST_SCHEMA,
            "service_shutdown_response": SERVICE_SHUTDOWN_RESPONSE_SCHEMA,
        }
    finally:
        server.shutdown()
        server.server_close()


def test_sidecar_health_propagates_background_partial(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "shared_context.plugin.http_server.background_maintenance_interval_seconds",
        lambda: 0.01,
    )
    monkeypatch.setattr(
        LocalSidecar,
        "run_background_maintenance_once",
        lambda _self: {
            "status": "partial",
            "reason": "durable_route_retryable",
        },
    )
    server = make_sidecar_server(
        "127.0.0.1",
        0,
        tmp_path / "home",
        tmp_path / "team",
        token="health-token",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/health"
    try:
        result: dict = {}
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            result = get_json(url, token="health-token")
            if result.get("status") == "partial":
                break
            time.sleep(0.02)
        assert result["status"] == "partial"
        assert result["background_maintenance"]["reason"] == (
            "durable_route_retryable"
        )
    finally:
        server.shutdown()
        server.server_close()


def test_background_maintenance_cadence_subtracts_run_time() -> None:
    assert background_maintenance_next_delay_seconds(300, 240) == 60
    assert background_maintenance_next_delay_seconds(300, 30) == 270
    assert background_maintenance_next_delay_seconds(300, 400) == 60
    assert background_maintenance_next_delay_seconds(0.01, 0) == 0.01
    assert background_maintenance_next_delay_seconds(
        300,
        240,
        continuous_drain_recommended=True,
    ) == 2
    assert background_maintenance_next_delay_seconds(
        300,
        30,
        next_due_at_epoch=1_060,
        now_epoch=1_000,
    ) == 60
    assert background_maintenance_next_delay_seconds(
        300,
        30,
        next_due_at_epoch=1_010,
        now_epoch=1_000,
    ) == 10
    assert background_maintenance_next_delay_seconds(
        300,
        30,
        next_due_at_epoch=999,
        now_epoch=1_000,
    ) == 1


def test_route_scheduler_uses_only_explicit_earliest_durable_due_epoch() -> None:
    assert earliest_route_due_epoch(
        [
            {
                "remaining_due": {
                    "history_triage": {"next_due_at_epoch": 1_200},
                    "projections": {"next_due_at_epoch": 1_100},
                },
                "retry_at": "2000-01-01T00:00:00+00:00",
            },
            {
                "due": {
                    "projections": {"next_due_at_epoch": 1_150},
                }
            },
            {
                "remaining_due": {
                    "route_jobs": {
                        "count": 0,
                        "next_due_at_epoch": 1_080,
                    },
                    "outbox": {
                        "count": 0,
                        "next_due_at_epoch": 1_090,
                    },
                }
            },
        ]
    ) == 1_080
    assert earliest_route_due_epoch(
        [{"retry_at": "2000-01-01T00:00:00+00:00"}]
    ) == 0


def test_completed_event_delivery_wakes_generic_durable_worker() -> None:
    assert context_event_delivery_should_wake_durable_work(
        {
            "results": [
                {
                    "event_id": "event-1",
                    "status": "completed",
                    "route_results": [
                        {"route_scope": "any-route", "status": "ok"}
                    ],
                }
            ]
        }
    ) is True
    assert context_event_delivery_should_wake_durable_work(
        {"results": [{"status": "retryable"}]}
    ) is False
    assert context_event_delivery_should_wake_durable_work(
        {
            "results": [
                {
                    "status": "retryable",
                    "route_results": [
                        {"route_scope": "route-a", "status": "ok"},
                        {"route_scope": "route-b", "status": "error"},
                    ],
                }
            ]
        }
    ) is True


def test_fast_artifact_sync_does_not_run_routes_llm_or_full_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    write_runtime_config(home, "http://central.invalid")
    sidecar = LocalSidecar(home, tmp_path / "team")
    identity = sidecar.state.register_identity(
        "gz1270",
        team_id="team-a",
    )
    calls = {"registration": 0, "artifact_sync": 0}

    def register(_identity):
        assert _identity == identity
        calls["registration"] += 1
        return {"status": "ok"}

    def artifact_sync(_identity):
        assert _identity == identity
        calls["artifact_sync"] += 1
        return {"status": "ok", "artifact": {"receipts": 1}}

    def forbidden(*_args, **_kwargs):
        raise AssertionError("fast_artifact_sync_must_not_run_route_or_full_sync")

    monkeypatch.setattr(sidecar, "_register_owner_endpoint", register)
    monkeypatch.setattr(
        sidecar.governance_sync,
        "sync_artifacts_once",
        artifact_sync,
    )
    monkeypatch.setattr(sidecar.governance_sync, "sync_once", forbidden)
    monkeypatch.setattr(sidecar, "run_context_triggers", forbidden)
    monkeypatch.setattr(sidecar, "run_background_maintenance_once", forbidden)

    first = sidecar.run_fast_artifact_sync_once()
    second = sidecar.run_fast_artifact_sync_once()

    assert first["status"] == "ok"
    assert second["status"] == "ok"
    assert first["contains_route_work"] is False
    assert first["contains_llm_work"] is False
    assert calls == {"registration": 1, "artifact_sync": 2}


def test_service_reconcile_refreshes_owner_endpoint_without_new_publish(
    tmp_path: Path,
) -> None:
    team = tmp_path / "team"
    broker = start_broker(team)
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    owner_home = tmp_path / "owner_home"
    write_runtime_config(
        owner_home,
        broker_url,
    )
    try:
        owner = LocalSidecar(owner_home, team)
        identity = owner.state.register_identity("gz1001", team_id="weiguang")

        result = owner.run_context_triggers(
            trigger_name="service_reconcile",
            all_workspaces=True,
        )

        endpoints = json.loads(
            (team / "users" / "owner-endpoints.json").read_text(
                encoding="utf-8"
            )
        )["endpoints"]
    finally:
        stop_server(broker)

    assert result["reason"] == "no_enabled_workspaces"
    assert endpoints[identity.local_device_id]["url"] == "http://127.0.0.1:8765"
