from __future__ import annotations

import secrets
from typing import Any, Mapping

from .service_identity import normalize_service_instance_id


CONTROL_SHUTDOWN_PATH = "/control/shutdown"
SERVICE_SHUTDOWN_REQUEST_SCHEMA = "service_shutdown_request.v1"
SERVICE_SHUTDOWN_RESPONSE_SCHEMA = "service_shutdown_response.v1"

_REQUEST_FIELDS = frozenset(
    {
        "schema",
        "service",
        "service_instance_id",
        "service_pid",
    }
)
_RESPONSE_FIELDS = _REQUEST_FIELDS | {"status"}
_MAX_SIGNED_INTEGER = (1 << 63) - 1


def _require_exact_fields(
    payload: Mapping[str, Any],
    expected: frozenset[str],
    *,
    wire: str,
) -> None:
    supplied = set(payload)
    missing = sorted(expected - supplied)
    unknown = sorted(supplied - expected)
    if missing:
        raise ValueError(f"{wire}_fields_missing:{','.join(missing)}")
    if unknown:
        raise ValueError(f"{wire}_fields_unknown:{','.join(unknown)}")


def _require_service_pid(value: Any, *, wire: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{wire}_service_pid_invalid")
    if value <= 0 or value > _MAX_SIGNED_INTEGER:
        raise ValueError(f"{wire}_service_pid_invalid")
    return value


def _require_instance_id(value: Any, *, wire: str) -> str:
    normalized = normalize_service_instance_id(value)
    if not normalized or normalized != value:
        raise ValueError(f"{wire}_service_instance_id_invalid")
    return normalized


def shutdown_request_payload(
    *,
    service: str,
    service_instance_id: str,
    service_pid: int,
) -> dict[str, Any]:
    payload = {
        "schema": SERVICE_SHUTDOWN_REQUEST_SCHEMA,
        "service": service,
        "service_instance_id": service_instance_id,
        "service_pid": service_pid,
    }
    validate_shutdown_request(
        payload,
        expected_service=service,
        expected_service_instance_id=service_instance_id,
        expected_service_pid=service_pid,
    )
    return payload


def validate_shutdown_request(
    payload: Mapping[str, Any],
    *,
    expected_service: str,
    expected_service_instance_id: str,
    expected_service_pid: int,
) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("service_shutdown_request_object_required")
    _require_exact_fields(
        payload,
        _REQUEST_FIELDS,
        wire="service_shutdown_request",
    )
    if payload.get("schema") != SERVICE_SHUTDOWN_REQUEST_SCHEMA:
        raise ValueError("service_shutdown_request_schema_mismatch")
    service = str(payload.get("service", ""))
    if not service or service != expected_service:
        raise ValueError("service_shutdown_request_service_mismatch")
    instance_id = _require_instance_id(
        payload.get("service_instance_id"),
        wire="service_shutdown_request",
    )
    expected_instance_id = normalize_service_instance_id(
        expected_service_instance_id
    )
    if not expected_instance_id or not secrets.compare_digest(
        instance_id,
        expected_instance_id,
    ):
        raise ValueError(
            "service_shutdown_request_service_instance_id_mismatch"
        )
    service_pid = _require_service_pid(
        payload.get("service_pid"),
        wire="service_shutdown_request",
    )
    if (
        isinstance(expected_service_pid, bool)
        or service_pid != expected_service_pid
    ):
        raise ValueError("service_shutdown_request_service_pid_mismatch")
    return dict(payload)


def shutdown_response_payload(
    *,
    service: str,
    service_instance_id: str,
    service_pid: int,
) -> dict[str, Any]:
    payload = {
        "schema": SERVICE_SHUTDOWN_RESPONSE_SCHEMA,
        "status": "accepted",
        "service": service,
        "service_instance_id": service_instance_id,
        "service_pid": service_pid,
    }
    validate_shutdown_response(
        payload,
        expected_service=service,
        expected_service_instance_id=service_instance_id,
        expected_service_pid=service_pid,
    )
    return payload


def validate_shutdown_response(
    payload: Mapping[str, Any],
    *,
    expected_service: str,
    expected_service_instance_id: str,
    expected_service_pid: int,
) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("service_shutdown_response_object_required")
    _require_exact_fields(
        payload,
        _RESPONSE_FIELDS,
        wire="service_shutdown_response",
    )
    if payload.get("schema") != SERVICE_SHUTDOWN_RESPONSE_SCHEMA:
        raise ValueError("service_shutdown_response_schema_mismatch")
    if payload.get("status") != "accepted":
        raise ValueError("service_shutdown_response_status_mismatch")
    service = str(payload.get("service", ""))
    if not service or service != expected_service:
        raise ValueError("service_shutdown_response_service_mismatch")
    instance_id = _require_instance_id(
        payload.get("service_instance_id"),
        wire="service_shutdown_response",
    )
    expected_instance_id = normalize_service_instance_id(
        expected_service_instance_id
    )
    if not expected_instance_id or not secrets.compare_digest(
        instance_id,
        expected_instance_id,
    ):
        raise ValueError(
            "service_shutdown_response_service_instance_id_mismatch"
        )
    service_pid = _require_service_pid(
        payload.get("service_pid"),
        wire="service_shutdown_response",
    )
    if (
        isinstance(expected_service_pid, bool)
        or service_pid != expected_service_pid
    ):
        raise ValueError("service_shutdown_response_service_pid_mismatch")
    return dict(payload)


__all__ = [
    "CONTROL_SHUTDOWN_PATH",
    "SERVICE_SHUTDOWN_REQUEST_SCHEMA",
    "SERVICE_SHUTDOWN_RESPONSE_SCHEMA",
    "shutdown_request_payload",
    "shutdown_response_payload",
    "validate_shutdown_request",
    "validate_shutdown_response",
]
