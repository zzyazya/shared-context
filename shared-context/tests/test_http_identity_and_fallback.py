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
from shared_context.contracts.sidecar_runtime import (
    SIDECAR_SCHEMA_VERSIONS,
    sidecar_build_contract_payload,
)
from shared_context.plugin.http_server import (
    background_maintenance_next_delay_seconds,
    context_event_delivery_should_wake_durable_work,
    make_sidecar_server,
)
from shared_context.plugin.design_thinking.artifacts import (
    DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION,
)
from shared_context.plugin.event_admission import EVENT_ADMISSION_SCHEMA
from shared_context.plugin.llm_budget import LLM_BUDGET_SCHEMA_VERSION
from shared_context.plugin.owner_endpoint import OWNER_READ_CAPABILITY_SCHEMA
from shared_context.plugin.sidecar import LocalSidecar, earliest_route_due_epoch


def test_user_id_is_normalized_and_validated(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    identity = sidecar.state.register_identity("GZ1270")

    assert identity.user_id == "gz1270"
    with pytest.raises(ValueError):
        sidecar.state.register_identity("gz12ab")


def test_http_sidecar_requires_token(tmp_path: Path) -> None:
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
        expected = sidecar_build_contract_payload()
        assert {
            field: ok[field]
            for field in expected
        } == expected
        assert SIDECAR_SCHEMA_VERSIONS == {
            "local_artifact_registry": "local_artifact_registry.v11",
            "conversation_governance": "conversation_governance.v7",
            "conversation_inbox": "conversation_inbox.v3",
            "user_distillation": "user_distillation.v16",
            "user_handbook_read_selector": (
                USER_HANDBOOK_READ_SELECTOR_VERSION
            ),
            "local_user_handbook": LOCAL_USER_HANDBOOK_INDEX_VERSION,
            "context_events": "context_events.v1",
            "context_event_outbox": "context_event_outbox.v1",
            "workspace_record": "workspace_record.v2",
            "window_activity": "window_activity.v9",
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
