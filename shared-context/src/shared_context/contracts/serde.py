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
    for key in (
        "truncated",
        "source_complete",
        "content_complete",
        "at_source_end",
    ):
        if key in data and not isinstance(data[key], bool):
            raise ValueError(f"read_result_{key}_boolean_required")
    for key in (
        "start_line",
        "end_line",
        "total_lines",
        "next_start_line",
        "returned_bytes",
        "source_total_bytes",
    ):
        value = data.get(key, 0)
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
        ):
            raise ValueError(f"read_result_{key}_nonnegative_integer_required")
    if status == "readable_now" and data.get("loaded_mode") == "full_text":
        required_page_fields = {
            "truncated",
            "source_complete",
            "content_complete",
            "at_source_end",
            "start_line",
            "end_line",
            "total_lines",
            "next_start_line",
            "returned_bytes",
            "source_total_bytes",
        }
        missing = sorted(required_page_fields.difference(data))
        if missing:
            raise ValueError(
                "read_result_full_text_page_fields_required:"
                + ",".join(missing)
            )
        start_line = int(data["start_line"])
        end_line = int(data["end_line"])
        total_lines = int(data["total_lines"])
        next_start_line = int(data["next_start_line"])
        at_source_end = bool(data["at_source_end"])
        content_complete = bool(data["content_complete"])
        if (
            start_line < 1
            or end_line > total_lines
            or (at_source_end and next_start_line != 0)
            or (not at_source_end and next_start_line != end_line + 1)
            or content_complete != (start_line == 1 and at_source_end)
            or bool(data["truncated"]) == at_source_end
            or data["returned_bytes"]
            != len(str(data.get("content", "")).encode("utf-8"))
            or data["source_total_bytes"] < data["returned_bytes"]
        ):
            raise ValueError("read_result_full_text_page_contract_invalid")
    return ReadResult(
        status=status,
        resource_id=resource_id,
        content=data.get("content", ""),
        content_hash=data.get("content_hash", ""),
        loaded_mode=data.get("loaded_mode", ""),
        reason=data.get("reason", ""),
        source_boundary=data.get("source_boundary", ""),
        truncated=data.get("truncated", False),
        source_complete=data.get("source_complete", True),
        content_complete=data.get("content_complete", True),
        at_source_end=data.get("at_source_end", True),
        start_line=data.get("start_line", 0),
        end_line=data.get("end_line", 0),
        total_lines=data.get("total_lines", 0),
        next_start_line=data.get("next_start_line", 0),
        returned_bytes=data.get("returned_bytes", 0),
        source_total_bytes=data.get("source_total_bytes", 0),
    )
