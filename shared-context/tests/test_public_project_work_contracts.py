from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError

from shared_context.contracts import public_project_work as progress_contracts
from shared_context.central.http_server import (
    authenticated_principal_payload,
    require_closed_public_project_work_http_payload,
)
from shared_context.contracts.public_project_work import (
    ATTENTION_MODES,
    OBSERVATION_KINDS,
    PARTICIPATION_MODES,
    PUBLIC_PROJECT_WORK_ACTIONS,
    PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA,
    PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
    PUBLIC_PROJECT_WORK_PARTICIPATION_SCHEMA,
    PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
    PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
    PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
    PublicProjectWorkContractError,
    public_project_work_payload_hash,
    validate_progress_participation_change,
    validate_public_project_work_observation,
    validate_public_project_work_selector,
    validate_work_catalog_proposal,
)
from shared_context.contracts.utils import sha256_text
from shared_context.mcp.server import (
    tool_descriptions,
    tool_registry,
    tool_schemas,
)


PROJECT_ID = "project-a"
SCOPE_REF = "project:project-a"
FEATURE_ID = "feature-a"
WORK_PACKAGE_ID = "work-package-a"
OWNER_ID = "owner-a"
DIGEST = sha256_text("public-project-work-test")


def source(*, source_kind: str = "authenticated_mcp") -> dict[str, Any]:
    return {
        "source_kind": source_kind,
        "source_id": "opaque-source-a",
        "source_revision": "revision-1",
        "source_hash": DIGEST,
        "occurred_at": "2026-07-27T08:00:00+00:00",
        "risk_flags": [],
    }


def target_selector(*, catalog_revision: int = 1) -> dict[str, Any]:
    return {
        "selector_version": PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
        "project_id": PROJECT_ID,
        "governed_scope_ref": SCOPE_REF,
        "acl_version": 1,
        "lifecycle_epoch": 1,
        "catalog_revision": catalog_revision,
        "feature_id": FEATURE_ID,
        "work_package_id": WORK_PACKAGE_ID,
    }


def evidence_ref() -> dict[str, Any]:
    return {
        "evidence_ref": "artifact-ref-a",
        "evidence_kind": "registered_artifact",
        "digest": DIGEST,
        "observed_at": "2026-07-27T08:00:00+00:00",
        "coverage": ["implementation"],
    }


def verification_policy(*, feature: bool = False) -> dict[str, Any]:
    policy: dict[str, Any] = {
        "verification_kind": "integration_test",
        "required_checks": [
            {"check_id": "integration-check", "title": "Integration passes"}
        ],
        "verification_owner_user_ids": ["tester-a"],
        "verification_role": "tester",
        "authorized_result_sources": ["authenticated_mcp_attestation"],
        "pass_condition": "all_required_checks_pass",
        "delivery_subject_policy": {
            "allowed_subject_kinds": ["commit"],
            "require_subject_digest": True,
        },
    }
    if feature:
        policy["aggregation_mode"] = "additional_required_checks"
    return policy


def with_payload_hash(value: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(value)
    result["payload_hash"] = public_project_work_payload_hash(result)
    return result


def catalog_observation() -> dict[str, Any]:
    return with_payload_hash(
        {
            "observation_schema": PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
            "observation_kind": "catalog_change",
            "observation_id": "observation-catalog-a",
            "payload_hash": "",
            "project_id": PROJECT_ID,
            "governed_scope_ref": SCOPE_REF,
            "expected_acl_version": 1,
            "observed_scope_lifecycle_epoch": 1,
            "expected_catalog_revision": 0,
            "source_proposal_id": "",
            "target": {
                "target_kind": "workstream",
                "workstream_id": "workstream-a",
                "feature_id": "",
                "work_package_id": "",
            },
            "patch": {
                "change_kind": "upsert",
                "set_fields": {
                    "title": "AIMC2 development",
                    "business_lifecycle": "active",
                },
            },
            "source": source(),
        }
    )


def contribution_observation() -> dict[str, Any]:
    return with_payload_hash(
        {
            "observation_schema": PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
            "observation_kind": "work_package_contribution",
            "observation_id": "observation-contribution-a",
            "payload_hash": "",
            "project_id": PROJECT_ID,
            "governed_scope_ref": SCOPE_REF,
            "expected_acl_version": 1,
            "observed_scope_lifecycle_epoch": 1,
            "catalog_revision": 1,
            "target_selector": target_selector(),
            "contributor_role": "primary_owner",
            "observed_stage": "implementation",
            "understanding_delta": "The package owns the Sidecar adapter.",
            "approach_delta": "Use the final bounded protocol.",
            "execution_plan_delta": "Implement and verify the adapter.",
            "progress_delta": "The adapter implementation is ready.",
            "blocker_delta": "",
            "next_action_delta": "Submit for verification.",
            "completion_claim": True,
            "verification_claim": "",
            "evidence_refs": [evidence_ref()],
            "source": source(),
        }
    )


def empty_contribution_observation() -> dict[str, Any]:
    value = contribution_observation()
    value.update(
        {
            "observed_stage": "",
            "understanding_delta": "",
            "approach_delta": "",
            "execution_plan_delta": "",
            "progress_delta": "",
            "blocker_delta": "",
            "next_action_delta": "",
            "completion_claim": False,
            "verification_claim": "",
            "evidence_refs": [],
        }
    )
    value["payload_hash"] = public_project_work_payload_hash(value)
    return value


def verification_observation() -> dict[str, Any]:
    return with_payload_hash(
        {
            "observation_schema": PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
            "observation_kind": "verification_attestation",
            "observation_id": "observation-verification-a",
            "payload_hash": "",
            "project_id": PROJECT_ID,
            "governed_scope_ref": SCOPE_REF,
            "expected_acl_version": 1,
            "observed_scope_lifecycle_epoch": 1,
            "catalog_revision": 1,
            "expected_verification_revision": 0,
            "target_selector": target_selector(),
            "attestation_action": "attest",
            "supersedes_attestation_id": "",
            "check_results": [
                {
                    "check_id": "integration-check",
                    "result": "passed",
                    "summary": "The integration scenario passed.",
                    "evidence_refs": [evidence_ref()],
                }
            ],
            "delivery_subject_selector": {
                "subject_kind": "commit",
                "subject_id": "repository-a",
                "subject_revision": "abc123",
                "subject_digest": DIGEST,
                "source_system": "git",
                "observed_at": "2026-07-27T08:10:00+00:00",
            },
            "result_source": {
                "source_kind": "authenticated_mcp_attestation",
                "source_ref": "attestation-source-a",
            },
            "occurred_at": "2026-07-27T08:10:00+00:00",
        }
    )


def catalog_proposal() -> dict[str, Any]:
    return with_payload_hash(
        {
            "proposal_schema": PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA,
            "proposal_id": "proposal-a",
            "payload_hash": "",
            "project_id": PROJECT_ID,
            "governed_scope_ref": SCOPE_REF,
            "expected_acl_version": 1,
            "observed_scope_lifecycle_epoch": 1,
            "base_catalog_revision": 0,
            "proposal_kind": "maintainer_catalog_change",
            "origin_work_package_selector": None,
            "target": {
                "target_kind": "feature",
                "workstream_id": "workstream-a",
                "feature_id": FEATURE_ID,
                "work_package_id": "",
            },
            "patch": {
                "change_kind": "upsert",
                "set_fields": {
                    "title": "Context protocol integration",
                    "goal_and_boundary": "Deliver the context protocol.",
                    "primary_owner_user_id": OWNER_ID,
                    "business_lifecycle": "active",
                },
            },
            "explicitness": "ambiguous",
            "source": source(source_kind="conversation_window"),
            "missing_fact": (
                "Define the Feature verification policy before Catalog "
                "activation."
            ),
            "expires_at": "2026-08-20T08:00:00+00:00",
        }
    )


def participation_change(
    mode: str = "explicit_only",
    attention_modes: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "participation_schema": PUBLIC_PROJECT_WORK_PARTICIPATION_SCHEMA,
        "project_id": PROJECT_ID,
        "governed_scope_ref": SCOPE_REF,
        "expected_acl_version": 1,
        "observed_scope_lifecycle_epoch": 1,
        "participation_mode": mode,
        "allowed_attention_modes": list(attention_modes or []),
        "expected_grant_revision": 0,
    }


def catalog_selector() -> dict[str, Any]:
    return {
        "selector_version": PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
        "object_kind": "catalog",
        "project_id": PROJECT_ID,
        "governed_scope_ref": SCOPE_REF,
        "acl_version": 1,
        "lifecycle_epoch": 1,
        "catalog_revision": 1,
        "feature_id": "",
        "work_package_id": "",
        "note_canonical_resource_id": "",
        "note_revision": 0,
        "note_content_hash": "",
        "feature_progress_revision": 0,
        "input_note_revision_set_digest": "",
        "object_read_digest": DIGEST,
        "query_view_generation": 1,
    }


def feature_selector() -> dict[str, Any]:
    return {
        **catalog_selector(),
        "object_kind": "feature",
        "feature_id": FEATURE_ID,
        "feature_progress_revision": 1,
        "input_note_revision_set_digest": DIGEST,
    }


def work_package_selector() -> dict[str, Any]:
    return {
        **catalog_selector(),
        "object_kind": "work_package",
        "feature_id": FEATURE_ID,
        "work_package_id": WORK_PACKAGE_ID,
        "note_canonical_resource_id": "pwpnote-a",
        "note_revision": 1,
        "note_content_hash": DIGEST,
    }


def test_final_public_project_work_contract_names_are_single_and_exact() -> None:
    assert PUBLIC_PROJECT_WORK_ROUTE_SCOPE == "public_project_work_progress"
    assert OBSERVATION_KINDS == {
        "catalog_change",
        "work_package_contribution",
        "verification_attestation",
    }
    assert PUBLIC_PROJECT_WORK_ACTIONS == {
        "read_project_work",
        "manage_project_work_catalog",
        "contribute_project_work",
        "verify_project_work",
        "manage_progress_participation",
    }
    assert PARTICIPATION_MODES == {
        "disabled",
        "explicit_only",
        "background_contribution",
    }
    assert ATTENTION_MODES == {"contribute", "verify"}
    assert not hasattr(progress_contracts, "WORK_PACKAGE_STATUSES")


@pytest.mark.parametrize(
    "payload_factory",
    [catalog_observation, contribution_observation, verification_observation],
)
def test_three_final_observation_branches_validate_as_closed_payloads(
    payload_factory,
) -> None:
    payload = payload_factory()

    validated = validate_public_project_work_observation(payload)

    assert validated == payload


def test_feature_catalog_patch_uses_the_complete_final_product_shape() -> None:
    payload = catalog_observation()
    payload["observation_id"] = "observation-feature-a"
    payload["expected_catalog_revision"] = 1
    payload["target"] = {
        "target_kind": "feature",
        "workstream_id": "workstream-a",
        "feature_id": FEATURE_ID,
        "work_package_id": "",
    }
    payload["patch"] = {
        "change_kind": "upsert",
        "set_fields": {
            "workstream_id": "workstream-a",
            "title": "Context protocol integration",
            "aliases": ["protocol integration"],
            "goal_and_boundary": "Deliver the shared context protocol boundary.",
            "milestone_id": "milestone-a",
            "module_id": "module-a",
            "area": "governance",
            "release": "demo-final",
            "planned_start": "2026-07-27",
            "planned_end": "2026-08-10",
            "primary_owner_user_id": "owner-a",
            "participant_user_ids": ["member-a", "member-b"],
            "coordinator_user_ids": ["coordinator-a"],
            "dependency_feature_ids": [],
            "business_lifecycle": "active",
            "current_stage_id": "implementation",
            "verification_policy": verification_policy(feature=True),
        },
    }
    payload["payload_hash"] = public_project_work_payload_hash(payload)

    validated = validate_public_project_work_observation(payload)

    fields = validated["patch"]["set_fields"]
    assert fields["area"] == "governance"
    assert fields["release"] == "demo-final"
    assert fields["participant_user_ids"] == ["member-a", "member-b"]
    assert fields["coordinator_user_ids"] == ["coordinator-a"]


def test_work_package_catalog_patch_uses_final_stages_and_document_refs() -> None:
    payload = catalog_observation()
    payload["observation_id"] = "observation-work-package-a"
    payload["expected_catalog_revision"] = 1
    payload["target"] = {
        "target_kind": "work_package",
        "workstream_id": "",
        "feature_id": FEATURE_ID,
        "work_package_id": WORK_PACKAGE_ID,
    }
    payload["patch"] = {
        "change_kind": "upsert",
        "set_fields": {
            "title": "Implement the Sidecar adapter",
            "aliases": ["sidecar adapter"],
            "goal_and_boundary": "Own the bounded adapter implementation.",
            "planned_start": "2026-07-27",
            "planned_end": "2026-08-03",
            "primary_owner_user_id": "owner-a",
            "contributor_user_ids": ["member-a"],
            "reviewer_user_ids": ["reviewer-a"],
            "tester_user_ids": ["tester-a"],
            "acceptance_owner_user_ids": ["acceptance-a"],
            "dependency_work_package_ids": [],
            "required": True,
            "business_lifecycle": "active",
            "current_stage_id": "implementation",
            "stages": [
                {
                    "stage_id": "implementation",
                    "title": "Implementation",
                    "sequence": 2,
                },
                {
                    "stage_id": "design",
                    "title": "Design",
                    "sequence": 1,
                },
            ],
            "bound_development_document_refs": [
                {
                    "document_ref": "plans/development-document-a.md",
                    "document_revision": "revision-3",
                    "content_hash": DIGEST,
                    "document_role": "implementation_plan",
                }
            ],
            "verification_policy": verification_policy(),
        },
    }
    payload["payload_hash"] = public_project_work_payload_hash(payload)

    validated = validate_public_project_work_observation(payload)

    fields = validated["patch"]["set_fields"]
    assert [stage["stage_id"] for stage in fields["stages"]] == [
        "design",
        "implementation",
    ]
    assert fields["bound_development_document_refs"] == [
        {
            "document_ref": "plans/development-document-a.md",
            "document_revision": "revision-3",
            "content_hash": DIGEST,
            "document_role": "implementation_plan",
        }
    ]
    redundant_parent = deepcopy(payload)
    redundant_parent["target"]["workstream_id"] = "workstream-a"
    redundant_parent["payload_hash"] = public_project_work_payload_hash(
        redundant_parent
    )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_catalog_target_identity_invalid",
    ):
        validate_public_project_work_observation(redundant_parent)


def test_contribution_requires_one_bounded_fact_and_allows_stage_only() -> None:
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_contribution_fact_required",
    ):
        validate_public_project_work_observation(
            empty_contribution_observation()
        )

    stage_only = empty_contribution_observation()
    stage_only["observed_stage"] = "implementation"
    stage_only["payload_hash"] = public_project_work_payload_hash(
        stage_only
    )
    assert validate_public_project_work_observation(stage_only)[
        "observed_stage"
    ] == "implementation"


@pytest.mark.parametrize("role", ["tester", "acceptance_owner"])
def test_verification_roles_are_claim_only_with_optional_evidence(
    role: str,
) -> None:
    valid = empty_contribution_observation()
    valid["contributor_role"] = role
    valid["verification_claim"] = "The bounded verification scenario passed."
    valid["evidence_refs"] = [evidence_ref()]
    valid["payload_hash"] = public_project_work_payload_hash(valid)
    normalized = validate_public_project_work_observation(valid)
    assert normalized["verification_claim"]
    assert normalized["observed_stage"] == ""
    assert normalized["evidence_refs"]

    for field, invalid_value in (
        ("observed_stage", "implementation"),
        ("progress_delta", "Implementation progressed."),
        ("completion_claim", True),
        ("verification_claim", ""),
    ):
        invalid = deepcopy(valid)
        invalid[field] = invalid_value
        invalid["payload_hash"] = public_project_work_payload_hash(invalid)
        with pytest.raises(
            PublicProjectWorkContractError,
            match=(
                "public_project_work_verification_only_"
                "contribution_required"
            ),
        ):
            validate_public_project_work_observation(invalid)


def test_verification_policies_have_only_the_two_final_feature_shapes() -> None:
    missing = catalog_observation()
    missing["target"] = {
        "target_kind": "feature",
        "workstream_id": "",
        "feature_id": FEATURE_ID,
        "work_package_id": "",
    }
    missing["patch"]["set_fields"] = {
        "title": "Missing completion mode",
        "goal_and_boundary": "Exercise the completion policy contract.",
    }
    missing["payload_hash"] = public_project_work_payload_hash(missing)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_feature_verification_policy_required",
    ):
        validate_public_project_work_observation(missing)

    feature = catalog_observation()
    feature["target"] = {
        "target_kind": "feature",
        "workstream_id": "",
        "feature_id": FEATURE_ID,
        "work_package_id": "",
    }
    feature["patch"]["set_fields"]["verification_policy"] = {
        "aggregation_mode": "derived_from_required_work_packages",
        "required_checks": [],
    }
    feature["payload_hash"] = public_project_work_payload_hash(feature)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="verification_policy_unknown_fields",
    ):
        validate_public_project_work_observation(feature)

    work_package = catalog_observation()
    work_package["target"] = {
        "target_kind": "work_package",
        "workstream_id": "",
        "feature_id": FEATURE_ID,
        "work_package_id": WORK_PACKAGE_ID,
    }
    work_package["patch"]["set_fields"] = {
        "title": "Implement the adapter",
        "verification_policy": {
            **verification_policy(),
            "required_checks": [],
        },
    }
    work_package["payload_hash"] = public_project_work_payload_hash(
        work_package
    )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_required_checks_empty",
    ):
        validate_public_project_work_observation(work_package)

    reviewer_policy = deepcopy(work_package)
    reviewer_policy["patch"]["set_fields"]["verification_policy"] = {
        **verification_policy(),
        "verification_role": "reviewer",
    }
    reviewer_policy["payload_hash"] = public_project_work_payload_hash(
        reviewer_policy
    )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_verification_role_invalid",
    ):
        validate_public_project_work_observation(reviewer_policy)


@pytest.mark.parametrize(
    ("payload_factory", "foreign_field"),
    [
        (catalog_observation, "progress_delta"),
        (contribution_observation, "check_results"),
        (verification_observation, "patch"),
    ],
)
def test_observation_branches_cannot_mix_fields(
    payload_factory,
    foreign_field: str,
) -> None:
    payload = payload_factory()
    payload[foreign_field] = [] if foreign_field == "check_results" else "x"
    payload["payload_hash"] = public_project_work_payload_hash(payload)

    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_observation_unknown_fields",
    ):
        validate_public_project_work_observation(payload)


@pytest.mark.parametrize(
    "identity_field",
    [
        "actor_user_id",
        "identity",
        "origin_endpoint_id",
        "requester",
        "team_id",
    ],
)
def test_transport_identity_is_rejected_recursively(
    identity_field: str,
) -> None:
    payload = contribution_observation()
    payload["source"][identity_field] = "forged-identity"
    payload["payload_hash"] = public_project_work_payload_hash(payload)

    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_transport_identity_forbidden",
    ):
        validate_public_project_work_observation(payload)


@pytest.mark.parametrize(
    "sensitive_field",
    [
        "raw_chat",
        "reasoning",
        "diff",
        "full_log",
        "locator",
        "absolute_path",
    ],
)
def test_sensitive_content_fields_are_rejected_recursively(
    sensitive_field: str,
) -> None:
    payload = contribution_observation()
    payload["source"][sensitive_field] = "sensitive-content"
    payload["payload_hash"] = public_project_work_payload_hash(payload)

    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_sensitive_content_forbidden",
    ):
        validate_public_project_work_observation(payload)


def test_absolute_local_evidence_and_source_locators_are_rejected() -> None:
    payload = contribution_observation()
    payload["source"]["source_id"] = "C:/Users/member/private/chat.jsonl"
    payload["payload_hash"] = public_project_work_payload_hash(payload)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_source_locator_forbidden",
    ):
        validate_public_project_work_observation(payload)

    payload = contribution_observation()
    payload["source"]["source_id"] = "file:///C:/Users/member/chat.jsonl"
    payload["payload_hash"] = public_project_work_payload_hash(payload)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_source_locator_forbidden",
    ):
        validate_public_project_work_observation(payload)

    payload = verification_observation()
    payload["delivery_subject_selector"]["subject_id"] = (
        "C:/Users/member/repository"
    )
    payload["payload_hash"] = public_project_work_payload_hash(payload)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_delivery_subject_locator_forbidden",
    ):
        validate_public_project_work_observation(payload)

    payload = verification_observation()
    payload["result_source"]["source_ref"] = "/tmp/attestation.json"
    payload["payload_hash"] = public_project_work_payload_hash(payload)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_result_source_locator_forbidden",
    ):
        validate_public_project_work_observation(payload)

    payload = contribution_observation()
    payload["evidence_refs"][0]["evidence_ref"] = "/home/member/test.log"
    payload["payload_hash"] = public_project_work_payload_hash(payload)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_evidence_locator_forbidden",
    ):
        validate_public_project_work_observation(payload)


@pytest.mark.parametrize(
    "document_ref",
    [
        "C:/Users/member/plan.md",
        "plans\\plan.md",
        "../plan.md",
        "plans//plan.md",
        "plans/plan.txt",
    ],
)
def test_bound_document_refs_are_canonical_workspace_markdown(
    document_ref: str,
) -> None:
    payload = catalog_observation()
    payload["target"] = {
        "target_kind": "work_package",
        "workstream_id": "",
        "feature_id": FEATURE_ID,
        "work_package_id": WORK_PACKAGE_ID,
    }
    payload["patch"]["set_fields"] = {
        "title": "Implement the adapter",
        "bound_development_document_refs": [
            {
                "document_ref": document_ref,
                "document_revision": "revision-1",
                "content_hash": DIGEST,
                "document_role": "implementation_plan",
            }
        ],
    }
    payload["payload_hash"] = public_project_work_payload_hash(payload)

    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_document_ref_invalid",
    ):
        validate_public_project_work_observation(payload)

def test_payload_hash_is_required_and_covers_the_entire_bounded_command() -> None:
    payload = contribution_observation()
    assert public_project_work_payload_hash(payload) == payload["payload_hash"]

    tampered = deepcopy(payload)
    tampered["progress_delta"] = "A different progress statement."
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_payload_hash_mismatch",
    ):
        validate_public_project_work_observation(tampered)


@pytest.mark.parametrize("lifecycle", ["completed", "done"])
def test_catalog_command_cannot_patch_completed_or_done(
    lifecycle: str,
) -> None:
    payload = catalog_observation()
    payload["patch"]["set_fields"]["business_lifecycle"] = lifecycle
    payload["payload_hash"] = public_project_work_payload_hash(payload)

    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_catalog_lifecycle_invalid",
    ):
        validate_public_project_work_observation(payload)


def test_background_catalog_proposal_can_never_claim_explicit_authority() -> None:
    inferred = catalog_proposal()
    inferred["patch"]["set_fields"]["verification_policy"] = (
        verification_policy(feature=True)
    )
    inferred["explicitness"] = "inferred"
    inferred["missing_fact"] = ""
    inferred["payload_hash"] = public_project_work_payload_hash(inferred)
    assert validate_work_catalog_proposal(inferred) == inferred

    forged = deepcopy(inferred)
    forged["explicitness"] = "explicit"
    forged["payload_hash"] = public_project_work_payload_hash(forged)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_catalog_proposal_explicitness_invalid",
    ):
        validate_work_catalog_proposal(forged)


def test_member_catalog_proposals_require_an_exact_origin_and_final_whitelist() -> None:
    member_scope = catalog_proposal()
    member_scope.update(
        {
            "base_catalog_revision": 1,
            "proposal_kind": "member_scope_change",
            "explicitness": "inferred",
            "missing_fact": "",
            "origin_work_package_selector": target_selector(
                catalog_revision=1
            ),
            "target": {
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            "patch": {
                "change_kind": "patch",
                "set_fields": {
                    "goal_and_boundary": "Clarify the owned boundary."
                },
            },
        }
    )
    member_scope["payload_hash"] = public_project_work_payload_hash(
        member_scope
    )
    assert validate_work_catalog_proposal(member_scope) == member_scope

    new_package = deepcopy(member_scope)
    new_package["proposal_id"] = "proposal-new-package"
    new_package["proposal_kind"] = "member_new_work_package"
    new_package["target"]["work_package_id"] = "work-package-b"
    new_package["patch"] = {
        "change_kind": "upsert",
        "set_fields": {
            "title": "Add integration coverage",
            "goal_and_boundary": "Own the cross-adapter scenario.",
        },
    }
    new_package["payload_hash"] = public_project_work_payload_hash(
        new_package
    )
    assert validate_work_catalog_proposal(new_package) == new_package

    for missing_field in ("title", "goal_and_boundary"):
        incomplete = deepcopy(new_package)
        incomplete["patch"]["set_fields"].pop(missing_field)
        incomplete["payload_hash"] = public_project_work_payload_hash(
            incomplete
        )
        with pytest.raises(PublicProjectWorkContractError):
            validate_work_catalog_proposal(incomplete)

    for empty_field in ("title", "goal_and_boundary"):
        incomplete = deepcopy(new_package)
        incomplete["patch"]["set_fields"][empty_field] = "  "
        incomplete["payload_hash"] = public_project_work_payload_hash(
            incomplete
        )
        with pytest.raises(PublicProjectWorkContractError):
            validate_work_catalog_proposal(incomplete)

    forbidden = deepcopy(new_package)
    forbidden["patch"]["set_fields"]["planned_end"] = "2026-09-01"
    forbidden["payload_hash"] = public_project_work_payload_hash(forbidden)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_member_new_package_proposal_invalid",
    ):
        validate_work_catalog_proposal(forbidden)

    maintainer_with_origin = catalog_proposal()
    maintainer_with_origin["origin_work_package_selector"] = target_selector()
    maintainer_with_origin["payload_hash"] = public_project_work_payload_hash(
        maintainer_with_origin
    )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_maintainer_proposal_origin_forbidden",
    ):
        validate_work_catalog_proposal(maintainer_with_origin)


@pytest.mark.parametrize(
    ("explicitness", "missing_fact"),
    [("inferred", "Define the policy."), ("ambiguous", "")],
)
def test_incomplete_feature_proposal_requires_a_real_clarification(
    explicitness: str,
    missing_fact: str,
) -> None:
    proposal = catalog_proposal()
    proposal["explicitness"] = explicitness
    proposal["missing_fact"] = missing_fact
    proposal["payload_hash"] = public_project_work_payload_hash(proposal)

    with pytest.raises(
        PublicProjectWorkContractError,
        match=(
            "public_project_work_incomplete_catalog_proposal_requires_"
            "clarification"
        ),
    ):
        validate_work_catalog_proposal(proposal)


@pytest.mark.parametrize(
    ("target_kind", "set_fields"),
    [
        (
            "feature",
            {
                "title": "Feature missing its boundary",
                "primary_owner_user_id": OWNER_ID,
                "business_lifecycle": "active",
                "verification_policy": verification_policy(feature=True),
            },
        ),
        (
            "feature",
            {
                "title": "Active Feature missing its owner",
                "goal_and_boundary": "Deliver one active Feature.",
                "business_lifecycle": "active",
                "verification_policy": verification_policy(feature=True),
            },
        ),
        (
            "work_package",
            {
                "title": "Work Package missing its boundary",
                "primary_owner_user_id": OWNER_ID,
            },
        ),
        (
            "work_package",
            {
                "title": "Work Package missing its owner",
                "goal_and_boundary": "Deliver one Work Package.",
            },
        ),
    ],
)
def test_maintainer_upsert_proposal_requires_all_formal_catalog_facts(
    target_kind: str,
    set_fields: dict[str, Any],
) -> None:
    proposal = catalog_proposal()
    proposal["target"] = {
        "target_kind": target_kind,
        "workstream_id": "workstream-a" if target_kind == "feature" else "",
        "feature_id": FEATURE_ID,
        "work_package_id": (
            WORK_PACKAGE_ID if target_kind == "work_package" else ""
        ),
    }
    proposal["patch"] = {
        "change_kind": "upsert",
        "set_fields": set_fields,
    }
    proposal["explicitness"] = "inferred"
    proposal["missing_fact"] = ""
    proposal["payload_hash"] = public_project_work_payload_hash(proposal)
    with pytest.raises(
        PublicProjectWorkContractError,
        match=(
            "public_project_work_incomplete_catalog_proposal_requires_"
            "clarification"
        ),
    ):
        validate_work_catalog_proposal(proposal)

    proposal["explicitness"] = "ambiguous"
    proposal["missing_fact"] = "Define the missing formal Catalog fact."
    proposal["payload_hash"] = public_project_work_payload_hash(proposal)
    assert validate_work_catalog_proposal(proposal) == proposal


def test_catalog_proposal_expiry_requires_an_offset_timestamp() -> None:
    proposal = catalog_proposal()
    proposal["expires_at"] = "2026-08-27T08:00:00"
    proposal["payload_hash"] = public_project_work_payload_hash(proposal)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_expires_at_timezone_required",
    ):
        validate_work_catalog_proposal(proposal)


def test_all_ordering_and_audit_timestamps_require_offsets() -> None:
    payload = contribution_observation()
    payload["source"]["occurred_at"] = "2026-07-27T08:00:00"
    payload["payload_hash"] = public_project_work_payload_hash(payload)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_occurred_at_timezone_required",
    ):
        validate_public_project_work_observation(payload)

    payload = contribution_observation()
    payload["evidence_refs"][0]["observed_at"] = "not-a-timestamp"
    payload["payload_hash"] = public_project_work_payload_hash(payload)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_evidence_observed_at_timestamp_invalid",
    ):
        validate_public_project_work_observation(payload)

    payload = verification_observation()
    payload["delivery_subject_selector"]["observed_at"] = (
        "2026-07-27T08:10:00"
    )
    payload["payload_hash"] = public_project_work_payload_hash(payload)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_observed_at_timezone_required",
    ):
        validate_public_project_work_observation(payload)

    payload = verification_observation()
    payload["occurred_at"] = "not-a-timestamp"
    payload["payload_hash"] = public_project_work_payload_hash(payload)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_occurred_at_timestamp_invalid",
    ):
        validate_public_project_work_observation(payload)


def test_participation_contract_has_no_implicit_background_permission() -> None:
    explicit_only = validate_progress_participation_change(
        participation_change()
    )
    assert explicit_only["participation_mode"] == "explicit_only"
    assert explicit_only["allowed_attention_modes"] == []

    background = validate_progress_participation_change(
        participation_change(
            "background_contribution",
            ["verify", "contribute"],
        )
    )
    assert background["allowed_attention_modes"] == ["contribute", "verify"]

    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_attention_modes_require_background",
    ):
        validate_progress_participation_change(
            participation_change("explicit_only", ["contribute"])
        )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_background_attention_mode_required",
    ):
        validate_progress_participation_change(
            participation_change("background_contribution")
        )


def test_participation_body_cannot_carry_an_actor_identity() -> None:
    change = participation_change()
    change["principal_user_id"] = "gz9999"

    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_transport_identity_forbidden",
    ):
        validate_progress_participation_change(change)


@pytest.mark.parametrize(
    "selector_factory",
    [catalog_selector, feature_selector, work_package_selector],
)
def test_public_query_selectors_are_closed_exact_product_selectors(
    selector_factory,
) -> None:
    selector = selector_factory()
    assert validate_public_project_work_selector(
        selector,
        expected_project_id=PROJECT_ID,
    ) == selector

    legacy = {**selector, "selector_version": "public_project_work_selector.v0"}
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_selector_version_invalid",
    ):
        validate_public_project_work_selector(legacy)

    unclosed = {**selector, "latest": True}
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_selector_unknown_fields",
    ):
        validate_public_project_work_selector(unclosed)


def test_catalog_only_work_package_selector_is_the_only_pre_note_shape() -> None:
    selector = {
        **work_package_selector(),
        "note_canonical_resource_id": "",
        "note_revision": 0,
        "note_content_hash": "",
    }
    assert validate_public_project_work_selector(selector) == selector

    partial = {**selector, "note_canonical_resource_id": "pwpnote-a"}
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_package_selector_revision_invalid",
    ):
        validate_public_project_work_selector(partial)


def test_note_revision_cannot_be_smuggled_into_delivery_subject_selector() -> None:
    payload = verification_observation()
    payload["delivery_subject_selector"]["note_revision"] = 1
    payload["payload_hash"] = public_project_work_payload_hash(payload)

    with pytest.raises(
        PublicProjectWorkContractError,
        match="delivery_subject_selector_unknown_fields",
    ):
        validate_public_project_work_observation(payload)


def test_progress_http_identity_is_authenticated_and_body_identity_is_closed() -> None:
    authenticated = {
        "user_id": "gz1002",
        "endpoint_id": "endpoint-authenticated",
        "team_id": "team-authenticated",
        "roles": ["member"],
        "authenticated_at": "2026-07-27T08:00:00+00:00",
    }
    envelope = {
        "_authenticated_principal": authenticated,
        # The HTTP route overwrites this internal convenience field before
        # validation; principal extraction must never consult it.
        "actor_user_id": "gz9999",
        "observation": contribution_observation(),
    }

    principal = authenticated_principal_payload(envelope)

    assert principal.user_id == authenticated["user_id"]
    assert principal.endpoint_id == authenticated["endpoint_id"]
    assert principal.team_id == authenticated["team_id"]
    require_closed_public_project_work_http_payload(
        envelope,
        "observation_submit",
    )

    for forged_transport_field in (
        "requester",
        "identity",
        "origin_endpoint_id",
        "endpoint_id",
        "team_id",
    ):
        forged_envelope = {
            **envelope,
            forged_transport_field: "forged-transport-identity",
        }
        with pytest.raises(
            ValueError,
            match="public_project_work_observation_submit_unknown_fields",
        ):
            require_closed_public_project_work_http_payload(
                forged_envelope,
                "observation_submit",
            )

    forged_observation = contribution_observation()
    forged_observation["actor_user_id"] = "gz9999"
    forged_observation["payload_hash"] = public_project_work_payload_hash(
        forged_observation
    )
    require_closed_public_project_work_http_payload(
        {
            "_authenticated_principal": authenticated,
            "observation": forged_observation,
        },
        "observation_submit",
    )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_transport_identity_forbidden",
    ):
        validate_public_project_work_observation(forged_observation)


def test_progress_mcp_surface_is_registered_and_has_three_closed_branches() -> None:
    progress_tools = {
        "get_public_project_work_context_tool",
        "submit_public_project_work_observation_tool",
    }
    registry = tool_registry()
    descriptions = tool_descriptions()
    schemas = tool_schemas()

    assert progress_tools <= set(registry)
    assert progress_tools <= set(descriptions)
    assert progress_tools <= set(schemas)
    assert all(callable(registry[name]) for name in progress_tools)
    assert all(descriptions[name].strip() for name in progress_tools)

    submit_schema = schemas["submit_public_project_work_observation_tool"]
    assert submit_schema["additionalProperties"] is False
    assert set(submit_schema["required"]) == {"observation"}
    observation_schema = submit_schema["properties"]["observation"]
    branches = observation_schema["oneOf"]
    assert len(branches) == 3
    assert {
        branch["properties"]["observation_kind"]["const"]
        for branch in branches
    } == set(OBSERVATION_KINDS)
    assert all(branch["additionalProperties"] is False for branch in branches)

    Draft202012Validator.check_schema(observation_schema)
    validator = Draft202012Validator(observation_schema)
    for valid in (
        catalog_observation(),
        contribution_observation(),
        verification_observation(),
    ):
        validator.validate(valid)
    with pytest.raises(JsonSchemaValidationError):
        validator.validate(empty_contribution_observation())
    stage_only = empty_contribution_observation()
    stage_only["observed_stage"] = "implementation"
    stage_only["payload_hash"] = public_project_work_payload_hash(
        stage_only
    )
    validator.validate(stage_only)

    tester_claim = empty_contribution_observation()
    tester_claim["contributor_role"] = "tester"
    tester_claim["verification_claim"] = "The bounded scenario passed."
    tester_claim["payload_hash"] = public_project_work_payload_hash(
        tester_claim
    )
    validator.validate(tester_claim)
    tester_stage = deepcopy(tester_claim)
    tester_stage["observed_stage"] = "implementation"
    tester_stage["payload_hash"] = public_project_work_payload_hash(
        tester_stage
    )
    with pytest.raises(JsonSchemaValidationError):
        validator.validate(tester_stage)

    for identity_field in (
        "actor_user_id",
        "requester",
        "identity",
        "origin_endpoint_id",
        "endpoint_id",
        "team_id",
    ):
        forged = contribution_observation()
        forged[identity_field] = "forged-transport-identity"
        forged["payload_hash"] = public_project_work_payload_hash(forged)
        with pytest.raises(JsonSchemaValidationError):
            validator.validate(forged)


def test_progress_exact_read_schema_is_object_and_operation_closed() -> None:
    schema = tool_schemas()["get_public_project_work_context_tool"]
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    pre_note_selector = {
        **work_package_selector(),
        "note_canonical_resource_id": "",
        "note_revision": 0,
        "note_content_hash": "",
    }

    valid_requests = (
        {"operation": "context", "query": "", "limit": 20, "filters": {}},
        {"operation": "summary", "selector": catalog_selector()},
        {
            "operation": "search",
            "selector": catalog_selector(),
            "query": "Sidecar adapter",
            "start_line": 1,
            "line_count": 100,
        },
        {
            "operation": "line_range",
            "selector": catalog_selector(),
            "start_line": 2,
            "line_count": 100,
        },
        {
            "operation": "full_text",
            "selector": catalog_selector(),
            "start_line": 1,
            "line_count": 100,
        },
        {"operation": "summary", "selector": feature_selector()},
        {"operation": "summary", "selector": pre_note_selector},
        {
            "operation": "summary",
            "selector": work_package_selector(),
            "line_count": 80,
        },
        {
            "operation": "search",
            "selector": work_package_selector(),
            "query": "verification",
            "line_count": 400,
        },
        {
            "operation": "line_range",
            "selector": work_package_selector(),
            "start_line": 2,
            "line_count": 400,
        },
        {"operation": "full_text", "selector": work_package_selector()},
    )
    for request in valid_requests:
        validator.validate(request)

    invalid_requests = (
        {"operation": "context", "start_line": 1},
        {"operation": "context", "selector": None},
        {"operation": "search", "selector": feature_selector(), "query": "x"},
        {"operation": "line_range", "selector": pre_note_selector},
        {"operation": "search", "selector": catalog_selector()},
        {"operation": "search", "selector": catalog_selector(), "query": ""},
        {"operation": "search", "selector": catalog_selector(), "query": "   "},
        {
            "operation": "search",
            "selector": catalog_selector(),
            "query": "x",
            "line_count": 101,
        },
        {"operation": "summary", "selector": catalog_selector(), "line_count": 1},
        {"operation": "summary", "selector": feature_selector(), "query": ""},
        {
            "operation": "search",
            "selector": work_package_selector(),
            "query": "x",
            "start_line": 1,
        },
        {
            "operation": "full_text",
            "selector": work_package_selector(),
            "line_count": 80,
        },
    )
    for request in invalid_requests:
        with pytest.raises(JsonSchemaValidationError):
            validator.validate(request)


def test_progress_mcp_schema_rejects_nonfinal_transport_material() -> None:
    observation_schema = tool_schemas()[
        "submit_public_project_work_observation_tool"
    ]["properties"]["observation"]
    validator = Draft202012Validator(observation_schema)

    invalid_contributions: list[dict[str, Any]] = []
    for field, value in (
        ("source_id", r"C:\\private\\workspace\\source.json"),
        ("source_revision", "   "),
        ("occurred_at", "2026-07-27T08:00:00"),
    ):
        payload = contribution_observation()
        payload["source"][field] = value
        invalid_contributions.append(payload)
    payload = contribution_observation()
    payload["evidence_refs"][0]["evidence_ref"] = "/private/evidence.log"
    invalid_contributions.append(payload)
    payload = contribution_observation()
    payload["evidence_refs"][0]["observed_at"] = "not-a-timestamp"
    invalid_contributions.append(payload)

    for payload in invalid_contributions:
        with pytest.raises(JsonSchemaValidationError):
            validator.validate(payload)

    invalid_verifications: list[dict[str, Any]] = []
    payload = verification_observation()
    payload["delivery_subject_selector"]["subject_id"] = "file:///private/repo"
    invalid_verifications.append(payload)
    payload = verification_observation()
    payload["delivery_subject_selector"]["observed_at"] = (
        "2026-07-27T08:10:00"
    )
    invalid_verifications.append(payload)
    payload = verification_observation()
    payload["result_source"]["source_ref"] = r"\\server\private\result.json"
    invalid_verifications.append(payload)
    payload = verification_observation()
    payload["occurred_at"] = "not-a-timestamp"
    invalid_verifications.append(payload)

    for payload in invalid_verifications:
        with pytest.raises(JsonSchemaValidationError):
            validator.validate(payload)

    feature = catalog_observation()
    feature["target"] = {
        "target_kind": "feature",
        "workstream_id": "workstream-a",
        "feature_id": FEATURE_ID,
        "work_package_id": "",
    }
    feature["patch"] = {
        "change_kind": "upsert",
        "set_fields": {
            "title": "Context protocol integration",
            "goal_and_boundary": "Deliver the final protocol boundary.",
            "verification_policy": verification_policy(feature=True),
        },
    }
    validator.validate(feature)
    feature["patch"]["set_fields"]["verification_policy"][
        "verification_role"
    ] = ""
    with pytest.raises(JsonSchemaValidationError):
        validator.validate(feature)
