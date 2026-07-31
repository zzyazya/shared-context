from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetAuthorizationError,
    GeneratedAssetConflictError,
    GeneratedAssetValidationError,
)
from shared_context.central.user_control import UserKnowledgeControlPlane
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialRegistry,
    GovernedScopeDirectory,
    GovernanceAuthorizationError,
    GovernanceConflictError,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text
from helpers import NoArtifactOwnerControl


def control_harness(
    root: Path,
) -> tuple[
    UserKnowledgeControlPlane,
    CentralGeneratedAssetRepository,
    AuthenticatedPrincipal,
]:
    paths = ContextPaths(root / "local", root / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    control = UserKnowledgeControlPlane(
        paths,
        generated_repository=repository,
        scope_directory=directory,
        endpoint_credentials=EndpointCredentialRegistry(paths),
        artifact_control=NoArtifactOwnerControl(),
    )
    principal = AuthenticatedPrincipal("gz1001", "device-a", "team-a")
    return control, repository, principal


def confirm_intent(command_id: str) -> dict[str, Any]:
    return {
        "command_id": command_id,
        "operation": "confirm",
        "target_resource_ref": {
            "identity_kind": "canonical_generated_asset",
            "canonical_resource_id": "canonical-a",
        },
        "expected_revision": 1,
        "expected_content_hash": sha256_text("canonical-a"),
        "expected_head_generation": 1,
        "expected_lifecycle_epoch": 1,
    }


@pytest.mark.parametrize(
    ("case_id", "action", "mutate", "error"),
    [
        (
            "bind-missing-strategy",
            "bind",
            lambda value: value.pop("content_strategy"),
            "component_control_fields_required:content_strategy",
        ),
        (
            "bind-access-field",
            "bind",
            lambda value: value.update({"access_action": "grant"}),
            "component_control_fields_invalid:access_action",
        ),
        (
            "grant-missing-action",
            "grant",
            lambda value: value.pop("access_action"),
            "component_access_action_required",
        ),
        (
            "grant-missing-operations",
            "grant",
            lambda value: value.pop("read_operations"),
            "component_control_fields_required:read_operations",
        ),
        (
            "grant-operation-expansion",
            "grant",
            lambda value: value.update(
                {"read_operations": ["summary", "admin"]}
            ),
            "component_access_operations_invalid",
        ),
        (
            "withdraw-grant-only-field",
            "withdraw",
            lambda value: value.update({"read_operations": ["full_text"]}),
            "component_control_fields_invalid:read_operations",
        ),
    ],
)
def test_central_component_control_schema_fails_before_command_persistence(
    tmp_path: Path,
    case_id: str,
    action: str,
    mutate,
    error: str,
) -> None:
    control, repository, principal = control_harness(tmp_path / case_id)
    common = {
        "component_ref_id": "component-a",
        "canonical_artifact_resource_id": "artifact-a",
        "canonical_artifact_view_id": "view-a",
        "canonical_artifact_view_revision": 1,
        "route_scope": "user_distillation",
        "governed_scope_ref": "scope-owner-a",
        "expected_canonical_artifact_record_revision": 1,
        "expected_full_content_digest": sha256_text("artifact-a"),
    }
    if action == "bind":
        component_control = {
            **common,
            "expected_component_contract_hash": sha256_text("contract-a"),
            "content_strategy": "owner_read_through",
        }
        operation = "bind_component"
    elif action == "grant":
        component_control = {
            **common,
            "access_action": "grant",
            "read_operations": ["summary"],
            "expected_grant_id": "",
            "expected_grant_revision": 0,
            "initiating_source_binding_id": "source-binding-a",
            "initiating_endpoint_installation": {
                "grant_id": "grant-a",
                "grant_revision": 1,
                "canonical_resource_id": "artifact-a",
                "canonical_view_id": "view-a",
                "canonical_view_revision": 1,
                "artifact_view_id": "artifact-view-a",
                "artifact_view_revision": 1,
                "route_scope": "user_distillation",
                "governed_scope_ref": "scope-owner-a",
                "source_binding_id": "source-binding-a",
                "source_binding_revision": 1,
                "local_artifact_id": "local-artifact-a",
                "local_binding_id": "local-binding-a",
                "local_record_revision": 1,
                "full_content_digest": sha256_text("artifact-a"),
                "scope_ref": "scope-project-a",
                "acl_version": 1,
                "scope_lifecycle_epoch": 1,
                "operations": ["summary"],
                "directive_digest": sha256_text("directive-a"),
                "installation_state": "prepared",
                "installation_proof_digest": sha256_text("proof-a"),
            },
        }
        operation = "grant_component_access"
    else:
        component_control = {
            **common,
            "access_action": "withdraw",
            "expected_grant_id": "grant-a",
            "expected_grant_revision": 1,
        }
        operation = "grant_component_access"
    mutate(component_control)
    intent = {
        "command_id": f"invalid-{case_id}",
        "operation": operation,
        "target_resource_ref": {
            "identity_kind": "canonical_generated_asset",
            "canonical_resource_id": "playbook-a",
        },
        "expected_revision": 1,
        "expected_content_hash": sha256_text("playbook-a"),
        "component_control": component_control,
    }
    if operation == "bind_component":
        intent.update(
            {
                "expected_head_generation": 1,
                "expected_lifecycle_epoch": 1,
            }
        )
    else:
        intent.update(
            {
                "scope_ref": "scope-project-a",
                "expected_acl_version": 1,
                "expected_scope_lifecycle_epoch": 1,
            }
        )

    with pytest.raises(ValueError, match=error):
        control.submit(principal, intent)
    assert control.get_command(principal, intent["command_id"]) is None
    assert repository._catalog("user_distillation")["high_watermark"] == 0


@pytest.mark.parametrize(
    ("case_id", "error", "outcome"),
    [
        pytest.param(
            "generated-conflict",
            GeneratedAssetConflictError("canonical_head_generation_conflict"),
            "review_required",
            id="generated conflict requires review",
        ),
        pytest.param(
            "governance-conflict",
            GovernanceConflictError("governed_scope_acl_stale"),
            "review_required",
            id="governance conflict requires review",
        ),
        pytest.param(
            "database-conflict",
            sqlite3.IntegrityError("control_cas_conflict"),
            "review_required",
            id="database integrity conflict requires review",
        ),
        pytest.param(
            "generated-auth",
            GeneratedAssetAuthorizationError("generated_control_owner_required"),
            "rejected",
            id="generated authorization is rejected",
        ),
        pytest.param(
            "governance-auth",
            GovernanceAuthorizationError("scope_membership_required"),
            "rejected",
            id="governance authorization is rejected",
        ),
        pytest.param(
            "validation",
            GeneratedAssetValidationError("generated_control_exact_revision_required"),
            "rejected",
            id="validation is rejected",
        ),
        pytest.param(
            "not-found",
            FileNotFoundError("canonical_generated_asset_not_found"),
            "rejected",
            id="not found is rejected",
        ),
        pytest.param(
            "program-error",
            RuntimeError("unexpected_program_failure"),
            "rejected",
            id="unknown program error is rejected",
        ),
    ],
)
def test_owner_command_failures_are_terminalized_by_error_type(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    error: Exception,
    outcome: str,
) -> None:
    control, repository, principal = control_harness(tmp_path / case_id)
    intent = confirm_intent(f"command-{case_id}")

    def fail_control(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise error

    monkeypatch.setattr(
        control,
        "_owned_user_canonical_manifest",
        lambda *_args, **_kwargs: {"route_scope": "user_distillation"},
    )
    monkeypatch.setattr(repository, "apply_control_transition", fail_control)
    receipt = control.submit(principal, intent)

    assert receipt["outcome"] == outcome
    assert receipt["reason"] == str(error)
    assert control.get_command(principal, intent["command_id"]) == receipt
    assert control.submit(principal, intent) == receipt


def test_temporary_storage_failure_stays_retryable_until_retry_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control, repository, principal = control_harness(tmp_path / "retryable")
    intent = confirm_intent("command-temporary-storage")

    def unavailable(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise OSError("central storage temporarily unavailable")

    monkeypatch.setattr(
        control,
        "_owned_user_canonical_manifest",
        lambda *_args, **_kwargs: {"route_scope": "user_distillation"},
    )
    monkeypatch.setattr(repository, "apply_control_transition", unavailable)
    status = control.submit(principal, intent)

    assert status["phase"] == "retryable"
    assert status["reason"] == "OSError:central storage temporarily unavailable"
    assert "outcome" not in status

    monkeypatch.setattr(
        repository,
        "apply_control_transition",
        lambda *_args, **_kwargs: {"outcome": "completed", "change_feed_cursor": 7},
    )
    receipt = control.retry(principal, intent["command_id"])

    assert receipt["outcome"] == "completed"
    assert receipt["change_feed_cursor"] == 7
    assert control.submit(principal, intent) == receipt
