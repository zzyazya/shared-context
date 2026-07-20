from __future__ import annotations

from pathlib import Path

import pytest

from shared_context.contracts.serde import (
    identity_from_dict,
    read_result_from_dict,
)
from shared_context.contracts.config import DEFAULT_CONFIG, merge_config
from shared_context.contracts.models import MaintenanceJob
from shared_context.contracts.utils import to_plain
from shared_context.central.generated_assets import (
    GeneratedAssetValidationError,
    generated_route_decision_from_mapping,
)
from shared_context.central.registry import (
    maintenance_job_from_dict,
    project_from_dict,
)
from shared_context.plugin.state import LocalState, workspace_from_dict
from shared_context.plugin.user_distillation.engine import (
    knowledge_card_from_dict,
)
from shared_context.plugin.user_distillation.admission import (
    sanitize_method_components,
    validate_admission_batch,
)
from shared_context.plugin.user_distillation.models import (
    normalize_scope_applications,
)


def test_shared_contract_models_reject_unknown_fields() -> None:
    with pytest.raises(ValueError, match="Identity_unknown_fields:legacy_id"):
        identity_from_dict(
            {
                "user_id": "gz1001",
                "local_device_id": "endpoint-a",
                "legacy_id": "removed",
            }
        )


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"status": "readable_now"}, "read_result_resource_id_required"),
        (
            {
                "status": "readable_now",
                "resource_id": "res-other",
            },
            "read_result_resource_id_mismatch",
        ),
        (
            {
                "status": "readable_now",
                "resource_id": "res-a",
                "legacy_locator": "removed",
            },
            "ReadResult_unknown_fields:legacy_locator",
        ),
    ],
)
def test_read_result_requires_closed_exact_response(
    payload: dict,
    reason: str,
) -> None:
    with pytest.raises(ValueError, match=reason):
        read_result_from_dict(
            payload,
            expected_resource_id="res-a",
        )


def test_full_text_read_result_requires_explicit_page_completeness() -> None:
    with pytest.raises(
        ValueError,
        match="read_result_full_text_page_fields_required",
    ):
        read_result_from_dict(
            {
                "status": "readable_now",
                "resource_id": "res-a",
                "content": "partial",
                "loaded_mode": "full_text",
            },
            expected_resource_id="res-a",
        )

    parsed = read_result_from_dict(
        {
            "status": "readable_now",
            "resource_id": "res-a",
            "content": "line one",
            "loaded_mode": "full_text",
            "truncated": True,
            "source_complete": True,
            "content_complete": False,
            "at_source_end": False,
            "start_line": 1,
            "end_line": 1,
            "total_lines": 2,
            "next_start_line": 2,
            "returned_bytes": len("line one".encode("utf-8")),
            "source_total_bytes": 18,
        },
        expected_resource_id="res-a",
    )
    assert parsed.content_complete is False
    assert parsed.next_start_line == 2


def test_local_state_rejects_removed_policy_fields(tmp_path: Path) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    value = state.store.read_json(state.paths.policies, {})
    value["personal_asset_discovery_enabled"] = True
    state.store.write_json(state.paths.policies, value)

    with pytest.raises(
        ValueError,
        match=(
            "LocalPolicies_unknown_fields:"
            "personal_asset_discovery_enabled"
        ),
    ):
        state.get_policies()


def test_workspace_record_requires_enable_generation_cutover() -> None:
    with pytest.raises(
        ValueError,
        match="WorkspaceRecord_required_fields_missing",
    ):
        workspace_from_dict(
            {
                "workspace_id": "workspace-a",
                "root_path": "D:/workspace-a",
                "display_name": "Workspace A",
            }
        )

    with pytest.raises(
        ValueError,
        match="WorkspaceRecord_schema_version_reset_required",
    ):
        workspace_from_dict(
            {
                "workspace_id": "workspace-a",
                "root_path": "D:/workspace-a",
                "display_name": "Workspace A",
                "schema_version": "workspace_record.v1",
                "enable_generation": 1,
                "enabled_at": "2026-07-20T00:00:00+00:00",
            }
        )


def test_central_persisted_models_reject_unknown_fields() -> None:
    with pytest.raises(
        ValueError,
        match="ProjectMaintainer_unknown_fields:legacy_role",
    ):
        project_from_dict(
            {
                "project_id": "project-a",
                "display_name": "Project A",
                "maintainers": [
                    {
                        "user_id": "gz1001",
                        "legacy_role": "owner",
                    }
                ],
            }
        )
    with pytest.raises(
        ValueError,
        match="MaintenanceJob_unknown_fields:legacy_payload",
    ):
        maintenance_job_from_dict(
            {
                "job_id": "job-a",
                "job_type": "refresh",
                "legacy_payload": {},
            }
        )
    current = to_plain(MaintenanceJob("job-current", "refresh"))
    old_shape = dict(current)
    old_shape.pop("retry_after_epoch")
    with pytest.raises(
        ValueError,
        match="MaintenanceJob_required_fields_missing:retry_after_epoch",
    ):
        maintenance_job_from_dict(old_shape)
    with pytest.raises(
        ValueError,
        match="MaintenanceJob_schema_version_reset_required",
    ):
        maintenance_job_from_dict(
            {**current, "schema_version": "central_maintenance_job.v1"}
        )


def test_generated_decision_and_user_models_reject_unknown_fields() -> None:
    with pytest.raises(
        GeneratedAssetValidationError,
        match="generated_route_decision_unknown_fields:redirect_target",
    ):
        generated_route_decision_from_mapping(
            {
                "route_decision_code": "new",
                "redirect_target": "removed",
            }
        )
    with pytest.raises(
        ValueError,
        match="KnowledgeCardDraft_unknown_fields:legacy_card_type",
    ):
        knowledge_card_from_dict({"legacy_card_type": "removed"})
    with pytest.raises(
        ValueError,
        match="ScopeApplication_unknown_fields:legacy_scope",
    ):
        normalize_scope_applications(
            [{"legacy_scope": "removed"}]
        )


def test_user_admission_rejects_removed_projection_digest_alias() -> None:
    with pytest.raises(
        ValueError,
        match="admission_projection_unknown_fields:projection_digest",
    ):
        validate_admission_batch(
            {"windows": [{}]},
            projections=[
                {
                    "projection_digest": "removed",
                    "text": "旧投影字段不能被接回。",
                }
            ],
            scope_candidates={},
        )


@pytest.mark.parametrize("removed_field", ["role", "required"])
def test_method_component_rejects_removed_field_aliases(
    removed_field: str,
) -> None:
    with pytest.raises(
        ValueError,
        match=f"method_component_unknown_fields:{removed_field}",
    ):
        sanitize_method_components([{removed_field: "removed"}])


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"legacy_mode": True}, "config_unknown_fields:legacy_mode"),
        (
            {"central": {"legacy_url": "http://removed"}},
            "config.central_unknown_fields:legacy_url",
        ),
        ({"version": 0}, "config_version_invalid"),
        (
            {"owner_endpoint": {"port": "8765"}},
            "config.owner_endpoint.port_type_invalid",
        ),
    ],
)
def test_runtime_config_is_closed_and_version_exact(
    override: dict,
    reason: str,
) -> None:
    with pytest.raises(ValueError, match=reason):
        merge_config(DEFAULT_CONFIG, override)
