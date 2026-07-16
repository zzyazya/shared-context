from __future__ import annotations

from dataclasses import fields
from typing import Any

from .models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Device,
    Identity,
    MAINTENANCE_JOB_SCHEMA_VERSION,
    MaintenanceJob,
    ProjectMaintainer,
    ProjectRecord,
    ReadResult,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
    WorkspaceRecord,
)


def dataclass_from_dict(cls, data: dict[str, Any]):
    allowed = {field.name for field in fields(cls)}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(
            f"{cls.__name__}_unknown_fields:{','.join(unknown)}"
        )
    return cls(**data)


def manifest_from_dict(data: dict[str, Any]) -> ResourceManifest:
    copied = dict(data)
    copied["source"] = ResourceSource(**copied.get("source", {}))
    copied["content_strategy"] = ContentStrategy(**copied.get("content_strategy", {}))
    copied["access"] = AccessPolicy(**copied.get("access", {}))
    copied["content_index"] = ContentIndex(**copied.get("content_index", {}))
    copied["quality"] = ResourceQuality(**copied.get("quality", {}))
    return ResourceManifest(**copied)


def identity_from_dict(data: dict[str, Any]) -> Identity:
    return dataclass_from_dict(Identity, data)


def device_from_dict(data: dict[str, Any]) -> Device:
    return dataclass_from_dict(Device, data)


def workspace_from_dict(data: dict[str, Any]) -> WorkspaceRecord:
    return dataclass_from_dict(WorkspaceRecord, data)


def maintainer_from_dict(data: dict[str, Any]) -> ProjectMaintainer:
    return dataclass_from_dict(ProjectMaintainer, data)


def project_from_dict(data: dict[str, Any]) -> ProjectRecord:
    allowed = {field.name for field in fields(ProjectRecord)}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(
            f"ProjectRecord_unknown_fields:{','.join(unknown)}"
        )
    copied = dict(data)
    copied["maintainers"] = [maintainer_from_dict(item) for item in copied.get("maintainers", [])]
    return ProjectRecord(**copied)


def maintenance_job_from_dict(data: dict[str, Any]) -> MaintenanceJob:
    allowed = {field.name for field in fields(MaintenanceJob)}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(
            f"MaintenanceJob_unknown_fields:{','.join(unknown)}"
        )
    missing = sorted(allowed - set(data))
    if missing:
        raise ValueError(
            f"MaintenanceJob_required_fields_missing:{','.join(missing)}"
        )
    if data.get("schema_version") != MAINTENANCE_JOB_SCHEMA_VERSION:
        raise ValueError("MaintenanceJob_schema_version_reset_required")
    if (
        isinstance(data.get("attempt_count"), bool)
        or not isinstance(data.get("attempt_count"), int)
        or int(data["attempt_count"]) < 0
    ):
        raise ValueError("MaintenanceJob_attempt_count_invalid")
    if (
        isinstance(data.get("retry_after_epoch"), bool)
        or not isinstance(data.get("retry_after_epoch"), int)
        or int(data["retry_after_epoch"]) < 0
    ):
        raise ValueError("MaintenanceJob_retry_after_epoch_invalid")
    return MaintenanceJob(**data)


def read_result_from_dict(
    data: dict[str, Any],
    *,
    expected_resource_id: str = "",
) -> ReadResult:
    allowed_fields = {field.name for field in fields(ReadResult)}
    unknown = sorted(set(data) - allowed_fields)
    if unknown:
        raise ValueError(
            f"ReadResult_unknown_fields:{','.join(unknown)}"
        )
    allowed_status = {
        "readable_now",
        "summary_only",
        "missing",
        "owner_offline",
        "needs_permission",
        "forbidden",
        "revoked",
        "stale",
        "invalid_request",
    }
    if "status" not in data:
        raise ValueError("read_result_status_required")
    status = data["status"]
    if status not in allowed_status:
        raise ValueError("read_result_status_invalid")
    resource_id = data.get("resource_id")
    if not isinstance(resource_id, str) or not resource_id:
        raise ValueError("read_result_resource_id_required")
    if expected_resource_id and resource_id != expected_resource_id:
        raise ValueError("read_result_resource_id_mismatch")
    return ReadResult(
        status=status,
        resource_id=resource_id,
        content=data.get("content", ""),
        content_hash=data.get("content_hash", ""),
        loaded_mode=data.get("loaded_mode", ""),
        reason=data.get("reason", ""),
        source_boundary=data.get("source_boundary", ""),
    )
