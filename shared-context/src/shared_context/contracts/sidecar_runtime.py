from __future__ import annotations

from typing import Any, Mapping

from ..version import __version__
from .design_member import DESIGN_MEMBER_READ_CONTRACT_VERSION
from .generated_read import (
    CANONICAL_GENERATED_EXACT_READ_RESPONSE_VERSION,
)
from .handbook import (
    LOCAL_USER_HANDBOOK_INDEX_VERSION,
    USER_HANDBOOK_READ_SELECTOR_VERSION,
)


SIDECAR_SERVICE_NAME = "shared-context-sidecar"
SIDECAR_SERVICE_CONTRACT = "shared_context_sidecar_http.v1"
SIDECAR_BUILD_CONTRACT = "shared_context_clean_cutover.v2"

# The health contract is deliberately explicit.  A listening TCP port or the
# package version alone is not enough to prove that the running Sidecar can
# read the current, clean-cutover local data planes.
SIDECAR_SCHEMA_VERSIONS: dict[str, str] = {
    "local_artifact_registry": "local_artifact_registry.v11",
    "conversation_governance": "conversation_governance.v7",
    "conversation_inbox": "conversation_inbox.v3",
    "user_distillation": "user_distillation.v16",
    "user_handbook_read_selector": USER_HANDBOOK_READ_SELECTOR_VERSION,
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
    "endpoint_llm_budget": "endpoint_llm_budget.v3",
    "design_artifact_members": "design_artifact_members.v2",
    "event_admission": "event_admission.v1",
    "owner_read_capability": "owner_read_capability.v3",
    "authenticated_endpoints": "authenticated_endpoints.v3",
    "user_owner_sync": "user_owner_sync.v1",
}


def sidecar_build_contract_payload() -> dict[str, Any]:
    return {
        "service": SIDECAR_SERVICE_NAME,
        "service_contract": SIDECAR_SERVICE_CONTRACT,
        "build_contract": SIDECAR_BUILD_CONTRACT,
        "package_version": __version__,
        "schema_versions": dict(SIDECAR_SCHEMA_VERSIONS),
    }


def sidecar_contract_mismatches(payload: Mapping[str, Any]) -> list[str]:
    expected = sidecar_build_contract_payload()
    mismatches: list[str] = []
    for field in (
        "service",
        "service_contract",
        "build_contract",
        "package_version",
    ):
        if payload.get(field) != expected[field]:
            mismatches.append(field)
    supplied_schemas = payload.get("schema_versions")
    if not isinstance(supplied_schemas, Mapping):
        mismatches.append("schema_versions")
        return mismatches
    supplied_schema_map = dict(supplied_schemas)
    for name in sorted(set(SIDECAR_SCHEMA_VERSIONS) | set(supplied_schema_map)):
        if (
            name not in SIDECAR_SCHEMA_VERSIONS
            or name not in supplied_schema_map
            or supplied_schema_map[name] != SIDECAR_SCHEMA_VERSIONS[name]
        ):
            mismatches.append(f"schema_versions.{name}")
    return mismatches


__all__ = [
    "SIDECAR_BUILD_CONTRACT",
    "SIDECAR_SCHEMA_VERSIONS",
    "SIDECAR_SERVICE_CONTRACT",
    "SIDECAR_SERVICE_NAME",
    "sidecar_build_contract_payload",
    "sidecar_contract_mismatches",
]
