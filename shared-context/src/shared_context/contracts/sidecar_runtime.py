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
from .generated_read import (
    CANONICAL_GENERATED_EXACT_READ_RESPONSE_VERSION,
)
from .handbook import (
    LOCAL_USER_HANDBOOK_INDEX_VERSION,
    USER_HANDBOOK_READ_SELECTOR_VERSION,
)
from .service_control import (
    SERVICE_SHUTDOWN_REQUEST_SCHEMA,
    SERVICE_SHUTDOWN_RESPONSE_SCHEMA,
)


SIDECAR_SERVICE_NAME = "shared-context-sidecar"
SIDECAR_SERVICE_CONTRACT = "shared_context_sidecar_http.v1"
SIDECAR_BUILD_CONTRACT = "shared_context_v4_md_first.v1"

# The health contract is deliberately explicit.  A listening TCP port or the
# package version alone is not enough to prove that the running Sidecar can
# read the current, clean-cutover local data planes.
SIDECAR_SCHEMA_VERSIONS: dict[str, str] = {
    "local_artifact_registry": "local_artifact_registry.v11",
    "conversation_governance": "conversation_governance.v8",
    "conversation_inbox": "conversation_inbox.v3",
    "playbooks_local": "playbooks_local.v1",
    "user_distillation": "user_distillation.v17",
    "route_semantic_leases": "route_semantic_leases.v2",
    "user_handbook_read_selector": USER_HANDBOOK_READ_SELECTOR_VERSION,
    "local_user_handbook": LOCAL_USER_HANDBOOK_INDEX_VERSION,
    "context_events": "context_events.v1",
    "context_event_outbox": "context_event_outbox.v1",
    "workspace_record": "workspace_record.v2",
    "window_activity": "window_activity.v11",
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
    "work_intent": "work_intent.v1",
    "public_project_work_progress": "public_project_work_progress_local.v1",
    "assist_runtime": "assist_runtime_local.v14",
    "assist_task_aggregate": "assist_task_aggregate.v8",
    "assist_evidence_binding": "assist_evidence_binding.v6",
    "assist_evidence_subject_coverage": "assist_evidence_subject_coverage.v2",
    "assist_binding_applicability_scope": "assist_binding_applicability_scope.v2",
    "assist_binding_source_applicability": "assist_binding_source_applicability.v1",
    "assist_context_lease": "assist_context_lease.v5",
    "hook_governance_ingress": "hook_governance_ingress.v5",
    "assist_composer_source_authority": "assist_composer_source_authority.v3",
    "assist_catalog_composition_store": "assist_catalog_composition_store.v3",
    "assist_native_hook_wire": "assist_native_hook_wire.v1",
    "assist_native_hook_wire_result": "assist_native_hook_wire_result.v1",
    "assist_host_capability": "assist_host_capability.v2",
    "assist_checkpoint": "assist_checkpoint.v6",
    "assist_team_method_focus": "assist_team_method_focus.v3",
    "assist_required_subject": "assist_required_subject.v1",
    "assist_checkpoint_result": "assist_checkpoint_result.v5",
    "assist_interaction_guidance": "assist_interaction_guidance.v1",
    "assist_task_attention_command": "assist_task_attention_command.v1",
    "assist_task_attention_result": "assist_task_attention_result.v1",
    "assist_work_catalog_source_collection": (
        "assist_work_catalog_source_collection.v1"
    ),
    "assist_work_catalog_source_collection_result": (
        "assist_work_catalog_source_collection_result.v1"
    ),
    "assist_work_catalog_composition": "assist_work_catalog_composition.v1",
    "assist_work_catalog_composition_result": (
        "assist_work_catalog_composition_result.v2"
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
