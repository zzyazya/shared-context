from __future__ import annotations

import os
import re
import secrets


SERVICE_INSTANCE_ID_ENV = "SHARED_CONTEXT_SERVICE_INSTANCE_ID"
_SERVICE_INSTANCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


def new_service_instance_id() -> str:
    """Return one unguessable identity for exactly one launched process."""

    value = secrets.token_urlsafe(32)
    if _SERVICE_INSTANCE_ID_PATTERN.fullmatch(value) is None:
        raise RuntimeError("service_instance_id_generation_failed")
    return value


def normalize_service_instance_id(value: object) -> str:
    normalized = str(value or "").strip()
    if _SERVICE_INSTANCE_ID_PATTERN.fullmatch(normalized) is None:
        return ""
    return normalized


def service_instance_id_from_environment() -> str:
    return normalize_service_instance_id(
        os.environ.get(SERVICE_INSTANCE_ID_ENV, "")
    )


__all__ = [
    "SERVICE_INSTANCE_ID_ENV",
    "new_service_instance_id",
    "normalize_service_instance_id",
    "service_instance_id_from_environment",
]
