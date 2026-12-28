from __future__ import annotations

from typing import Any, Mapping

from ..version import __version__
from .assist_public_work import (
    ASSIST_PUBLIC_PROJECT_WORK_DELTA_REQUEST_SCHEMA,
    ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA,
    PUBLIC_WORK_CONTINUATION_SCHEMA,
    WORK_VIEW_TOKEN_SCHEMA,
)
from .design_member import DESIGN_MEMBER_READ_CONTRACT_VERSION
from .design_subject_resolution import (
    DESIGN_SUBJECT_RESOLUTION_CONTRACT_VERSION,
)
from .generated_read import (
    CANONICAL_GENERATED_EXACT_READ_RESPONSE_VERSION,
)
from .handbook import (
    CENTRAL_USER_HANDBOOK_INDEX_VERSION,
    USER_HANDBOOK_READ_SELECTOR_VERSION,
)
from .service_control import (
    SERVICE_SHUTDOWN_REQUEST_SCHEMA,
    SERVICE_SHUTDOWN_RESPONSE_SCHEMA,
)


BROKER_SERVICE_NAME = "shared-context-broker"
BROKER_SERVICE_CONTRACT = "shared_context_broker_http.v1"
BROKER_BUILD_CONTRACT = "shared_context_v4_md_first.v1"
BROKER_LLM_DOCTOR_CONTRACT = "central_llm_doctor.v1"

# These are the contracts a Sidecar from this build can safely speak.  The
# Broker publishes the same map from /health so an old, still-running process
# cannot look healthy merely because its TCP port answers.
BROKER_SCHEMA_VERSIONS: dict[str, str] = {
    "generic_search": "central_search.v9",
    "artifact_registry": "central_artifact_registry.v13",
    "generated_search": "generated_route_search.v9",
    "playbooks_vault": "playbooks_vault.v1",
    "designs_vault": "designs_vault.v1",
    "plane_manager": "central_plane_manager.v1",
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
    "design_subject_resolution": (
        DESIGN_SUBJECT_RESOLUTION_CONTRACT_VERSION
    ),
    "owner_read_capability": "owner_read_capability.v3",
    "authenticated_endpoints": "authenticated_endpoints.v3",
    "user_owner_sync": "user_owner_sync.v1",
    "work_intent_handoff": "work_intent_handoff.v1",
    "central_steward": "central_steward.v2",
    "public_project_work_control": "public_project_work_control.v1",
    "public_project_work_index": "public_project_work_index.v1",
    "public_project_work_projection": "public_project_work_projection.v1",
    "public_project_work_catalog_transaction": (
        "public_project_work_catalog_transaction.v1"
    ),
    "public_project_work_contribution_command": (
        "public_project_work_contribution_command.v1"
    ),
    "public_project_work_verification_command": (
        "public_project_work_verification_command.v1"
    ),
    "public_project_work_participation_command": (
        "public_project_work_participation_command.v1"
    ),
    "public_project_work_application_receipt": (
        "public_project_work_application_receipt.v1"
    ),
    "public_project_work_participation_preview": (
        "public_project_work_participation_preview.v1"
    ),
    "public_project_work_catalog_proposal": (
        "public_project_work_catalog_proposal.v1"
    ),
    "public_project_work_selector": "public_project_work_selector.v1",
    "public_project_work_target_selector": (
        "public_project_work_target_selector.v1"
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

BROKER_HEALTH_HTTP_TIMEOUT_SECONDS = 1.5
BROKER_LLM_DOCTOR_STATIC_HTTP_TIMEOUT_SECONDS = 3.0
BROKER_LLM_DOCTOR_PROVIDER_TIMEOUT_SECONDS = 45.0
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
