from __future__ import annotations

from typing import Any, Mapping

from ..version import __version__
from .design_member import DESIGN_MEMBER_READ_CONTRACT_VERSION
from .generated_read import (
    CANONICAL_GENERATED_EXACT_READ_RESPONSE_VERSION,
)
from .handbook import (
    CENTRAL_USER_HANDBOOK_INDEX_VERSION,
    USER_HANDBOOK_READ_SELECTOR_VERSION,
)


BROKER_SERVICE_NAME = "shared-context-broker"
BROKER_SERVICE_CONTRACT = "shared_context_broker_http.v1"
BROKER_BUILD_CONTRACT = "shared_context_clean_cutover.v2"
BROKER_LLM_DOCTOR_CONTRACT = "central_llm_doctor.v1"

# These are the contracts a Sidecar from this build can safely speak.  The
# Broker publishes the same map from /health so an old, still-running process
# cannot look healthy merely because its TCP port answers.
BROKER_SCHEMA_VERSIONS: dict[str, str] = {
    "generic_search": "central_search.v9",
    "artifact_registry": "central_artifact_registry.v13",
    "generated_search": "generated_route_search.v9",
    "user_handbook": CENTRAL_USER_HANDBOOK_INDEX_VERSION,
    "user_handbook_read_selector": USER_HANDBOOK_READ_SELECTOR_VERSION,
    "user_inspect": "central_user_inspect.v1",
    "user_knowledge_canonical": "user_knowledge_canonical_maintenance.v3",
    "maintenance_job": "central_maintenance_job.v2",
    "exact_resource_selector": "exact_resource_selector.v1",
    "design_member_read": DESIGN_MEMBER_READ_CONTRACT_VERSION,
    "canonical_generated_exact_read_response": (
        CANONICAL_GENERATED_EXACT_READ_RESPONSE_VERSION
    ),
    "design_artifact_members": "design_artifact_members.v2",
    "owner_read_capability": "owner_read_capability.v3",
    "authenticated_endpoints": "authenticated_endpoints.v3",
    "user_owner_sync": "user_owner_sync.v1",
    "central_steward": "central_steward.v2",
}

BROKER_HEALTH_HTTP_TIMEOUT_SECONDS = 1.5
BROKER_LLM_DOCTOR_STATIC_HTTP_TIMEOUT_SECONDS = 3.0
BROKER_LLM_DOCTOR_PROVIDER_TIMEOUT_SECONDS = 15.0
BROKER_LLM_DOCTOR_LIVE_HTTP_TIMEOUT_SECONDS = (
    BROKER_LLM_DOCTOR_PROVIDER_TIMEOUT_SECONDS + 3.0
)


def broker_build_contract_payload() -> dict[str, Any]:
    return {
        "service": BROKER_SERVICE_NAME,
        "service_contract": BROKER_SERVICE_CONTRACT,
        "build_contract": BROKER_BUILD_CONTRACT,
        "package_version": __version__,
        "schema_versions": dict(BROKER_SCHEMA_VERSIONS),
    }


def broker_contract_mismatches(payload: Mapping[str, Any]) -> list[str]:
    expected = broker_build_contract_payload()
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
    for name in sorted(set(BROKER_SCHEMA_VERSIONS) | set(supplied_schema_map)):
        if (
            name not in BROKER_SCHEMA_VERSIONS
            or name not in supplied_schema_map
            or supplied_schema_map[name] != BROKER_SCHEMA_VERSIONS[name]
        ):
            mismatches.append(f"schema_versions.{name}")
    return mismatches


__all__ = [
    "BROKER_BUILD_CONTRACT",
    "BROKER_HEALTH_HTTP_TIMEOUT_SECONDS",
    "BROKER_LLM_DOCTOR_CONTRACT",
    "BROKER_LLM_DOCTOR_LIVE_HTTP_TIMEOUT_SECONDS",
    "BROKER_LLM_DOCTOR_PROVIDER_TIMEOUT_SECONDS",
    "BROKER_LLM_DOCTOR_STATIC_HTTP_TIMEOUT_SECONDS",
    "BROKER_SCHEMA_VERSIONS",
    "BROKER_SERVICE_CONTRACT",
    "BROKER_SERVICE_NAME",
    "broker_build_contract_payload",
    "broker_contract_mismatches",
]
