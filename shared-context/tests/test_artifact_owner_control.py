from __future__ import annotations

from pathlib import Path

import pytest

from shared_context.central.artifact_registry import command_payload_hash
from shared_context.central.control_plane import CentralGovernanceControlPlane
from shared_context.central.generated_assets import GeneratedRouteDecision
from shared_context.contracts.artifact_access import (
    artifact_read_grant_directive_digest,
    artifact_read_grant_id,
    artifact_read_installation_proof_digest,
)
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeProjector,
)
from shared_context.contracts.models import ProjectMaintainer, ProjectRecord
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.generated_assets.proposals import proposal_payload_hash
from shared_context.plugin.artifact_registry import artifact_route_view_id
from shared_context.contracts.user_components import (
    canonical_component_contract_hash,
)


def owner() -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal("gz1001", "device-a", "team-a")


def create_playbook(
    control: CentralGovernanceControlPlane,
    principal: AuthenticatedPrincipal,
) -> tuple[str, dict, dict]:
    scope = control.scope_directory.resolve_owner_team_handbook_scope(principal)
    project_scope = control.scope_directory.get_governed_scope(
        GovernedScopeProjector.project_scope_ref("project-a")
    )
    assert project_scope is not None
    safety_hash = sha256_text("learning-method-safe-for-project-a")
    owner_team_safety_hash = sha256_text(
        "route3-team-handbook-scope.v1:"
        f"{principal.team_id}:{principal.user_id}"
    )
    component = {
        "component_ref_id": "component-learning-plan",
        "component_target": {
            "kind": "unresolved_contract_ref",
            "contract_ref": "component-contract-learning-plan",
        },
        "step_key": "plan",
        "component_slot_key": "learning-plan",
        "component_role": "学习计划模板",
        "component_kind": "template",
        "requiredness": "required",
        "purpose": "形成学习计划",
        "input_contract": "技术主题",
        "output_contract": "学习计划",
        "quality_contract": "包含实践与复盘",
        "substitution_contract": "可用满足同一契约的模板替代",
        "expected_canonical_artifact_record_revision": 0,
        "expected_full_content_digest": "",
        "content_strategy": "local_only",
        "binding_generation": 0,
    }
    content = "# 学习方法\n\n## 步骤\n先调研，再制定计划。\n\n## 质量门\n完成实践与复盘。\n"
    canonical_id = control.generated_repository.allocate_canonical_resource_id()
    proposal = {
        "proposal_id": "initial-playbook",
        "route_scope": "user_distillation",
        "local_resource_id": "local-playbook",
        "local_revision": 1,
        "local_content_hash": sha256_text(content),
        "proposed_content_body": content,
        "resource_type": "user_method_playbook",
        "owner_user_id": principal.user_id,
        "origin_endpoint_id": principal.endpoint_id,
        "canonical_resource_id": "",
        "base_canonical_revision": 0,
        "base_canonical_content_hash": "",
        "route_payload": {
            "schema_version": "user_knowledge_change.v2",
            "acl_partition": {
                "kind": "project",
                "scope_ref": scope.scope_ref,
                "acl_version": scope.acl_version,
                "lifecycle_epoch": scope.lifecycle_epoch,
                "access_principals": list(scope.access_principals),
            },
            "manifest": {
                "title": "学习方法",
                "summary": "先调研，再制定计划并实践复盘。",
                "person_specific_delta": "该用户习惯先完成横向调研，再用实践质量门验证学习结果。",
                "work_domain": "technology",
                "candidate_anchor": "learning method",
                "governed_scope_applications": [
                    {
                        "scope_ref": scope.scope_ref,
                        "scope_role": "primary",
                        "transfer_basis": "route_team_publication",
                        "safety_generalization_hash": owner_team_safety_hash,
                    },
                    {
                        "scope_ref": project_scope.scope_ref,
                        "scope_role": "applicable",
                        "transfer_basis": "explicit_owner_transfer",
                        "safety_generalization_hash": safety_hash,
                    },
                ],
                "future_use_questions": ["怎样学习一个新技术？"],
                "domain_tags": ["learning", "research"],
                "transferable_application_contexts": ["学习陌生技术"],
                "origin_examples": ["先调研，再制定计划并实践复盘"],
                "problem_types": ["learning"],
                "question_types": ["apply_method"],
                "confirmation_state": "inferred",
                "maintenance_state": "clean",
                "lifecycle_status": "active",
                "lifecycle_epoch": 1,
            },
            "candidate_match_keys": {
                "anchor": "learning method",
                "domain": "technology",
                "problem_types": ["learning"],
            },
            "change_kind": "create",
            "claim_basis": "explicit_owner_statement",
            "owner_action": "teach",
            "scope_application_attestations": [
                {
                    "scope_ref": scope.scope_ref,
                    "scope_role": "primary",
                    "transfer_basis": "route_team_publication",
                    "safety_generalization_hash": owner_team_safety_hash,
                    "expected_acl_version": scope.acl_version,
                    "observed_scope_lifecycle_epoch": scope.lifecycle_epoch,
                    "coverage_digest": sha256_text("coverage"),
                    "evidence_count": 1,
                    "evidence_mode": "explicit_owner_statement",
                },
                {
                    "scope_ref": project_scope.scope_ref,
                    "scope_role": "applicable",
                    "transfer_basis": "explicit_owner_transfer",
                    "safety_generalization_hash": safety_hash,
                    "expected_acl_version": project_scope.acl_version,
                    "observed_scope_lifecycle_epoch": project_scope.lifecycle_epoch,
                    "coverage_digest": sha256_text("coverage"),
                    "evidence_count": 1,
                    "evidence_mode": "explicit_owner_statement",
                },
            ],
            "coverage_digest": sha256_text("coverage"),
            "evidence_count": 1,
            "evidence_mode": "explicit_owner_statement",
            "relation_refs": [],
            "method_component_refs": [component],
        },
        "source_fingerprints": [sha256_text("coverage")],
        "governance_run_id": "initial-playbook",
        "submitted_at": "2026-07-14T10:00:00+08:00",
    }
    proposal["proposal_payload_hash"] = proposal_payload_hash(proposal)
    manifest = {
        **proposal["route_payload"]["manifest"],
        "method_component_refs": [component],
        "acl_partition": proposal["route_payload"]["acl_partition"],
    }
    receipt = control.generated_repository.commit_revision(
        principal,
        proposal,
        GeneratedRouteDecision(
            route_decision_code="owner_initial_playbook",
            engine_action="create_revision",
            canonical_resource_id=canonical_id,
            content=content,
            manifest=manifest,
            search_projection={},
            head_name="latest_shared",
            stale_base_action="conflict",
            reason="owner_created_playbook",
        ),
    )
    return canonical_id, component, receipt


def publish_component(
    control: CentralGovernanceControlPlane,
    principal: AuthenticatedPrincipal,
) -> dict:
    owner_scope = control.scope_directory.resolve_owner_private_scope(principal)
    artifact_view_id = artifact_route_view_id(
        "local-component",
        "user_distillation",
        owner_scope.scope_ref,
    )
    payload = {
        "operation": "publish_manifest",
        "local_artifact_id": "local-component",
        "local_binding_id": "local-binding",
        "local_record_revision": 2,
        "full_content_digest": "sha256:" + "a" * 64,
        "bytes_hashed": 10,
        "file_size": 10,
        "canonical_resource_id": "",
        "base_canonical_record_revision": 0,
        "base_canonical_content_digest": "",
        "principal_user_id": principal.user_id,
        "principal_endpoint_id": principal.endpoint_id,
        "visibility": "private",
        "scope_ref": "",
        "canonical_key": "learning-plan-component",
        "manifest": {
            "schema_version": "artifact_manifest.v1",
            "resource_type": "template",
            "route_scope": "user_distillation",
            "title": "Learning plan component",
            "description": "Independently governed method component.",
            "content_strategy": "owner_read_through",
            "route_claims": {
                "project_context_assets": {"claim_type": "project_reference"},
                "user_distillation": {"claim_type": "method_component_ref"},
            },
            "does_not_include_raw_text": True,
        },
        "read_operations": ["summary", "search", "line_range", "full_text"],
        "read_principals": [principal.user_id],
        "read_scopes": [owner_scope.scope_ref],
        "acl_version": owner_scope.acl_version,
        "scope_lifecycle_epoch": owner_scope.lifecycle_epoch,
        "artifact_view_id": artifact_view_id,
        "artifact_view_revision": 1,
        "route_scope": "user_distillation",
        "view_scope_ref": owner_scope.scope_ref,
    }
    artifact_principal = control.artifact_principal(principal)
    control.artifact_registry.submit_command(
        "publish-component",
        command_payload_hash(payload),
        "publish_manifest",
        payload,
        artifact_principal,
    )
    return control.artifact_registry.process_submitted_command(
        "publish-component",
        artifact_principal,
    )


def exact_component_control(published: dict) -> dict:
    return {
        "canonical_artifact_resource_id": published["canonical_resource_id"],
        "canonical_artifact_view_id": published["canonical_view_id"],
        "canonical_artifact_view_revision": published[
            "accepted_canonical_view_revision"
        ],
        "route_scope": published["route_scope"],
        "governed_scope_ref": published["view_scope_ref"],
        "expected_canonical_artifact_record_revision": published[
            "accepted_canonical_record_revision"
        ],
        "expected_full_content_digest": published[
            "accepted_full_content_digest"
        ],
    }


def test_artifact_owner_boundary_rejects_withdraw_permission_expansion_before_writes(
    tmp_path: Path,
) -> None:
    principal = owner()
    control = CentralGovernanceControlPlane(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    component_control = {
        "component_ref_id": "component-a",
        "canonical_artifact_resource_id": "artifact-a",
        "canonical_artifact_view_id": "view-a",
        "canonical_artifact_view_revision": 1,
        "route_scope": "user_distillation",
        "governed_scope_ref": "scope-owner-a",
        "expected_canonical_artifact_record_revision": 1,
        "expected_full_content_digest": sha256_text("artifact-a"),
        "access_action": "withdraw",
        "expected_grant_id": "grant-a",
        "expected_grant_revision": 1,
        "read_operations": ["full_text"],
    }

    with pytest.raises(
        ValueError,
        match="component_control_fields_invalid:read_operations",
    ):
        control.artifact_owner_control.apply_owner_operation(
            principal,
            "grant_component_access",
            {"component_control": component_control},
        )
    assert control.generated_repository._catalog("user_distillation")[
        "high_watermark"
    ] == 0


def installation_proof(
    published: dict,
    principal: AuthenticatedPrincipal,
    scope_ref: str,
    acl_version: int,
    lifecycle_epoch: int,
) -> dict:
    operations = ["summary", "full_text"]
    grant_id = artifact_read_grant_id(
        principal.user_id,
        published["canonical_resource_id"],
        published["canonical_view_id"],
        scope_ref,
    )
    digest = artifact_read_grant_directive_digest(
        grant_id=grant_id,
        grant_revision=1,
        canonical_resource_id=published["canonical_resource_id"],
        canonical_view_id=published["canonical_view_id"],
        canonical_view_revision=published[
            "accepted_canonical_view_revision"
        ],
        artifact_view_id=published["artifact_view_id"],
        expected_artifact_view_revision=published[
            "accepted_artifact_view_revision"
        ],
        route_scope=published["route_scope"],
        governed_scope_ref=published["view_scope_ref"],
        source_binding_id=published["source_binding_id"],
        owner_endpoint_id=principal.endpoint_id,
        scope_ref=scope_ref,
        acl_version=acl_version,
        scope_lifecycle_epoch=lifecycle_epoch,
        operations=operations,
        expected_source_binding_revision=published["binding_revision"],
        expected_local_record_revision=published[
            "accepted_local_record_revision"
        ],
        expected_full_content_digest=published[
            "accepted_full_content_digest"
        ],
    )
    proof = {
        "grant_id": grant_id,
        "grant_revision": 1,
        "canonical_resource_id": published["canonical_resource_id"],
        "canonical_view_id": published["canonical_view_id"],
        "canonical_view_revision": published[
            "accepted_canonical_view_revision"
        ],
        "artifact_view_id": published["artifact_view_id"],
        "artifact_view_revision": published[
            "accepted_artifact_view_revision"
        ],
        "route_scope": published["route_scope"],
        "governed_scope_ref": published["view_scope_ref"],
        "source_binding_id": published["source_binding_id"],
        "source_binding_revision": published["binding_revision"],
        "local_artifact_id": published["local_artifact_id"],
        "local_binding_id": published["local_binding_id"],
        "local_record_revision": published["accepted_local_record_revision"],
        "full_content_digest": published["accepted_full_content_digest"],
        "scope_ref": scope_ref,
        "acl_version": acl_version,
        "scope_lifecycle_epoch": lifecycle_epoch,
        "operations": sorted(operations),
        "directive_digest": digest,
        "installation_state": "prepared",
    }
    proof["installation_proof_digest"] = artifact_read_installation_proof_digest(
        proof
    )
    return proof


def test_bind_and_multi_scope_grant_are_deterministic_safe_and_withdraw_fail_closed(
    tmp_path: Path,
) -> None:
    principal = owner()
    project = ProjectRecord(
        project_id="project-a",
        display_name="Project A",
        maintainers=[ProjectMaintainer(user_id=principal.user_id)],
        member_user_ids=[principal.user_id, "gz2002"],
        created_by=principal.user_id,
        governance_state="public",
        access_principals=[f"team:{principal.team_id}"],
    )
    control = CentralGovernanceControlPlane(
        ContextPaths(tmp_path / "local", tmp_path / "team"),
        project_records=[project],
    )
    playbook_id, component, playbook_receipt = create_playbook(
        control,
        principal,
    )
    published = publish_component(control, principal)
    heads = control.generated_repository.get_heads(playbook_id)
    bind = control.user_control.submit(
        principal,
        {
            "command_id": "bind-component",
            "operation": "bind_component",
            "target_resource_ref": {
                "identity_kind": "canonical_generated_asset",
                "canonical_resource_id": playbook_id,
            },
            "expected_revision": 1,
            "expected_content_hash": playbook_receipt[
                "accepted_canonical_content_hash"
            ],
            "expected_head_generation": heads["generation"],
            "expected_lifecycle_epoch": 1,
            "component_control": {
                "component_ref_id": component["component_ref_id"],
                "expected_component_contract_hash": (
                    canonical_component_contract_hash(component)
                ),
                **exact_component_control(published),
                "content_strategy": "owner_read_through",
            },
        },
    )
    assert bind["outcome"] == "completed", bind
    assert bind["applied_revision"] == 2
    handbook_scope = control.scope_directory.resolve_owner_team_handbook_scope(
        principal
    )
    shared_heads = control.generated_repository.get_heads(playbook_id)[
        "latest_shared"
    ]
    assert len(shared_heads) == 1
    handbook_grant_id = next(iter(shared_heads))
    exact = control.generated_repository.read(
        principal,
        playbook_id,
        exact_revision=2,
        operation="full_text",
        scope_ref=handbook_scope.scope_ref,
        grant_id=handbook_grant_id,
    )
    assert published["canonical_resource_id"] not in exact["content"]
    assert published["accepted_full_content_digest"] not in exact["content"]
    revision = control.generated_repository.get_revision_metadata(playbook_id, 2)
    bound = revision["revision_manifest_snapshot"]["method_component_refs"][0]
    assert bound["component_target"]["canonical_artifact_resource_id"] == published[
        "canonical_resource_id"
    ]
    assert control.user_control.submit(
        principal,
        {
            "command_id": "bind-component",
            "operation": "bind_component",
            "target_resource_ref": {
                "identity_kind": "canonical_generated_asset",
                "canonical_resource_id": playbook_id,
            },
            "expected_revision": 1,
            "expected_content_hash": playbook_receipt[
                "accepted_canonical_content_hash"
            ],
            "expected_head_generation": heads["generation"],
            "expected_lifecycle_epoch": 1,
            "component_control": {
                "component_ref_id": component["component_ref_id"],
                "expected_component_contract_hash": canonical_component_contract_hash(
                    component
                ),
                **exact_component_control(published),
                "content_strategy": "owner_read_through",
            },
        },
    ) == bind

    scope = control.scope_directory.get_governed_scope(
        GovernedScopeProjector.project_scope_ref("project-a")
    )
    assert scope is not None
    proof = installation_proof(
        published,
        principal,
        scope.scope_ref,
        scope.acl_version,
        scope.lifecycle_epoch,
    )
    grant = control.user_control.submit(
        principal,
        {
            "command_id": "grant-component",
            "operation": "grant_component_access",
            "target_resource_ref": {
                "identity_kind": "canonical_generated_asset",
                "canonical_resource_id": playbook_id,
            },
            "expected_revision": 2,
            "expected_content_hash": bind["applied_content_hash"],
            "scope_ref": scope.scope_ref,
            "expected_acl_version": scope.acl_version,
            "expected_scope_lifecycle_epoch": scope.lifecycle_epoch,
            "component_control": {
                "component_ref_id": component["component_ref_id"],
                **exact_component_control(published),
                "access_action": "grant",
                "read_operations": ["summary", "full_text"],
                "expected_grant_id": "",
                "expected_grant_revision": 0,
                "initiating_source_binding_id": published["source_binding_id"],
                "initiating_endpoint_installation": proof,
            },
        },
    )
    assert grant["outcome"] == "completed"
    reader = control.artifact_principal(
        AuthenticatedPrincipal("gz2002", "device-reader", "team-a")
    )
    assert control.artifact_registry.select_current_read_binding(
        published["canonical_view_id"],
        reader,
        "full_text",
        expected_full_content_digest=published["accepted_full_content_digest"],
        expected_record_revision=published[
            "accepted_canonical_record_revision"
        ],
        expected_canonical_view_revision=published[
            "accepted_canonical_view_revision"
        ],
    ).allowed
    withdrawn = control.user_control.submit(
        principal,
        {
            "command_id": "withdraw-component",
            "operation": "grant_component_access",
            "target_resource_ref": {
                "identity_kind": "canonical_generated_asset",
                "canonical_resource_id": playbook_id,
            },
            "expected_revision": 2,
            "expected_content_hash": bind["applied_content_hash"],
            "scope_ref": scope.scope_ref,
            "expected_acl_version": scope.acl_version,
            "expected_scope_lifecycle_epoch": scope.lifecycle_epoch,
            "component_control": {
                "component_ref_id": component["component_ref_id"],
                **exact_component_control(published),
                "access_action": "withdraw",
                "expected_grant_id": grant["grant_id"],
                "expected_grant_revision": grant["grant_revision"],
            },
        },
    )
    assert withdrawn["outcome"] == "completed"
    assert not control.artifact_registry.select_current_read_binding(
        published["canonical_view_id"],
        reader,
        "full_text",
        expected_full_content_digest=published["accepted_full_content_digest"],
        expected_record_revision=published[
            "accepted_canonical_record_revision"
        ],
        expected_canonical_view_revision=published[
            "accepted_canonical_view_revision"
        ],
    ).allowed
