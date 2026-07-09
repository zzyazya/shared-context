from __future__ import annotations

from typing import Any

from .models import ResourceManifest

RISK_SCORE_PENALTIES = {
    "sensitive_content_detected": 0.35,
    "permission_boundary_unclear": 0.3,
    "project_identity_required_for_project_view": 0.25,
    "conflict_with_existing_resource": 0.22,
    "stale_or_unverified": 0.18,
    "scope_requires_confirmation": 0.12,
    "duplicate_candidate": 0.1,
}

RISK_CONFIRMATION_FLAGS = {
    "sensitive_content_detected",
    "permission_boundary_unclear",
    "project_identity_required_for_project_view",
    "conflict_with_existing_resource",
    "scope_requires_confirmation",
}

FULL_READ_BLOCKING_RISK_FLAGS = {
    "sensitive_content_detected",
    "permission_boundary_unclear",
}

SNAPSHOT_BLOCKING_RISK_FLAGS = {
    "sensitive_content_detected",
    "permission_boundary_unclear",
    "stale_or_unverified",
}


def central_risk_flags(resource: ResourceManifest) -> list[str]:
    return string_list(resource.source.metadata.get("central_risk_flags"))


def risk_score_penalty(flags: list[str]) -> float:
    penalty = 0.0
    for flag in flags:
        penalty += RISK_SCORE_PENALTIES.get(flag, 0.08)
    return min(0.5, penalty)


def requires_confirmation_for_risks(flags: list[str]) -> bool:
    return any(flag in RISK_CONFIRMATION_FLAGS for flag in flags)


def blocks_full_read_for_risks(flags: list[str]) -> bool:
    return any(flag in FULL_READ_BLOCKING_RISK_FLAGS for flag in flags)


def blocks_snapshot_for_risks(flags: list[str]) -> bool:
    return any(flag in SNAPSHOT_BLOCKING_RISK_FLAGS for flag in flags)


def risk_reason(prefix: str, flags: list[str]) -> str:
    return f"{prefix}:{','.join(flags)}" if flags else prefix


def string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return [str(item) for item in value if str(item)]
    return [str(value)]
