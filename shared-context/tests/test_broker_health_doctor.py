from __future__ import annotations

import threading
from pathlib import Path
from urllib.error import HTTPError

import pytest

from helpers import start_broker, stop_server, write_runtime_config
from shared_context.central.artifact_registry import SCHEMA_VERSION as ARTIFACT_SCHEMA
from shared_context.central.broker import OWNER_READ_CAPABILITY_SCHEMA
from shared_context.central.control_plane import CentralGovernanceControlPlane
from shared_context.central.generated_assets import GENERATED_SEARCH_INDEX_SCHEMA
from shared_context.central.public_project_work import (
    PUBLIC_PROJECT_WORK_CONTROL_SCHEMA,
    PUBLIC_PROJECT_WORK_INDEX_SCHEMA,
    PUBLIC_PROJECT_WORK_PROJECTION_SCHEMA,
)
from shared_context.central.registry import (
    CENTRAL_SEARCH_SCHEMA_VERSION,
    CENTRAL_USER_INSPECT_SCHEMA_VERSION,
    CentralRegistry,
)
from shared_context.central.steward_llm import (
    CENTRAL_STEWARD_SCHEMA_VERSION,
    llm_doctor as central_llm_doctor,
)
from shared_context.central.user_handbook import HANDBOOK_INDEX_SCHEMA
from shared_context.contracts.broker_runtime import (
    BROKER_BUILD_CONTRACT,
    BROKER_LLM_DOCTOR_CONTRACT,
    BROKER_LLM_DOCTOR_PROVIDER_TIMEOUT_SECONDS,
    BROKER_SCHEMA_VERSIONS,
    BROKER_SERVICE_CONTRACT,
    broker_build_contract_payload,
)
from shared_context.contracts.assist_public_work import (
    ASSIST_PUBLIC_PROJECT_WORK_DELTA_REQUEST_SCHEMA,
    ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA,
    PUBLIC_WORK_CONTINUATION_SCHEMA,
    WORK_VIEW_TOKEN_SCHEMA,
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
from shared_context.contracts.http_client import get_json, post_json
from shared_context.contracts.service_control import (
    SERVICE_SHUTDOWN_REQUEST_SCHEMA,
    SERVICE_SHUTDOWN_RESPONSE_SCHEMA,
)
from shared_context.contracts.handbook import (
    USER_HANDBOOK_READ_SELECTOR_VERSION,
)
from shared_context.contracts.models import MAINTENANCE_JOB_SCHEMA_VERSION
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.public_project_work import (
    PUBLIC_PROJECT_WORK_APPLICATION_RECEIPT_SCHEMA,
    PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA,
    PUBLIC_PROJECT_WORK_CATALOG_TRANSACTION_SCHEMA,
    PUBLIC_PROJECT_WORK_CONTRIBUTION_COMMAND_SCHEMA,
    PUBLIC_PROJECT_WORK_PARTICIPATION_COMMAND_SCHEMA,
    PUBLIC_PROJECT_WORK_PARTICIPATION_PREVIEW_SELECTOR_VERSION,
    PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
    PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
    PUBLIC_PROJECT_WORK_VERIFICATION_COMMAND_SCHEMA,
)
from shared_context.contracts.selectors import EXACT_RESOURCE_SELECTOR_VERSION
from shared_context.contracts.storage import JsonStore
from shared_context.plugin.central_client import (
    DisabledTeamClient,
    HttpTeamBrokerClient,
)
from shared_context.plugin.design_thinking.artifacts import (
    DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION,
)
from shared_context.plugin.sidecar import LocalSidecar, server_side_llm_status


def test_broker_health_publishes_current_build_and_schema_contracts(
    tmp_path: Path,
) -> None:
    broker = start_broker(tmp_path / "team")
    try:
        result = get_json(
            f"http://127.0.0.1:{broker.server_port}/health",
            token="broker-token",
        )
    finally:
        stop_server(broker)

    expected = broker_build_contract_payload()
    assert {field: result[field] for field in expected} == expected
    assert BROKER_SCHEMA_VERSIONS == {
        "generic_search": CENTRAL_SEARCH_SCHEMA_VERSION,
        "artifact_registry": ARTIFACT_SCHEMA,
        "generated_search": GENERATED_SEARCH_INDEX_SCHEMA,
        "user_handbook": HANDBOOK_INDEX_SCHEMA,
        "user_handbook_read_selector": USER_HANDBOOK_READ_SELECTOR_VERSION,
        "user_inspect": CENTRAL_USER_INSPECT_SCHEMA_VERSION,
        "user_knowledge_canonical": (
            "user_knowledge_canonical_maintenance.v3"
        ),
        "maintenance_job": MAINTENANCE_JOB_SCHEMA_VERSION,
        "exact_resource_selector": EXACT_RESOURCE_SELECTOR_VERSION,
        "design_member_read": DESIGN_MEMBER_READ_CONTRACT_VERSION,
        "design_subject_resolution": "design_subject_resolution_response.v1",
        "work_intent_handoff": "work_intent_handoff.v1",
        "canonical_generated_exact_read_response": (
            CANONICAL_GENERATED_EXACT_READ_RESPONSE_VERSION
        ),
        "design_artifact_members": DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION,
        "owner_read_capability": OWNER_READ_CAPABILITY_SCHEMA,
        "authenticated_endpoints": EndpointCredentialRegistry.SCHEMA,
        "user_owner_sync": USER_OWNER_SYNC_CONTRACT,
        "central_steward": CENTRAL_STEWARD_SCHEMA_VERSION,
        "public_project_work_control": PUBLIC_PROJECT_WORK_CONTROL_SCHEMA,
        "public_project_work_index": PUBLIC_PROJECT_WORK_INDEX_SCHEMA,
        "public_project_work_projection": (
            PUBLIC_PROJECT_WORK_PROJECTION_SCHEMA
        ),
        "public_project_work_catalog_transaction": (
            PUBLIC_PROJECT_WORK_CATALOG_TRANSACTION_SCHEMA
        ),
        "public_project_work_contribution_command": (
            PUBLIC_PROJECT_WORK_CONTRIBUTION_COMMAND_SCHEMA
        ),
        "public_project_work_verification_command": (
            PUBLIC_PROJECT_WORK_VERIFICATION_COMMAND_SCHEMA
        ),
        "public_project_work_participation_command": (
            PUBLIC_PROJECT_WORK_PARTICIPATION_COMMAND_SCHEMA
        ),
        "public_project_work_application_receipt": (
            PUBLIC_PROJECT_WORK_APPLICATION_RECEIPT_SCHEMA
        ),
        "public_project_work_participation_preview": (
            PUBLIC_PROJECT_WORK_PARTICIPATION_PREVIEW_SELECTOR_VERSION
        ),
        "public_project_work_catalog_proposal": (
            PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA
        ),
        "public_project_work_selector": PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
        "public_project_work_target_selector": (
            PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION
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


def test_broker_fast_worker_runs_while_llm_worker_is_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fast_seen = threading.Event()
    llm_started = threading.Event()
    release_llm = threading.Event()

    monkeypatch.setattr(
        "shared_context.central.http_server.central_fast_maintenance_poll_seconds",
        lambda: 0.01,
    )
    monkeypatch.setattr(
        "shared_context.central.http_server.central_llm_maintenance_poll_seconds",
        lambda: 0.01,
    )

    def fast_once(_self, *, limit: int):
        assert limit > 0
        fast_seen.set()
        return {
            "status": "ok",
            "partial_reasons": [],
            "artifact": {"claimed": 0, "completed": 0, "retryable": 0},
        }

    def blocked_llm(
        _self,
        *,
        limit_per_route: int,
        max_concurrency: int,
    ):
        assert limit_per_route > 0
        assert max_concurrency > 0
        llm_started.set()
        assert release_llm.wait(3)
        return {"status": "ok", "partial_reasons": []}

    monkeypatch.setattr(
        CentralGovernanceControlPlane,
        "process_fast_once",
        fast_once,
    )
    monkeypatch.setattr(
        CentralGovernanceControlPlane,
        "process_llm_once",
        blocked_llm,
    )
    broker = start_broker(tmp_path / "team")
    try:
        assert llm_started.wait(1)
        assert fast_seen.wait(1)
        health = get_json(
            f"http://127.0.0.1:{broker.server_port}/health",
            token="broker-token",
        )
        background = health["background_maintenance"]
        assert background["fast"]["status"] == "ok"
        assert background["fast"]["contains_llm_work"] is False
        assert background["llm"]["contains_llm_work"] is True
    finally:
        release_llm.set()
        stop_server(broker)


def test_broker_health_uses_maintained_generic_hint_without_authority_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = start_broker(tmp_path / "team")

    def authority_scan_forbidden(*_args, **_kwargs):
        raise AssertionError("health_must_not_scan_generic_authority")

    monkeypatch.setattr(
        CentralRegistry,
        "list_resources",
        authority_scan_forbidden,
    )
    try:
        result = get_json(
            f"http://127.0.0.1:{broker.server_port}/health",
            token="broker-token",
        )
    finally:
        stop_server(broker)

    generic = result["storage_planes"]["generic"]
    assert generic == {
        "plane": "generic",
        "authority": "manifest_and_projection_files",
        "status": "empty",
        "index_state": "empty_unmaterialized",
        "resource_count": 0,
        "generation_id": "",
        "catalog_version": generic["catalog_version"],
        "permission_version": generic["permission_version"],
        "resource_count_is_generation_hint": True,
        "health_read_path": "maintained_immutable_generation_hint",
        "business_directories_are_lazy": True,
    }
    assert generic["catalog_version"].startswith("sha256:")
    assert generic["permission_version"].startswith("sha256:")


def test_central_llm_doctor_declares_user_canonical_and_handbook_rerank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_AUTOLOAD_ENV_FILES", "0")
    monkeypatch.delenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", raising=False)

    doctor = central_llm_doctor(check_connection=False)

    assert {
        "user_knowledge_canonical_merge",
        "user_handbook_bounded_rerank",
    }.issubset(set(doctor["capabilities"]))


def test_generic_health_snapshot_marks_failed_maintenance_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    registry = CentralRegistry(JsonStore(paths))

    def authority_unavailable(*_args, **_kwargs):
        raise OSError("authority_offline")

    monkeypatch.setattr(registry, "list_resources", authority_unavailable)
    maintenance = registry.maintain_search_indexes()
    generic = registry.generic_storage_status()

    assert maintenance["status"] == "error"
    assert generic["status"] == "index_unavailable"
    assert generic["index_state"] == "maintenance_rebuild_required"
    assert generic["resource_count"] == 0
    assert generic["reason"].startswith("generic_authority_unavailable:")


def test_authenticated_broker_llm_doctor_executes_in_broker_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[bool, float | None, int]] = []

    def fake_doctor(
        check_connection: bool = False,
        timeout: float | None = None,
    ) -> dict[str, object]:
        calls.append((check_connection, timeout, threading.get_ident()))
        return {
            "status": "ready",
            "api_key_present": True,
            "connection": (
                {"status": "ok"} if check_connection else None
            ),
        }

    monkeypatch.setattr(
        "shared_context.central.http_server.llm_doctor",
        fake_doctor,
    )
    broker = start_broker(tmp_path / "team")
    base_url = f"http://127.0.0.1:{broker.server_port}"
    client = HttpTeamBrokerClient(base_url, "broker-token")
    try:
        assert client.register_owner_endpoint(
            "device-doctor",
            "gz1270",
            "team-a",
            token="endpoint-secret",
        )["status"] == "ok"

        static = client.llm_doctor()
        live = client.llm_doctor(check_connection=True)

        endpoint_headers = {
            "X-Shared-Context-Endpoint": "device-doctor",
            "X-Shared-Context-Endpoint-Token": "endpoint-secret",
        }
        for invalid_payload in (
            {"check_connection": False, "legacy_local_probe": True},
            {},
            {"check_connection": "false"},
        ):
            with pytest.raises(HTTPError) as closed_payload:
                post_json(
                    base_url + "/doctor/llm",
                    invalid_payload,
                    token="broker-token",
                    extra_headers=endpoint_headers,
                )
            assert closed_payload.value.code == 400
    finally:
        stop_server(broker)

    assert static["execution"] == "broker_process"
    assert static["doctor_contract"] == BROKER_LLM_DOCTOR_CONTRACT
    assert static["check_connection"] is False
    assert set(static) == {
        "status",
        "service_contract",
        "build_contract",
        "doctor_contract",
        "execution",
        "check_connection",
        "doctor",
    }
    assert live["status"] == "ok"
    assert live["check_connection"] is True
    assert calls[0][:2] == (False, None)
    assert calls[1][:2] == (
        True,
        BROKER_LLM_DOCTOR_PROVIDER_TIMEOUT_SECONDS,
    )
    assert all(thread_id != threading.get_ident() for *_, thread_id in calls)


def test_broker_llm_doctor_rejects_missing_endpoint_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def forbidden_doctor(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("unauthenticated_request_reached_doctor")

    monkeypatch.setattr(
        "shared_context.central.http_server.llm_doctor",
        forbidden_doctor,
    )
    broker = start_broker(tmp_path / "team")
    try:
        result = HttpTeamBrokerClient(
            f"http://127.0.0.1:{broker.server_port}",
            "broker-token",
        ).llm_doctor()
    finally:
        stop_server(broker)

    assert result["status"] == "broker_request_failed"
    assert "authenticated_endpoint_headers_required" in result["reason"]
    assert called is False


def test_sidecar_doctor_uses_current_broker_process_for_server_llm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "shared_context.central.http_server.llm_doctor",
        lambda **_kwargs: {"status": "ready", "api_key_present": True},
    )
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.client_side_llm_status",
        lambda **_kwargs: {
            "status": "available_for_local_enrichment",
            "doctor": {"status": "ready"},
        },
    )
    team = tmp_path / "team"
    home = tmp_path / "home"
    broker = start_broker(team)
    write_runtime_config(
        home,
        f"http://127.0.0.1:{broker.server_port}",
        owner_token="endpoint-secret",
    )
    try:
        sidecar = LocalSidecar(home, team)
        identity = sidecar.state.register_identity(
            "gz1270",
            team_id="team-a",
        )
        assert sidecar._register_owner_endpoint(identity)["status"] == "ok"

        result = sidecar.doctor_context()
    finally:
        stop_server(broker)

    server_check = next(
        item for item in result["checks"] if item["name"] == "server_side_llm"
    )
    assert server_check["status"] == "ok"
    assert server_check["detail"]["status"] == "ready"
    assert server_check["detail"]["execution"] == "broker_process"
    assert server_check["detail"]["check_connection"] is False


def test_sidecar_server_llm_check_fails_visible_for_unconfigured_unreachable_and_old_broker() -> None:
    unconfigured = server_side_llm_status(DisabledTeamClient())
    unreachable_client = HttpTeamBrokerClient(
        "http://127.0.0.1:1",
        "broker-token",
    )
    unreachable = server_side_llm_status(unreachable_client)

    class OldBroker:
        doctor_called = False

        def health(self):
            return {"status": "ok", "service": "shared-context-broker"}

        def llm_doctor(self, **_kwargs):
            self.doctor_called = True
            raise AssertionError("old_contract_doctor_must_not_run")

    old_broker = OldBroker()
    old = server_side_llm_status(old_broker)

    assert unconfigured["status"] == "central_not_configured"
    assert unreachable["status"] == "broker_unavailable"
    assert old["status"] == "broker_contract_mismatch"
    assert old["reason"] == "broker_restart_or_upgrade_required"
    assert "build_contract" in old["mismatches"]
    assert old_broker.doctor_called is False


def test_ctx_doctor_marks_old_broker_contract_as_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class OldBroker:
        doctor_called = False

        def search_meta(self, *_args, **_kwargs):
            return {"status": "ok", "resource_count": 0}

        def artifact_catalog(self, *_args, **_kwargs):
            return {"items": [], "has_more": False}

        def health(self):
            return {"status": "ok", "service": "shared-context-broker"}

        def llm_doctor(self, **_kwargs):
            self.doctor_called = True
            raise AssertionError("old_contract_doctor_must_not_run")

    monkeypatch.setattr(
        "shared_context.plugin.sidecar.client_side_llm_status",
        lambda **_kwargs: {
            "status": "available_for_local_enrichment",
            "doctor": {"status": "ready"},
        },
    )
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270", team_id="team-a")
    old_broker = OldBroker()
    sidecar.team = old_broker  # type: ignore[assignment]

    result = sidecar.doctor_context()

    server_check = next(
        item for item in result["checks"] if item["name"] == "server_side_llm"
    )
    assert result["status"] == "warning"
    assert server_check["status"] == "warning"
    assert server_check["detail"]["status"] == "broker_contract_mismatch"
    assert server_check["detail"]["reason"] == (
        "broker_restart_or_upgrade_required"
    )
    assert old_broker.doctor_called is False


def test_sidecar_passes_live_probe_flag_only_to_valid_broker_contract() -> None:
    class CurrentBroker:
        flags: list[bool]

        def __init__(self) -> None:
            self.flags = []

        def health(self):
            return {"status": "ok", **broker_build_contract_payload()}

        def llm_doctor(self, *, check_connection: bool = False):
            self.flags.append(check_connection)
            return {
                "status": "ok",
                "service_contract": BROKER_SERVICE_CONTRACT,
                "build_contract": BROKER_BUILD_CONTRACT,
                "doctor_contract": BROKER_LLM_DOCTOR_CONTRACT,
                "execution": "broker_process",
                "check_connection": check_connection,
                "doctor": {"status": "ready"},
            }

    broker = CurrentBroker()
    static = server_side_llm_status(broker)
    live = server_side_llm_status(broker, check_connection=True)

    assert static["status"] == "ready"
    assert live["status"] == "ready"
    assert broker.flags == [False, True]
