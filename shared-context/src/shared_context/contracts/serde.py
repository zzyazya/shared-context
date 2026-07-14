from __future__ import annotations

from dataclasses import fields
from typing import Any

from .models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Device,
    GeneratedContentRevision,
    Identity,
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
    return cls(**{key: value for key, value in data.items() if key in allowed})


def manifest_from_dict(data: dict[str, Any]) -> ResourceManifest:
    copied = dict(data)
    copied.pop("id", None)
    copied["source"] = ResourceSource(**copied.get("source", {}))
    copied["content_strategy"] = ContentStrategy(**copied.get("content_strategy", {}))
    copied["access"] = AccessPolicy(**copied.get("access", {}))
    copied["content_index"] = ContentIndex(**copied.get("content_index", {}))
    copied["quality"] = ResourceQuality(**copied.get("quality", {}))
    return ResourceManifest(**copied)


def generated_content_revision_from_dict(data: dict[str, Any]) -> GeneratedContentRevision:
    return dataclass_from_dict(GeneratedContentRevision, data)


def identity_from_dict(data: dict[str, Any]) -> Identity:
    return dataclass_from_dict(Identity, data)


def device_from_dict(data: dict[str, Any]) -> Device:
    return dataclass_from_dict(Device, data)


def workspace_from_dict(data: dict[str, Any]) -> WorkspaceRecord:
    return dataclass_from_dict(WorkspaceRecord, data)


def maintainer_from_dict(data: dict[str, Any]) -> ProjectMaintainer:
    return dataclass_from_dict(ProjectMaintainer, data)


def project_from_dict(data: dict[str, Any]) -> ProjectRecord:
    copied = {field.name: data[field.name] for field in fields(ProjectRecord) if field.name in data}
    copied["maintainers"] = [maintainer_from_dict(item) for item in copied.get("maintainers", [])]
    return ProjectRecord(**copied)


def maintenance_job_from_dict(data: dict[str, Any]) -> MaintenanceJob:
    return dataclass_from_dict(MaintenanceJob, data)


def read_result_from_dict(data: dict[str, Any], fallback_resource_id: str = "") -> ReadResult:
    allowed_status = {
        "readable_now",
        "summary_only",
        "missing",
        "owner_offline",
        "needs_permission",
        "forbidden",
        "revoked",
    }
    status = data.get("status", "missing")
    if status not in allowed_status:
        status = "missing"
    return ReadResult(
        status=status,
        resource_id=data.get("resource_id") or fallback_resource_id,
        content=data.get("content", ""),
        content_hash=data.get("content_hash", ""),
        loaded_mode=data.get("loaded_mode", ""),
        reason=data.get("reason", ""),
        source_boundary=data.get("source_boundary", ""),
    )
