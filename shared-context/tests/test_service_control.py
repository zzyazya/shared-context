from __future__ import annotations

import os
import threading
from pathlib import Path
from urllib.error import HTTPError

import pytest

from shared_context.central import http_server as broker_http
from shared_context.contracts.broker_runtime import BROKER_SERVICE_NAME
from shared_context.contracts.http_client import get_json, post_json
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.service_control import (
    CONTROL_SHUTDOWN_PATH,
    SERVICE_SHUTDOWN_REQUEST_SCHEMA,
    SERVICE_SHUTDOWN_RESPONSE_SCHEMA,
    shutdown_request_payload,
    shutdown_response_payload,
    validate_shutdown_request,
    validate_shutdown_response,
)
from shared_context.contracts.service_identity import SERVICE_INSTANCE_ID_ENV
from shared_context.contracts.sidecar_runtime import SIDECAR_SERVICE_NAME
from shared_context.contracts.storage import ProcessFileLock
from shared_context.plugin import http_server as sidecar_http
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.service_manager import service_owner_lock_path


INSTANCE_ID = "S" * 43


def test_shutdown_wire_contracts_are_closed_and_identity_bound() -> None:
    request = shutdown_request_payload(
        service=SIDECAR_SERVICE_NAME,
        service_instance_id=INSTANCE_ID,
        service_pid=4242,
    )
    assert request == {
        "schema": SERVICE_SHUTDOWN_REQUEST_SCHEMA,
        "service": SIDECAR_SERVICE_NAME,
        "service_instance_id": INSTANCE_ID,
        "service_pid": 4242,
    }
    assert validate_shutdown_request(
        request,
        expected_service=SIDECAR_SERVICE_NAME,
        expected_service_instance_id=INSTANCE_ID,
        expected_service_pid=4242,
    ) == request

    response = shutdown_response_payload(
        service=SIDECAR_SERVICE_NAME,
        service_instance_id=INSTANCE_ID,
        service_pid=4242,
    )
    assert response == {
        "schema": SERVICE_SHUTDOWN_RESPONSE_SCHEMA,
        "status": "accepted",
        "service": SIDECAR_SERVICE_NAME,
        "service_instance_id": INSTANCE_ID,
        "service_pid": 4242,
    }
    assert validate_shutdown_response(
        response,
        expected_service=SIDECAR_SERVICE_NAME,
        expected_service_instance_id=INSTANCE_ID,
        expected_service_pid=4242,
    ) == response

    with pytest.raises(ValueError, match="fields_unknown"):
        validate_shutdown_request(
            {**request, "legacy_fallback": True},
            expected_service=SIDECAR_SERVICE_NAME,
            expected_service_instance_id=INSTANCE_ID,
            expected_service_pid=4242,
        )
    with pytest.raises(ValueError, match="fields_missing"):
        validate_shutdown_response(
            {
                key: value
                for key, value in response.items()
                if key != "schema"
            },
            expected_service=SIDECAR_SERVICE_NAME,
            expected_service_instance_id=INSTANCE_ID,
            expected_service_pid=4242,
        )


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("service", BROKER_SERVICE_NAME, "service_mismatch"),
        ("service_instance_id", "W" * 43, "service_instance_id_mismatch"),
        ("service_pid", 4343, "service_pid_mismatch"),
    ],
)
def test_shutdown_request_rejects_wrong_live_identity(
    field: str,
    value: object,
    reason: str,
) -> None:
    request = shutdown_request_payload(
        service=SIDECAR_SERVICE_NAME,
        service_instance_id=INSTANCE_ID,
        service_pid=4242,
    )
    request[field] = value

    with pytest.raises(ValueError, match=reason):
        validate_shutdown_request(
            request,
            expected_service=SIDECAR_SERVICE_NAME,
            expected_service_instance_id=INSTANCE_ID,
            expected_service_pid=4242,
        )


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("service", BROKER_SERVICE_NAME, "service_mismatch"),
        ("service_instance_id", "W" * 43, "service_instance_id_mismatch"),
        ("service_pid", 4343, "service_pid_mismatch"),
    ],
)
def test_shutdown_response_rejects_wrong_live_identity(
    field: str,
    value: object,
    reason: str,
) -> None:
    response = shutdown_response_payload(
        service=SIDECAR_SERVICE_NAME,
        service_instance_id=INSTANCE_ID,
        service_pid=4242,
    )
    response[field] = value

    with pytest.raises(ValueError, match=reason):
        validate_shutdown_response(
            response,
            expected_service=SIDECAR_SERVICE_NAME,
            expected_service_instance_id=INSTANCE_ID,
            expected_service_pid=4242,
        )


def test_sidecar_shutdown_requires_bearer_and_exact_live_identity_then_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    monkeypatch.setenv(SERVICE_INSTANCE_ID_ENV, INSTANCE_ID)
    monkeypatch.setattr(
        LocalSidecar,
        "run_context_triggers",
        lambda *_args, **_kwargs: {"status": "ok"},
    )
    server = sidecar_http.make_sidecar_server(
        "127.0.0.1",
        0,
        home,
        team,
        token="shutdown-secret",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    shutdown_call_threads: list[str] = []
    real_shutdown = server.shutdown

    def observed_shutdown() -> None:
        shutdown_call_threads.append(threading.current_thread().name)
        real_shutdown()

    server.shutdown = observed_shutdown  # type: ignore[method-assign]
    url = f"http://127.0.0.1:{server.server_port}{CONTROL_SHUTDOWN_PATH}"
    exact_request = shutdown_request_payload(
        service=SIDECAR_SERVICE_NAME,
        service_instance_id=INSTANCE_ID,
        service_pid=os.getpid(),
    )
    try:
        with pytest.raises(HTTPError) as bearer_error:
            post_json(url, exact_request, timeout=2)
        assert bearer_error.value.code == 401

        for invalid_request in (
            {**exact_request, "service_instance_id": "W" * 43},
            {**exact_request, "service_pid": os.getpid() + 1},
            {**exact_request, "legacy_fallback": True},
        ):
            with pytest.raises(HTTPError) as request_error:
                post_json(
                    url,
                    invalid_request,
                    token="shutdown-secret",
                    timeout=2,
                )
            assert request_error.value.code == 400
            assert thread.is_alive()

        response = post_json(
            url,
            exact_request,
            token="shutdown-secret",
            timeout=2,
        )
        assert response == shutdown_response_payload(
            service=SIDECAR_SERVICE_NAME,
            service_instance_id=INSTANCE_ID,
            service_pid=os.getpid(),
        )
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert shutdown_call_threads == [
            "shared-context-sidecar-control-shutdown"
        ]
    finally:
        if thread.is_alive():
            server.shutdown()
            thread.join(timeout=3)
        server.server_close()

    assert all(not worker.is_alive() for worker in server.owned_worker_threads)
    owner_path = service_owner_lock_path(
        ContextPaths(home, team),
        "sidecar",
    )
    replacement_owner = ProcessFileLock(owner_path)
    replacement_owner.acquire(timeout=0.0)
    replacement_owner.release()


def test_sidecar_failed_shutdown_reports_blocked_and_same_identity_can_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    monkeypatch.setenv(SERVICE_INSTANCE_ID_ENV, INSTANCE_ID)
    monkeypatch.setattr(
        LocalSidecar,
        "run_context_triggers",
        lambda *_args, **_kwargs: {"status": "ok"},
    )
    server = sidecar_http.make_sidecar_server(
        "127.0.0.1",
        0,
        home,
        team,
        token="shutdown-retry-secret",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ingress = server.hook_ingress
    assert ingress is not None
    retry_redactions = ingress.governance_store.retry_pending_redactions
    attempts = 0
    allow_checkpoint = False

    def checkpoint_once_busy() -> dict[str, int | str]:
        nonlocal attempts, allow_checkpoint
        attempts += 1
        if not allow_checkpoint:
            raise RuntimeError("sqlite_secure_checkpoint_busy")
        return retry_redactions()

    monkeypatch.setattr(
        ingress.governance_store,
        "retry_pending_redactions",
        checkpoint_once_busy,
    )
    base_url = f"http://127.0.0.1:{server.server_port}"
    request = shutdown_request_payload(
        service=SIDECAR_SERVICE_NAME,
        service_instance_id=INSTANCE_ID,
        service_pid=os.getpid(),
    )
    owner_path = service_owner_lock_path(ContextPaths(home, team), "sidecar")
    contender = ProcessFileLock(owner_path)
    try:
        with pytest.raises(HTTPError) as blocked_shutdown:
            post_json(
                f"{base_url}{CONTROL_SHUTDOWN_PATH}",
                request,
                token="shutdown-retry-secret",
                timeout=2,
            )
        assert blocked_shutdown.value.code == 500
        assert thread.is_alive()

        health = get_json(
            f"{base_url}/health",
            token="shutdown-retry-secret",
            timeout=2,
        )
        status = get_json(
            f"{base_url}/assist/status",
            token="shutdown-retry-secret",
            timeout=2,
        )
        assert health["status"] == "error"
        assert health["assist_hook_runtime"]["status"] == "blocked"
        assert health["assist_hook_runtime"]["accepting_new_hooks"] is False
        assert status["status"] == "blocked"
        assert status["governance"]["status"] == "blocked"
        assert status["governance"]["accepting_new_hooks"] is False
        with pytest.raises(TimeoutError, match="lock timeout"):
            contender.acquire(timeout=0.0)

        allow_checkpoint = True
        response = post_json(
            f"{base_url}{CONTROL_SHUTDOWN_PATH}",
            request,
            token="shutdown-retry-secret",
            timeout=2,
        )
        assert response == shutdown_response_payload(
            service=SIDECAR_SERVICE_NAME,
            service_instance_id=INSTANCE_ID,
            service_pid=os.getpid(),
        )
        assert attempts >= 2
        thread.join(timeout=3)
        assert not thread.is_alive()
        with pytest.raises(TimeoutError, match="lock timeout"):
            contender.acquire(timeout=0.0)
    finally:
        if thread.is_alive():
            server.shutdown()
            thread.join(timeout=3)
        server.server_close()

    contender.acquire(timeout=0.0)
    contender.release()


def test_broker_shutdown_needs_no_endpoint_principal_and_exits_server_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SERVICE_INSTANCE_ID_ENV, INSTANCE_ID)
    server = broker_http.make_broker_server(
        "127.0.0.1",
        0,
        tmp_path / "team",
        token="broker-shutdown-secret",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}{CONTROL_SHUTDOWN_PATH}"
    request = shutdown_request_payload(
        service=BROKER_SERVICE_NAME,
        service_instance_id=INSTANCE_ID,
        service_pid=os.getpid(),
    )
    try:
        with pytest.raises(HTTPError) as bearer_error:
            post_json(url, request, timeout=2)
        assert bearer_error.value.code == 401
        assert thread.is_alive()

        # Bearer auth is sufficient for this local process-control endpoint;
        # owner endpoint principal headers are deliberately not required.
        response = post_json(
            url,
            request,
            token="broker-shutdown-secret",
            timeout=2,
        )
        assert response == shutdown_response_payload(
            service=BROKER_SERVICE_NAME,
            service_instance_id=INSTANCE_ID,
            service_pid=os.getpid(),
        )
        thread.join(timeout=3)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            server.shutdown()
            thread.join(timeout=3)
        server.server_close()


@pytest.mark.parametrize(
    ("module", "factory_name", "argv"),
    [
        (broker_http, "make_broker_server", ["--port", "0"]),
        (sidecar_http, "make_sidecar_server", ["--port", "0"]),
    ],
)
def test_service_main_always_closes_server_after_loop_returns(
    monkeypatch: pytest.MonkeyPatch,
    module: object,
    factory_name: str,
    argv: list[str],
) -> None:
    calls: list[str] = []

    class FakeServer:
        def serve_forever(self) -> None:
            calls.append("serve_forever")

        def server_close(self) -> None:
            calls.append("server_close")

    monkeypatch.setattr(module, factory_name, lambda *_args, **_kwargs: FakeServer())

    assert module.main(argv) == 0
    assert calls == ["serve_forever", "server_close"]
