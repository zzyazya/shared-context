from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
from urllib.error import HTTPError

import pytest

import shared_context.central.http_server as public_project_work_http_module
import shared_context.central.public_project_work as public_project_work_module
import shared_context.mcp.server as public_project_work_mcp_module
from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetAuthorizationError,
    generated_command_payload_hash,
)
from shared_context.central.registry import CentralRegistry
from shared_context.central.public_project_work import (
    PUBLIC_PROJECT_WORK_CONTROL_SCHEMA,
    PublicProjectWorkAttentionOverflowError,
    PublicProjectWorkAuthorizationError,
    PublicProjectWorkConflictError,
    PublicProjectWorkService,
    PublicProjectWorkStaleError,
    PublicProjectWorkStore,
)
from shared_context.contracts.assist_public_work import (
    ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA,
    PUBLIC_WORK_QUERY_CLOSURE_SCHEMA,
)
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernedScopeProjector,
)
from shared_context.contracts.http_client import post_json
from shared_context.contracts.models import (
    ContextEvent,
    Identity,
    LocalPolicies,
    ProjectMaintainer,
    ProjectRecord,
    WorkspaceRecord,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.public_project_work import (
    PUBLIC_PROJECT_WORK_CATALOG_TRANSACTION_SCHEMA,
    PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA,
    PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
    PUBLIC_PROJECT_WORK_PARTICIPATION_COMMAND_SCHEMA,
    PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
    PublicProjectWorkContractError,
    public_project_work_payload_hash,
    validate_public_project_work_selector,
)
from shared_context.contracts.storage import JsonStore
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.public_project_work_progress.route import (
    ProgressLLMContinuationRequired,
    ProgressLLMRunBudget,
    PublicProjectWorkProgressRoute,
    attention_background_authorized,
    eligible_background_attention,
)
from shared_context.plugin.public_project_work_progress.models import (
    AttentionItem,
    BackgroundSnapshot,
    ParticipationGrant,
    ProjectAuthority,
)
from shared_context.plugin.public_project_work_progress.storage import (
    LOCAL_PROGRESS_SCHEMA_VERSION,
    PublicProjectWorkProgressConflict,
    PublicProjectWorkProgressStore,
)
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.state import LocalState


PROJECT_ID = "project-a"
FEATURE_ID = "feature-a"
WORK_PACKAGE_ID = "work-package-a"
MAINTAINER_ID = "gz1001"
OWNER_ID = "gz1002"
CONTRIBUTOR_ID = "gz1003"
REVIEWER_ID = "gz1004"
TESTER_ID = "gz1005"
ACCEPTANCE_ID = "gz1006"
TEAM_ID = "team-a"


class InternalObservationTestService(PublicProjectWorkService):
    """Test-only adapter for exercising internal observations after clean cutover."""

    def submit_observation(
        self,
        authenticated_principal: AuthenticatedPrincipal,
        observation: dict[str, Any],
    ) -> dict[str, Any]:
        if observation["observation_kind"] != "catalog_change":
            return self._submit_internal_observation(
                authenticated_principal, observation
            )
        source_proposal_id = str(observation["source_proposal_id"])
        target = dict(observation["target"])
        transaction: dict[str, Any] = {
            "transaction_schema": PUBLIC_PROJECT_WORK_CATALOG_TRANSACTION_SCHEMA,
            "command_id": str(observation["observation_id"]),
            "payload_hash": "",
            "project_id": str(observation["project_id"]),
            "governed_scope_ref": str(observation["governed_scope_ref"]),
            "expected_acl_version": int(observation["expected_acl_version"]),
            "observed_scope_lifecycle_epoch": int(
                observation["observed_scope_lifecycle_epoch"]
            ),
            "expected_catalog_revision": int(
                observation["expected_catalog_revision"]
            ),
            "changes": (
                []
                if source_proposal_id
                else [
                    {
                        "client_ref": str(
                            target[
                                {
                                    "workstream": "workstream_id",
                                    "feature": "feature_id",
                                    "work_package": "work_package_id",
                                }[str(target["target_kind"])]
                            ]
                        ),
                        "target": target,
                        "patch": dict(observation["patch"]),
                    }
                ]
            ),
            "proposal_acceptance_ids": (
                [source_proposal_id] if source_proposal_id else []
            ),
            "proposal_rejections": [],
            "dry_run": False,
        }
        transaction["payload_hash"] = public_project_work_payload_hash(
            transaction
        )
        receipt = self.apply_catalog_transaction(
            authenticated_principal, transaction
        )
        business = dict(receipt["normalized_business_result"])
        return {
            "status": (
                "no_change" if receipt["status"] == "no_op" else "committed"
            ),
            "submission_id": str(observation["observation_id"]),
            "observation_id": str(observation["observation_id"]),
            "observation_kind": "catalog_change",
            "project_id": str(observation["project_id"]),
            "catalog_revision": int(receipt["committed_revision"]),
            "source_proposal_id": source_proposal_id,
            "target": target,
            "merge_unit_ids": list(business.get("merge_unit_ids", [])),
            "principal_user_id": authenticated_principal.user_id,
            "completed_at": str(receipt["completed_at"]),
            **(
                {"idempotent": True}
                if bool(receipt.get("idempotent", False))
                else {}
            ),
        }

    def set_participation(
        self,
        authenticated_principal: AuthenticatedPrincipal,
        change: dict[str, Any],
    ) -> dict[str, Any]:
        command: dict[str, Any] = {
            "command_schema": PUBLIC_PROJECT_WORK_PARTICIPATION_COMMAND_SCHEMA,
            "command_id": "testpart-"
            + sha256_text(
                json.dumps(
                    {
                        "principal_user_id": authenticated_principal.user_id,
                        "change": change,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )[7:39],
            "payload_hash": "",
            "project_id": str(change["project_id"]),
            "governed_scope_ref": str(change["governed_scope_ref"]),
            "expected_acl_version": int(change["expected_acl_version"]),
            "observed_scope_lifecycle_epoch": int(
                change["observed_scope_lifecycle_epoch"]
            ),
            "participation_mode": str(change["participation_mode"]),
            "allowed_attention_modes": list(change["allowed_attention_modes"]),
            "expected_grant_revision": int(change["expected_grant_revision"]),
        }
        command["payload_hash"] = public_project_work_payload_hash(command)
        receipt = self.set_participation_command(
            authenticated_principal, command
        )
        return {
            **dict(receipt["normalized_business_result"]),
            "project_id": str(change["project_id"]),
            "principal_user_id": authenticated_principal.user_id,
            **(
                {"idempotent": True}
                if bool(receipt.get("idempotent", False))
                else {}
            ),
        }
DIGEST = sha256_text("public-project-work-control-test")


def principal(user_id: str) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        user_id=user_id,
        endpoint_id=f"endpoint-{user_id}",
        team_id=TEAM_ID,
    )


def source(
    source_id: str,
    source_revision: str,
    *,
    source_kind: str = "authenticated_mcp",
) -> dict[str, Any]:
    return {
        "source_kind": source_kind,
        "source_id": source_id,
        "source_revision": source_revision,
        "source_hash": sha256_text(f"{source_id}:{source_revision}"),
        "occurred_at": "2026-07-27T08:00:00+00:00",
        "risk_flags": [],
    }


def evidence_ref(label: str = "implementation") -> dict[str, Any]:
    return {
        "evidence_ref": f"artifact-{label}",
        "evidence_kind": "registered_artifact",
        "digest": sha256_text(label),
        "observed_at": "2026-07-27T08:00:00+00:00",
        "coverage": [label],
    }


def verification_policy(*, feature: bool = False) -> dict[str, Any]:
    if feature:
        return {"aggregation_mode": "derived_from_required_work_packages"}
    value: dict[str, Any] = {
        "verification_kind": "integration_test",
        "required_checks": [
            {
                "check_id": "integration-check",
                "title": "Integration scenario passes",
            }
        ],
        "verification_owner_user_ids": [TESTER_ID],
        "verification_role": "tester",
        "authorized_result_sources": ["authenticated_mcp_attestation"],
        "pass_condition": "all_required_checks_pass",
        "delivery_subject_policy": {
            "allowed_subject_kinds": ["commit"],
            "require_subject_digest": True,
        },
    }
    return value


def feature_additional_verification_policy() -> dict[str, Any]:
    return {
        **verification_policy(),
        "aggregation_mode": "additional_required_checks",
    }


def with_payload_hash(value: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(value)
    result["payload_hash"] = public_project_work_payload_hash(result)
    return result


def catalog_change(
    system: dict[str, Any],
    *,
    observation_id: str,
    expected_revision: int,
    target: dict[str, str],
    set_fields: dict[str, Any],
    change_kind: str = "upsert",
    source_proposal_id: str = "",
) -> dict[str, Any]:
    scope = system["scope"]
    return with_payload_hash(
        {
            "observation_schema": PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
            "observation_kind": "catalog_change",
            "observation_id": observation_id,
            "payload_hash": "",
            "project_id": PROJECT_ID,
            "governed_scope_ref": scope.scope_ref,
            "expected_acl_version": scope.acl_version,
            "observed_scope_lifecycle_epoch": scope.lifecycle_epoch,
            "expected_catalog_revision": expected_revision,
            "source_proposal_id": source_proposal_id,
            "target": target,
            "patch": {
                "change_kind": change_kind,
                "set_fields": set_fields,
            },
            "source": source(observation_id, "revision-1"),
        }
    )


def target_selector(
    system: dict[str, Any],
    *,
    catalog_revision: int = 2,
    feature_id: str = FEATURE_ID,
    work_package_id: str = WORK_PACKAGE_ID,
) -> dict[str, Any]:
    scope = system["scope"]
    return {
        "selector_version": PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
        "project_id": PROJECT_ID,
        "governed_scope_ref": scope.scope_ref,
        "acl_version": scope.acl_version,
        "lifecycle_epoch": scope.lifecycle_epoch,
        "catalog_revision": catalog_revision,
        "feature_id": feature_id,
        "work_package_id": work_package_id,
    }


def contribution(
    system: dict[str, Any],
    *,
    observation_id: str,
    contributor_role: str,
    source_id: str,
    source_revision: str,
    source_kind: str = "authenticated_mcp",
    completion_claim: bool = False,
    progress_delta: str = "Implementation progressed.",
    blocker_delta: str = "",
    verification_claim: str = "",
    catalog_revision: int = 2,
    feature_id: str = FEATURE_ID,
    work_package_id: str = WORK_PACKAGE_ID,
) -> dict[str, Any]:
    scope = system["scope"]
    return with_payload_hash(
        {
            "observation_schema": PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
            "observation_kind": "work_package_contribution",
            "observation_id": observation_id,
            "payload_hash": "",
            "project_id": PROJECT_ID,
            "governed_scope_ref": scope.scope_ref,
            "expected_acl_version": scope.acl_version,
            "observed_scope_lifecycle_epoch": scope.lifecycle_epoch,
            "catalog_revision": catalog_revision,
            "target_selector": target_selector(
                system,
                catalog_revision=catalog_revision,
                feature_id=feature_id,
                work_package_id=work_package_id,
            ),
            "contributor_role": contributor_role,
            "observed_stage": "implementation",
            "understanding_delta": "This package owns the Sidecar adapter.",
            "approach_delta": "Use the final bounded Progress protocol.",
            "execution_plan_delta": "Implement, review, and verify the adapter.",
            "progress_delta": progress_delta,
            "blocker_delta": blocker_delta,
            "next_action_delta": "Run the required integration scenario.",
            "completion_claim": completion_claim,
            "verification_claim": verification_claim,
            "evidence_refs": [evidence_ref(source_revision)],
            "source": source(
                source_id,
                source_revision,
                source_kind=source_kind,
            ),
        }
    )


def verification(
    system: dict[str, Any],
    *,
    observation_id: str,
    expected_revision: int,
    result: str = "passed",
    action: str = "attest",
    supersedes: str = "",
    include_required_check: bool = True,
    subject_revision: str = "commit-a",
    work_package_id: str = WORK_PACKAGE_ID,
    catalog_revision: int = 2,
    feature_id: str = FEATURE_ID,
) -> dict[str, Any]:
    scope = system["scope"]
    check_results = []
    if action == "attest":
        check_results = [
            {
                "check_id": (
                    "integration-check"
                    if include_required_check
                    else "non-required-check"
                ),
                "result": result,
                "summary": f"Integration check {result}.",
                "evidence_refs": [evidence_ref(f"verification-{expected_revision}")],
            }
        ]
    return with_payload_hash(
        {
            "observation_schema": PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
            "observation_kind": "verification_attestation",
            "observation_id": observation_id,
            "payload_hash": "",
            "project_id": PROJECT_ID,
            "governed_scope_ref": scope.scope_ref,
            "expected_acl_version": scope.acl_version,
            "observed_scope_lifecycle_epoch": scope.lifecycle_epoch,
            "catalog_revision": catalog_revision,
            "expected_verification_revision": expected_revision,
            "target_selector": target_selector(
                system,
                catalog_revision=catalog_revision,
                feature_id=feature_id,
                work_package_id=work_package_id,
            ),
            "attestation_action": action,
            "supersedes_attestation_id": supersedes,
            "check_results": check_results,
            "delivery_subject_selector": {
                "subject_kind": "commit",
                "subject_id": "repository-a",
                "subject_revision": subject_revision,
                "subject_digest": sha256_text(subject_revision),
                "source_system": "git",
                "observed_at": "2026-07-27T08:10:00+00:00",
            },
            "result_source": {
                "source_kind": "authenticated_mcp_attestation",
                "source_ref": f"attestation-source-{observation_id}",
            },
            "occurred_at": "2026-07-27T08:10:00+00:00",
        }
    )


def participation_change(
    system: dict[str, Any],
    *,
    mode: str,
    expected_revision: int,
    attention_modes: list[str] | None = None,
) -> dict[str, Any]:
    scope = system["scope"]
    return {
        "project_id": PROJECT_ID,
        "governed_scope_ref": scope.scope_ref,
        "expected_acl_version": scope.acl_version,
        "observed_scope_lifecycle_epoch": scope.lifecycle_epoch,
        "participation_mode": mode,
        "allowed_attention_modes": list(attention_modes or []),
        "expected_grant_revision": expected_revision,
    }


def enable_background_participation(
    system: dict[str, Any],
    *,
    user_id: str = MAINTAINER_ID,
    attention_modes: list[str] | None = None,
) -> dict[str, Any]:
    service: PublicProjectWorkService = system["service"]
    return service.set_participation(
        principal(user_id),
        participation_change(
            system,
            mode="background_contribution",
            expected_revision=0,
            attention_modes=attention_modes or ["verify"],
        ),
    )


def catalog_proposal(
    system: dict[str, Any],
    *,
    proposal_id: str = "proposal-a",
    base_catalog_revision: int = 2,
    proposal_kind: str = "maintainer_catalog_change",
    origin_work_package_selector: dict[str, Any] | None = None,
    target: dict[str, str] | None = None,
    patch: dict[str, Any] | None = None,
    missing_fact: str = "Confirm the changed delivery date.",
    expires_at: str = "2026-08-20T08:00:00+00:00",
) -> dict[str, Any]:
    scope = system["scope"]
    return with_payload_hash(
        {
            "proposal_schema": PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA,
            "proposal_id": proposal_id,
            "payload_hash": "",
            "project_id": PROJECT_ID,
            "governed_scope_ref": scope.scope_ref,
            "expected_acl_version": scope.acl_version,
            "observed_scope_lifecycle_epoch": scope.lifecycle_epoch,
            "base_catalog_revision": base_catalog_revision,
            "proposal_kind": proposal_kind,
            "origin_work_package_selector": deepcopy(
                origin_work_package_selector
            ),
            "target": deepcopy(
                target
                or {
                    "target_kind": "feature",
                    "workstream_id": "",
                    "feature_id": FEATURE_ID,
                    "work_package_id": "",
                }
            ),
            "patch": deepcopy(
                patch
                or {
                    "change_kind": "patch",
                    "set_fields": {"planned_end": "2026-08-12"},
                }
            ),
            "explicitness": "inferred",
            "source": source(
                "conversation-window-a",
                "cursor-10-20",
                source_kind="conversation_window",
            ),
            "missing_fact": missing_fact,
            "expires_at": expires_at,
        }
    )


@pytest.fixture
def central_system(tmp_path: Path) -> dict[str, Any]:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    project = ProjectRecord(
        project_id=PROJECT_ID,
        display_name="Project A",
        workspace_ids=["workspace-a"],
        governance_state="public",
        access_principals=[f"team:{TEAM_ID}"],
        maintainers=[ProjectMaintainer(MAINTAINER_ID)],
        member_user_ids=[
            OWNER_ID,
            CONTRIBUTOR_ID,
            REVIEWER_ID,
            TESTER_ID,
            ACCEPTANCE_ID,
        ],
        created_by=MAINTAINER_ID,
    )
    scope_directory = GovernedScopeDirectory(paths)
    scope = GovernedScopeProjector(scope_directory).project_project_record(project)
    generated = CentralGeneratedAssetRepository(
        paths,
        scope_directory=scope_directory,
    )
    service = InternalObservationTestService(
        paths,
        scope_directory=scope_directory,
        project_provider=lambda project_id: project if project_id == PROJECT_ID else None,
        generated_repository=generated,
    )
    return {
        "paths": paths,
        "project": project,
        "scope": scope,
        "scope_directory": scope_directory,
        "generated": generated,
        "service": service,
    }


def catalog_transaction(
    system: dict[str, Any],
    *,
    command_id: str,
    expected_revision: int,
    changes: list[dict[str, Any]],
    dry_run: bool = False,
) -> dict[str, Any]:
    scope = system["scope"]
    return with_payload_hash(
        {
            "transaction_schema": PUBLIC_PROJECT_WORK_CATALOG_TRANSACTION_SCHEMA,
            "command_id": command_id,
            "payload_hash": "",
            "project_id": PROJECT_ID,
            "governed_scope_ref": scope.scope_ref,
            "expected_acl_version": scope.acl_version,
            "observed_scope_lifecycle_epoch": scope.lifecycle_epoch,
            "expected_catalog_revision": expected_revision,
            "changes": changes,
            "proposal_acceptance_ids": [],
            "proposal_rejections": [],
            "dry_run": dry_run,
        }
    )


def transaction_feature_change(
    feature_id: str,
    *,
    owner_user_id: str = OWNER_ID,
    dependency_ids: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "client_ref": feature_id,
        "target": {
            "target_kind": "feature",
            "workstream_id": "",
            "feature_id": feature_id,
            "work_package_id": "",
        },
        "patch": {
            "change_kind": "upsert",
            "set_fields": {
                "title": f"Feature {feature_id}",
                "goal_and_boundary": f"Deliver {feature_id}.",
                "primary_owner_user_id": owner_user_id,
                "participant_user_ids": [owner_user_id],
                "coordinator_user_ids": [MAINTAINER_ID],
                "dependency_feature_ids": list(dependency_ids or []),
                "business_lifecycle": "planned",
                "current_stage_id": "planning",
                "verification_policy": verification_policy(feature=True),
            },
        },
    }


def transaction_work_package_change(
    feature_id: str,
    work_package_id: str,
    *,
    dependency_ids: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "client_ref": work_package_id,
        "target": {
            "target_kind": "work_package",
            "workstream_id": "",
            "feature_id": feature_id,
            "work_package_id": work_package_id,
        },
        "patch": {
            "change_kind": "upsert",
            "set_fields": {
                "title": f"Work package {work_package_id}",
                "goal_and_boundary": f"Deliver {work_package_id}.",
                "primary_owner_user_id": OWNER_ID,
                "contributor_user_ids": [OWNER_ID],
                "reviewer_user_ids": [REVIEWER_ID],
                "tester_user_ids": [TESTER_ID],
                "acceptance_owner_user_ids": [ACCEPTANCE_ID],
                "dependency_work_package_ids": list(dependency_ids or []),
                "required": True,
                "business_lifecycle": "planned",
                "current_stage_id": "planning",
                "stages": [
                    {"stage_id": "planning", "title": "Plan", "sequence": 1},
                    {
                        "stage_id": "implementation",
                        "title": "Implement",
                        "sequence": 2,
                    },
                    {"stage_id": "verification", "title": "Verify", "sequence": 3},
                    {"stage_id": "acceptance", "title": "Accept", "sequence": 4},
                ],
                "bound_development_document_refs": [],
                "verification_policy": verification_policy(),
            },
        },
    }


def test_catalog_transaction_creates_full_demo_in_one_revision_and_replays(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    changes: list[dict[str, Any]] = []
    package_count = 0
    for feature_index in range(7):
        feature_id = f"feature-batch-{feature_index + 1}"
        changes.append(transaction_feature_change(feature_id))
        count = 4 if feature_index == 0 else 3
        previous = ""
        for package_index in range(count):
            package_count += 1
            work_package_id = f"work-package-batch-{package_count}"
            changes.append(
                transaction_work_package_change(
                    feature_id,
                    work_package_id,
                    dependency_ids=[previous] if previous else [],
                )
            )
            previous = work_package_id
    assert package_count == 22
    command = catalog_transaction(
        central_system,
        command_id="catalog-batch-command",
        expected_revision=0,
        changes=changes,
    )

    receipt = service.apply_catalog_transaction(
        principal(MAINTAINER_ID), command
    )
    replay = service.apply_catalog_transaction(
        principal(MAINTAINER_ID), command
    )

    assert receipt["status"] == "committed"
    assert receipt["base_revision"] == 0
    assert receipt["committed_revision"] == 1
    assert replay == {**receipt, "idempotent": True}
    state = service.store.current_project_state(PROJECT_ID)
    assert state is not None
    catalog = json.loads(str(state["catalog_json"]))
    assert int(state["catalog_revision"]) == 1
    assert len(catalog["features"]) == 7
    assert len(catalog["work_packages"]) == 22
    with service.store.connect() as db:
        revisions = db.execute(
            "SELECT catalog_revision FROM catalog_revisions WHERE project_id=? ORDER BY catalog_revision",
            (PROJECT_ID,),
        ).fetchall()
    assert [int(row["catalog_revision"]) for row in revisions] == [0, 1]


def test_priority_entry_query_closure_proves_global_dependency_answer(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature_id = "feature-priority-entry"
    entry_id = "wp-priority-entry"
    ready_successor_id = "wp-ready-after-entry"
    intermediate_id = "wp-intermediate-blocker"
    waiting_successor_id = "wp-waiting-after-entry"
    command = catalog_transaction(
        central_system,
        command_id="catalog-priority-entry-proof",
        expected_revision=0,
        changes=[
            transaction_feature_change(feature_id),
            transaction_work_package_change(feature_id, entry_id),
            transaction_work_package_change(
                feature_id,
                ready_successor_id,
                dependency_ids=[entry_id],
            ),
            transaction_work_package_change(
                feature_id,
                intermediate_id,
                dependency_ids=[ready_successor_id],
            ),
            transaction_work_package_change(
                feature_id,
                waiting_successor_id,
                dependency_ids=[entry_id, intermediate_id],
            ),
        ],
    )
    receipt = service.apply_catalog_transaction(
        principal(MAINTAINER_ID), command
    )
    assert receipt["status"] == "committed"
    drain_progress(service)

    result = service.query_assist_delta(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        max_total_items=3,
        result_extent="bounded",
        focus={
            "workstream_ids": [],
            "feature_ids": [],
            "work_package_ids": [],
        },
        known_work_view_token=None,
        baseline_mode="establish",
        page_size=3,
        analysis_kind="priority_entry",
    )

    assert result["status"] == "changed"
    assert len(result["relevant_work_items"]) == 1
    assert result["relevant_work_items"][0]["work_package_id"] == entry_id
    closure = result["query_closure"]
    assert closure["coverage_complete"] is True
    assert closure["answer_ready"] is True
    assert closure["total_work_packages"] == 4
    assert closure["unfinished_work_packages"] == 4
    assert PUBLIC_WORK_QUERY_CLOSURE_SCHEMA == "public_work_query_closure.v2"
    assert closure["schema"] == PUBLIC_WORK_QUERY_CLOSURE_SCHEMA
    assert closure["dependency_root_count"] == 1
    assert closure["dependency_root_ids"] == [entry_id]
    assert closure["unique_entry"]["work_package_id"] == entry_id
    successors = {
        item["work_package_id"]: item
        for item in closure["direct_successors"]
    }
    assert set(successors) == {ready_successor_id, waiting_successor_id}
    assert successors[ready_successor_id][
        "remaining_blocking_dependency_ids_after_entry"
    ] == []
    assert successors[ready_successor_id][
        "dependency_gate_cleared_after_entry"
    ] is True
    assert successors[waiting_successor_id][
        "remaining_blocking_dependency_ids_after_entry"
    ] == [intermediate_id]
    assert successors[waiting_successor_id][
        "dependency_gate_cleared_after_entry"
    ] is False
    assert closure["proof_digest"].startswith("sha256:")
    assert len(closure["proof_digest"]) == 71

    legacy_focus_digest = sha256_text(
        json.dumps(
            {
                "mode": "role_query",
                "query": "",
                "limit": 3,
                "response_schema": (
                    ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA
                ),
                "coverage_complete": True,
                "analysis_kind": "priority_entry",
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    legacy_token = {
        **result["work_view_token"],
        "focus_digest": legacy_focus_digest,
    }
    with pytest.raises(
        PublicProjectWorkContractError,
        match="assist_public_project_work_delta_recheck_scope_mismatch",
    ):
        service.query_assist_delta(
            principal(MAINTAINER_ID),
            PROJECT_ID,
            query="",
            max_total_items=3,
            result_extent="bounded",
            focus={
                "workstream_ids": [],
                "feature_ids": [],
                "work_package_ids": [],
            },
            known_work_view_token=legacy_token,
            baseline_mode="recheck",
            page_size=3,
            analysis_kind="priority_entry",
        )


def test_priority_entry_successor_actionability_respects_business_lifecycle(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature_id = "feature-successor-actionability"
    entry_id = "wp-successor-entry"
    lifecycle_cases = {
        "wp-successor-paused": ("paused", "paused"),
        "wp-successor-cancelled": ("cancelled", "terminal_lifecycle"),
        "wp-successor-archived": ("archived", "terminal_lifecycle"),
    }
    successor_changes: list[dict[str, Any]] = []
    for work_package_id, (lifecycle, _expected) in lifecycle_cases.items():
        change = transaction_work_package_change(
            feature_id,
            work_package_id,
            dependency_ids=[entry_id],
        )
        change["patch"]["set_fields"]["business_lifecycle"] = lifecycle
        successor_changes.append(change)
    receipt = service.apply_catalog_transaction(
        principal(MAINTAINER_ID),
        catalog_transaction(
            central_system,
            command_id="catalog-successor-actionability",
            expected_revision=0,
            changes=[
                transaction_feature_change(feature_id),
                transaction_work_package_change(feature_id, entry_id),
                *successor_changes,
            ],
        ),
    )
    assert receipt["status"] == "committed"
    drain_progress(service)

    result = service.query_assist_delta(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        max_total_items=3,
        result_extent="bounded",
        focus={
            "workstream_ids": [],
            "feature_ids": [],
            "work_package_ids": [],
        },
        known_work_view_token=None,
        baseline_mode="establish",
        page_size=3,
        analysis_kind="priority_entry",
    )

    closure = result["query_closure"]
    assert closure["dependency_root_ids"] == [entry_id]
    successors = {
        item["work_package_id"]: item
        for item in closure["direct_successors"]
    }
    assert set(successors) == set(lifecycle_cases)
    for work_package_id, (lifecycle, expected_reason) in lifecycle_cases.items():
        successor = successors[work_package_id]
        assert successor["business_lifecycle"] == lifecycle
        assert successor["has_reported_blocker"] is False
        assert successor["dependency_gate_cleared_after_entry"] is True
        assert successor["becomes_actionable_after_entry"] is False
        assert successor["actionability_after_entry"] == expected_reason


def test_priority_entry_successor_actionability_respects_reported_blocker(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature_id = "feature-successor-reported-blocker"
    entry_id = "wp-successor-reported-blocker-entry"
    successor_id = "wp-successor-reported-blocker"
    receipt = service.apply_catalog_transaction(
        principal(MAINTAINER_ID),
        catalog_transaction(
            central_system,
            command_id="catalog-successor-reported-blocker",
            expected_revision=0,
            changes=[
                transaction_feature_change(feature_id),
                transaction_work_package_change(feature_id, entry_id),
                transaction_work_package_change(
                    feature_id,
                    successor_id,
                    dependency_ids=[entry_id],
                ),
            ],
        ),
    )
    assert receipt["status"] == "committed"
    drain_progress(service)

    blocked = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="successor-reported-blocker-progress",
            contributor_role="primary_owner",
            source_id="successor-reported-blocker-source",
            source_revision="revision-1",
            blocker_delta="A maintainer decision is still required.",
            catalog_revision=1,
            feature_id=feature_id,
            work_package_id=successor_id,
        ),
    )
    assert blocked["work_package_status"] == "blocked"
    drain_progress(service)

    result = service.query_assist_delta(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        max_total_items=3,
        result_extent="bounded",
        focus={
            "workstream_ids": [],
            "feature_ids": [],
            "work_package_ids": [],
        },
        known_work_view_token=None,
        baseline_mode="establish",
        page_size=3,
        analysis_kind="priority_entry",
    )

    closure = result["query_closure"]
    assert closure["dependency_root_ids"] == [entry_id]
    assert len(closure["direct_successors"]) == 1
    successor = closure["direct_successors"][0]
    assert successor["work_package_id"] == successor_id
    assert successor["has_reported_blocker"] is True
    assert successor["dependency_gate_cleared_after_entry"] is True
    assert successor["becomes_actionable_after_entry"] is False
    assert successor["actionability_after_entry"] == "reported_blocker"


def test_priority_entry_keeps_reported_blocked_dependency_root(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature_id = "feature-reported-blocked-root"
    root_id = "wp-reported-blocked-root"
    successor_id = "wp-after-reported-blocked-root"
    receipt = service.apply_catalog_transaction(
        principal(MAINTAINER_ID),
        catalog_transaction(
            central_system,
            command_id="catalog-reported-blocked-root",
            expected_revision=0,
            changes=[
                transaction_feature_change(feature_id),
                transaction_work_package_change(feature_id, root_id),
                transaction_work_package_change(
                    feature_id,
                    successor_id,
                    dependency_ids=[root_id],
                ),
            ],
        ),
    )
    assert receipt["status"] == "committed"
    drain_progress(service)

    blocked = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="reported-blocked-root-progress",
            contributor_role="primary_owner",
            source_id="reported-blocked-root-source",
            source_revision="revision-1",
            blocker_delta="A maintainer decision is still required.",
            catalog_revision=1,
            feature_id=feature_id,
            work_package_id=root_id,
        ),
    )
    assert blocked["work_package_status"] == "blocked"
    drain_progress(service)

    result = service.query_assist_delta(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        max_total_items=3,
        result_extent="bounded",
        focus={
            "workstream_ids": [],
            "feature_ids": [],
            "work_package_ids": [],
        },
        known_work_view_token=None,
        baseline_mode="establish",
        page_size=3,
        analysis_kind="priority_entry",
    )

    assert result["status"] == "changed"
    assert len(result["relevant_work_items"]) == 1
    root_item = result["relevant_work_items"][0]
    assert root_item["work_package_id"] == root_id
    assert root_item["status"] == "blocked"
    assert root_item["compact"]["delivery_state"][
        "has_reported_blocker"
    ] is True
    selector = validate_public_project_work_selector(
        root_item["exact_selector"], expected_project_id=PROJECT_ID
    )
    assert selector["object_kind"] == "work_package"
    assert selector["work_package_id"] == root_id

    closure = result["query_closure"]
    assert closure["schema"] == PUBLIC_WORK_QUERY_CLOSURE_SCHEMA
    assert closure["answer_ready"] is True
    assert closure["dependency_root_count"] == 1
    assert closure["dependency_root_ids"] == [root_id]
    assert closure["unique_entry"]["status"] == "blocked"
    assert closure["unique_entry"]["current_blocking_dependency_ids"] == []
    assert closure["unique_entry"]["verification_status"] == "missing"
    assert [
        item["work_package_id"] for item in closure["direct_successors"]
    ] == [successor_id]


def test_priority_entry_zero_dependency_root_has_no_fallback_item(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature_id = "feature-zero-dependency-root"
    terminal_dependency_id = "wp-terminal-unfinished-dependency"
    waiting_id = "wp-waiting-on-terminal-dependency"
    terminal_dependency = transaction_work_package_change(
        feature_id,
        terminal_dependency_id,
    )
    terminal_dependency["patch"]["set_fields"][
        "business_lifecycle"
    ] = "archived"
    receipt = service.apply_catalog_transaction(
        principal(MAINTAINER_ID),
        catalog_transaction(
            central_system,
            command_id="catalog-zero-dependency-root",
            expected_revision=0,
            changes=[
                transaction_feature_change(feature_id),
                terminal_dependency,
                transaction_work_package_change(
                    feature_id,
                    waiting_id,
                    dependency_ids=[terminal_dependency_id],
                ),
            ],
        ),
    )
    assert receipt["status"] == "committed"
    drain_progress(service)

    result = service.query_assist_delta(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        max_total_items=3,
        result_extent="bounded",
        focus={
            "workstream_ids": [],
            "feature_ids": [],
            "work_package_ids": [],
        },
        known_work_view_token=None,
        baseline_mode="establish",
        page_size=3,
        analysis_kind="priority_entry",
    )

    assert result["status"] == "changed"
    assert result["relevant_work_items"] == []
    closure = result["query_closure"]
    assert closure["schema"] == PUBLIC_WORK_QUERY_CLOSURE_SCHEMA
    assert closure["coverage_complete"] is True
    assert closure["answer_ready"] is False
    assert closure["unfinished_work_packages"] == 1
    assert closure["dependency_root_count"] == 0
    assert closure["dependency_root_ids"] == []
    assert closure["unique_entry"] == {}
    assert closure["direct_successors"] == []
    assert closure["reasons"] == ["dependency_root_not_unique"]


def test_priority_entry_multiple_dependency_roots_has_no_body_items(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature_id = "feature-multiple-dependency-roots"
    first_root_id = "wp-first-dependency-root"
    second_root_id = "wp-second-dependency-root"
    receipt = service.apply_catalog_transaction(
        principal(MAINTAINER_ID),
        catalog_transaction(
            central_system,
            command_id="catalog-multiple-dependency-roots",
            expected_revision=0,
            changes=[
                transaction_feature_change(feature_id),
                transaction_work_package_change(feature_id, first_root_id),
                transaction_work_package_change(feature_id, second_root_id),
            ],
        ),
    )
    assert receipt["status"] == "committed"
    drain_progress(service)

    result = service.query_assist_delta(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        max_total_items=3,
        result_extent="bounded",
        focus={
            "workstream_ids": [],
            "feature_ids": [],
            "work_package_ids": [],
        },
        known_work_view_token=None,
        baseline_mode="establish",
        page_size=3,
        analysis_kind="priority_entry",
    )

    assert result["status"] == "changed"
    assert result["relevant_work_items"] == []
    closure = result["query_closure"]
    assert closure["schema"] == PUBLIC_WORK_QUERY_CLOSURE_SCHEMA
    assert closure["coverage_complete"] is True
    assert closure["answer_ready"] is False
    assert closure["unfinished_work_packages"] == 2
    assert closure["dependency_root_count"] == 2
    assert closure["dependency_root_ids"] == sorted(
        [first_root_id, second_root_id]
    )
    assert closure["unique_entry"] == {}
    assert closure["direct_successors"] == []
    assert closure["reasons"] == ["dependency_root_not_unique"]


def test_natural_language_query_resolves_one_exact_work_title_and_feature_summary(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature_id = "feature-readable-progress"
    target_id = "wp-outbox-receipt-pending-merge"
    lexical_neighbor_id = "wp-receipt-query-adapter"
    feature_change = transaction_feature_change(feature_id)
    feature_change["patch"]["set_fields"].update(
        {
            "title": "任务进度可靠提交",
            "goal_and_boundary": "保证任务进度可靠提交并可恢复。",
        }
    )
    target_change = transaction_work_package_change(feature_id, target_id)
    target_change["patch"]["set_fields"].update(
        {
            "title": "Outbox、Receipt 与 Pending Merge",
            "goal_and_boundary": "实现可靠提交、中断恢复和回执收敛。",
        }
    )
    lexical_neighbor = transaction_work_package_change(
        feature_id, lexical_neighbor_id
    )
    lexical_neighbor["patch"]["set_fields"].update(
        {
            "title": "Receipt 查询适配",
            "goal_and_boundary": "为查询端提供 receipt 状态。",
        }
    )
    receipt = service.apply_catalog_transaction(
        principal(MAINTAINER_ID),
        catalog_transaction(
            central_system,
            command_id="catalog-readable-progress-query",
            expected_revision=0,
            changes=[feature_change, target_change, lexical_neighbor],
        ),
    )
    assert receipt["status"] == "committed"
    drain_progress(service)

    result = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="Outbox、Receipt 与 Pending Merge 这个任务做得怎么样了",
        limit=20,
    )

    assert result["query_summary"]["matched_total"] == 1
    assert result["query_summary"]["target_resolution"] == {
        "mode": "unique_title_or_alias",
        "is_unique": True,
        "resolved_object": {
            "object_kind": "work_package",
            "title": "Outbox、Receipt 与 Pending Merge",
            "feature_id": feature_id,
            "work_package_id": target_id,
        },
    }
    assert [
        item["work_package_id"] for item in result["relevant_work_items"]
    ] == [target_id]
    assert result["query_summary"]["feature_count"] == 1
    feature_summary = result["query_summary"]["feature_summaries"][0]
    assert feature_summary["title"] == "任务进度可靠提交"
    assert feature_summary["work_package_count"] == 2
    assert feature_summary["work_package_progress_counts"][
        "no_progress_observed"
    ] == 2
    assert result["query_summary"]["work_package_progress_counts"] == {
        "matched": 1,
        "no_progress_observed": 1,
        "implementation_in_progress": 0,
        "implementation_reported_complete": 0,
        "verification_pending_after_completion_claim": 0,
        "reported_blocker": 0,
        "waiting_on_dependency": 0,
        "formal_done": 0,
        "verification_failed": 0,
    }

    feature_result = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="任务进度可靠提交这个功能做得怎么样了",
        limit=20,
    )
    assert feature_result["query_summary"]["matched_total"] == 1
    assert feature_result["query_summary"]["target_resolution"]["resolved_object"] == {
        "object_kind": "feature",
        "title": "任务进度可靠提交",
        "feature_id": feature_id,
        "work_package_id": "",
    }
    assert [
        item["object_kind"] for item in feature_result["relevant_work_items"]
    ] == ["feature"]
    assert feature_result["query_summary"]["feature_summaries"][0][
        "work_package_count"
    ] == 2


@pytest.mark.parametrize("invalid_index", [0, 1, 2])
def test_catalog_transaction_any_invalid_change_rolls_back_all_business_state(
    central_system: dict[str, Any],
    invalid_index: int,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    changes = [
        transaction_feature_change(f"feature-atomic-{index}")
        for index in range(3)
    ]
    changes[invalid_index] = transaction_feature_change(
        f"feature-atomic-{invalid_index}", owner_user_id="gz9999"
    )
    command = catalog_transaction(
        central_system,
        command_id=f"catalog-atomic-failure-{invalid_index}",
        expected_revision=0,
        changes=changes,
    )

    with pytest.raises(
        PublicProjectWorkAuthorizationError,
        match="public_project_work_catalog_user_outside_project",
    ):
        service.apply_catalog_transaction(principal(MAINTAINER_ID), command)

    state = service.store.current_project_state(PROJECT_ID)
    assert state is not None
    catalog = json.loads(str(state["catalog_json"]))
    assert int(state["catalog_revision"]) == 0
    assert catalog["features"] == []
    with service.store.connect() as db:
        assert db.execute(
            "SELECT COUNT(*) FROM feature_verification_state WHERE project_id=?",
            (PROJECT_ID,),
        ).fetchone()[0] == 0
        assert db.execute(
            "SELECT COUNT(*) FROM terminal_receipts WHERE receipt_id=?",
            (str(command["command_id"]),),
        ).fetchone()[0] == 0


def establish_catalog(
    system: dict[str, Any],
    *,
    feature_policy: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    service: PublicProjectWorkService = system["service"]
    feature = catalog_change(
        system,
        observation_id="catalog-feature-a",
        expected_revision=0,
        target={
            "target_kind": "feature",
            "workstream_id": "",
            "feature_id": FEATURE_ID,
            "work_package_id": "",
        },
        set_fields={
            "title": "Context protocol integration",
            "aliases": ["protocol integration"],
            "goal_and_boundary": "Deliver the bounded context protocol.",
            "milestone_id": "milestone-a",
            "module_id": "module-a",
            "area": "governance",
            "release": "demo-final",
            "planned_start": "2026-07-27",
            "planned_end": "2026-08-10",
            "primary_owner_user_id": OWNER_ID,
            "participant_user_ids": [OWNER_ID, CONTRIBUTOR_ID, TESTER_ID],
            "coordinator_user_ids": [MAINTAINER_ID],
            "dependency_feature_ids": [],
            "business_lifecycle": "active",
            "current_stage_id": "implementation",
            "verification_policy": deepcopy(
                feature_policy
                if feature_policy is not None
                else verification_policy(feature=True)
            ),
        },
    )
    feature_receipt = service.submit_observation(principal(MAINTAINER_ID), feature)
    work_package = catalog_change(
        system,
        observation_id="catalog-work-package-a",
        expected_revision=1,
        target={
            "target_kind": "work_package",
            "workstream_id": "",
            "feature_id": FEATURE_ID,
            "work_package_id": WORK_PACKAGE_ID,
        },
        set_fields={
            "title": "Implement the Sidecar adapter",
            "aliases": ["sidecar adapter"],
            "goal_and_boundary": "Own the bounded adapter implementation.",
            "planned_start": "2026-07-27",
            "planned_end": "2026-08-03",
            "primary_owner_user_id": OWNER_ID,
            "contributor_user_ids": [CONTRIBUTOR_ID],
            "reviewer_user_ids": [REVIEWER_ID],
            "tester_user_ids": [TESTER_ID],
            "acceptance_owner_user_ids": [ACCEPTANCE_ID],
            "dependency_work_package_ids": [],
            "required": True,
            "business_lifecycle": "active",
            "current_stage_id": "implementation",
            "stages": [
                {
                    "stage_id": "implementation",
                    "title": "Implementation",
                    "sequence": 1,
                }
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
    )
    package_receipt = service.submit_observation(
        principal(MAINTAINER_ID), work_package
    )
    return feature_receipt, package_receipt


def drain_progress(service: PublicProjectWorkService) -> None:
    for _ in range(10):
        result = service.process_pending(limit=100)
        if (
            result["merge_units"]["claimed"] == 0
            and result["projection"]["status"] == "idle"
        ):
            return
    raise AssertionError("public project work processing did not quiesce")


def test_feature_summary_aggregates_mixed_delivery_states_from_central_facts(
    central_system: dict[str, Any],
) -> None:
    """R404 fixture: one Feature carries progress, completion and a real blocker."""

    service: PublicProjectWorkService = central_system["service"]
    feature_id = "feature-mixed-delivery"
    in_progress_id = "wp-mixed-in-progress"
    completed_id = "wp-mixed-completed"
    blocked_id = "wp-mixed-blocked"
    receipt = service.apply_catalog_transaction(
        principal(MAINTAINER_ID),
        catalog_transaction(
            central_system,
            command_id="catalog-feature-mixed-delivery",
            expected_revision=0,
            changes=[
                transaction_feature_change(feature_id),
                transaction_work_package_change(feature_id, in_progress_id),
                transaction_work_package_change(feature_id, completed_id),
                transaction_work_package_change(feature_id, blocked_id),
            ],
        ),
    )
    catalog_revision = int(receipt["committed_revision"])

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="mixed-delivery-in-progress",
            contributor_role="primary_owner",
            source_id="mixed-in-progress-window",
            source_revision="revision-1",
            progress_delta="Implementation is actively progressing.",
            catalog_revision=catalog_revision,
            feature_id=feature_id,
            work_package_id=in_progress_id,
        ),
    )
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="mixed-delivery-completed",
            contributor_role="primary_owner",
            source_id="mixed-completed-window",
            source_revision="revision-1",
            completion_claim=True,
            progress_delta="Implementation and tests are reported complete.",
            catalog_revision=catalog_revision,
            feature_id=feature_id,
            work_package_id=completed_id,
        ),
    )
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="mixed-delivery-blocked",
            contributor_role="primary_owner",
            source_id="mixed-blocked-window",
            source_revision="revision-1",
            progress_delta="Implementation reached the ownership boundary.",
            blocker_delta="A maintainer ownership decision is required.",
            catalog_revision=catalog_revision,
            feature_id=feature_id,
            work_package_id=blocked_id,
        ),
    )
    drain_progress(service)

    context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query=f"Feature {feature_id}",
        limit=20,
    )
    feature = next(
        item
        for item in context["query_summary"]["feature_summaries"]
        if item["feature_id"] == feature_id
    )
    counts = feature["work_package_progress_counts"]
    assert counts["implementation_in_progress"] == 1
    assert counts["implementation_reported_complete"] == 1
    assert counts["verification_pending_after_completion_claim"] == 1
    assert counts["reported_blocker"] == 1
    assert counts["formal_done"] == 0
    assert counts["verification_failed"] == 0

    notables = feature["notable_work_packages"]
    assert [
        item["work_package_id"]
        for item in notables["implementation_in_progress"]
    ] == [in_progress_id]
    assert [
        item["work_package_id"]
        for item in notables["implementation_reported_complete"]
    ] == [completed_id]
    assert [
        item["work_package_id"]
        for item in notables["reported_blocker"]
    ] == [blocked_id]
    assert all(
        truncated is False
        for truncated in feature["notable_work_packages_truncated"].values()
    )
    # These are orthogonal facts: the same completed package is also pending
    # Verification, so callers must never sum categories into a completion rate.
    assert (
        counts["implementation_reported_complete"]
        + counts["verification_pending_after_completion_claim"]
        + counts["reported_blocker"]
    ) == 3
    assert feature["work_package_count"] == 3


@pytest.mark.parametrize(
    ("stale_acl_delta", "stale_lifecycle_delta"),
    [(-1, 0), (0, -1)],
)
def test_project_scope_fence_never_regresses_authority_or_generation(
    central_system: dict[str, Any],
    stale_acl_delta: int,
    stale_lifecycle_delta: int,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    initial_scope = deepcopy(central_system["scope"])
    service._ensure_project_state(central_system["project"], initial_scope)

    advanced_scope = deepcopy(initial_scope)
    advanced_scope.acl_version += 1
    advanced_scope.lifecycle_epoch += 1
    advanced_scope.access_principals = [
        f"team:{TEAM_ID}",
        f"user:{MAINTAINER_ID}",
    ]
    service._ensure_project_state(central_system["project"], advanced_scope)
    advanced_state = service.store.current_project_state(PROJECT_ID)
    assert advanced_state is not None

    stale_scope = deepcopy(advanced_scope)
    stale_scope.acl_version += stale_acl_delta
    stale_scope.lifecycle_epoch += stale_lifecycle_delta
    if stale_acl_delta:
        stale_scope.access_principals = [f"team:{TEAM_ID}"]
    with pytest.raises(
        PublicProjectWorkStaleError,
        match="public_project_work_scope_fence_stale",
    ):
        service._ensure_project_state(central_system["project"], stale_scope)

    after_stale = service.store.current_project_state(PROJECT_ID)
    assert after_stale is not None
    assert {
        key: after_stale[key]
        for key in (
            "governed_scope_ref",
            "scope_acl_version",
            "scope_lifecycle_epoch",
            "access_principals_json",
            "source_generation",
            "query_view_generation",
        )
    } == {
        key: advanced_state[key]
        for key in (
            "governed_scope_ref",
            "scope_acl_version",
            "scope_lifecycle_epoch",
            "access_principals_json",
            "source_generation",
            "query_view_generation",
        )
    }


def test_project_scope_fence_rejects_unversioned_acl_material_change(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    current_scope = deepcopy(central_system["scope"])
    service._ensure_project_state(central_system["project"], current_scope)
    before = service.store.current_project_state(PROJECT_ID)
    assert before is not None

    conflicting_scope = deepcopy(current_scope)
    conflicting_scope.access_principals = [
        f"team:{TEAM_ID}",
        f"user:{MAINTAINER_ID}",
    ]
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_scope_acl_material_conflict",
    ):
        service._ensure_project_state(
            central_system["project"], conflicting_scope
        )

    assert service.store.current_project_state(PROJECT_ID) == before


def test_resultant_catalog_gate_closes_feature_and_package_responsibility(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature_target = {
        "target_kind": "feature",
        "workstream_id": "",
        "feature_id": FEATURE_ID,
        "work_package_id": "",
    }
    feature_fields = {
        "title": "Resultant Catalog feature",
        "verification_policy": verification_policy(feature=True),
    }

    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_feature_goal_and_boundary_required",
    ):
        service.submit_observation(
            principal(MAINTAINER_ID),
            catalog_change(
                central_system,
                observation_id="catalog-feature-missing-boundary",
                expected_revision=0,
                target=feature_target,
                set_fields={
                    **feature_fields,
                    "primary_owner_user_id": OWNER_ID,
                    "business_lifecycle": "active",
                },
            ),
        )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_active_feature_primary_owner_required",
    ):
        service.submit_observation(
            principal(MAINTAINER_ID),
            catalog_change(
                central_system,
                observation_id="catalog-feature-missing-responsibility",
                expected_revision=0,
                target=feature_target,
                set_fields={
                    **feature_fields,
                    "goal_and_boundary": "Keep one closed feature boundary.",
                    "business_lifecycle": "active",
                },
            ),
        )

    created_feature = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-feature-planned",
            expected_revision=0,
            target=feature_target,
            set_fields={
                **feature_fields,
                "goal_and_boundary": "Keep one closed feature boundary.",
                "business_lifecycle": "planned",
            },
        ),
    )
    assert created_feature["catalog_revision"] == 1
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_feature_goal_and_boundary_required",
    ):
        service.submit_observation(
            principal(MAINTAINER_ID),
            catalog_change(
                central_system,
                observation_id="catalog-feature-clear-boundary",
                expected_revision=1,
                target=feature_target,
                set_fields={"goal_and_boundary": ""},
                change_kind="patch",
            ),
        )

    package_target = {
        "target_kind": "work_package",
        "workstream_id": "",
        "feature_id": FEATURE_ID,
        "work_package_id": WORK_PACKAGE_ID,
    }
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_package_goal_and_boundary_required",
    ):
        service.submit_observation(
            principal(MAINTAINER_ID),
            catalog_change(
                central_system,
                observation_id="catalog-package-missing-boundary",
                expected_revision=1,
                target=package_target,
                set_fields={
                    "title": "Resultant Catalog package",
                    "primary_owner_user_id": OWNER_ID,
                },
            ),
        )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_package_primary_owner_required",
    ):
        service.submit_observation(
            principal(MAINTAINER_ID),
            catalog_change(
                central_system,
                observation_id="catalog-package-missing-owner",
                expected_revision=1,
                target=package_target,
                set_fields={
                    "title": "Resultant Catalog package",
                    "goal_and_boundary": "Retain the package responsibility.",
                },
            ),
        )

    created_package = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-package-closed",
            expected_revision=1,
            target=package_target,
            set_fields={
                "title": "Resultant Catalog package",
                "goal_and_boundary": "Retain the package responsibility.",
                "primary_owner_user_id": OWNER_ID,
            },
        ),
    )
    assert created_package["catalog_revision"] == 2
    activated = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-feature-activate-with-package",
            expected_revision=2,
            target=feature_target,
            set_fields={"business_lifecycle": "active"},
            change_kind="patch",
        ),
    )
    assert activated["catalog_revision"] == 3
    archived = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-package-archived",
            expected_revision=3,
            target=package_target,
            set_fields={"business_lifecycle": "archived"},
            change_kind="patch",
        ),
    )
    assert archived["catalog_revision"] == 4
    for field, reason in (
        (
            "goal_and_boundary",
            "public_project_work_package_goal_and_boundary_required",
        ),
        (
            "primary_owner_user_id",
            "public_project_work_package_primary_owner_required",
        ),
    ):
        with pytest.raises(PublicProjectWorkConflictError, match=reason):
            service.submit_observation(
                principal(MAINTAINER_ID),
                catalog_change(
                    central_system,
                    observation_id=f"catalog-archived-package-clear-{field}",
                    expected_revision=4,
                    target=package_target,
                    set_fields={field: ""},
                    change_kind="patch",
                ),
            )


def test_foreground_empty_contribution_is_rejected_without_state_change(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    before = service.store.current_project_state(PROJECT_ID)
    assert before is not None
    empty = contribution(
        central_system,
        observation_id="contribution-empty",
        contributor_role="primary_owner",
        source_id="empty-window",
        source_revision="revision-1",
    )
    for field in (
        "observed_stage",
        "understanding_delta",
        "approach_delta",
        "execution_plan_delta",
        "progress_delta",
        "blocker_delta",
        "next_action_delta",
        "verification_claim",
    ):
        empty[field] = ""
    empty["completion_claim"] = False
    empty["evidence_refs"] = []
    empty["payload_hash"] = public_project_work_payload_hash(empty)

    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_contribution_fact_required",
    ):
        service.submit_observation(principal(OWNER_ID), empty)

    after = service.store.current_project_state(PROJECT_ID)
    assert after is not None
    assert after["source_generation"] == before["source_generation"]
    with service.store.connect() as db:
        assert db.execute(
            "SELECT COUNT(*) FROM contributions WHERE project_id=?",
            (PROJECT_ID,),
        ).fetchone()[0] == 0


def test_future_contribution_timestamp_is_rejected_without_poisoning_order(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    future = contribution(
        central_system,
        observation_id="future-contribution",
        contributor_role="primary_owner",
        source_id="owner-future-window",
        source_revision="revision-1",
    )
    future["source"]["occurred_at"] = "9999-01-01T00:00:00+00:00"
    future["payload_hash"] = public_project_work_payload_hash(future)
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_timestamp_too_far_future",
    ):
        service.submit_observation(principal(OWNER_ID), future)

    accepted = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="current-contribution",
            contributor_role="primary_owner",
            source_id="owner-future-window",
            source_revision="revision-2",
        ),
    )
    assert accepted["ledger_revision"] == 1


def test_catalog_semantic_noop_does_not_create_a_product_revision(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    before = service.store.current_project_state(PROJECT_ID)
    receipt = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-feature-noop",
            expected_revision=2,
            target={
                "target_kind": "feature",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": "",
            },
            set_fields={"title": "Context protocol integration"},
            change_kind="patch",
        ),
    )
    after = service.store.current_project_state(PROJECT_ID)
    assert receipt["status"] == "no_change"
    assert receipt["catalog_revision"] == 2
    assert int(after["catalog_revision"]) == 2
    assert int(after["source_generation"]) == int(
        before["source_generation"]
    )


def test_optional_package_advances_feature_view_without_reopening_done(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    optional_id = "work-package-optional"
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-work-package-optional",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": optional_id,
            },
            set_fields={
                "title": "Optional polish",
                "goal_and_boundary": "Polish the optional demo surface.",
                "primary_owner_user_id": OWNER_ID,
                "required": False,
                "business_lifecycle": "active",
                "stages": [],
                "bound_development_document_refs": [],
            },
        ),
    )
    drain_progress(service)
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="required-package-complete",
            contributor_role="primary_owner",
            source_id="required-package-window",
            source_revision="revision-1",
            completion_claim=True,
            catalog_revision=3,
        ),
    )
    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="required-package-pass",
            expected_revision=0,
            catalog_revision=3,
        ),
    )
    drain_progress(service)
    before = next(
        item
        for item in service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            query="",
            limit=20,
            filters={"feature_id": FEATURE_ID},
        )["relevant_work_items"]
        if item["object_kind"] == "feature"
        and item["feature_id"] == FEATURE_ID
    )
    assert before["status"] == "done"
    default_after_done = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )["relevant_work_items"]
    assert not any(
        item["object_kind"] == "feature"
        and item["feature_id"] == FEATURE_ID
        for item in default_after_done
    )
    assert any(
        item["object_kind"] == "work_package"
        and item["work_package_id"] == optional_id
        for item in default_after_done
    )

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="optional-package-progress",
            contributor_role="primary_owner",
            source_id="optional-package-window",
            source_revision="revision-1",
            progress_delta="Optional polish is now in progress.",
            catalog_revision=3,
            work_package_id=optional_id,
        ),
    )
    drain_progress(service)
    after = next(
        item
        for item in service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            query="",
            limit=20,
            filters={"feature_id": FEATURE_ID},
        )["relevant_work_items"]
        if item["object_kind"] == "feature"
        and item["feature_id"] == FEATURE_ID
    )
    assert after["status"] == "done"
    assert after["exact_selector"]["feature_progress_revision"] > before[
        "exact_selector"
    ]["feature_progress_revision"]
    assert after["exact_selector"][
        "input_note_revision_set_digest"
    ] != before["exact_selector"]["input_note_revision_set_digest"]
    selected = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=after["exact_selector"],
        operation="summary",
    )
    assert selected["content"]["status_by_work_package"][optional_id] == (
        "in_progress"
    )


def test_catalog_change_updates_only_related_projection_inputs(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    feature_b = "feature-b"
    package_b = "work-package-b"
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-isolated-feature-b",
            expected_revision=2,
            target={
                "target_kind": "feature",
                "workstream_id": "",
                "feature_id": feature_b,
                "work_package_id": "",
            },
            set_fields={
                "title": "Independent feature B",
                "goal_and_boundary": "Keep feature B independent.",
                "primary_owner_user_id": OWNER_ID,
                "business_lifecycle": "active",
                "verification_policy": verification_policy(feature=True),
            },
        ),
    )
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-isolated-package-b",
            expected_revision=3,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": feature_b,
                "work_package_id": package_b,
            },
            set_fields={
                "title": "Independent package B",
                "goal_and_boundary": "Keep package B independent.",
                "primary_owner_user_id": OWNER_ID,
                "business_lifecycle": "active",
            },
        ),
    )
    drain_progress(service)

    before_items = {
        (item["object_kind"], item["feature_id"], item["work_package_id"]): item
        for item in service.context(
            principal(OWNER_ID), PROJECT_ID, query="", limit=20
        )["relevant_work_items"]
    }
    with service.store.connect() as db:
        before_state_updated_at = {
            (str(row["feature_id"]), str(row["work_package_id"])): str(
                row["updated_at"]
            )
            for row in db.execute(
                """SELECT feature_id, work_package_id, updated_at
                   FROM work_package_state WHERE project_id=?""",
                (PROJECT_ID,),
            )
        }

    latest_existing_update = max(
        datetime.fromisoformat(str(item["updated_at"]))
        for item in before_items.values()
    )
    catalog_change_time = (
        latest_existing_update + timedelta(seconds=1)
    ).isoformat(timespec="seconds")
    monkeypatch.setattr(
        public_project_work_module,
        "now_iso",
        lambda: catalog_change_time,
    )
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-update-only-package-a",
            expected_revision=4,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={
                "goal_and_boundary": "Own the final bounded adapter implementation."
            },
            change_kind="patch",
        ),
    )
    with service.store.connect() as db:
        after_submit_state_updated_at = {
            (str(row["feature_id"]), str(row["work_package_id"])): str(
                row["updated_at"]
            )
            for row in db.execute(
                """SELECT feature_id, work_package_id, updated_at
                   FROM work_package_state WHERE project_id=?""",
                (PROJECT_ID,),
            )
        }
    assert after_submit_state_updated_at == before_state_updated_at

    drain_progress(service)
    after_context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    after_items = {
        (item["object_kind"], item["feature_id"], item["work_package_id"]): item
        for item in after_context["relevant_work_items"]
    }
    feature_a_key = ("feature", FEATURE_ID, "")
    package_a_key = ("work_package", FEATURE_ID, WORK_PACKAGE_ID)
    feature_b_key = ("feature", feature_b, "")
    package_b_key = ("work_package", feature_b, package_b)
    assert after_items[feature_a_key]["exact_selector"][
        "feature_progress_revision"
    ] > before_items[feature_a_key]["exact_selector"][
        "feature_progress_revision"
    ]
    assert after_items[feature_a_key]["updated_at"] == catalog_change_time
    assert after_items[package_a_key]["updated_at"] == catalog_change_time
    assert after_items[feature_b_key]["exact_selector"][
        "feature_progress_revision"
    ] == before_items[feature_b_key]["exact_selector"][
        "feature_progress_revision"
    ]
    assert after_items[feature_b_key]["exact_selector"][
        "input_note_revision_set_digest"
    ] == before_items[feature_b_key]["exact_selector"][
        "input_note_revision_set_digest"
    ]
    assert after_items[feature_b_key]["updated_at"] == before_items[
        feature_b_key
    ]["updated_at"]
    assert after_items[package_b_key]["updated_at"] == before_items[
        package_b_key
    ]["updated_at"]
    assert after_context["catalog_revision"] == 5
    for unrelated_key in (feature_b_key, package_b_key):
        old_item = before_items[unrelated_key]
        current_item = after_items[unrelated_key]
        assert old_item["exact_selector"]["catalog_revision"] == 4
        assert current_item["exact_selector"]["catalog_revision"] == 5
        assert current_item["exact_selector"]["object_read_digest"] == (
            old_item["exact_selector"]["object_read_digest"]
        )
        assert current_item["submission_target_selector"][
            "catalog_revision"
        ] == 5

        old_read = service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=old_item["exact_selector"],
            operation="summary",
        )
        assert old_read["exact_selector"] == old_item["exact_selector"]
        assert old_read["catalog_revision"] == 4
        assert old_read["submission_target_selector"][
            "catalog_revision"
        ] == 4
        if unrelated_key == feature_b_key:
            assert old_read["content"]["catalog_revision"] == 4

    for changed_key in (feature_a_key, package_a_key):
        with pytest.raises(
            PublicProjectWorkStaleError,
            match="public_project_work_selector_stale",
        ):
            service.context(
                principal(OWNER_ID),
                PROJECT_ID,
                selector=before_items[changed_key]["exact_selector"],
                operation="summary",
            )


def test_object_selectors_cover_parent_roles_dependencies_and_verification(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    workstream_id = "workstream-object-material"
    dependency_id = "work-package-object-dependency"
    changes = [
        catalog_change(
            central_system,
            observation_id="object-material-workstream",
            expected_revision=0,
            target={
                "target_kind": "workstream",
                "workstream_id": workstream_id,
                "feature_id": "",
                "work_package_id": "",
            },
            set_fields={
                "title": "Object material stream",
                "aliases": ["material stream"],
                "business_lifecycle": "active",
            },
        ),
        catalog_change(
            central_system,
            observation_id="object-material-feature",
            expected_revision=1,
            target={
                "target_kind": "feature",
                "workstream_id": workstream_id,
                "feature_id": FEATURE_ID,
                "work_package_id": "",
            },
            set_fields={
                "title": "Object material feature",
                "goal_and_boundary": "Pin only this feature's formal inputs.",
                "primary_owner_user_id": OWNER_ID,
                "participant_user_ids": [OWNER_ID],
                "coordinator_user_ids": [MAINTAINER_ID],
                "dependency_feature_ids": [],
                "business_lifecycle": "active",
                "verification_policy": verification_policy(feature=True),
            },
        ),
        catalog_change(
            central_system,
            observation_id="object-material-dependency",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": dependency_id,
            },
            set_fields={
                "title": "Object material dependency",
                "goal_and_boundary": "Provide the exact dependency anchor.",
                "primary_owner_user_id": CONTRIBUTOR_ID,
                "tester_user_ids": [TESTER_ID],
                "dependency_work_package_ids": [],
                "required": True,
                "business_lifecycle": "active",
                "stages": [],
                "bound_development_document_refs": [],
                "verification_policy": verification_policy(),
            },
        ),
        catalog_change(
            central_system,
            observation_id="object-material-target",
            expected_revision=3,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={
                "title": "Object material target",
                "goal_and_boundary": "Exercise exact object invalidation.",
                "primary_owner_user_id": OWNER_ID,
                "tester_user_ids": [TESTER_ID],
                "dependency_work_package_ids": [],
                "required": True,
                "business_lifecycle": "active",
                "stages": [],
                "bound_development_document_refs": [],
                "verification_policy": verification_policy(),
            },
        ),
    ]
    for change in changes:
        service.submit_observation(principal(MAINTAINER_ID), change)
    drain_progress(service)

    def related_items(user_id: str = OWNER_ID) -> dict[str, dict[str, Any]]:
        return {
            item["object_kind"]: item
            for item in service.context(
                principal(user_id),
                PROJECT_ID,
                query="",
                limit=20,
                filters={"feature_id": FEATURE_ID},
            )["relevant_work_items"]
            if item["object_kind"] == "feature"
            or item["work_package_id"] == WORK_PACKAGE_ID
        }

    def assert_published_stale(items: dict[str, dict[str, Any]]) -> None:
        for item in items.values():
            with pytest.raises(
                PublicProjectWorkStaleError,
                match="public_project_work_selector_stale",
            ):
                service.context(
                    principal(OWNER_ID),
                    PROJECT_ID,
                    selector=item["exact_selector"],
                    operation="summary",
                )

    before_parent = related_items()
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="object-material-parent-paused",
            expected_revision=4,
            target={
                "target_kind": "workstream",
                "workstream_id": workstream_id,
                "feature_id": "",
                "work_package_id": "",
            },
            set_fields={"business_lifecycle": "paused"},
            change_kind="patch",
        ),
    )
    drain_progress(service)
    after_parent = related_items()
    assert after_parent["feature"]["exact_selector"][
        "feature_progress_revision"
    ] == before_parent["feature"]["exact_selector"][
        "feature_progress_revision"
    ]
    for kind in ("feature", "work_package"):
        assert after_parent[kind]["exact_selector"][
            "object_read_digest"
        ] != before_parent[kind]["exact_selector"]["object_read_digest"]
    assert_published_stale(before_parent)

    before_roles = after_parent
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="object-material-role-change",
            expected_revision=5,
            target={
                "target_kind": "feature",
                "workstream_id": workstream_id,
                "feature_id": FEATURE_ID,
                "work_package_id": "",
            },
            set_fields={"coordinator_user_ids": [CONTRIBUTOR_ID]},
            change_kind="patch",
        ),
    )
    drain_progress(service)
    assert_published_stale(before_roles)
    contributor_view = related_items(CONTRIBUTOR_ID)
    assert "coordinator" in contributor_view["feature"]["roles"]
    assert "coordinator" in contributor_view["work_package"]["roles"]

    before_dependency = related_items()
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="object-material-dependency-change",
            expected_revision=6,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={"dependency_work_package_ids": [dependency_id]},
            change_kind="patch",
        ),
    )
    drain_progress(service)
    assert_published_stale(before_dependency)
    assert related_items()["work_package"]["dependencies"] == [dependency_id]

    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="object-material-dependency-reset",
            expected_revision=7,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={"dependency_work_package_ids": []},
            change_kind="patch",
        ),
    )
    drain_progress(service)
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="object-material-ready-for-verification",
            contributor_role="primary_owner",
            source_id="object-material-delivery",
            source_revision="commit-a",
            completion_claim=True,
            catalog_revision=8,
        ),
    )
    drain_progress(service)
    before_verification = related_items()
    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="object-material-verification",
            expected_revision=0,
            catalog_revision=8,
        ),
    )
    for item in before_verification.values():
        assert service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=item["exact_selector"],
            operation="summary",
        )["status"] == "readable_now"
    drain_progress(service)
    assert_published_stale(before_verification)
    assert related_items()["work_package"]["verification_revision"] == 1


def test_feature_selector_ignores_generation_only_and_stales_on_material_publish(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    drain_progress(service)
    context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    selector = next(
        item["exact_selector"]
        for item in context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    older_generation_selector = {
        **selector,
        "query_view_generation": max(
            1, int(selector["query_view_generation"]) - 1
        ),
    }
    selected = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=older_generation_selector,
        operation="summary",
    )
    assert selected["status"] == "readable_now"

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="feature-selector-pending-input",
            contributor_role="primary_owner",
            source_id="feature-selector-window",
            source_revision="revision-1",
        ),
    )
    assert service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=older_generation_selector,
        operation="summary",
    )["status"] == "readable_now"
    drain_progress(service)
    with pytest.raises(
        PublicProjectWorkStaleError,
        match="public_project_work_selector_stale",
    ):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=older_generation_selector,
            operation="summary",
        )


def test_empty_catalog_projection_is_readable_and_revision_zero_bootstraps(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    assert context["status"] == "ok"
    assert context["catalog_revision"] == 0
    assert len(context["relevant_work_items"]) == 1
    catalog_item = context["relevant_work_items"][0]
    assert catalog_item["object_kind"] == "catalog"
    assert catalog_item["exact_selector"]["catalog_revision"] == 0
    selected = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=catalog_item["exact_selector"],
        operation="summary",
    )
    assert selected["content"]["catalog_revision"] == 0
    assert selected["content"]["counts"]["total_objects"] == 0

    feature_receipt, package_receipt = establish_catalog(central_system)
    assert feature_receipt["catalog_revision"] == 1
    assert package_receipt["catalog_revision"] == 2


def test_unicode_workspace_project_identity_is_bootstrap_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = "共享上下文能力推荐插件"
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    project = ProjectRecord(
        project_id=project_id,
        display_name=project_id,
        workspace_ids=[project_id],
        governance_state="public",
        access_principals=[f"team:{TEAM_ID}"],
        maintainers=[ProjectMaintainer(MAINTAINER_ID)],
        member_user_ids=[MAINTAINER_ID],
        created_by=MAINTAINER_ID,
    )
    scope_directory = GovernedScopeDirectory(paths)
    scope = GovernedScopeProjector(scope_directory).project_project_record(
        project
    )
    service = InternalObservationTestService(
        paths,
        scope_directory=scope_directory,
        project_provider=lambda requested_id: (
            project if requested_id == project_id else None
        ),
        generated_repository=CentralGeneratedAssetRepository(
            paths,
            scope_directory=scope_directory,
        ),
    )

    context = service.context(
        principal(MAINTAINER_ID),
        project_id,
        query="",
        limit=20,
    )

    assert context["status"] == "ok"
    assert context["project"]["project_id"] == project_id
    assert context["catalog_revision"] == 0
    catalog_item = context["relevant_work_items"][0]
    assert catalog_item["object_kind"] == "catalog"
    assert catalog_item["exact_selector"]["project_id"] == project_id
    assert catalog_item["exact_selector"]["governed_scope_ref"] == (
        scope.scope_ref
    )

    class UnicodeProjectTeam:
        def list_projects(self) -> list[ProjectRecord]:
            return [project]

        def public_project_work_context(
            self, payload: dict[str, Any]
        ) -> dict[str, Any]:
            return service.context(
                principal(MAINTAINER_ID),
                str(payload["project_id"]),
                query=payload.get("query"),
                limit=payload.get("limit"),
                filters=payload.get("filters"),
                cursor=payload.get("cursor"),
                operation=str(payload.get("operation", "context")),
            )

    workspace_root = tmp_path / project_id
    workspace_root.mkdir()
    sidecar = LocalSidecar(tmp_path / "sidecar-local", tmp_path / "sidecar-team")
    sidecar.state.register_identity(MAINTAINER_ID, team_id=TEAM_ID)
    sidecar.state.enable_workspace(workspace_root, workspace_id=project_id)
    sidecar.team = UnicodeProjectTeam()  # type: ignore[assignment]
    monkeypatch.setattr(
        sidecar,
        "_register_owner_endpoint",
        lambda _identity: {"status": "ok"},
    )
    sidecar_context = sidecar.get_public_project_work_context(
        workspace_path=str(workspace_root),
    )
    assert sidecar_context["status"] == "ok"
    assert sidecar_context["project"]["project_id"] == project_id

    observation = catalog_change(
        {"scope": scope},
        observation_id="unicode-project-workstream",
        expected_revision=0,
        target={
            "target_kind": "workstream",
            "workstream_id": "workstream-a",
            "feature_id": "",
            "work_package_id": "",
        },
        set_fields={
            "title": "Task routing",
            "aliases": ["Progress Route"],
            "business_lifecycle": "active",
        },
    )
    observation["project_id"] = project_id
    observation["payload_hash"] = public_project_work_payload_hash(observation)
    receipt = service.submit_observation(
        principal(MAINTAINER_ID),
        observation,
    )
    assert receipt["status"] == "committed"
    assert receipt["project_id"] == project_id
    assert receipt["catalog_revision"] == 1


def test_partial_query_freezes_material_roles_commands_and_freshness_filters(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    drain_progress(service)
    before = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    old_package = next(
        item
        for item in before["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="partial-material-contribution",
            contributor_role="primary_owner",
            source_id="partial-material-window",
            source_revision="revision-1",
        ),
    )
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="partial-material-role-change",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={"primary_owner_user_id": CONTRIBUTOR_ID},
            change_kind="patch",
        ),
    )

    def projection_unavailable() -> dict[str, Any]:
        raise OSError("projection intentionally unavailable")

    monkeypatch.setattr(
        service, "_process_projection_once", projection_unavailable
    )
    partial = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    assert partial["status"] == "partial"
    assert partial["query_view_generation"] < partial["source_generation"]
    assert partial["relevant_work_items"]
    assert {
        item["freshness"] for item in partial["relevant_work_items"]
    } == {"pending_merge"}
    partial_package = next(
        item
        for item in partial["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert partial_package["compact"] == old_package["compact"]
    assert partial_package["exact_selector"] == old_package["exact_selector"]
    assert partial_package["roles"] == old_package["roles"]
    assert "primary_owner" in partial_package["roles"]
    assert partial_package["submission_target_selector"] == old_package[
        "submission_target_selector"
    ]
    assert partial_package["submission_target_selector"][
        "catalog_revision"
    ] == 2
    assert partial_package["verification_revision"] == old_package[
        "verification_revision"
    ]
    selected = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=partial_package["exact_selector"],
        operation="summary",
    )
    assert selected["work_package_status"] == "not_started"
    with service.store.connect() as db:
        current = db.execute(
            """SELECT status FROM work_package_state WHERE project_id=?
               AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert current["status"] == "in_progress"
    fresh_filtered = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
        filters={"freshness": "fresh"},
    )
    assert fresh_filtered["relevant_work_items"] == []
    assert fresh_filtered["query_summary"] == {
        "matched_total": 0,
        "target_resolution": {
            "mode": "no_match",
            "is_unique": False,
            "resolved_object": {},
        },
        "object_kind_counts": {},
        "formal_status_counts": {},
        "work_package_formal_status_counts": {},
        "work_package_progress_counts": {
            "matched": 0,
            "no_progress_observed": 0,
            "implementation_in_progress": 0,
            "implementation_reported_complete": 0,
            "verification_pending_after_completion_claim": 0,
            "reported_blocker": 0,
            "waiting_on_dependency": 0,
            "formal_done": 0,
            "verification_failed": 0,
        },
        "latest_matched_work_update_at": "",
        "feature_count": 0,
        "feature_summaries": [],
        "feature_summaries_truncated": False,
        "workstream_count": 0,
        "workstream_summaries": [],
        "workstream_summaries_truncated": False,
        "complete_for_query_view_generation": True,
        "source_projection_pending": True,
        "observation_coverage": {
            "covers": "central_accepted_route4_facts",
            "observed_through": "",
            "current_active_windows_fully_observed": "unknown",
            "limitations": [
                "current_or_active_window_facts_not_yet_submitted_are_not_visible"
            ],
        },
    }
    assert fresh_filtered["page"] == {
        "offset": 0,
        "returned_count": 0,
        "matched_total": 0,
        "has_more": False,
        "limit": 20,
        "query_view_generation": fresh_filtered["query_view_generation"],
        "next_cursor": None,
    }
    pending_filtered = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
        filters={"freshness": "pending_merge"},
    )
    assert pending_filtered["status"] == "partial"
    assert pending_filtered["relevant_work_items"]
    assert {
        item["freshness"]
        for item in pending_filtered["relevant_work_items"]
    } == {"pending_merge"}


def test_exact_read_rejects_target_material_published_mid_read(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    drain_progress(service)
    selector = next(
        item["exact_selector"]
        for item in service.context(
            principal(OWNER_ID), PROJECT_ID, query="", limit=20
        )["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="mid-read-publish-contribution",
            contributor_role="primary_owner",
            source_id="mid-read-publish-window",
            source_revision="revision-1",
        ),
    )
    original_authorize = service._authorize_project
    authorization_calls = 0

    def publish_before_postcheck(*args: Any, **kwargs: Any):
        nonlocal authorization_calls
        authorization_calls += 1
        if authorization_calls == 2:
            drain_progress(service)
        return original_authorize(*args, **kwargs)

    monkeypatch.setattr(
        service, "_authorize_project", publish_before_postcheck
    )
    with pytest.raises(
        PublicProjectWorkStaleError,
        match="public_project_work_selector_stale",
    ):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=selector,
            operation="summary",
        )


def test_exact_read_rejects_acl_change_mid_read_and_query_fails_closed(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    project: ProjectRecord = central_system["project"]
    establish_catalog(central_system)
    drain_progress(service)
    selector = next(
        item["exact_selector"]
        for item in service.context(
            principal(OWNER_ID), PROJECT_ID, query="", limit=20
        )["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    original_authorize = service._authorize_project
    authorization_calls = 0

    def change_acl_before_postcheck(*args: Any, **kwargs: Any):
        nonlocal authorization_calls
        authorization_calls += 1
        if authorization_calls == 2:
            project.access_principals = [
                f"team:{TEAM_ID}",
                f"user:{CONTRIBUTOR_ID}",
            ]
            GovernedScopeProjector(
                central_system["scope_directory"]
            ).project_project_record(project)
        return original_authorize(*args, **kwargs)

    monkeypatch.setattr(
        service, "_authorize_project", change_acl_before_postcheck
    )
    with pytest.raises(PublicProjectWorkStaleError):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=selector,
            operation="summary",
        )

    monkeypatch.setattr(service, "_authorize_project", original_authorize)

    def projection_unavailable() -> dict[str, Any]:
        raise OSError("projection intentionally unavailable")

    monkeypatch.setattr(
        service, "_process_projection_once", projection_unavailable
    )
    failed_closed = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    assert failed_closed["status"] == "partial"
    assert failed_closed["relevant_work_items"] == []
    with pytest.raises(PublicProjectWorkStaleError):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=selector,
            operation="summary",
        )


def test_context_query_rejects_acl_change_during_projection_read(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    project: ProjectRecord = central_system["project"]
    establish_catalog(central_system)
    drain_progress(service)
    original_query = service.projection.query
    acl_changed = False

    def change_acl_before_projection_read(*args: Any, **kwargs: Any):
        nonlocal acl_changed
        if not acl_changed:
            acl_changed = True
            project.access_principals = [f"user:{CONTRIBUTOR_ID}"]
            GovernedScopeProjector(
                central_system["scope_directory"]
            ).project_project_record(project)
        return original_query(*args, **kwargs)

    monkeypatch.setattr(
        service.projection, "query", change_acl_before_projection_read
    )
    with pytest.raises(PublicProjectWorkStaleError):
        service.context(
            principal(OWNER_ID), PROJECT_ID, query="", limit=20
        )


@pytest.mark.parametrize("attention_overflow", [False, True])
def test_background_snapshot_rejects_acl_change_during_assembly(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    attention_overflow: bool,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    project: ProjectRecord = central_system["project"]
    establish_catalog(central_system)
    original_attention_items = service._attention_items

    def change_acl_during_attention(*args: Any, **kwargs: Any):
        project.access_principals = [f"user:{CONTRIBUTOR_ID}"]
        GovernedScopeProjector(
            central_system["scope_directory"]
        ).project_project_record(project)
        if attention_overflow:
            raise PublicProjectWorkAttentionOverflowError(
                "public_project_work_attention_set_exceeds_limit"
            )
        return original_attention_items(*args, **kwargs)

    monkeypatch.setattr(
        service, "_attention_items", change_acl_during_attention
    )
    with pytest.raises(PublicProjectWorkStaleError):
        service.fetch_background_snapshot(
            principal(OWNER_ID), PROJECT_ID
        )


def test_note_exact_read_rechecks_generated_grant_after_body_read(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    generated: CentralGeneratedAssetRepository = central_system["generated"]
    establish_catalog(central_system)
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="note-post-access-contribution",
            contributor_role="primary_owner",
            source_id="note-post-access-window",
            source_revision="revision-1",
        ),
    )
    drain_progress(service)
    selector = next(
        item["exact_selector"]
        for item in service.context(
            principal(OWNER_ID), PROJECT_ID, query="", limit=20
        )["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert selector["note_revision"] > 0
    original_read = generated.read_project_collective_revision
    read_calls = 0

    def withdraw_grant_after_first_read(*args: Any, **kwargs: Any):
        nonlocal read_calls
        result = original_read(*args, **kwargs)
        read_calls += 1
        if read_calls == 1:
            canonical_id = str(selector["note_canonical_resource_id"])
            heads = generated.get_heads(canonical_id)
            manifest = generated.get_manifest(canonical_id)
            command = {
                    "command_id": "note-post-read-unshare",
                "route_scope": "public_project_work_progress",
                "canonical_resource_id": canonical_id,
                    "operation": "unshare",
                "expected_head_generation": int(heads["generation"]),
                "expected_lifecycle_epoch": int(
                    manifest["lifecycle_epoch"]
                ),
                "exact_canonical_revision": int(
                    selector["note_revision"]
                ),
                "exact_canonical_content_hash": str(
                    selector["note_content_hash"]
                ),
                "grant_id": str(result["grant_id"]),
                "scope_ref": str(selector["governed_scope_ref"]),
            }
            command["command_payload_hash"] = (
                generated_command_payload_hash(command)
            )
            generated.apply_control_transition(
                principal(MAINTAINER_ID), command
            )
        return result

    monkeypatch.setattr(
        generated,
        "read_project_collective_revision",
        withdraw_grant_after_first_read,
    )
    with pytest.raises(GeneratedAssetAuthorizationError):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=selector,
            operation="summary",
        )
    assert read_calls == 1


def test_atomic_projection_state_write_cleans_temporary_file_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "state.json"

    def fail_replace(source_path: Path, target_path: Path) -> None:
        del source_path, target_path
        raise OSError("publish failed")

    monkeypatch.setattr(
        public_project_work_module.os, "replace", fail_replace
    )
    with pytest.raises(OSError, match="publish failed"):
        public_project_work_module._atomic_write_json(
            target, {"query_view_generation": 1}
        )
    assert list(tmp_path.glob(".*.tmp")) == []


def test_projection_reconcile_preserves_a_higher_generation_staging_worker(
    tmp_path: Path,
) -> None:
    projection = public_project_work_module.PublicProjectWorkProjection(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    old_root = projection.generations / "1"
    old_root.mkdir(parents=True)
    (old_root / "index.sqlite3").write_bytes(b"old")
    higher_root = projection.generations / "3"
    higher_root.mkdir(parents=True)
    higher_stage = higher_root / "index.live.stage"
    higher_stage.write_bytes(b"live")
    state, staged_db = projection.build(2, [])

    projection.install_generation(state, staged_db)

    assert old_root.exists()
    assert projection.state()["query_view_generation"] == 0

    projection.reconcile(
        official_generation=2,
        retained_generations={2},
    )

    assert not old_root.exists()
    assert higher_stage.read_bytes() == b"live"


def test_projection_generation_install_is_immutable(tmp_path: Path) -> None:
    projection = public_project_work_module.PublicProjectWorkProjection(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    first_state, first_staged = projection.build(1, [])
    projection.install_generation(first_state, first_staged)
    catalog = public_project_work_module._empty_catalog(PROJECT_ID)
    read_material = {"catalog_revision": 0}
    conflicting_state, conflicting_staged = projection.build(
        1,
        [
            public_project_work_module._catalog_projection_document(
                catalog,
                selector={
                    "selector_version": "public_project_work_selector.v1",
                    "object_kind": "catalog",
                    "project_id": PROJECT_ID,
                    "governed_scope_ref": "scope-test",
                    "acl_version": 1,
                    "lifecycle_epoch": 1,
                    "catalog_revision": 0,
                    "feature_id": "",
                    "work_package_id": "",
                    "note_canonical_resource_id": "",
                    "note_revision": 0,
                    "note_content_hash": "",
                    "feature_progress_revision": 0,
                    "input_note_revision_set_digest": "",
                    "object_read_digest": sha256_text(
                        public_project_work_module._canonical_json(
                            read_material
                        )
                    ),
                    "query_view_generation": 1,
                },
                read_material=read_material,
            )
        ],
    )

    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_index_generation_immutable_conflict",
    ):
        projection.install_generation(conflicting_state, conflicting_staged)

    assert projection.generation_state(1) == first_state


def test_projection_control_commit_failure_keeps_previous_generation_queryable(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    drain_progress(service)
    before = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    previous_generation = int(before["query_view_generation"])
    previous_index = service.projection.generation_db_path(
        previous_generation
    )
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="projection-commit-failure",
            expected_revision=2,
            target={
                "target_kind": "feature",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": "",
            },
            set_fields={"planned_end": "2026-08-18"},
            change_kind="patch",
        ),
    )
    with service.store.connect() as db:
        target_generation = int(
            db.execute(
                "SELECT source_generation FROM project_state WHERE project_id=?",
                (PROJECT_ID,),
            ).fetchone()["source_generation"]
        )

    original_transaction = service.store.transaction
    transaction_calls = 0

    @contextmanager
    def fail_projection_commit():
        nonlocal transaction_calls
        transaction_calls += 1
        call_number = transaction_calls
        with original_transaction() as db:
            yield db
            if call_number == 3:
                raise sqlite3.OperationalError("forced projection commit failure")

    monkeypatch.setattr(service.store, "transaction", fail_projection_commit)
    degraded = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )

    assert degraded["status"] == "partial"
    assert degraded["query_view_generation"] == previous_generation
    assert degraded["relevant_work_items"]
    assert previous_index.is_file()
    assert service.projection.generation_db_path(target_generation).is_file()
    assert service.projection.state()["query_view_generation"] == (
        previous_generation
    )
    with service.store.connect() as db:
        project_state = db.execute(
            "SELECT * FROM project_state WHERE project_id=?",
            (PROJECT_ID,),
        ).fetchone()
        job = db.execute(
            "SELECT * FROM projection_jobs WHERE source_generation=?",
            (target_generation,),
        ).fetchone()
    assert int(project_state["query_view_generation"]) == previous_generation
    assert int(project_state["source_generation"]) == target_generation
    assert job is not None
    assert str(job["state"]) == "retryable"


def test_process_pending_reports_projection_retryable_after_durable_merge(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    drain_progress(service)
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="durable-merge-before-projection-failure",
            contributor_role="primary_owner",
            source_id="durable-merge-window",
            source_revision="revision-1",
        ),
    )

    def fail_projection_build(
        generation: int, documents: list[dict[str, Any]]
    ) -> tuple[dict[str, Any], Path]:
        del generation, documents
        raise OSError("forced projection build failure")

    monkeypatch.setattr(service.projection, "build", fail_projection_build)
    result = service.process_pending(limit=100)

    assert result["status"] == "partial"
    assert result["merge_units"]["completed"] == 1
    assert result["merge_units"]["retryable"] == 0
    assert result["projection"]["status"] == "retryable"
    with service.store.connect() as db:
        work_state = db.execute(
            """SELECT * FROM work_package_state WHERE project_id=?
               AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        projection_job = db.execute(
            """SELECT * FROM projection_jobs
               ORDER BY source_generation DESC LIMIT 1"""
        ).fetchone()
    assert work_state is not None
    assert int(work_state["note_revision"]) > 0
    assert projection_job is not None
    assert str(projection_job["state"]) == "retryable"


def test_projection_state_failure_does_not_hide_committed_generation(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    drain_progress(service)
    previous_generation = int(
        service.store.current_project_state(PROJECT_ID)[
            "query_view_generation"
        ]
    )
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="projection-state-failure",
            expected_revision=2,
            target={
                "target_kind": "feature",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": "",
            },
            set_fields={"planned_end": "2026-08-19"},
            change_kind="patch",
        ),
    )
    target_generation = int(
        service.store.current_project_state(PROJECT_ID)["source_generation"]
    )
    original_atomic_write = public_project_work_module._atomic_write_json

    def fail_projection_state_write(
        path: Path, value: dict[str, Any]
    ) -> None:
        if path == service.projection.state_path:
            raise OSError("forced projection state failure")
        original_atomic_write(path, value)

    monkeypatch.setattr(
        public_project_work_module,
        "_atomic_write_json",
        fail_projection_state_write,
    )
    current = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )

    assert current["status"] == "ok"
    assert current["query_view_generation"] == target_generation
    assert current["relevant_work_items"]
    assert service.projection.state()["query_view_generation"] == (
        previous_generation
    )
    assert service.projection.generation_db_path(previous_generation).is_file()
    assert service.projection.generation_db_path(target_generation).is_file()

    monkeypatch.setattr(
        public_project_work_module,
        "_atomic_write_json",
        original_atomic_write,
    )
    repaired = service._reconcile_projection_files()

    assert repaired["query_view_generation"] == target_generation
    assert service.projection.state()["query_view_generation"] == (
        target_generation
    )
    assert not (
        service.projection.generations / str(previous_generation)
    ).exists()


def test_projection_gc_retains_every_control_store_generation_reference(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    drain_progress(service)
    previous_state = service.store.current_project_state(PROJECT_ID)
    previous_generation = int(previous_state["query_view_generation"])
    next_generation = previous_generation + 1
    snapshot = service._build_projection_snapshot(next_generation)
    index_state, staged_db = service.projection.build(
        next_generation, snapshot["documents"]
    )
    service.projection.install_generation(index_state, staged_db)
    with service.store.transaction() as db:
        db.execute(
            """UPDATE project_state SET source_generation=?,
                   query_view_generation=? WHERE project_id=?""",
            (next_generation, next_generation, PROJECT_ID),
        )
        db.execute(
            """INSERT INTO project_state(
                   project_id, governed_scope_ref, scope_acl_version,
                   scope_lifecycle_epoch, access_principals_json,
                   catalog_revision, catalog_json, source_generation,
                   query_view_generation
               )
               SELECT ?, governed_scope_ref, scope_acl_version,
                      scope_lifecycle_epoch, access_principals_json,
                      catalog_revision, catalog_json, ?, ?
               FROM project_state WHERE project_id=?""",
            (
                "project-b",
                previous_generation,
                previous_generation,
                PROJECT_ID,
            ),
        )

    service._reconcile_projection_files()

    assert service.projection.generation_db_path(previous_generation).is_file()
    assert service.projection.generation_db_path(next_generation).is_file()

    with service.store.transaction() as db:
        db.execute("DELETE FROM project_state WHERE project_id='project-b'")
    service._reconcile_projection_files()

    assert not (
        service.projection.generations / str(previous_generation)
    ).exists()


def test_stale_projection_worker_is_fenced_before_generation_install(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    drain_progress(service)
    current_state = service.store.current_project_state(PROJECT_ID)
    current_generation = int(current_state["query_view_generation"])
    stale_generation = current_generation - 1
    assert stale_generation > 0
    current_index = service.projection.generation_db_path(current_generation)
    current_index_state = service.projection.generation_state(
        current_generation
    )
    with service.store.transaction() as db:
        db.execute(
            """INSERT INTO projection_jobs(
                   source_generation, state, lease_token,
                   lease_expires_at_epoch
               ) VALUES(?, 'retryable', '', 0)""",
            (stale_generation,),
        )

    with pytest.raises(
        PublicProjectWorkStaleError,
        match="public_project_work_projection_generation_regression",
    ):
        service._process_projection_once()

    assert current_index.is_file()
    assert service.projection.generation_state(
        current_generation
    ) == current_index_state
    assert service.store.current_project_state(PROJECT_ID)[
        "query_view_generation"
    ] == current_generation
    assert service.projection.state()["query_view_generation"] == (
        current_generation
    )
    assert not (
        service.projection.generations / str(stale_generation)
    ).exists()


def test_projection_snapshot_uses_one_sqlite_read_transaction(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="snapshot-read-transaction",
            contributor_role="primary_owner",
            source_id="snapshot-window",
            source_revision="revision-1",
        ),
    )
    drain_progress(service)
    with service.store.connect() as db:
        before_status = str(
            db.execute(
                """SELECT status FROM work_package_state
                   WHERE project_id=? AND feature_id=? AND work_package_id=?""",
                (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
            ).fetchone()["status"]
        )
    assert before_status != "done"
    original_connect = service.store.connect
    interleaved = False

    class InterleavedConnection:
        def __init__(self, db: sqlite3.Connection) -> None:
            self.db = db

        def execute(
            self, sql: str, parameters: tuple[Any, ...] = ()
        ) -> sqlite3.Cursor:
            nonlocal interleaved
            cursor = self.db.execute(sql, parameters)
            if (
                not interleaved
                and "SELECT * FROM project_state ORDER BY project_id" in sql
            ):
                interleaved = True
                with service.store.transaction() as writer:
                    writer.execute(
                        """UPDATE work_package_state SET status='done'
                           WHERE project_id=? AND feature_id=?
                             AND work_package_id=?""",
                        (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
                    )
            return cursor

        def close(self) -> None:
            self.db.close()

    monkeypatch.setattr(
        service.store,
        "connect",
        lambda: InterleavedConnection(original_connect()),
    )
    generation = int(
        service.store.current_project_state(PROJECT_ID)["source_generation"]
    )
    snapshot = service._build_projection_snapshot(generation)
    work_package = next(
        document
        for document in snapshot["documents"]
        if document["object_kind"] == "work_package"
        and document["feature_id"] == FEATURE_ID
        and document["work_package_id"] == WORK_PACKAGE_ID
    )

    assert interleaved is True
    assert work_package["status"] == before_status
    with original_connect() as db:
        assert (
            db.execute(
                """SELECT status FROM work_package_state
                   WHERE project_id=? AND feature_id=? AND work_package_id=?""",
                (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
            ).fetchone()["status"]
            == "done"
        )


def test_projection_query_rejects_mismatched_generation_metadata(
    tmp_path: Path,
) -> None:
    projection = public_project_work_module.PublicProjectWorkProjection(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    state, staged_db = projection.build(1, [])
    projection.install_generation(state, staged_db)
    db_path = projection.generation_db_path(1)
    with sqlite3.connect(db_path) as db:
        db.execute(
            """UPDATE metadata SET value='2'
               WHERE key='query_view_generation'"""
        )

    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_index_generation_mismatch",
    ):
        projection.query(
            generation=1,
            project_id=PROJECT_ID,
            principal_user_id=OWNER_ID,
            principal_is_maintainer=False,
            query="",
            filters={},
            limit=20,
        )


def test_query_relation_priority_and_semantic_fields_survive_index_bounds(
    tmp_path: Path,
) -> None:
    projection = public_project_work_module.PublicProjectWorkProjection(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )

    def document(
        index: int,
        *,
        related: bool = False,
    ) -> dict[str, Any]:
        work_package_id = f"work-package-{index:03d}"
        read_material = {"work_package_id": work_package_id}
        return {
            "document_id": f"work-package:{PROJECT_ID}:{work_package_id}",
            "object_kind": "work_package",
            "project_id": PROJECT_ID,
            "workstream_id": "",
            "milestone_id": "",
            "feature_id": FEATURE_ID,
            "work_package_id": work_package_id,
            "owner_user_id": OWNER_ID if related else CONTRIBUTOR_ID,
            "relation_priorities": {OWNER_ID: 0} if related else {},
            "roles": ["primary_owner"],
            "status": "in_progress",
            "lifecycle": "active",
            "freshness": "fresh",
            "dependencies": [],
            "selector": {
                "selector_version": "public_project_work_selector.v1",
                "object_kind": "work_package",
                "project_id": PROJECT_ID,
                "governed_scope_ref": "scope-test",
                "acl_version": 1,
                "lifecycle_epoch": 1,
                "catalog_revision": 1,
                "feature_id": FEATURE_ID,
                "work_package_id": work_package_id,
                "note_canonical_resource_id": "",
                "note_revision": 0,
                "note_content_hash": "",
                "feature_progress_revision": 0,
                "input_note_revision_set_digest": "",
                "object_read_digest": sha256_text(
                    public_project_work_module._canonical_json(
                        read_material
                    )
                ),
                "query_view_generation": 1,
            },
            "read_material": read_material,
            "default_visible": True,
            "compact": {
                "title": work_package_id,
                "summary": "",
                "aliases": [],
                "catalog_revision": 1,
                "note_revision": 0,
            },
            "updated_at": (
                "2026-07-01T00:00:00+00:00"
                if related
                else "2026-07-27T08:00:00+00:00"
            ),
        }

    documents = [document(0, related=True)] + [
        document(index) for index in range(1, 502)
    ]
    documents[0]["workstream_id"] = "workstream-parent"
    documents[0]["compact"].update(
        {
            "summary": (
                " ".join(
                    f"summarytoken{index}" for index in range(20)
                )
                + " Exact target title exact target alias"
            ),
            "aliases": ["rare-feature-alias"],
            "workstream_title": "Parent delivery stream",
            "workstream_aliases": ["rare-stream-alias"],
        }
    )
    documents[500]["compact"]["aliases"] = ["exact target alias"]
    documents[501]["compact"]["title"] = "Exact target title"
    state, staged_db = projection.build(1, documents)
    projection.install_generation(state, staged_db)

    result = projection.query(
        generation=1,
        project_id=PROJECT_ID,
        principal_user_id=OWNER_ID,
        principal_is_maintainer=False,
        query="",
        filters={},
        limit=500,
    )

    assert len(result["items"]) == 500
    assert result["items"][0]["work_package_id"] == "work-package-000"
    assert result["items"][0]["relation_priority"] == 0

    exact = projection.query(
        generation=1,
        project_id=PROJECT_ID,
        principal_user_id=OWNER_ID,
        principal_is_maintainer=False,
        query="work-package-501",
        filters={},
        limit=1,
    )
    assert exact["items"][0]["work_package_id"] == "work-package-501"

    exact_shapes = (
        ("work_package:work-package-501", "work-package-501"),
        ("work-package:work-package-501", "work-package-501"),
        ("  EXACT target title  ", "work-package-501"),
        ("exact target alias", "work-package-500"),
        ("rare-feature-alias", "work-package-000"),
        ("workstream:workstream-parent", "work-package-000"),
        ("Parent delivery stream", "work-package-000"),
        ("rare-stream-alias", "work-package-000"),
    )
    for semantic_query, expected_id in exact_shapes:
        semantic_match = projection.query(
            generation=1,
            project_id=PROJECT_ID,
            principal_user_id=OWNER_ID,
            principal_is_maintainer=False,
            query=semantic_query,
            filters={},
            limit=1,
        )
        assert semantic_match["items"][0]["work_package_id"] == expected_id
        assert semantic_match["items"][0]["score"] >= 1000, semantic_query


def test_exact_feature_and_catalog_queries_precede_user_relation(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    drain_progress(service)

    exact_queries = (
        (f"feature:{FEATURE_ID}", "feature"),
        ("Context protocol integration", "feature"),
        ("protocol integration", "feature"),
        (f"work_package:{WORK_PACKAGE_ID}", "work_package"),
        ("Implement the Sidecar adapter", "work_package"),
        ("sidecar adapter", "work_package"),
        (f"catalog:{PROJECT_ID}", "catalog"),
    )
    for query, expected_kind in exact_queries:
        result = service.context(
            principal(OWNER_ID), PROJECT_ID, query=query, limit=1
        )
        assert result["relevant_work_items"][0]["object_kind"] == (
            expected_kind
        )


def test_feature_participant_has_direct_feature_relation_priority() -> None:
    priorities = public_project_work_module._feature_relation_priorities(
        {"work_packages": []},
        {
            "feature_id": FEATURE_ID,
            "primary_owner_user_id": "",
            "participant_user_ids": [REVIEWER_ID],
            "coordinator_user_ids": [],
        },
    )

    assert priorities == {REVIEWER_ID: 2}


@pytest.mark.parametrize(
    (
        "status",
        "feature_lifecycle",
        "workstream_lifecycle",
        "expected_visible",
    ),
    [
        ("done", "active", "active", False),
        ("in_progress", "archived", "active", False),
        ("in_progress", "active", "cancelled", False),
        ("in_progress", "paused", "paused", True),
    ],
)
def test_feature_default_visibility_matrix(
    status: str,
    feature_lifecycle: str,
    workstream_lifecycle: str,
    expected_visible: bool,
) -> None:
    catalog = {
        "catalog_revision": 1,
        "workstreams": [
            {
                "workstream_id": "workstream-a",
                "business_lifecycle": workstream_lifecycle,
            }
        ],
        "work_packages": [],
    }
    feature = {
        "feature_id": FEATURE_ID,
        "workstream_id": "workstream-a",
        "business_lifecycle": feature_lifecycle,
    }
    progress = {
        "project_id": PROJECT_ID,
        "feature_id": FEATURE_ID,
        "overall_status": status,
        "business_lifecycle": feature_lifecycle,
        "freshness": "fresh",
        "feature_progress_revision": 1,
        "feature_verification_summary": "missing",
        "review_state": "current",
        "conflict_work_package_ids": [],
        "updated_at": "2026-07-27T08:00:00+00:00",
    }
    document = public_project_work_module._feature_projection_document(
        catalog,
        feature,
        progress,
        selector={},
        read_material={},
    )
    assert document["default_visible"] is expected_visible


@pytest.mark.parametrize(
    (
        "status",
        "package_lifecycle",
        "feature_lifecycle",
        "workstream_lifecycle",
        "expected_visible",
    ),
    [
        ("done", "active", "active", "active", False),
        ("in_progress", "archived", "active", "active", False),
        ("in_progress", "active", "superseded", "active", False),
        ("in_progress", "active", "active", "archived", False),
        ("in_progress", "paused", "paused", "paused", True),
        ("not_started", "active", "active", "active", True),
    ],
)
def test_work_package_default_visibility_matrix(
    status: str,
    package_lifecycle: str,
    feature_lifecycle: str,
    workstream_lifecycle: str,
    expected_visible: bool,
) -> None:
    catalog = {
        "project_id": PROJECT_ID,
        "catalog_revision": 1,
        "workstreams": [
            {
                "workstream_id": "workstream-a",
                "business_lifecycle": workstream_lifecycle,
            }
        ],
        "features": [
            {
                "feature_id": FEATURE_ID,
                "workstream_id": "workstream-a",
                "business_lifecycle": feature_lifecycle,
            }
        ],
    }
    work_package = {
        "feature_id": FEATURE_ID,
        "work_package_id": WORK_PACKAGE_ID,
        "business_lifecycle": package_lifecycle,
        "required": False,
    }
    state = {
        "verification_state_json": "{}",
        "note_contribution_high_watermark": 0,
        "contribution_high_watermark": 0,
        "note_verification_revision": 0,
        "verification_revision": 0,
        "status": status,
        "note_status": status,
        "note_revision": 0,
        "note_review_state": "current",
        "note_conflict_fields_json": "[]",
        "updated_at": "2026-07-27T08:00:00+00:00",
    }
    document = public_project_work_module._work_package_projection_document(
        catalog,
        work_package,
        state,
        selector={},
        read_material={},
        development_status="not_started",
            progress_provenance={
            "kind": "none",
            "agent_reported_current_heads": 0,
            "member_reported_current_heads": 0,
                "agent_completion_unverified": False,
            },
            status_facts=[],
            observed_stages=[],
            blocking_dependency_ids=[],
            pending_merge=False,
    )
    assert document["default_visible"] is expected_visible


def test_hidden_terminal_document_is_recalled_by_explicit_query_or_filter(
    tmp_path: Path,
) -> None:
    projection = public_project_work_module.PublicProjectWorkProjection(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    read_material = {"case": "terminal-feature"}
    selector = {
        "selector_version": "public_project_work_selector.v1",
        "object_kind": "feature",
        "project_id": PROJECT_ID,
        "governed_scope_ref": "scope-test",
        "acl_version": 1,
        "lifecycle_epoch": 1,
        "catalog_revision": 1,
        "feature_id": FEATURE_ID,
        "work_package_id": "",
        "note_canonical_resource_id": "",
        "note_revision": 0,
        "note_content_hash": "",
        "feature_progress_revision": 1,
        "input_note_revision_set_digest": DIGEST,
        "object_read_digest": sha256_text(
            public_project_work_module._canonical_json(read_material)
        ),
        "query_view_generation": 1,
    }
    document = public_project_work_module._feature_projection_document(
        {
            "catalog_revision": 1,
            "workstreams": [],
            "work_packages": [],
        },
        {
            "feature_id": FEATURE_ID,
            "business_lifecycle": "archived",
        },
        {
            "project_id": PROJECT_ID,
            "feature_id": FEATURE_ID,
            "overall_status": "in_progress",
            "business_lifecycle": "archived",
            "freshness": "fresh",
            "feature_progress_revision": 1,
            "feature_verification_summary": "missing",
            "review_state": "current",
            "conflict_work_package_ids": [],
            "updated_at": "2026-07-27T08:00:00+00:00",
        },
        selector=selector,
        read_material=read_material,
    )
    state, staged_db = projection.build(1, [document])
    projection.install_generation(state, staged_db)
    assert projection.query(
        generation=1,
        project_id=PROJECT_ID,
        principal_user_id=OWNER_ID,
        principal_is_maintainer=False,
        query="",
        filters={},
        limit=20,
    )["items"] == []
    assert len(
        projection.query(
            generation=1,
            project_id=PROJECT_ID,
            principal_user_id=OWNER_ID,
            principal_is_maintainer=False,
            query=FEATURE_ID,
            filters={},
            limit=20,
        )["items"]
    ) == 1
    assert len(
        projection.query(
            generation=1,
            project_id=PROJECT_ID,
            principal_user_id=OWNER_ID,
            principal_is_maintainer=False,
            query="",
            filters={"business_lifecycle": "archived"},
            limit=20,
        )["items"]
    ) == 1


def test_all_structured_filters_flow_through_service_http_and_mcp(
    central_system: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    workstream_id = "workstream-filter-a"
    dependency_id = "work-package-filter-dependency"
    catalog_changes = [
        catalog_change(
            central_system,
            observation_id="filter-workstream",
            expected_revision=0,
            target={
                "target_kind": "workstream",
                "workstream_id": workstream_id,
                "feature_id": "",
                "work_package_id": "",
            },
            set_fields={
                "title": "Filter workstream",
                "aliases": ["filter stream"],
                "milestone_id": "milestone-filter-a",
                "business_lifecycle": "active",
            },
        ),
        catalog_change(
            central_system,
            observation_id="filter-feature",
            expected_revision=1,
            target={
                "target_kind": "feature",
                "workstream_id": workstream_id,
                "feature_id": FEATURE_ID,
                "work_package_id": "",
            },
            set_fields={
                "title": "Filter feature",
                "goal_and_boundary": "Exercise every closed query filter.",
                "milestone_id": "milestone-filter-a",
                "primary_owner_user_id": OWNER_ID,
                "participant_user_ids": [OWNER_ID, TESTER_ID],
                "coordinator_user_ids": [MAINTAINER_ID],
                "dependency_feature_ids": [],
                "business_lifecycle": "active",
                "verification_policy": verification_policy(feature=True),
            },
        ),
        catalog_change(
            central_system,
            observation_id="filter-dependency-package",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": dependency_id,
            },
            set_fields={
                "title": "Filter dependency package",
                "goal_and_boundary": "Provide the dependency filter anchor.",
                "primary_owner_user_id": CONTRIBUTOR_ID,
                "tester_user_ids": [TESTER_ID],
                "dependency_work_package_ids": [],
                "required": True,
                "business_lifecycle": "active",
                "stages": [],
                "bound_development_document_refs": [],
                "verification_policy": verification_policy(),
            },
        ),
        catalog_change(
            central_system,
            observation_id="filter-target-package",
            expected_revision=3,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={
                "title": "Filter target package",
                "goal_and_boundary": "Match all ten structured filters.",
                "primary_owner_user_id": OWNER_ID,
                "tester_user_ids": [TESTER_ID],
                "dependency_work_package_ids": [dependency_id],
                "required": True,
                "business_lifecycle": "active",
                "stages": [],
                "bound_development_document_refs": [],
                "verification_policy": verification_policy(),
            },
        ),
    ]
    for change in catalog_changes:
        service.submit_observation(principal(MAINTAINER_ID), change)
    drain_progress(service)

    filters = {
        "workstream_id": workstream_id,
        "milestone_id": "milestone-filter-a",
        "feature_id": FEATURE_ID,
        "work_package_id": WORK_PACKAGE_ID,
        "owner_user_id": OWNER_ID,
        "role": "tester",
        "status": "blocked",
        "business_lifecycle": "active",
        "freshness": "fresh",
        "dependency_id": dependency_id,
    }

    service_result = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
        filters=filters,
    )
    assert service_result["applied_filters"] == filters
    assert [
        item["work_package_id"]
        for item in service_result["relevant_work_items"]
    ] == [WORK_PACKAGE_ID]
    selector = service_result["relevant_work_items"][0]["exact_selector"]
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_exact_read_filters_forbidden",
    ):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            filters={"feature_id": FEATURE_ID},
            selector=selector,
            operation="summary",
        )

    class NoopThread:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def start(self) -> None:
            pass

    monkeypatch.setattr(
        public_project_work_http_module.threading,
        "Thread",
        NoopThread,
    )
    server = public_project_work_http_module.make_broker_server(
        "127.0.0.1",
        0,
        tmp_path / "http-team",
    )
    try:
        server.governance_control_plane.public_project_work = service  # type: ignore[attr-defined]
        http_payload = {
            "_authenticated_principal": {
                "user_id": OWNER_ID,
                "endpoint_id": "endpoint-http-owner",
                "team_id": TEAM_ID,
                "roles": [],
            },
            "project_id": PROJECT_ID,
            "query": "",
            "limit": 20,
            "filters": filters,
            "operation": "context",
        }
        http_result = server.route_post(  # type: ignore[attr-defined]
            "/public-project-work/context",
            http_payload,
        )
        assert http_result["applied_filters"] == filters
        assert http_result["relevant_work_items"][0]["work_package_id"] == (
            WORK_PACKAGE_ID
        )
        with pytest.raises(
            ValueError,
            match="public_project_work_exact_read_filters_forbidden",
        ):
            server.route_post(  # type: ignore[attr-defined]
                "/public-project-work/context",
                {
                    **http_payload,
                    "filters": {"feature_id": FEATURE_ID},
                    "operation": "summary",
                    "selector": selector,
                },
            )
    finally:
        server.server_close()

    class ServiceTeam:
        def __init__(self) -> None:
            self.payload: dict[str, Any] = {}

        def list_projects(self) -> list[ProjectRecord]:
            return [central_system["project"]]

        def public_project_work_context(
            self, payload: dict[str, Any]
        ) -> dict[str, Any]:
            self.payload = deepcopy(payload)
            return service.context(
                principal(OWNER_ID),
                str(payload["project_id"]),
                query=payload.get("query"),
                limit=payload.get("limit"),
                filters=payload.get("filters"),
                cursor=payload.get("cursor"),
                selector=payload.get("selector"),
                operation=str(payload.get("operation", "context")),
                start_line=payload.get("start_line"),
                line_count=payload.get("line_count"),
            )

    workspace_root = tmp_path / "mcp-workspace"
    workspace_root.mkdir()
    sidecar = LocalSidecar(tmp_path / "mcp-local", tmp_path / "mcp-team")
    sidecar.state.register_identity(OWNER_ID, team_id=TEAM_ID)
    sidecar.state.enable_workspace(workspace_root, workspace_id="workspace-a")
    team = ServiceTeam()
    sidecar.team = team  # type: ignore[assignment]
    monkeypatch.setattr(
        sidecar,
        "_register_owner_endpoint",
        lambda _identity: {"status": "ok"},
    )
    monkeypatch.setattr(
        public_project_work_mcp_module,
        "sidecar",
        lambda: sidecar,
    )

    mcp_result = public_project_work_mcp_module.get_public_project_work_context(
        workspace_path=str(workspace_root),
        filters=filters,
        limit=20,
    )
    assert team.payload["filters"] == filters
    assert mcp_result["applied_filters"] == filters
    assert mcp_result["relevant_work_items"][0]["work_package_id"] == (
        WORK_PACKAGE_ID
    )
    exact_result = public_project_work_mcp_module.read_public_project_work_item(
        workspace_path=str(workspace_root),
        operation="summary",
        selector=selector,
    )
    assert exact_result["status"] == "readable_now"
    assert set(team.payload) == {"project_id", "operation", "selector"}
    with pytest.raises(TypeError, match="unexpected keyword argument 'filters'"):
        public_project_work_mcp_module.read_public_project_work_item(
            workspace_path=str(workspace_root),
            filters={"feature_id": FEATURE_ID},
            operation="summary",
            selector=selector,
        )


@pytest.mark.parametrize(
    ("error_type", "response_status"),
    [
        (PublicProjectWorkConflictError, "conflict"),
        (PublicProjectWorkStaleError, "stale"),
    ],
)
def test_public_project_work_http_preserves_conflict_semantics(
    error_type: type[Exception],
    response_status: str,
) -> None:
    server = public_project_work_http_module.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        public_project_work_http_module.JsonHandler,
    )
    server.auth_manager = type(
        "AllowAuth",
        (),
        {"verify_header": lambda _self, _value: True},
    )()

    def reject(_path: str, _payload: dict[str, Any]) -> dict[str, Any]:
        raise error_type("public_project_work_test_conflict")

    server.route_post = reject
    server.route_get = reject
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(HTTPError) as caught:
            post_json(
                f"http://127.0.0.1:{server.server_port}/test",
                {},
            )
        assert caught.value.code == 409
        body = json.loads(caught.value.read().decode("utf-8"))
        assert body == {
            "status": response_status,
            "error_type": error_type.__name__,
            "error": "public_project_work_test_conflict",
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    "payload_hash",
    ["", "sha256:", "sha256:" + "g" * 64, "0" * 64],
)
def test_submission_receipt_http_requires_exact_payload_hash(
    payload_hash: str,
) -> None:
    with pytest.raises(
        ValueError,
        match="public_project_work_receipt_payload_hash_invalid",
    ):
        public_project_work_http_module.require_closed_public_project_work_http_payload(
            {
                "project_id": PROJECT_ID,
                "submission_id": "receipt-hash-check",
                "payload_hash": payload_hash,
            },
            "submission_receipt",
        )


def test_submission_receipt_lookup_is_payload_hash_bound(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    observation = contribution(
        central_system,
        observation_id="receipt-hash-bound-contribution",
        contributor_role="primary_owner",
        source_id="receipt-hash-bound-source",
        source_revision="revision-1",
    )
    accepted = service.submit_observation(
        principal(OWNER_ID), observation
    )
    assert accepted["submission_id"] == observation["observation_id"]

    for invalid_hash in ("", "sha256:", "not-a-hash"):
        with pytest.raises(
            PublicProjectWorkContractError,
            match="public_project_work_receipt_payload_hash_invalid",
        ):
            service.get_submission_receipt(
                principal(OWNER_ID),
                PROJECT_ID,
                observation["observation_id"],
                invalid_hash,
            )
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_terminal_receipt_payload_conflict",
    ):
        service.get_submission_receipt(
            principal(OWNER_ID),
            PROJECT_ID,
            observation["observation_id"],
            sha256_text("different-receipt-payload"),
        )

    found = service.get_submission_receipt(
        principal(OWNER_ID),
        PROJECT_ID,
        observation["observation_id"],
        observation["payload_hash"],
    )
    assert found["status"] == "terminal"
    assert found["terminal_receipt"]["payload_hash"] == (
        observation["payload_hash"]
    )


def test_partial_context_keeps_the_official_generation_order(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    sibling_id = "work-package-order-sibling"
    establish_catalog(central_system)
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="order-sibling-create",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": sibling_id,
            },
            set_fields={
                "title": "Initially unrelated package",
                "goal_and_boundary": "Exercise generation-stable ordering.",
                "primary_owner_user_id": CONTRIBUTOR_ID,
                "tester_user_ids": [TESTER_ID],
                "dependency_work_package_ids": [],
                "required": False,
                "business_lifecycle": "active",
                "stages": [],
                "bound_development_document_refs": [],
                "verification_policy": verification_policy(),
            },
        ),
    )
    drain_progress(service)

    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="order-original-owner-change",
            expected_revision=3,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={
                "primary_owner_user_id": CONTRIBUTOR_ID,
                "contributor_user_ids": [],
            },
            change_kind="patch",
        ),
    )
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="order-sibling-owner-change",
            expected_revision=4,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": sibling_id,
            },
            set_fields={"primary_owner_user_id": OWNER_ID},
            change_kind="patch",
        ),
    )

    def projection_unavailable() -> dict[str, Any]:
        raise OSError("projection intentionally unavailable")

    monkeypatch.setattr(
        service,
        "_process_projection_once",
        projection_unavailable,
    )
    result = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    work_package_order = [
        item["work_package_id"]
        for item in result["relevant_work_items"]
        if item["object_kind"] == "work_package"
    ]

    assert result["status"] == "partial"
    assert work_package_order.index(WORK_PACKAGE_ID) < (
        work_package_order.index(sibling_id)
    )


def test_catalog_candidate_tail_fill_keeps_parent_closure() -> None:
    count = 34
    catalog = {
        "workstreams": [
            {
                "workstream_id": f"workstream-{index:02d}",
                "title": f"Workstream {index}",
                "business_lifecycle": "archived",
                "updated_at": "2026-07-01T00:00:00+00:00",
            }
            for index in range(count)
        ],
        "features": [
            {
                "feature_id": f"feature-{index:02d}",
                "workstream_id": f"workstream-{index:02d}",
                "title": f"Feature {index}",
                "business_lifecycle": "active",
                "updated_at": "2026-07-27T08:00:00+00:00",
            }
            for index in range(count)
        ],
        "work_packages": [
            {
                "feature_id": f"feature-{index:02d}",
                "work_package_id": f"package-{index:02d}",
                "title": f"Package {index}",
                "business_lifecycle": "active",
                "updated_at": "2026-07-27T09:00:00+00:00",
            }
            for index in range(count)
        ],
    }
    _, candidates = public_project_work_module._background_catalog_candidates(
        catalog, []
    )
    keys = {
        (
            item["object_kind"],
            item["workstream_id"],
            item["feature_id"],
            item["work_package_id"],
        )
        for item in candidates
    }
    assert len(candidates) <= 100
    for item in candidates:
        if item["object_kind"] in {"feature", "work_package"}:
            assert (
                "feature",
                item["workstream_id"],
                item["feature_id"],
                "",
            ) in keys
        if item["workstream_id"]:
            assert (
                "workstream",
                item["workstream_id"],
                "",
                "",
            ) in keys


def test_catalog_revision_zero_cas_idempotency_and_pending_proposal(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature = catalog_change(
        central_system,
        observation_id="catalog-feature-a",
        expected_revision=0,
        target={
            "target_kind": "feature",
            "workstream_id": "",
            "feature_id": FEATURE_ID,
            "work_package_id": "",
        },
        set_fields={
            "title": "Context protocol integration",
            "goal_and_boundary": "Deliver the bounded context protocol.",
            "primary_owner_user_id": OWNER_ID,
            "participant_user_ids": [OWNER_ID],
            "coordinator_user_ids": [MAINTAINER_ID],
            "business_lifecycle": "active",
            "verification_policy": verification_policy(feature=True),
        },
    )

    committed = service.submit_observation(principal(MAINTAINER_ID), feature)
    replayed = service.submit_observation(principal(MAINTAINER_ID), feature)

    assert committed["catalog_revision"] == 1
    assert replayed["catalog_revision"] == 1
    assert replayed["idempotent"] is True
    assert service.store.current_catalog(PROJECT_ID)["catalog_revision"] == 1

    conflicting_identity = deepcopy(feature)
    conflicting_identity["patch"]["set_fields"]["title"] = "Different title"
    conflicting_identity["payload_hash"] = public_project_work_payload_hash(
        conflicting_identity
    )
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_observation_payload_conflict",
    ):
        service.submit_observation(principal(MAINTAINER_ID), conflicting_identity)

    stale = deepcopy(feature)
    stale["observation_id"] = "catalog-feature-stale"
    stale["payload_hash"] = public_project_work_payload_hash(stale)
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_catalog_revision_conflict",
    ):
        service.submit_observation(principal(MAINTAINER_ID), stale)

    work_package = catalog_change(
        central_system,
        observation_id="catalog-work-package-a",
        expected_revision=1,
        target={
            "target_kind": "work_package",
            "workstream_id": "",
            "feature_id": FEATURE_ID,
            "work_package_id": WORK_PACKAGE_ID,
        },
        set_fields={
            "title": "Implement the Sidecar adapter",
            "goal_and_boundary": "Own the bounded adapter implementation.",
            "primary_owner_user_id": OWNER_ID,
            "contributor_user_ids": [CONTRIBUTOR_ID],
            "reviewer_user_ids": [REVIEWER_ID],
            "tester_user_ids": [TESTER_ID],
            "acceptance_owner_user_ids": [ACCEPTANCE_ID],
            "business_lifecycle": "active",
            "stages": [],
            "bound_development_document_refs": [],
            "verification_policy": verification_policy(),
        },
    )
    service.submit_observation(principal(MAINTAINER_ID), work_package)

    context_without_clarification = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        limit=20,
    )
    assert context_without_clarification["assistant_action"] == "continue"
    assert context_without_clarification["missing_critical_fact"] == ""
    assert context_without_clarification["suggested_question"] == ""
    assert context_without_clarification["must_not_ask_fields"] == [
        "aliases",
        "area",
        "release",
        "planned_start",
        "planned_end",
        "dependency_feature_ids",
        "dependency_work_package_ids",
        "bound_development_document_refs",
    ]
    for item in context_without_clarification["relevant_work_items"]:
        assert validate_public_project_work_selector(
            item["exact_selector"],
            expected_project_id=PROJECT_ID,
        ) == item["exact_selector"]

    proposal = catalog_proposal(central_system)
    with pytest.raises(
        PublicProjectWorkAuthorizationError,
        match="public_project_work_background_participation_required",
    ):
        service.submit_catalog_proposal(
            principal(MAINTAINER_ID), proposal
        )
    enable_background_participation(central_system)
    pending = service.submit_catalog_proposal(
        principal(MAINTAINER_ID), proposal
    )
    replayed_proposal = service.submit_catalog_proposal(
        principal(MAINTAINER_ID), proposal
    )

    assert pending == {
        "status": "accepted",
        "proposal_id": "proposal-a",
        "project_id": PROJECT_ID,
        "payload_hash": proposal["payload_hash"],
        "proposal_state": "pending",
        "does_not_create_catalog_revision": True,
    }
    assert replayed_proposal["idempotent"] is True
    assert service.store.current_catalog(PROJECT_ID)["catalog_revision"] == 2

    second_proposal = deepcopy(proposal)
    second_proposal["proposal_id"] = "proposal-b"
    second_proposal["target"] = {
        "target_kind": "work_package",
        "workstream_id": "",
        "feature_id": FEATURE_ID,
        "work_package_id": WORK_PACKAGE_ID,
    }
    second_proposal["patch"] = {
        "change_kind": "patch",
        "set_fields": {"planned_end": "2026-08-15"},
    }
    second_proposal["source"] = source(
        "conversation-window-b",
        "cursor-30-40",
        source_kind="conversation_window",
    )
    second_proposal["missing_fact"] = (
        "Confirm whether the Work Package date should move."
    )
    second_proposal["payload_hash"] = public_project_work_payload_hash(
        second_proposal
    )
    service.submit_catalog_proposal(
        principal(MAINTAINER_ID),
        second_proposal,
    )
    with service.store.transaction() as db:
        db.execute(
            """UPDATE pending_clarifications SET updated_at=
                   CASE source_proposal_id
                       WHEN 'proposal-a' THEN '2026-07-27T08:00:00+00:00'
                       WHEN 'proposal-b' THEN '2026-07-27T08:01:00+00:00'
                       ELSE updated_at
                   END
               WHERE project_id=?""",
            (PROJECT_ID,),
        )

    context_with_clarifications = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        limit=20,
    )
    first_clarification = context_with_clarifications[
        "pending_clarifications"
    ][0]
    assert len(context_with_clarifications["pending_clarifications"]) == 2
    assert first_clarification["source_proposal_id"] == "proposal-b"
    assert context_with_clarifications["assistant_action"] == "ask_one_question"
    assert context_with_clarifications["missing_critical_fact"] == (
        first_clarification["question"]
    )
    assert context_with_clarifications["suggested_question"] == (
        first_clarification["question"]
    )
    assert "Confirm the changed delivery date." != (
        context_with_clarifications["suggested_question"]
    )
    with service.store.connect() as db:
        assert db.execute(
            "SELECT state FROM catalog_proposals WHERE proposal_id='proposal-a'"
        ).fetchone()[0] == "pending"


def test_maintainer_background_scope_is_current_and_foreground_is_independent(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    grant = enable_background_participation(
        central_system,
        attention_modes=["verify"],
    )
    assert grant["participation_mode"] == "background_contribution"
    assert grant["allowed_attention_modes"] == ["verify"]
    snapshot = service.fetch_background_snapshot(
        principal(MAINTAINER_ID),
        PROJECT_ID,
    )
    assert snapshot["participation"]["background_enabled"] is True
    assert snapshot["attention_items"]
    assert all(
        "verify" not in item["attention_modes"]
        for item in snapshot["attention_items"]
    )
    accepted = service.submit_catalog_proposal(
        principal(MAINTAINER_ID),
        catalog_proposal(
            central_system,
            proposal_id="maintainer-current-background",
        ),
    )
    assert accepted["proposal_state"] == "pending"

    project: ProjectRecord = central_system["project"]
    project.access_principals = [
        f"team:{TEAM_ID}",
        f"user:{MAINTAINER_ID}",
    ]
    new_scope = GovernedScopeProjector(
        central_system["scope_directory"]
    ).project_project_record(project)
    central_system["scope"] = new_scope
    refreshed = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        limit=20,
    )
    assert refreshed["project"]["acl_version"] == new_scope.acl_version

    with pytest.raises(
        PublicProjectWorkAuthorizationError,
        match="public_project_work_background_participation_required",
    ):
        service.submit_catalog_proposal(
            principal(MAINTAINER_ID),
            catalog_proposal(
                central_system,
                proposal_id="maintainer-stale-background-scope",
            ),
        )

    foreground = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="foreground-after-background-scope-stale",
            expected_revision=2,
            target={
                "target_kind": "feature",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": "",
            },
            set_fields={"planned_end": "2026-08-16"},
            change_kind="patch",
        ),
    )
    assert foreground["catalog_revision"] == 3


def test_resultant_catalog_no_op_is_terminal_and_not_pending(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    enable_background_participation(central_system)
    proposal = catalog_proposal(
        central_system,
        proposal_id="resultant-no-op",
        patch={
            "change_kind": "patch",
            "set_fields": {"planned_end": "2026-08-10"},
        },
        missing_fact="This clarification must not be created for a no-op.",
    )

    accepted = service.submit_catalog_proposal(
        principal(MAINTAINER_ID), proposal
    )
    replayed = service.submit_catalog_proposal(
        principal(MAINTAINER_ID), proposal
    )

    assert accepted == {
        "status": "accepted",
        "proposal_id": "resultant-no-op",
        "project_id": PROJECT_ID,
        "payload_hash": proposal["payload_hash"],
        "proposal_state": "no_op",
        "does_not_create_catalog_revision": True,
    }
    assert replayed == {
        "status": "accepted",
        "proposal_id": "resultant-no-op",
        "project_id": PROJECT_ID,
        "payload_hash": proposal["payload_hash"],
        "proposal_state": "no_op",
        "idempotent": True,
    }
    assert service.store.current_catalog(PROJECT_ID)["catalog_revision"] == 2
    context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    assert all(
        item["proposal_id"] != "resultant-no-op"
        for item in context["pending_catalog_proposals"]
    )
    assert all(
        item["source_proposal_id"] != "resultant-no-op"
        for item in context["pending_clarifications"]
    )
    with service.store.connect() as db:
        assert db.execute(
            "SELECT state FROM catalog_proposals WHERE proposal_id=?",
            ("resultant-no-op",),
        ).fetchone()[0] == "no_op"
        assert db.execute(
            "SELECT COUNT(*) FROM pending_clarifications "
            "WHERE source_proposal_id=?",
            ("resultant-no-op",),
        ).fetchone()[0] == 0


def test_pending_catalog_proposal_becomes_no_op_after_equivalent_change(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    enable_background_participation(central_system)
    proposal = catalog_proposal(
        central_system,
        proposal_id="pending-then-no-op",
        patch={
            "change_kind": "patch",
            "set_fields": {"planned_end": "2026-08-12"},
        },
        missing_fact="Confirm the proposed delivery date.",
    )
    assert service.submit_catalog_proposal(
        principal(MAINTAINER_ID), proposal
    )["proposal_state"] == "pending"

    receipt = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="equivalent-independent-change",
            expected_revision=2,
            target={
                "target_kind": "feature",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": "",
            },
            set_fields={"planned_end": "2026-08-12"},
            change_kind="patch",
        ),
    )
    assert receipt["catalog_revision"] == 3
    context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    assert all(
        item["proposal_id"] != "pending-then-no-op"
        for item in context["pending_catalog_proposals"]
    )
    assert all(
        item["source_proposal_id"] != "pending-then-no-op"
        for item in context["pending_clarifications"]
    )
    with service.store.connect() as db:
        assert db.execute(
            "SELECT state FROM catalog_proposals WHERE proposal_id=?",
            ("pending-then-no-op",),
        ).fetchone()[0] == "no_op"
        assert db.execute(
            "SELECT state FROM pending_clarifications "
            "WHERE source_proposal_id=?",
            ("pending-then-no-op",),
        ).fetchone()[0] == "no_op"

def test_same_source_proposals_for_sibling_targets_are_adopted_independently(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    enable_background_participation(central_system)
    sibling_id = "work-package-b"
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-work-package-b",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": sibling_id,
            },
            set_fields={
                "title": "Implement the sibling adapter",
                "goal_and_boundary": "Own the sibling adapter boundary.",
                "primary_owner_user_id": CONTRIBUTOR_ID,
                "contributor_user_ids": [],
                "reviewer_user_ids": [REVIEWER_ID],
                "tester_user_ids": [TESTER_ID],
                "acceptance_owner_user_ids": [ACCEPTANCE_ID],
                "dependency_work_package_ids": [],
                "required": True,
                "business_lifecycle": "active",
                "stages": [],
                "bound_development_document_refs": [],
                "verification_policy": verification_policy(),
            },
        ),
    )
    target_a = {
        "target_kind": "work_package",
        "workstream_id": "",
        "feature_id": FEATURE_ID,
        "work_package_id": WORK_PACKAGE_ID,
    }
    target_b = {**target_a, "work_package_id": sibling_id}
    patch_a = {
        "change_kind": "patch",
        "set_fields": {"planned_end": "2026-08-11"},
    }
    patch_b = {
        "change_kind": "patch",
        "set_fields": {"planned_end": "2026-08-12"},
    }
    proposal_a = catalog_proposal(
        central_system,
        proposal_id="same-source-target-a",
        base_catalog_revision=3,
        target=target_a,
        patch=patch_a,
        missing_fact="",
    )
    proposal_b = catalog_proposal(
        central_system,
        proposal_id="same-source-target-b",
        base_catalog_revision=3,
        target=target_b,
        patch=patch_b,
        missing_fact="",
    )
    assert proposal_a["source"] == proposal_b["source"]
    service.submit_catalog_proposal(
        principal(MAINTAINER_ID), proposal_a
    )
    service.submit_catalog_proposal(
        principal(MAINTAINER_ID), proposal_b
    )

    first = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="adopt-same-source-target-a",
            expected_revision=3,
            source_proposal_id="same-source-target-a",
            target=target_a,
            set_fields=patch_a["set_fields"],
            change_kind="patch",
        ),
    )
    assert first["catalog_revision"] == 4
    with service.store.connect() as db:
        assert db.execute(
            "SELECT state FROM catalog_proposals WHERE proposal_id=?",
            ("same-source-target-b",),
        ).fetchone()[0] == "pending"

    second = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="adopt-same-source-target-b",
            expected_revision=4,
            source_proposal_id="same-source-target-b",
            target=target_b,
            set_fields=patch_b["set_fields"],
            change_kind="patch",
        ),
    )
    assert second["catalog_revision"] == 5
    catalog = service.store.current_catalog(PROJECT_ID)
    package_by_id = {
        item["work_package_id"]: item
        for item in catalog["work_packages"]
    }
    assert package_by_id[WORK_PACKAGE_ID]["planned_end"] == "2026-08-11"
    assert package_by_id[sibling_id]["planned_end"] == "2026-08-12"
    with service.store.connect() as db:
        states = {
            row["proposal_id"]: row["state"]
            for row in db.execute(
                """SELECT proposal_id, state FROM catalog_proposals
                   WHERE proposal_id IN (?,?)""",
                ("same-source-target-a", "same-source-target-b"),
            )
        }
    assert states == {
        "same-source-target-a": "resolved",
        "same-source-target-b": "resolved",
    }


def test_member_proposal_is_hot_anchored_visible_and_resolved_by_exact_adoption(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    origin = target_selector(central_system)
    scope_patch = {
        "change_kind": "patch",
        "set_fields": {
            "goal_and_boundary": "Clarify the adapter ownership boundary."
        },
    }
    scope_target = {
        "target_kind": "work_package",
        "workstream_id": "",
        "feature_id": FEATURE_ID,
        "work_package_id": WORK_PACKAGE_ID,
    }
    member_scope = catalog_proposal(
        central_system,
        proposal_id="member-scope-proposal",
        proposal_kind="member_scope_change",
        origin_work_package_selector=origin,
        target=scope_target,
        patch=scope_patch,
        missing_fact="Confirm the clarified responsibility boundary.",
    )

    with pytest.raises(
        PublicProjectWorkAuthorizationError,
        match="public_project_work_background_participation_required",
    ):
        service.submit_catalog_proposal(
            principal(CONTRIBUTOR_ID), member_scope
        )
    service.set_participation(
        principal(CONTRIBUTOR_ID),
        participation_change(
            central_system,
            mode="background_contribution",
            expected_revision=0,
            attention_modes=["contribute"],
        ),
    )

    accepted = service.submit_catalog_proposal(
        principal(CONTRIBUTOR_ID), member_scope
    )
    assert accepted == {
        "status": "accepted",
        "proposal_id": "member-scope-proposal",
        "project_id": PROJECT_ID,
        "payload_hash": member_scope["payload_hash"],
        "proposal_state": "pending",
        "does_not_create_catalog_revision": True,
    }
    replayed = service.submit_catalog_proposal(
        principal(CONTRIBUTOR_ID), member_scope
    )
    assert replayed["status"] == "accepted"
    assert replayed["proposal_state"] == "pending"
    assert replayed["idempotent"] is True
    with pytest.raises(
        PublicProjectWorkAuthorizationError,
        match="public_project_work_proposal_actor_mismatch",
    ):
        service.submit_catalog_proposal(
            principal(OWNER_ID), member_scope
        )

    new_package = catalog_proposal(
        central_system,
        proposal_id="member-new-package-proposal",
        proposal_kind="member_new_work_package",
        origin_work_package_selector=origin,
        target={
            "target_kind": "work_package",
            "workstream_id": "",
            "feature_id": FEATURE_ID,
            "work_package_id": "work-package-promoted",
        },
        patch={
            "change_kind": "upsert",
            "set_fields": {
                "title": "Add the promoted integration boundary",
                "goal_and_boundary": "Own the cross-adapter integration.",
            },
        },
        missing_fact="",
    )
    service.submit_catalog_proposal(
        principal(CONTRIBUTOR_ID), new_package
    )

    maintainer_context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    proposal_by_id = {
        item["proposal_id"]: item
        for item in maintainer_context["pending_catalog_proposals"]
    }
    visible = proposal_by_id["member-scope-proposal"]
    assert visible["actor_user_id"] == CONTRIBUTOR_ID
    assert visible["proposal_kind"] == "member_scope_change"
    assert visible["origin_work_package_selector"] == origin
    assert visible["source"]["source_kind"] == "conversation_window"
    assert visible["source"]["risk_flags"] == []
    assert service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )["pending_catalog_proposals"] == []
    assert {
        item["proposal_id"]
        for item in service.context(
            principal(CONTRIBUTOR_ID), PROJECT_ID, query="", limit=20
        )["pending_catalog_proposals"]
    } == {"member-scope-proposal", "member-new-package-proposal"}

    adopted = catalog_transaction(
        central_system,
        command_id="adopt-member-scope-proposal",
        expected_revision=2,
        changes=[],
    )
    adopted["proposal_acceptance_ids"] = ["member-scope-proposal"]
    adopted["payload_hash"] = public_project_work_payload_hash(adopted)
    receipt = service.apply_catalog_transaction(
        principal(MAINTAINER_ID), adopted
    )
    assert receipt["normalized_business_result"]["accepted_proposal_ids"] == [
        "member-scope-proposal"
    ]
    assert receipt["committed_revision"] == 3
    with service.store.connect() as db:
        states = {
            str(row["proposal_id"]): str(row["state"])
            for row in db.execute(
                """SELECT proposal_id, state FROM catalog_proposals
                   WHERE project_id=?""",
                (PROJECT_ID,),
            ).fetchall()
        }
        clarification_state = db.execute(
            """SELECT state FROM pending_clarifications
               WHERE source_proposal_id='member-scope-proposal'"""
        ).fetchone()[0]
    assert states == {
        "member-scope-proposal": "resolved",
        "member-new-package-proposal": "superseded",
    }
    assert clarification_state == "resolved"
    catalog = service.store.current_catalog(PROJECT_ID)
    package = next(
        item
        for item in catalog["work_packages"]
        if item["work_package_id"] == WORK_PACKAGE_ID
    )
    assert package["goal_and_boundary"] == (
        "Clarify the adapter ownership boundary."
    )


def test_pending_proposal_and_clarification_expire_together(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    enable_background_participation(central_system)
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_proposal_expiry_out_of_range",
    ):
        service.submit_catalog_proposal(
            principal(MAINTAINER_ID),
            catalog_proposal(
                central_system,
                proposal_id="proposal-too-long-lived",
                expires_at="2030-01-01T00:00:00+00:00",
            ),
        )
    proposal = catalog_proposal(
        central_system,
        proposal_id="proposal-to-expire",
    )
    service.submit_catalog_proposal(principal(MAINTAINER_ID), proposal)
    with service.store.transaction() as db:
        db.execute(
            """UPDATE catalog_proposals SET expires_at=?
               WHERE proposal_id='proposal-to-expire'""",
            ("2020-01-01T00:00:00+00:00",),
        )
        db.execute(
            """UPDATE pending_clarifications SET expires_at=?
               WHERE source_proposal_id='proposal-to-expire'""",
            ("2020-01-01T00:00:00+00:00",),
        )

    context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    assert all(
        item["proposal_id"] != "proposal-to-expire"
        for item in context["pending_catalog_proposals"]
    )
    assert all(
        item["source_proposal_id"] != "proposal-to-expire"
        for item in context["pending_clarifications"]
    )
    with service.store.connect() as db:
        proposal_state = db.execute(
            """SELECT state FROM catalog_proposals
               WHERE proposal_id='proposal-to-expire'"""
        ).fetchone()[0]
        clarification_state = db.execute(
            """SELECT state FROM pending_clarifications
               WHERE source_proposal_id='proposal-to-expire'"""
        ).fetchone()[0]
    assert proposal_state == "expired"
    assert clarification_state == "expired"


def test_catalog_exact_selector_is_bounded_paginated_and_never_raw(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    total_entries = 125
    for index in range(total_entries):
        workstream_id = f"workstream-page-{index:03d}"
        service.submit_observation(
            principal(MAINTAINER_ID),
            catalog_change(
                central_system,
                observation_id=f"catalog-page-{index:03d}",
                expected_revision=index,
                target={
                    "target_kind": "workstream",
                    "workstream_id": workstream_id,
                    "feature_id": "",
                    "work_package_id": "",
                },
                set_fields={
                    "title": f"Catalog Page Entry {index:03d}",
                    "business_lifecycle": "active",
                },
            ),
        )

    context = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        limit=20,
    )
    catalog_selector = next(
        item["exact_selector"]
        for item in context["relevant_work_items"]
        if item["object_kind"] == "catalog"
    )
    assert validate_public_project_work_selector(
        catalog_selector,
        expected_project_id=PROJECT_ID,
    ) == catalog_selector

    summary = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=catalog_selector,
        operation="summary",
    )["content"]
    assert summary["catalog_revision"] == total_entries
    assert summary["counts"] == {
        "workstreams": total_entries,
        "features": 0,
        "work_packages": 0,
        "total_objects": total_entries,
    }
    assert summary["items"] == []
    assert summary["continuation"] == {
        "start_line": 1,
        "returned_count": 0,
        "total_count": total_entries,
        "has_more": True,
        "next_start_line": 1,
    }

    first_page = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=catalog_selector,
        operation="full_text",
        start_line=1,
        line_count=100,
    )["content"]
    second_page = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=catalog_selector,
        operation="full_text",
        start_line=first_page["continuation"]["next_start_line"],
        line_count=100,
    )["content"]
    assert len(first_page["items"]) == 100
    assert first_page["continuation"] == {
        "start_line": 1,
        "requested_count": 100,
        "returned_count": 100,
        "total_count": total_entries,
        "has_more": True,
        "next_start_line": 101,
    }
    assert len(second_page["items"]) == 25
    assert second_page["continuation"] == {
        "start_line": 101,
        "requested_count": 100,
        "returned_count": 25,
        "total_count": total_entries,
        "has_more": False,
        "next_start_line": None,
    }
    paged_ids = [
        item["workstream_id"]
        for item in [*first_page["items"], *second_page["items"]]
    ]
    assert paged_ids == [
        f"workstream-page-{index:03d}" for index in range(total_entries)
    ]

    line_page = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=catalog_selector,
        operation="line_range",
        start_line=25,
        line_count=100,
    )["content"]
    assert len(line_page["items"]) == 100
    assert line_page["continuation"] == {
        "start_line": 25,
        "requested_count": 100,
        "returned_count": 100,
        "total_count": total_entries,
        "has_more": True,
        "next_start_line": 125,
    }

    search_page = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="Catalog Page Entry",
        selector=catalog_selector,
        operation="search",
        start_line=1,
        line_count=100,
    )["content"]
    assert len(search_page["items"]) == 100
    assert search_page["continuation"]["total_count"] == total_entries
    assert search_page["continuation"]["next_start_line"] == 101

    raw_catalog = service.store.current_catalog(PROJECT_ID)
    assert len(raw_catalog["workstreams"]) == total_entries
    for bounded in (
        summary,
        first_page,
        second_page,
        line_page,
        search_page,
    ):
        assert "workstreams" not in bounded
        assert "features" not in bounded
        assert "work_packages" not in bounded
        assert bounded != raw_catalog


def test_exact_read_capabilities_follow_frozen_selector_material(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    selectors = {
        item["object_kind"]: item["exact_selector"]
        for item in context["relevant_work_items"]
    }
    catalog_selector = selectors["catalog"]
    feature_selector = selectors["feature"]
    pre_note_selector = selectors["work_package"]
    assert pre_note_selector["note_revision"] == 0

    pre_note = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=pre_note_selector,
        operation="summary",
    )
    assert pre_note["content"]["operation"] == "summary"
    assert pre_note["content"]["work_package"]["work_package_id"] == (
        WORK_PACKAGE_ID
    )
    assert pre_note["content"]["work_package_state"] == {
        "note_available": False,
        "status": "not_started",
        "review_state": "current",
        "conflict_fields": [],
        "verification_state": {},
        "updated_at": pre_note["content"]["work_package_state"]["updated_at"],
    }
    assert "items" not in pre_note["content"]

    for selector, operation in (
        (feature_selector, "search"),
        (pre_note_selector, "line_range"),
    ):
        with pytest.raises(
            PublicProjectWorkContractError,
            match="public_project_work_(?:feature|work_package)_read_operation_invalid",
        ):
            service.context(
                principal(MAINTAINER_ID),
                PROJECT_ID,
                selector=selector,
                operation=operation,
                query="term" if operation == "search" else None,
            )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_exact_search_query_required",
    ):
        service.context(
            principal(MAINTAINER_ID),
            PROJECT_ID,
            selector=catalog_selector,
            operation="search",
            query="   ",
        )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_exact_read_line_count_forbidden",
    ):
        service.context(
            principal(MAINTAINER_ID),
            PROJECT_ID,
            selector=catalog_selector,
            operation="summary",
            line_count=1,
        )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_context_line_count_range_invalid",
    ):
        service.context(
            principal(MAINTAINER_ID),
            PROJECT_ID,
            selector=catalog_selector,
            operation="full_text",
            line_count=101,
        )

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="exact-read-note-contribution",
            contributor_role="primary_owner",
            source_id="exact-read-note-source",
            source_revision="revision-1",
        ),
    )
    drain_progress(service)
    refreshed = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    note_selector = next(
        item["exact_selector"]
        for item in refreshed["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert note_selector["note_revision"] > 0
    note_search = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=note_selector,
        operation="search",
        query="Sidecar",
        line_count=20,
    )
    assert "Sidecar" in note_search["content"]
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_exact_read_start_line_forbidden",
    ):
        service.context(
            principal(MAINTAINER_ID),
            PROJECT_ID,
            selector=note_selector,
            operation="search",
            query="Sidecar",
            start_line=1,
        )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_exact_read_line_count_forbidden",
    ):
        service.context(
            principal(MAINTAINER_ID),
            PROJECT_ID,
            selector=note_selector,
            operation="full_text",
            line_count=80,
        )


def test_catalog_dependencies_are_closed_and_work_package_ids_project_unique(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]

    feature_a = catalog_change(
        central_system,
        observation_id="catalog-dependency-feature-a",
        expected_revision=0,
        target={
            "target_kind": "feature",
            "workstream_id": "",
            "feature_id": "feature-dependency-a",
            "work_package_id": "",
        },
        set_fields={
            "title": "Dependency feature A",
            "goal_and_boundary": "Deliver dependency feature A.",
            "primary_owner_user_id": OWNER_ID,
            "dependency_feature_ids": [],
            "business_lifecycle": "active",
            "verification_policy": verification_policy(feature=True),
        },
    )
    service.submit_observation(principal(MAINTAINER_ID), feature_a)
    feature_b = catalog_change(
        central_system,
        observation_id="catalog-dependency-feature-b",
        expected_revision=1,
        target={
            "target_kind": "feature",
            "workstream_id": "",
            "feature_id": "feature-dependency-b",
            "work_package_id": "",
        },
        set_fields={
            "title": "Dependency feature B",
            "goal_and_boundary": "Deliver dependency feature B.",
            "primary_owner_user_id": OWNER_ID,
            "dependency_feature_ids": ["feature-dependency-a"],
            "business_lifecycle": "active",
            "verification_policy": verification_policy(feature=True),
        },
    )
    accepted_feature = service.submit_observation(
        principal(MAINTAINER_ID),
        feature_b,
    )
    assert accepted_feature["catalog_revision"] == 2

    self_feature = catalog_change(
        central_system,
        observation_id="catalog-dependency-feature-self",
        expected_revision=2,
        target={
            "target_kind": "feature",
            "workstream_id": "",
            "feature_id": "feature-dependency-self",
            "work_package_id": "",
        },
        set_fields={
            "title": "Self dependent feature",
            "goal_and_boundary": "Reject a self-dependent feature.",
            "primary_owner_user_id": OWNER_ID,
            "dependency_feature_ids": ["feature-dependency-self"],
            "verification_policy": verification_policy(feature=True),
        },
    )
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_feature_self_dependency",
    ):
        service.submit_observation(principal(MAINTAINER_ID), self_feature)

    missing_feature = catalog_change(
        central_system,
        observation_id="catalog-dependency-feature-missing",
        expected_revision=2,
        target={
            "target_kind": "feature",
            "workstream_id": "",
            "feature_id": "feature-dependency-missing-owner",
            "work_package_id": "",
        },
        set_fields={
            "title": "Missing dependency feature",
            "goal_and_boundary": "Reject a missing feature dependency.",
            "primary_owner_user_id": OWNER_ID,
            "dependency_feature_ids": ["feature-does-not-exist"],
            "verification_policy": verification_policy(feature=True),
        },
    )
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_feature_dependency_missing",
    ):
        service.submit_observation(principal(MAINTAINER_ID), missing_feature)

    package_a = catalog_change(
        central_system,
        observation_id="catalog-dependency-package-a",
        expected_revision=2,
        target={
            "target_kind": "work_package",
            "workstream_id": "",
            "feature_id": "feature-dependency-a",
            "work_package_id": "package-dependency-a",
        },
        set_fields={
            "title": "Dependency package A",
            "goal_and_boundary": "Deliver dependency package A.",
            "primary_owner_user_id": OWNER_ID,
            "dependency_work_package_ids": [],
            "business_lifecycle": "active",
        },
    )
    service.submit_observation(principal(MAINTAINER_ID), package_a)
    package_b = catalog_change(
        central_system,
        observation_id="catalog-dependency-package-b",
        expected_revision=3,
        target={
            "target_kind": "work_package",
            "workstream_id": "",
            "feature_id": "feature-dependency-b",
            "work_package_id": "package-dependency-b",
        },
        set_fields={
            "title": "Dependency package B",
            "goal_and_boundary": "Deliver dependency package B.",
            "primary_owner_user_id": OWNER_ID,
            "dependency_work_package_ids": ["package-dependency-a"],
            "business_lifecycle": "active",
        },
    )
    accepted_package = service.submit_observation(
        principal(MAINTAINER_ID),
        package_b,
    )
    assert accepted_package["catalog_revision"] == 4

    self_package = catalog_change(
        central_system,
        observation_id="catalog-dependency-package-self",
        expected_revision=4,
        target={
            "target_kind": "work_package",
            "workstream_id": "",
            "feature_id": "feature-dependency-a",
            "work_package_id": "package-dependency-self",
        },
        set_fields={
            "title": "Self dependent package",
            "goal_and_boundary": "Reject a self-dependent package.",
            "primary_owner_user_id": OWNER_ID,
            "dependency_work_package_ids": ["package-dependency-self"],
        },
    )
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_package_self_dependency",
    ):
        service.submit_observation(principal(MAINTAINER_ID), self_package)

    missing_package = catalog_change(
        central_system,
        observation_id="catalog-dependency-package-missing",
        expected_revision=4,
        target={
            "target_kind": "work_package",
            "workstream_id": "",
            "feature_id": "feature-dependency-a",
            "work_package_id": "package-dependency-missing-owner",
        },
        set_fields={
            "title": "Missing dependency package",
            "goal_and_boundary": "Reject a missing package dependency.",
            "primary_owner_user_id": OWNER_ID,
            "dependency_work_package_ids": ["package-does-not-exist"],
        },
    )
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_package_dependency_missing",
    ):
        service.submit_observation(principal(MAINTAINER_ID), missing_package)

    duplicate_package = catalog_change(
        central_system,
        observation_id="catalog-dependency-package-duplicate",
        expected_revision=4,
        target={
            "target_kind": "work_package",
            "workstream_id": "",
            "feature_id": "feature-dependency-b",
            "work_package_id": "package-dependency-a",
        },
        set_fields={
            "title": "Duplicate project package id",
            "goal_and_boundary": "Reject a duplicate package identity.",
            "primary_owner_user_id": OWNER_ID,
        },
    )
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_package_id_not_project_unique",
    ):
        service.submit_observation(principal(MAINTAINER_ID), duplicate_package)

    feature_cycle = catalog_change(
        central_system,
        observation_id="catalog-dependency-feature-cycle",
        expected_revision=4,
        target={
            "target_kind": "feature",
            "workstream_id": "",
            "feature_id": "feature-dependency-a",
            "work_package_id": "",
        },
        set_fields={"dependency_feature_ids": ["feature-dependency-b"]},
        change_kind="patch",
    )
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_feature_dependency_cycle",
    ):
        service.submit_observation(principal(MAINTAINER_ID), feature_cycle)

    package_cycle = catalog_change(
        central_system,
        observation_id="catalog-dependency-package-cycle",
        expected_revision=4,
        target={
            "target_kind": "work_package",
            "workstream_id": "",
            "feature_id": "feature-dependency-a",
            "work_package_id": "package-dependency-a",
        },
        set_fields={
            "dependency_work_package_ids": ["package-dependency-b"]
        },
        change_kind="patch",
    )
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_package_dependency_cycle",
    ):
        service.submit_observation(principal(MAINTAINER_ID), package_cycle)

    catalog = service.store.current_catalog(PROJECT_ID)
    feature_by_id = {
        item["feature_id"]: item for item in catalog["features"]
    }
    package_by_id = {
        item["work_package_id"]: item
        for item in catalog["work_packages"]
    }
    assert feature_by_id["feature-dependency-b"][
        "dependency_feature_ids"
    ] == ["feature-dependency-a"]
    assert package_by_id["package-dependency-b"][
        "dependency_work_package_ids"
    ] == ["package-dependency-a"]


def test_feature_dependency_must_be_formally_done_before_dependent_feature(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature_a = "feature-gate-a"
    feature_b = "feature-gate-b"
    package_a = "package-gate-a"
    package_b = "package-gate-b"

    for revision, feature_id, dependencies in (
        (0, feature_a, []),
        (2, feature_b, [feature_a]),
    ):
        service.submit_observation(
            principal(MAINTAINER_ID),
            catalog_change(
                central_system,
                observation_id=f"catalog-{feature_id}",
                expected_revision=revision,
                target={
                    "target_kind": "feature",
                    "workstream_id": "",
                    "feature_id": feature_id,
                    "work_package_id": "",
                },
                set_fields={
                    "title": feature_id,
                    "goal_and_boundary": f"Deliver {feature_id}.",
                    "primary_owner_user_id": OWNER_ID,
                    "participant_user_ids": [OWNER_ID, TESTER_ID],
                    "dependency_feature_ids": dependencies,
                    "business_lifecycle": "active",
                    "verification_policy": verification_policy(feature=True),
                },
            ),
        )
        package_id = package_a if feature_id == feature_a else package_b
        service.submit_observation(
            principal(MAINTAINER_ID),
            catalog_change(
                central_system,
                observation_id=f"catalog-{package_id}",
                expected_revision=revision + 1,
                target={
                    "target_kind": "work_package",
                    "workstream_id": "",
                    "feature_id": feature_id,
                    "work_package_id": package_id,
                },
                set_fields={
                    "title": package_id,
                    "goal_and_boundary": f"Deliver {package_id}.",
                    "primary_owner_user_id": OWNER_ID,
                    "tester_user_ids": [TESTER_ID],
                    "required": True,
                    "business_lifecycle": "active",
                    "verification_policy": verification_policy(),
                },
            ),
        )

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="dependent-package-complete",
            contributor_role="primary_owner",
            source_id="dependent-window",
            source_revision="revision-1",
            completion_claim=True,
            catalog_revision=4,
            feature_id=feature_b,
            work_package_id=package_b,
        ),
    )
    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="dependent-package-pass",
            expected_revision=0,
            catalog_revision=4,
            feature_id=feature_b,
            work_package_id=package_b,
        ),
    )
    drain_progress(service)
    blocked_context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    blocked_feature = next(
        item
        for item in blocked_context["relevant_work_items"]
        if item["object_kind"] == "feature"
        and item["feature_id"] == feature_b
    )
    assert blocked_feature["status"] == "blocked"
    dependency_change_time = "2030-07-29T12:00:00+08:00"
    monkeypatch.setattr(
        public_project_work_module,
        "now_iso",
        lambda: dependency_change_time,
    )

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="dependency-package-complete",
            contributor_role="primary_owner",
            source_id="dependency-window",
            source_revision="revision-1",
            completion_claim=True,
            catalog_revision=4,
            feature_id=feature_a,
            work_package_id=package_a,
        ),
    )
    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="dependency-package-pass",
            expected_revision=0,
            catalog_revision=4,
            feature_id=feature_a,
            work_package_id=package_a,
        ),
    )
    drain_progress(service)
    completed_context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
        filters={"status": "done"},
    )
    status_by_feature = {
        item["feature_id"]: item["status"]
        for item in completed_context["relevant_work_items"]
        if item["object_kind"] == "feature"
    }
    assert status_by_feature[feature_a] == "done"
    assert status_by_feature[feature_b] == "done"
    completed_feature = next(
        item
        for item in completed_context["relevant_work_items"]
        if item["object_kind"] == "feature"
        and item["feature_id"] == feature_b
    )
    assert completed_feature["exact_selector"][
        "feature_progress_revision"
    ] > blocked_feature["exact_selector"]["feature_progress_revision"]
    assert completed_feature["updated_at"] == dependency_change_time


@pytest.mark.parametrize("work_package_count", [500, 501])
def test_large_background_snapshot_is_complete_or_closed_overflow(
    central_system: dict[str, Any],
    work_package_count: int,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    workstreams = [
        {
            "workstream_id": f"workstream-bulk-{index:02d}",
            "title": f"Bulk workstream {index:02d}",
            "aliases": [],
            "goal_and_boundary": "Bound snapshot breadth.",
            "milestone_id": "",
            "planned_start": "",
            "planned_end": "",
            "business_lifecycle": "active",
            "created_at": "2026-07-27T08:00:00+00:00",
            "updated_at": "2026-07-27T08:00:00+00:00",
        }
        for index in range(10)
    ]
    features = [
        {
            "feature_id": f"feature-bulk-{index:03d}",
            "workstream_id": f"workstream-bulk-{index % 10:02d}",
            "title": f"Bulk feature {index:03d}",
            "aliases": [],
            "goal_and_boundary": "Provide a parent for bounded packages.",
            "milestone_id": "",
            "module_id": "",
            "area": "",
            "release": "",
            "planned_start": "",
            "planned_end": "",
            "primary_owner_user_id": OWNER_ID,
            "participant_user_ids": [OWNER_ID],
            "coordinator_user_ids": [],
            "dependency_feature_ids": [],
            "business_lifecycle": "active",
            "current_stage_id": "",
            "created_at": "2026-07-27T08:00:00+00:00",
            "updated_at": "2026-07-27T08:00:00+00:00",
        }
        for index in range(60)
    ]
    work_packages = [
        {
            "feature_id": f"feature-bulk-{index % 60:03d}",
            "work_package_id": f"package-bulk-{index:03d}",
            "title": f"Bulk package {index:03d}",
            "aliases": [],
            "goal_and_boundary": "Exercise bounded attention selection.",
            "planned_start": "",
            "planned_end": "",
            "primary_owner_user_id": OWNER_ID,
            "contributor_user_ids": [],
            "reviewer_user_ids": [],
            "tester_user_ids": [],
            "acceptance_owner_user_ids": [],
            "dependency_work_package_ids": [],
            "required": True,
            "business_lifecycle": "active",
            "current_stage_id": "",
            "stages": [],
            "bound_development_document_refs": [],
            "created_at": "2026-07-27T08:00:00+00:00",
            "updated_at": "2026-07-27T08:00:00+00:00",
        }
        for index in range(work_package_count)
    ]
    catalog = {
        "schema_version": "public_project_work_catalog.v1",
        "project_id": PROJECT_ID,
        "catalog_revision": 3,
        "workstreams": workstreams,
        "features": features,
        "work_packages": work_packages,
        "created_at": "2026-07-27T08:00:00+00:00",
        "updated_at": "2026-07-27T08:05:00+00:00",
    }
    encoded = json.dumps(
        catalog,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    with service.store.transaction() as db:
        db.execute(
            """INSERT INTO catalog_revisions(
                   project_id, catalog_revision, catalog_json
               ) VALUES(?,?,?)""",
            (
                PROJECT_ID,
                3,
                encoded,
            ),
        )
        db.execute(
            """UPDATE project_state SET catalog_revision=?, catalog_json=?
               WHERE project_id=?""",
            (3, encoded, PROJECT_ID),
        )

    first = service.fetch_background_snapshot(
        principal(OWNER_ID),
        PROJECT_ID,
    )
    second = service.fetch_background_snapshot(
        principal(OWNER_ID),
        PROJECT_ID,
    )
    if work_package_count == 501:
        assert first == second
        assert first["project"] == {
            "status": "attention_overflow",
            "reason": "relevant_attention_items_exceed_product_limit",
        }
        assert first["participation"]["participation_mode"] == "disabled"
        assert first["participation"]["background_enabled"] is False
        assert first["attention_items"] == []
        assert first["catalog_candidates"] == []
        assert first["catalog_pointer"] is None
        return

    assert first["attention_items"] == second["attention_items"]
    assert first["catalog_candidates"] == second["catalog_candidates"]
    assert len(first["attention_items"]) == 500
    assert len(first["catalog_candidates"]) <= 100

    candidate_keys = {
        (
            item["object_kind"],
            item["feature_id"],
            item["work_package_id"],
            item["workstream_id"],
        )
        for item in first["catalog_candidates"]
    }
    for candidate in first["catalog_candidates"]:
        if candidate["object_kind"] in {"feature", "work_package"}:
            assert (
                "feature",
                candidate["feature_id"],
                "",
                candidate["workstream_id"],
            ) in candidate_keys
        if candidate["workstream_id"]:
            assert (
                "workstream",
                "",
                "",
                candidate["workstream_id"],
            ) in candidate_keys


def test_contribution_ledger_keeps_multiple_people_and_background_is_opt_in(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)

    owner_value = contribution(
        central_system,
        observation_id="contribution-owner-a",
        contributor_role="primary_owner",
        source_id="owner-window-a",
        source_revision="revision-1",
        completion_claim=True,
    )
    owner_receipt = service.submit_observation(principal(OWNER_ID), owner_value)
    owner_replay = service.submit_observation(principal(OWNER_ID), owner_value)

    assert owner_receipt["ledger_revision"] == 1
    assert owner_receipt["work_package_status"] == "ready_for_verification"
    assert owner_replay["idempotent"] is True

    background_value = contribution(
        central_system,
        observation_id="contribution-member-a",
        contributor_role="contributor",
        source_id="member-window-a",
        source_revision="revision-1",
        source_kind="conversation_window",
    )
    with pytest.raises(
        PublicProjectWorkAuthorizationError,
        match="public_project_work_background_participation_required",
    ):
        service.submit_work_package_contribution(
            principal(CONTRIBUTOR_ID), background_value
        )

    grant = service.set_participation(
        principal(CONTRIBUTOR_ID),
        participation_change(
            central_system,
            mode="background_contribution",
            expected_revision=0,
            attention_modes=["contribute"],
        ),
    )
    assert grant["principal_user_id"] == CONTRIBUTOR_ID
    assert grant["granted_by_current_user"] is True

    member_receipt = service.submit_work_package_contribution(
        principal(CONTRIBUTOR_ID), background_value
    )
    assert member_receipt["background"] is True
    assert member_receipt["ledger_revision"] == 2

    with service.store.connect() as db:
        rows = db.execute(
            """SELECT contributor_user_id, contributor_role
               FROM contributions ORDER BY contribution_seq"""
        ).fetchall()
    assert [(row[0], row[1]) for row in rows] == [
        (OWNER_ID, "primary_owner"),
        (CONTRIBUTOR_ID, "contributor"),
    ]

    disabled = service.set_participation(
        principal(CONTRIBUTOR_ID),
        participation_change(
            central_system,
            mode="explicit_only",
            expected_revision=1,
        ),
    )
    assert disabled["grant_revision"] == 2
    assert disabled["principal_user_id"] == CONTRIBUTOR_ID

    next_background = contribution(
        central_system,
        observation_id="contribution-member-b",
        contributor_role="contributor",
        source_id="member-window-a",
        source_revision="revision-2",
        source_kind="conversation_window",
    )
    with pytest.raises(
        PublicProjectWorkAuthorizationError,
        match="public_project_work_background_participation_required",
    ):
        service.submit_work_package_contribution(
            principal(CONTRIBUTOR_ID), next_background
        )


def test_verify_only_background_contribution_is_accepted_then_revoke_blocks_it(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    grant = service.set_participation(
        principal(TESTER_ID),
        participation_change(
            central_system,
            mode="background_contribution",
            expected_revision=0,
            attention_modes=["verify"],
        ),
    )
    assert grant["allowed_attention_modes"] == ["verify"]

    verify_claim = contribution(
        central_system,
        observation_id="contribution-verify-only-a",
        contributor_role="tester",
        source_id="tester-window-a",
        source_revision="revision-1",
        source_kind="conversation_window",
        progress_delta="",
        verification_claim="The integration scenario passed locally.",
    )
    for field in (
        "observed_stage",
        "understanding_delta",
        "approach_delta",
        "execution_plan_delta",
        "blocker_delta",
        "next_action_delta",
    ):
        verify_claim[field] = ""
    verify_claim["payload_hash"] = public_project_work_payload_hash(
        verify_claim
    )
    invalid_stage_claim = deepcopy(verify_claim)
    invalid_stage_claim["observation_id"] = "contribution-verify-stage"
    invalid_stage_claim["observed_stage"] = "implementation"
    invalid_stage_claim["payload_hash"] = public_project_work_payload_hash(
        invalid_stage_claim
    )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_verification_only_contribution_required",
    ):
        service.submit_work_package_contribution(
            principal(TESTER_ID), invalid_stage_claim
        )
    accepted = service.submit_work_package_contribution(
        principal(TESTER_ID),
        verify_claim,
    )
    assert accepted["background"] is True
    assert accepted["observation_kind"] == "work_package_contribution"
    with service.store.connect() as db:
        stored = db.execute(
            """SELECT contribution_json FROM contributions
               WHERE contribution_id=?""",
            ("contribution-verify-only-a",),
        ).fetchone()
        attestations = db.execute(
            "SELECT COUNT(*) FROM verification_attestations"
        ).fetchone()[0]
    stored_observation = json.loads(str(stored["contribution_json"]))
    assert stored_observation["verification_claim"] == (
        "The integration scenario passed locally."
    )
    assert stored_observation["observed_stage"] == ""
    assert "attestation_action" not in stored_observation
    assert attestations == 0

    revoked = service.set_participation(
        principal(TESTER_ID),
        participation_change(
            central_system,
            mode="disabled",
            expected_revision=1,
        ),
    )
    assert revoked["participation_mode"] == "disabled"
    after_revoke = deepcopy(verify_claim)
    after_revoke["observation_id"] = "contribution-verify-only-b"
    after_revoke["source"]["source_revision"] = "revision-2"
    after_revoke["source"]["source_hash"] = sha256_text(
        "tester-window-a:revision-2"
    )
    after_revoke["payload_hash"] = public_project_work_payload_hash(
        after_revoke
    )
    with pytest.raises(
        PublicProjectWorkAuthorizationError,
        match="public_project_work_background_participation_required",
    ):
        service.submit_work_package_contribution(
            principal(TESTER_ID),
            after_revoke,
        )


@pytest.mark.parametrize("result", ["passed", "failed"])
@pytest.mark.parametrize(
    ("development_status", "submit_development_fact"),
    [("not_started", False), ("in_progress", True)],
)
def test_work_package_attestation_requires_ready_development(
    central_system: dict[str, Any],
    development_status: str,
    submit_development_fact: bool,
    result: str,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    if submit_development_fact:
        receipt = service.submit_observation(
            principal(OWNER_ID),
            contribution(
                central_system,
                observation_id=f"premature-{development_status}-contribution",
                contributor_role="primary_owner",
                source_id=f"premature-{development_status}-source",
                source_revision="revision-1",
            ),
        )
        assert receipt["work_package_status"] == development_status

    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_package_not_ready_for_verification",
    ):
        service.submit_observation(
            principal(TESTER_ID),
            verification(
                central_system,
                observation_id=(
                    f"premature-{development_status}-{result}-attestation"
                ),
                expected_revision=0,
                result=result,
            ),
        )

    with service.store.connect() as db:
        state = db.execute(
            """SELECT status, verification_revision
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        attestation_count = db.execute(
            """SELECT COUNT(*) FROM verification_attestations
               WHERE project_id=? AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()[0]
    assert state["status"] == development_status
    assert state["verification_revision"] == 0
    assert attestation_count == 0


def test_work_package_attestation_reopens_when_policy_owners_change(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="policy-change-owner-complete",
            contributor_role="primary_owner",
            source_id="policy-change-owner-source",
            source_revision="revision-1",
            completion_claim=True,
        ),
    )
    passed = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="policy-change-tester-passed",
            expected_revision=0,
        ),
    )
    assert passed["work_package_status"] == "done"
    with service.store.connect() as db:
        verification_state = json.loads(
            str(
                db.execute(
                    """SELECT verification_state_json
                       FROM work_package_state WHERE project_id=?
                       AND feature_id=? AND work_package_id=?""",
                    (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
                ).fetchone()["verification_state_json"]
            )
        )
    assert verification_state["attestor_user_id"] == TESTER_ID

    acceptance_policy = verification_policy()
    acceptance_policy["verification_owner_user_ids"] = [ACCEPTANCE_ID]
    acceptance_policy["verification_role"] = "acceptance_owner"
    changed = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="policy-change-use-acceptance-owner",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={"verification_policy": acceptance_policy},
            change_kind="patch",
        ),
    )
    assert changed["catalog_revision"] == 3
    with service.store.connect() as db:
        state = db.execute(
            """SELECT status, verification_revision
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert state["status"] == "ready_for_verification"
    assert state["verification_revision"] == 1
    drain_progress(service)
    context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    work_item = next(
        item
        for item in context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert work_item["compact"]["verification_state"] == (
        "stale_after_verifier_change"
    )
    note = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=work_item["exact_selector"],
        operation="full_text",
    )["content"]
    assert "State: `stale_after_verifier_change`" in note


def test_work_package_attestation_reopens_when_role_roster_changes(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    role_policy = verification_policy()
    role_policy["verification_owner_user_ids"] = []
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="roster-policy-uses-tester-role",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={"verification_policy": role_policy},
            change_kind="patch",
        ),
    )
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="roster-change-owner-complete",
            contributor_role="primary_owner",
            source_id="roster-change-owner-source",
            source_revision="revision-1",
            completion_claim=True,
            catalog_revision=3,
        ),
    )
    passed = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="roster-change-tester-passed",
            expected_revision=0,
            catalog_revision=3,
        ),
    )
    assert passed["work_package_status"] == "done"

    changed = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="roster-change-replace-tester",
            expected_revision=3,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={"tester_user_ids": [ACCEPTANCE_ID]},
            change_kind="patch",
        ),
    )
    assert changed["catalog_revision"] == 4
    with service.store.connect() as db:
        state = db.execute(
            """SELECT status, verification_revision
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert state["status"] == "ready_for_verification"
    assert state["verification_revision"] == 1
    drain_progress(service)
    context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    work_item = next(
        item
        for item in context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert work_item["compact"]["verification_state"] == (
        "stale_after_verifier_change"
    )
    note = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=work_item["exact_selector"],
        operation="full_text",
    )["content"]
    assert "State: `stale_after_verifier_change`" in note


@pytest.mark.parametrize("change_kind", ["policy", "delivery"])
def test_work_package_verification_display_stales_on_catalog_material_change(
    central_system: dict[str, Any],
    change_kind: str,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id=f"catalog-stale-{change_kind}-complete",
            contributor_role="primary_owner",
            source_id=f"catalog-stale-{change_kind}-source",
            source_revision="revision-1",
            completion_claim=True,
        ),
    )
    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id=f"catalog-stale-{change_kind}-passed",
            expected_revision=0,
        ),
    )

    if change_kind == "policy":
        changed_policy = verification_policy()
        changed_policy["required_checks"].append(
            {
                "check_id": "new-catalog-check",
                "title": "New catalog check",
            }
        )
        set_fields = {"verification_policy": changed_policy}
    else:
        set_fields = {
            "goal_and_boundary": (
                "The bounded delivery contract changed after attestation."
            )
        }
    changed = service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id=f"catalog-stale-{change_kind}-change",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields=set_fields,
            change_kind="patch",
        ),
    )
    assert changed["catalog_revision"] == 3
    drain_progress(service)

    context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    work_item = next(
        item
        for item in context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert work_item["status"] == "ready_for_verification"
    assert work_item["compact"]["verification_state"] == (
        "stale_after_catalog_change"
    )
    note = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=work_item["exact_selector"],
        operation="full_text",
    )["content"]
    assert "State: `stale_after_catalog_change`" in note


def test_failed_verification_display_stales_after_new_delivery(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="failed-display-complete",
            contributor_role="primary_owner",
            source_id="failed-display-source",
            source_revision="revision-1",
            completion_claim=True,
        ),
    )
    failed = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="failed-display-attestation",
            expected_revision=0,
            result="failed",
        ),
    )
    assert failed["work_package_status"] == "verification_failed"

    advanced = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="failed-display-new-delivery",
            contributor_role="primary_owner",
            source_id="failed-display-source",
            source_revision="revision-2",
            completion_claim=True,
            progress_delta="The failed delivery was revised.",
        ),
    )
    assert advanced["work_package_status"] == "ready_for_verification"
    drain_progress(service)

    context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    work_item = next(
        item
        for item in context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert work_item["compact"]["verification_state"] == (
        "stale_after_new_contribution"
    )
    note = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=work_item["exact_selector"],
        operation="full_text",
    )["content"]
    assert "State: `stale_after_new_contribution`" in note


def test_feature_attestation_reopens_when_policy_owners_change(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(
        central_system,
        feature_policy=feature_additional_verification_policy(),
    )
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="feature-policy-change-owner-complete",
            contributor_role="primary_owner",
            source_id="feature-policy-change-owner-source",
            source_revision="revision-1",
            completion_claim=True,
        ),
    )
    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="feature-policy-change-package-passed",
            expected_revision=0,
        ),
    )
    drain_progress(service)
    feature_passed = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="feature-policy-change-feature-passed",
            expected_revision=0,
            work_package_id="",
        ),
    )
    assert feature_passed["feature_status"] == "done"

    acceptance_policy = feature_additional_verification_policy()
    acceptance_policy["verification_owner_user_ids"] = [ACCEPTANCE_ID]
    acceptance_policy["verification_role"] = "acceptance_owner"
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="feature-policy-change-use-acceptance-owner",
            expected_revision=2,
            target={
                "target_kind": "feature",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": "",
            },
            set_fields={"verification_policy": acceptance_policy},
            change_kind="patch",
        ),
    )
    drain_progress(service)
    context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        filters={"feature_id": FEATURE_ID},
        limit=20,
    )
    feature_item = next(
        item
        for item in context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    assert feature_item["status"] == "ready_for_verification"
    feature_read = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=feature_item["exact_selector"],
        operation="summary",
    )
    assert feature_read["content"]["feature_verification_summary"] != "passed"


def test_feature_attestation_reopens_when_role_roster_changes(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature_policy = feature_additional_verification_policy()
    feature_policy["verification_owner_user_ids"] = []
    establish_catalog(central_system, feature_policy=feature_policy)

    package_policy = verification_policy()
    package_policy["verification_owner_user_ids"] = [ACCEPTANCE_ID]
    package_policy["verification_role"] = "acceptance_owner"
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="feature-roster-package-acceptance-policy",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={"verification_policy": package_policy},
            change_kind="patch",
        ),
    )
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="feature-roster-owner-complete",
            contributor_role="primary_owner",
            source_id="feature-roster-owner-source",
            source_revision="revision-1",
            completion_claim=True,
            catalog_revision=3,
        ),
    )
    package_passed = service.submit_observation(
        principal(ACCEPTANCE_ID),
        verification(
            central_system,
            observation_id="feature-roster-package-passed",
            expected_revision=0,
            catalog_revision=3,
        ),
    )
    assert package_passed["work_package_status"] == "done"
    drain_progress(service)
    feature_passed = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="feature-roster-feature-passed",
            expected_revision=0,
            work_package_id="",
            catalog_revision=3,
        ),
    )
    assert feature_passed["feature_status"] == "done"

    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="feature-roster-replace-tester",
            expected_revision=3,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={"tester_user_ids": [CONTRIBUTOR_ID]},
            change_kind="patch",
        ),
    )
    with service.store.connect() as db:
        package_state = db.execute(
            """SELECT status FROM work_package_state WHERE project_id=?
               AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert package_state["status"] == "done"

    drain_progress(service)
    context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        filters={"feature_id": FEATURE_ID},
        limit=20,
    )
    feature_item = next(
        item
        for item in context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    assert feature_item["status"] == "ready_for_verification"
    feature_read = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=feature_item["exact_selector"],
        operation="summary",
    )
    assert feature_read["content"]["feature_verification_summary"] != "passed"


def test_verification_requires_exact_checks_and_reopens_after_withdrawal(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="contribution-owner-a",
            contributor_role="primary_owner",
            source_id="owner-window-a",
            source_revision="revision-1",
            completion_claim=True,
        ),
    )

    incomplete = verification(
        central_system,
        observation_id="verification-incomplete",
        expected_revision=0,
        include_required_check=False,
    )
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_required_checks_incomplete",
    ):
        service.submit_observation(principal(TESTER_ID), incomplete)

    failed = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="verification-failed",
            expected_revision=0,
            result="failed",
        ),
    )
    assert failed["verification_revision"] == 1
    assert failed["work_package_status"] == "verification_failed"

    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_verification_revision_conflict",
    ):
        service.submit_observation(
            principal(TESTER_ID),
            verification(
                central_system,
                observation_id="verification-stale",
                expected_revision=0,
            ),
        )

    passed = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="verification-passed",
            expected_revision=1,
        ),
    )
    assert passed["verification_revision"] == 2
    assert passed["verification_status"] == "passed"
    assert passed["work_package_status"] == "done"
    done_snapshot = service.fetch_background_snapshot(
        principal(OWNER_ID),
        PROJECT_ID,
    )
    done_attention = next(
        item
        for item in done_snapshot["attention_items"]
        if item["work_package_id"] == WORK_PACKAGE_ID
    )
    assert done_attention["attention_state"] == "cold"

    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_superseded_attestation_not_current",
    ):
        service.submit_observation(
            principal(TESTER_ID),
            verification(
                central_system,
                observation_id="verification-withdraw-old-result",
                expected_revision=2,
                action="withdraw",
                supersedes="verification-failed",
                include_required_check=False,
            ),
        )

    withdrawn = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="verification-withdrawn",
            expected_revision=2,
            action="withdraw",
            supersedes="verification-passed",
            include_required_check=False,
        ),
    )
    assert withdrawn["verification_revision"] == 3
    assert withdrawn["verification_status"] == "withdrawn"
    assert withdrawn["work_package_status"] == "ready_for_verification"
    reopened_snapshot = service.fetch_background_snapshot(
        principal(OWNER_ID),
        PROJECT_ID,
    )
    reopened_attention = next(
        item
        for item in reopened_snapshot["attention_items"]
        if item["work_package_id"] == WORK_PACKAGE_ID
    )
    assert reopened_attention["attention_state"] == "hot"


def test_pre_note_selector_is_submittable_and_invalidates_on_each_new_fact(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)

    initial_context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    initial_item = next(
        item
        for item in initial_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    initial_selector = initial_item["exact_selector"]
    assert initial_selector["note_revision"] == 0
    assert initial_selector["note_canonical_resource_id"] == ""
    assert initial_selector["note_content_hash"] == ""
    assert initial_item["submission_target_selector"] == target_selector(
        central_system
    )
    assert initial_item["verification_revision"] == 0

    accepted = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="pre-note-contribution-a",
            contributor_role="primary_owner",
            source_id="owner-window-pre-note",
            source_revision="revision-1",
        ),
    )
    assert accepted["work_package_status"] == "in_progress"
    pending_old_read = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=initial_selector,
        operation="summary",
    )
    assert pending_old_read["status"] == "readable_now"
    assert pending_old_read["content"]["work_package_state"]["status"] == (
        "not_started"
    )

    pending_context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    pending_selector = next(
        item["exact_selector"]
        for item in pending_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert pending_selector["note_revision"] == 0
    pending_read = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=pending_selector,
        operation="summary",
    )
    assert pending_read["content"]["work_package_state"]["status"] == (
        "in_progress"
    )

    drain_progress(service)
    with pytest.raises(PublicProjectWorkStaleError):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=pending_selector,
            operation="summary",
        )
    published_context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    published_item = next(
        item
        for item in published_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert published_item["exact_selector"]["note_revision"] >= 1
    assert published_item["verification_revision"] == 0


def test_note_explains_catalog_stage_and_current_dependency_blockers(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    dependency_id = "work-package-note-dependency"
    dependency_change = transaction_work_package_change(
        FEATURE_ID,
        dependency_id,
    )
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-note-dependency",
            expected_revision=2,
            target=dict(dependency_change["target"]),
            set_fields=dict(dependency_change["patch"]["set_fields"]),
        ),
    )
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-note-target-dependency",
            expected_revision=3,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={"dependency_work_package_ids": [dependency_id]},
            change_kind="patch",
        ),
    )
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="note-target-progress",
            contributor_role="primary_owner",
            source_id="note-target-window",
            source_revision="revision-1",
            catalog_revision=4,
        ),
    )
    drain_progress(service)

    blocked_context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    blocked_item = next(
        item
        for item in blocked_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
        and item["work_package_id"] == WORK_PACKAGE_ID
    )
    blocked_note = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=blocked_item["exact_selector"],
        operation="full_text",
    )["content"]
    assert blocked_item["status"] == "blocked"
    feature_summary = next(
        item
        for item in blocked_context["query_summary"]["feature_summaries"]
        if item["feature_id"] == FEATURE_ID
    )
    assert feature_summary["work_package_progress_counts"][
        "waiting_on_dependency"
    ] == 1
    assert [
        item["work_package_id"]
        for item in feature_summary["notable_work_packages"][
            "waiting_on_dependency"
        ]
    ] == [WORK_PACKAGE_ID]
    assert feature_summary["notable_work_packages"]["reported_blocker"] == []
    assert (
        "- Catalog planned stage (maintainer-authored): `implementation`"
        in blocked_note
    )
    assert "- Catalog stage is an observed execution fact: `false`" in blocked_note
    assert "- Current stage:" not in blocked_note
    assert "## Observed stage facts" in blocked_note
    assert "## Dependency status" in blocked_note
    assert f"- Declared dependencies: `{dependency_id}`" in blocked_note
    assert (
        "- Current blocking dependencies (formal status is not done): "
        f"`{dependency_id}`"
    ) in blocked_note
    blocked_revision = int(blocked_item["exact_selector"]["note_revision"])

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="note-dependency-complete",
            contributor_role="primary_owner",
            source_id="note-dependency-window",
            source_revision="revision-1",
            completion_claim=True,
            catalog_revision=4,
            work_package_id=dependency_id,
        ),
    )
    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="note-dependency-verified",
            expected_revision=0,
            catalog_revision=4,
            work_package_id=dependency_id,
        ),
    )
    drain_progress(service)

    unblocked_context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    unblocked_item = next(
        item
        for item in unblocked_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
        and item["work_package_id"] == WORK_PACKAGE_ID
    )
    unblocked_note = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=unblocked_item["exact_selector"],
        operation="full_text",
    )["content"]
    assert unblocked_item["status"] == "in_progress"
    unblocked_feature_summary = next(
        item
        for item in unblocked_context["query_summary"]["feature_summaries"]
        if item["feature_id"] == FEATURE_ID
    )
    assert unblocked_feature_summary["work_package_progress_counts"][
        "waiting_on_dependency"
    ] == 0
    assert unblocked_feature_summary["notable_work_packages"][
        "waiting_on_dependency"
    ] == []
    assert int(unblocked_item["exact_selector"]["note_revision"]) > blocked_revision
    assert f"- Declared dependencies: `{dependency_id}`" in unblocked_note
    assert (
        "- Current blocking dependencies (formal status is not done): none"
        in unblocked_note
    )


def test_review_facts_do_not_drive_development_or_formal_verification(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)

    review = service.submit_observation(
        principal(REVIEWER_ID),
        contribution(
            central_system,
            observation_id="review-contribution-a",
            contributor_role="reviewer",
            source_id="review-window-a",
            source_revision="revision-1",
            verification_claim="The code review found no blocking issue.",
        ),
    )
    assert review["work_package_status"] == "not_started"

    with pytest.raises(
        PublicProjectWorkAuthorizationError,
        match="public_project_work_verification_role_not_authorized",
    ):
        service.submit_observation(
            principal(REVIEWER_ID),
            verification(
                central_system,
                observation_id="reviewer-attestation-forbidden",
                expected_revision=0,
            ),
        )
    with service.store.connect() as db:
        state = db.execute(
            """SELECT status, verification_revision
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        attestations = db.execute(
            "SELECT COUNT(*) FROM verification_attestations"
        ).fetchone()[0]
    assert state["status"] == "not_started"
    assert state["verification_revision"] == 0
    assert attestations == 0


def test_note_heads_and_delivery_heads_have_independent_effects(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    drain_progress(service)
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="delivery-head-initial",
            contributor_role="primary_owner",
            source_id="owner-delivery-source",
            source_revision="revision-current",
            completion_claim=True,
        ),
    )
    drain_progress(service)
    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="delivery-head-passed",
            expected_revision=0,
        ),
    )
    drain_progress(service)

    done_context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
        filters={"status": "done"},
    )
    done_work = next(
        item
        for item in done_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    done_feature = next(
        item
        for item in done_context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    work_selector = deepcopy(done_work["exact_selector"])
    feature_selector = deepcopy(done_feature["exact_selector"])
    service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=work_selector,
        operation="summary",
    )
    with service.store.connect() as db:
        before_state = db.execute(
            """SELECT contribution_high_watermark,
                      note_contribution_high_watermark, note_revision,
                      note_content_hash, status
               FROM work_package_state WHERE project_id=? AND feature_id=?
                 AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        before_generation = db.execute(
            "SELECT source_generation FROM project_state WHERE project_id=?",
            (PROJECT_ID,),
        ).fetchone()[0]
    assert before_state["status"] == "done"

    def claim_only(
        *, observation_id: str, role: str, source_id: str
    ) -> dict[str, Any]:
        value = contribution(
            central_system,
            observation_id=observation_id,
            contributor_role=role,
            source_id=source_id,
            source_revision="revision-1",
            verification_claim="A non-authoritative review/test claim.",
        )
        for field in (
            "observed_stage",
            "understanding_delta",
            "approach_delta",
            "execution_plan_delta",
            "progress_delta",
            "blocker_delta",
            "next_action_delta",
        ):
            value[field] = ""
        value["completion_claim"] = False
        value["evidence_refs"] = []
        return with_payload_hash(value)

    reviewer_receipt = service.submit_observation(
        principal(REVIEWER_ID),
        claim_only(
            observation_id="delivery-head-review-comment",
            role="reviewer",
            source_id="review-delivery-source",
        ),
    )
    tester_receipt = service.submit_observation(
        principal(TESTER_ID),
        claim_only(
            observation_id="delivery-head-test-claim",
            role="tester",
            source_id="test-delivery-source",
        ),
    )
    developer_claim = claim_only(
        observation_id="delivery-head-developer-test-claim",
        role="primary_owner",
        source_id="owner-delivery-source",
    )
    developer_claim["source"]["occurred_at"] = "2026-07-27T10:00:00+00:00"
    developer_claim = with_payload_hash(developer_claim)
    developer_claim_receipt = service.submit_observation(
        principal(OWNER_ID), developer_claim
    )
    late = contribution(
        central_system,
        observation_id="delivery-head-late-ledger",
        contributor_role="primary_owner",
        source_id="owner-delivery-source",
        source_revision="revision-late",
        progress_delta="A late historical delivery observation.",
    )
    late["source"]["occurred_at"] = "2026-07-27T07:00:00+00:00"
    late = with_payload_hash(late)
    late_receipt = service.submit_observation(principal(OWNER_ID), late)

    assert reviewer_receipt["merge_unit_id"]
    assert tester_receipt["merge_unit_id"] == reviewer_receipt["merge_unit_id"]
    assert developer_claim_receipt["merge_unit_id"] == (
        reviewer_receipt["merge_unit_id"]
    )
    assert "merge_unit_id" not in late_receipt
    drain_progress(service)
    note_changed_context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
        filters={"status": "done"},
    )
    note_changed_work = next(
        item
        for item in note_changed_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    note_changed_feature = next(
        item
        for item in note_changed_context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    assert note_changed_work["status"] == "done"
    assert note_changed_feature["status"] == "done"
    assert note_changed_work["exact_selector"] != work_selector
    assert note_changed_feature["exact_selector"] != feature_selector
    with pytest.raises(PublicProjectWorkStaleError):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=work_selector,
            operation="summary",
        )
    note_changed_selector = deepcopy(note_changed_work["exact_selector"])
    note_text = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=note_changed_selector,
        operation="full_text",
    )["content"]
    assert "delivery-head-review-comment" in note_text
    assert "delivery-head-test-claim" in note_text
    assert "delivery-head-developer-test-claim" in note_text
    assert "delivery-head-initial" in note_text
    assert "artifact-revision-current" in note_text
    assert "delivery-head-late-ledger" not in note_text
    assert "State: `passed`" in note_text
    with service.store.connect() as db:
        note_changed_state = db.execute(
            """SELECT contribution_high_watermark,
                      note_contribution_high_watermark, note_revision,
                      note_content_hash, status
               FROM work_package_state WHERE project_id=? AND feature_id=?
                 AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        note_changed_generation = db.execute(
            "SELECT source_generation FROM project_state WHERE project_id=?",
            (PROJECT_ID,),
        ).fetchone()[0]
        ledger_count = db.execute(
            "SELECT COUNT(*) FROM contributions WHERE project_id=?",
            (PROJECT_ID,),
        ).fetchone()[0]
    assert note_changed_state["contribution_high_watermark"] == 1
    assert note_changed_state["note_contribution_high_watermark"] == 4
    assert note_changed_state["note_revision"] > before_state["note_revision"]
    assert note_changed_state["note_content_hash"] != before_state[
        "note_content_hash"
    ]
    assert note_changed_state["status"] == "done"
    assert note_changed_generation > before_generation
    assert ledger_count == 5

    advanced = contribution(
        central_system,
        observation_id="delivery-head-advanced",
        contributor_role="primary_owner",
        source_id="owner-delivery-source",
        source_revision="revision-next",
        progress_delta="Delivery evidence advanced to the next revision.",
    )
    for field in (
        "understanding_delta",
        "approach_delta",
        "execution_plan_delta",
        "blocker_delta",
        "next_action_delta",
    ):
        advanced[field] = ""
    advanced["source"]["occurred_at"] = "2026-07-27T09:00:00+00:00"
    advanced = with_payload_hash(advanced)
    advanced_receipt = service.submit_observation(
        principal(OWNER_ID), advanced
    )
    assert advanced_receipt["work_package_status"] == "in_progress"
    assert advanced_receipt["merge_unit_id"]
    drain_progress(service)

    with pytest.raises(PublicProjectWorkStaleError):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=note_changed_selector,
            operation="summary",
        )
    reopened_context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    reopened_work = next(
        item
        for item in reopened_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert reopened_work["status"] == "in_progress"
    assert reopened_work["freshness"] == "fresh"
    assert reopened_work["exact_selector"] != note_changed_selector
    reopened_note = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=reopened_work["exact_selector"],
        operation="full_text",
    )["content"]
    assert "State: `stale_after_new_contribution`" in reopened_note
    assert "delivery-head-developer-test-claim" in reopened_note
    assert "delivery-head-advanced" in reopened_note
    assert "Delivery evidence advanced to the next revision." in reopened_note
    assert "artifact-revision-next" in reopened_note
    with service.store.connect() as db:
        reopened_state = db.execute(
            """SELECT contribution_high_watermark,
                      note_contribution_high_watermark, note_revision,
                      note_content_hash, status
               FROM work_package_state WHERE project_id=? AND feature_id=?
                 AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert reopened_state["contribution_high_watermark"] == 6
    assert reopened_state["note_contribution_high_watermark"] == 6
    assert reopened_state["note_revision"] > before_state["note_revision"]
    assert reopened_state["note_content_hash"] != before_state[
        "note_content_hash"
    ]
    assert reopened_state["status"] == "in_progress"


def test_note_conflicts_persist_and_propagate_to_compact_and_feature(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="catalog-work-package-conflict-stages",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={
                "stages": [
                    {
                        "stage_id": "implementation",
                        "title": "Implementation",
                        "sequence": 1,
                    },
                    {
                        "stage_id": "verification",
                        "title": "Verification",
                        "sequence": 2,
                    },
                ]
            },
            change_kind="patch",
        ),
    )
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="conflict-owner-complete",
            contributor_role="primary_owner",
            source_id="conflict-owner-source",
            source_revision="revision-1",
            completion_claim=True,
            catalog_revision=3,
        ),
    )
    blocker = contribution(
        central_system,
        observation_id="conflict-contributor-blocked",
        contributor_role="contributor",
        source_id="conflict-contributor-source",
        source_revision="revision-1",
        blocker_delta="The delivery contract is still blocked.",
        catalog_revision=3,
    )
    blocker["observed_stage"] = "verification"
    blocker = with_payload_hash(blocker)
    service.submit_observation(principal(CONTRIBUTOR_ID), blocker)
    drain_progress(service)

    conflict_context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    work_item = next(
        item
        for item in conflict_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    feature_item = next(
        item
        for item in conflict_context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    expected_fields = [
        "observed_stage",
        "blocker_delta",
        "completion_claim",
    ]
    assert work_item["compact"]["review_state"] == "conflict"
    assert work_item["compact"]["conflict_fields"] == expected_fields
    assert feature_item["compact"]["review_state"] == "conflict"
    assert feature_item["compact"]["conflict_work_package_ids"] == [
        WORK_PACKAGE_ID
    ]
    with service.store.connect() as db:
        state = db.execute(
            """SELECT note_review_state, note_conflict_fields_json
               FROM work_package_state WHERE project_id=? AND feature_id=?
                 AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert state["note_review_state"] == "conflict"
    assert json.loads(str(state["note_conflict_fields_json"])) == expected_fields
    note_text = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=work_item["exact_selector"],
        operation="full_text",
    )["content"]
    assert "Review state: `conflict`" in note_text
    assert "Conflict fields: `observed_stage`, `blocker_delta`, `completion_claim`" in note_text
    feature_progress = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=feature_item["exact_selector"],
        operation="summary",
    )["content"]
    assert feature_progress["review_state"] == "conflict"
    assert feature_progress["conflict_work_package_ids"] == [WORK_PACKAGE_ID]

    resolved = contribution(
        central_system,
        observation_id="conflict-contributor-resolved",
        contributor_role="contributor",
        source_id="conflict-contributor-source",
        source_revision="revision-2",
        progress_delta="The delivery contract blocker is resolved.",
        catalog_revision=3,
    )
    service.submit_observation(principal(CONTRIBUTOR_ID), resolved)
    drain_progress(service)
    resolved_context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    resolved_work = next(
        item
        for item in resolved_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    resolved_feature = next(
        item
        for item in resolved_context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    assert resolved_work["compact"]["review_state"] == "current"
    assert resolved_work["compact"]["conflict_fields"] == []
    assert resolved_feature["compact"]["review_state"] == "current"
    assert resolved_feature["compact"]["conflict_work_package_ids"] == []


def test_same_actor_status_advances_across_windows_without_losing_audit_history(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="same-actor-sources-add-verification-stage",
            expected_revision=2,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={
                "stages": [
                    {
                        "stage_id": "implementation",
                        "title": "Implementation",
                        "sequence": 1,
                    },
                    {
                        "stage_id": "verification",
                        "title": "Verification",
                        "sequence": 2,
                    },
                ]
            },
            change_kind="patch",
        ),
    )

    completed = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="same-actor-complete-window-a",
            contributor_role="primary_owner",
            source_id="owner-window-a",
            source_revision="revision-1",
            completion_claim=True,
            catalog_revision=3,
        ),
    )
    assert completed["work_package_status"] == "ready_for_verification"

    blocked_value = contribution(
        central_system,
        observation_id="same-actor-blocked-window-b",
        contributor_role="primary_owner",
        source_id="owner-window-b",
        source_revision="revision-1",
        blocker_delta="Waiting for the dependency contract.",
        catalog_revision=3,
    )
    blocked_value["observed_stage"] = "verification"
    blocked = service.submit_observation(
        principal(OWNER_ID), with_payload_hash(blocked_value)
    )
    assert blocked["work_package_status"] == "blocked"
    drain_progress(service)

    context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    work_item = next(
        item
        for item in context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    feature_item = next(
        item
        for item in context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    assert work_item["status"] == "blocked"
    assert work_item["compact"]["review_state"] == "current"
    assert work_item["compact"]["conflict_fields"] == []
    assert feature_item["compact"]["review_state"] == "attention_required"
    note = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=work_item["exact_selector"],
        operation="full_text",
    )["content"]
    assert "`verification`" in note
    assert "same-actor-complete-window-a" in note
    assert "same-actor-blocked-window-b" in note
    feature = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=feature_item["exact_selector"],
        operation="summary",
    )["content"]
    assert feature["current_stage_summary"] == f"{WORK_PACKAGE_ID}:verification"

    resolved = contribution(
        central_system,
        observation_id="same-actor-resolved-window-c",
        contributor_role="primary_owner",
        source_id="owner-window-c",
        source_revision="revision-1",
        progress_delta="The dependency contract is available.",
        catalog_revision=3,
    )
    resolved_receipt = service.submit_observation(
        principal(OWNER_ID), resolved
    )
    assert resolved_receipt["work_package_status"] == "in_progress"
    drain_progress(service)
    resolved_context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    resolved_work = next(
        item
        for item in resolved_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    resolved_note = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=resolved_work["exact_selector"],
        operation="full_text",
    )["content"]
    assert resolved_work["status"] == "in_progress"
    assert resolved_work["compact"]["review_state"] == "current"
    assert "Waiting for the dependency contract." not in resolved_note
    assert "same-actor-blocked-window-b" in resolved_note
    assert "same-actor-resolved-window-c" in resolved_note

    late_old = contribution(
        central_system,
        observation_id="same-actor-late-old-window",
        contributor_role="primary_owner",
        source_id="owner-window-old",
        source_revision="revision-1",
        blocker_delta="An older window still reported the dependency missing.",
        catalog_revision=3,
    )
    late_old["source"]["occurred_at"] = "2026-07-27T07:00:00+00:00"
    late_old = with_payload_hash(late_old)
    late_old_receipt = service.submit_observation(
        principal(OWNER_ID), late_old
    )
    assert late_old_receipt["work_package_status"] == "in_progress"
    drain_progress(service)
    final_context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    final_work = next(
        item
        for item in final_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    final_note = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=final_work["exact_selector"],
        operation="full_text",
    )["content"]
    assert final_work["status"] == "in_progress"
    assert "An older window still reported the dependency missing." not in final_note
    assert "same-actor-late-old-window" in final_note


def test_same_actor_bound_documents_remain_independent_status_sources(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    service.set_participation(
        principal(OWNER_ID),
        participation_change(
            central_system,
            mode="background_contribution",
            expected_revision=0,
            attention_modes=["contribute"],
        ),
    )

    completed_document = contribution(
        central_system,
        observation_id="bound-document-complete-a",
        contributor_role="primary_owner",
        source_id="docs/delivery-a.md",
        source_revision="revision-1",
        source_kind="bound_document",
        completion_claim=True,
        progress_delta="Delivery A is ready for verification.",
    )
    service.submit_work_package_contribution(
        principal(OWNER_ID), completed_document
    )

    blocked_document = contribution(
        central_system,
        observation_id="bound-document-blocked-b",
        contributor_role="primary_owner",
        source_id="docs/delivery-b.md",
        source_revision="revision-1",
        source_kind="bound_document",
        blocker_delta="Delivery B is waiting for an external dependency.",
        progress_delta="Delivery B implementation has started.",
    )
    service.submit_work_package_contribution(
        principal(OWNER_ID), blocked_document
    )
    drain_progress(service)

    context = service.context(
        principal(MAINTAINER_ID), PROJECT_ID, query="", limit=20
    )
    work_item = next(
        item
        for item in context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert work_item["status"] == "blocked"
    assert work_item["compact"]["review_state"] == "conflict"
    assert work_item["compact"]["conflict_fields"] == [
        "blocker_delta",
        "completion_claim",
    ]
    note = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        selector=work_item["exact_selector"],
        operation="full_text",
    )["content"]
    assert "Delivery A is ready for verification." in note
    assert "Delivery B is waiting for an external dependency." in note
    with service.store.connect() as db:
        source_ids = {
            str(row["source_id"])
            for row in db.execute(
                """SELECT source_id FROM contributions
                   WHERE project_id=? AND work_package_id=?""",
                (PROJECT_ID, WORK_PACKAGE_ID),
            ).fetchall()
        }
    assert source_ids == {"docs/delivery-a.md", "docs/delivery-b.md"}


def test_observation_replay_is_actor_bound_and_source_revision_is_content_bound(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    original = contribution(
        central_system,
        observation_id="actor-bound-contribution",
        contributor_role="primary_owner",
        source_id="actor-bound-window",
        source_revision="revision-1",
    )
    service.submit_observation(principal(OWNER_ID), original)

    with pytest.raises(
        PublicProjectWorkAuthorizationError,
        match="public_project_work_observation_actor_mismatch",
    ):
        service.submit_observation(principal(CONTRIBUTOR_ID), original)

    changed = contribution(
        central_system,
        observation_id="same-source-different-content",
        contributor_role="primary_owner",
        source_id="actor-bound-window",
        source_revision="revision-1",
        progress_delta="This is a different claim for the same source revision.",
    )
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_source_revision_payload_conflict",
    ):
        service.submit_observation(principal(OWNER_ID), changed)

    same_material = deepcopy(original)
    same_material["observation_id"] = "same-source-same-content"
    same_material["payload_hash"] = public_project_work_payload_hash(
        same_material
    )
    replayed = service.submit_observation(
        principal(OWNER_ID), same_material
    )
    assert replayed["idempotent_source_revision"] is True


def test_feature_additional_verification_is_cas_bound_and_reopens_on_input_change(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(
        central_system,
        feature_policy=feature_additional_verification_policy(),
    )
    drain_progress(service)

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="feature-gate-owner-complete",
            contributor_role="primary_owner",
            source_id="owner-feature-gate-a",
            source_revision="revision-1",
            completion_claim=True,
        ),
    )
    drain_progress(service)
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_feature_not_ready_for_verification",
    ):
        service.submit_observation(
            principal(TESTER_ID),
            verification(
                central_system,
                observation_id="feature-attestation-too-early",
                expected_revision=0,
                work_package_id="",
            ),
        )

    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="work-package-pass-for-feature",
            expected_revision=0,
        ),
    )
    drain_progress(service)

    failed = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="feature-attestation-failed",
            expected_revision=0,
            result="failed",
            work_package_id="",
        ),
    )
    assert failed["target_kind"] == "feature"
    assert failed["verification_revision"] == 1
    assert failed["feature_status"] == "verification_failed"
    drain_progress(service)
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_verification_revision_conflict",
    ):
        service.submit_observation(
            principal(TESTER_ID),
            verification(
                central_system,
                observation_id="feature-attestation-stale-cas",
                expected_revision=0,
                work_package_id="",
            ),
        )

    passed = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="feature-attestation-passed",
            expected_revision=1,
            work_package_id="",
        ),
    )
    assert passed["verification_revision"] == 2
    assert passed["feature_status"] == "done"
    drain_progress(service)
    done_context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
        filters={"feature_id": FEATURE_ID},
    )
    done_feature = next(
        item
        for item in done_context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    assert done_feature["status"] == "done"

    done_feature_selector = deepcopy(done_feature["exact_selector"])
    reviewer_claim = contribution(
        central_system,
        observation_id="feature-gate-reviewer-note-only",
        contributor_role="reviewer",
        source_id="feature-gate-review-source",
        source_revision="revision-1",
        verification_claim="Review material changed without changing delivery.",
    )
    for field in (
        "observed_stage",
        "understanding_delta",
        "approach_delta",
        "execution_plan_delta",
        "progress_delta",
        "blocker_delta",
        "next_action_delta",
    ):
        reviewer_claim[field] = ""
    reviewer_claim["completion_claim"] = False
    reviewer_claim["evidence_refs"] = []
    reviewer_claim = with_payload_hash(reviewer_claim)
    reviewer_receipt = service.submit_observation(
        principal(REVIEWER_ID), reviewer_claim
    )
    assert reviewer_receipt["work_package_status"] == "done"
    assert reviewer_receipt["merge_unit_id"]
    drain_progress(service)

    reviewed_context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
        filters={"feature_id": FEATURE_ID},
    )
    reviewed_feature = next(
        item
        for item in reviewed_context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    assert reviewed_feature["status"] == "done"
    assert reviewed_feature["exact_selector"] != done_feature_selector
    reviewed_feature_read = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=reviewed_feature["exact_selector"],
        operation="summary",
    )
    assert reviewed_feature_read["content"]["feature_verification_summary"] == (
        "passed"
    )
    with pytest.raises(PublicProjectWorkStaleError):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=done_feature_selector,
            operation="summary",
        )

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="feature-input-advanced",
            contributor_role="primary_owner",
            source_id="owner-feature-gate-b",
            source_revision="revision-1",
        ),
    )
    drain_progress(service)
    reopened_context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    reopened_feature_selector = next(
        item["exact_selector"]
        for item in reopened_context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    reopened_feature = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=reopened_feature_selector,
        operation="summary",
    )
    assert reopened_feature["content"]["overall_status"] == "in_progress"
    assert reopened_feature["content"]["feature_verification_summary"] == (
        "stale_after_input_change"
    )

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="feature-input-complete-again",
            contributor_role="primary_owner",
            source_id="owner-feature-gate-b",
            source_revision="revision-2",
            completion_claim=True,
        ),
    )
    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="work-package-pass-again",
            expected_revision=1,
        ),
    )
    drain_progress(service)
    passed_again = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="feature-attestation-passed-again",
            expected_revision=2,
            work_package_id="",
        ),
    )
    assert passed_again["feature_status"] == "done"
    drain_progress(service)

    withdrawn = service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="feature-attestation-withdrawn",
            expected_revision=3,
            action="withdraw",
            supersedes="feature-attestation-passed-again",
            include_required_check=False,
            work_package_id="",
        ),
    )
    assert withdrawn["verification_revision"] == 4
    assert withdrawn["verification_status"] == "withdrawn"
    assert withdrawn["feature_status"] == "ready_for_verification"


def test_feature_policy_owner_is_authorized_and_directly_relevant(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    feature_policy = feature_additional_verification_policy()
    feature_policy["verification_owner_user_ids"] = [OWNER_ID]
    establish_catalog(central_system, feature_policy=feature_policy)

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="feature-policy-owner-complete",
            contributor_role="primary_owner",
            source_id="feature-policy-owner-window",
            source_revision="revision-1",
            completion_claim=True,
        ),
    )
    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="feature-policy-package-pass",
            expected_revision=0,
        ),
    )
    drain_progress(service)

    context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        filters={"role": "tester"},
        limit=20,
    )
    feature_item = next(
        item
        for item in context["relevant_work_items"]
        if item["object_kind"] == "feature"
    )
    assert "tester" in feature_item["roles"]
    projected = service.projection.query(
        generation=int(context["query_view_generation"]),
        project_id=PROJECT_ID,
        principal_user_id=OWNER_ID,
        principal_is_maintainer=False,
        query="",
        filters={"role": "tester"},
        limit=20,
    )
    projected_feature = next(
        item
        for item in projected["items"]
        if item["object_kind"] == "feature"
    )
    assert projected_feature["relation_priority"] == 0

    accepted = service.submit_observation(
        principal(OWNER_ID),
        verification(
            central_system,
            observation_id="feature-policy-owner-accepted",
            expected_revision=0,
            work_package_id="",
        ),
    )
    assert accepted["verification_status"] == "passed"
    assert accepted["feature_status"] == "done"
    with service.store.connect() as db:
        feature_attestations = db.execute(
            """SELECT COUNT(*) FROM verification_attestations
               WHERE project_id=? AND feature_id=? AND work_package_id=''""",
            (PROJECT_ID, FEATURE_ID),
        ).fetchone()[0]
    assert feature_attestations == 1


def test_parent_feature_lifecycle_bounds_work_package_attention(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)

    paused = catalog_change(
        central_system,
        observation_id="feature-paused",
        expected_revision=2,
        target={
            "target_kind": "feature",
            "workstream_id": "",
            "feature_id": FEATURE_ID,
            "work_package_id": "",
        },
        set_fields={"business_lifecycle": "paused"},
        change_kind="patch",
    )
    service.submit_observation(principal(MAINTAINER_ID), paused)
    paused_item = next(
        item
        for item in service.fetch_background_snapshot(
            principal(OWNER_ID), PROJECT_ID
        )["attention_items"]
        if item["work_package_id"] == WORK_PACKAGE_ID
    )
    assert paused_item["attention_state"] == "warm"

    cancelled = catalog_change(
        central_system,
        observation_id="feature-cancelled",
        expected_revision=3,
        target={
            "target_kind": "feature",
            "workstream_id": "",
            "feature_id": FEATURE_ID,
            "work_package_id": "",
        },
        set_fields={"business_lifecycle": "cancelled"},
        change_kind="patch",
    )
    service.submit_observation(principal(MAINTAINER_ID), cancelled)
    cancelled_item = next(
        item
        for item in service.fetch_background_snapshot(
            principal(OWNER_ID), PROJECT_ID
        )["attention_items"]
        if item["work_package_id"] == WORK_PACKAGE_ID
    )
    assert cancelled_item["attention_state"] == "cold"


def test_missing_work_package_policy_never_completes_and_emits_no_empty_attention(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="missing-policy-feature",
            expected_revision=0,
            target={
                "target_kind": "feature",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": "",
            },
            set_fields={
                "title": "Feature with an incomplete package gate",
                "goal_and_boundary": "Deliver a package without a policy.",
                "primary_owner_user_id": OWNER_ID,
                "participant_user_ids": [OWNER_ID, TESTER_ID],
                "business_lifecycle": "active",
                "verification_policy": verification_policy(feature=True),
            },
        ),
    )
    service.submit_observation(
        principal(MAINTAINER_ID),
        catalog_change(
            central_system,
            observation_id="missing-policy-package",
            expected_revision=1,
            target={
                "target_kind": "work_package",
                "workstream_id": "",
                "feature_id": FEATURE_ID,
                "work_package_id": WORK_PACKAGE_ID,
            },
            set_fields={
                "title": "Package awaiting a completion policy",
                "goal_and_boundary": "Implement the policy-less package.",
                "primary_owner_user_id": OWNER_ID,
                "tester_user_ids": [TESTER_ID],
                "required": True,
                "business_lifecycle": "active",
            },
        ),
    )

    completed_claim = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="missing-policy-completion-claim",
            contributor_role="primary_owner",
            source_id="missing-policy-window",
            source_revision="revision-1",
            completion_claim=True,
        ),
    )
    assert completed_claim["work_package_status"] == "ready_for_verification"
    with pytest.raises(
        PublicProjectWorkConflictError,
        match="public_project_work_verification_policy_missing",
    ):
        service.submit_observation(
            principal(TESTER_ID),
            verification(
                central_system,
                observation_id="missing-policy-attestation",
                expected_revision=0,
            ),
        )
    drain_progress(service)
    context = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    status_by_kind = {
        item["object_kind"]: item["status"]
        for item in context["relevant_work_items"]
        if item["object_kind"] in {"feature", "work_package"}
    }
    assert status_by_kind == {
        "feature": "ready_for_verification",
        "work_package": "ready_for_verification",
    }
    assert service.fetch_background_snapshot(
        principal(TESTER_ID), PROJECT_ID
    )["attention_items"] == []
    maintainer_snapshot = service.fetch_background_snapshot(
        principal(MAINTAINER_ID), PROJECT_ID
    )
    assert maintainer_snapshot["attention_items"] == []
    assert {
        item["object_kind"]
        for item in maintainer_snapshot["catalog_candidates"]
    } == {"feature", "work_package"}


def test_note_merge_is_latest_shared_only_generic_isolated_and_selector_stale(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    generated: CentralGeneratedAssetRepository = central_system["generated"]
    establish_catalog(central_system)
    contribution_receipt = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="contribution-owner-a",
            contributor_role="primary_owner",
            source_id="owner-window-a",
            source_revision="revision-1",
            completion_claim=True,
        ),
    )
    service.submit_observation(
        principal(TESTER_ID),
        verification(
            central_system,
            observation_id="verification-passed",
            expected_revision=0,
        ),
    )

    processed = service.process_pending(limit=20)
    assert processed["merge_units"]["retryable"] == 0
    with service.store.connect() as db:
        state = db.execute(
            """SELECT * FROM work_package_state WHERE project_id=?
               AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        merge = db.execute(
            "SELECT state FROM merge_units WHERE merge_unit_id=?",
            (contribution_receipt["merge_unit_id"],),
        ).fetchone()
        terminal = db.execute(
            "SELECT receipt_json FROM terminal_receipts WHERE receipt_id=?",
            (contribution_receipt["merge_unit_id"],),
        ).fetchone()
    assert state["note_revision"] >= 1
    assert state["status"] == "done"
    assert merge is None
    assert json.loads(str(terminal["receipt_json"]))["status"] == "committed"

    canonical_resource_id = str(state["canonical_resource_id"])
    heads = generated.get_heads(canonical_resource_id)
    manifest = generated.get_manifest(canonical_resource_id)
    assert heads["latest_owner"] is None
    assert heads["latest_owner_confirmed"] is None
    assert len(heads["latest_shared"]) == 1
    assert manifest["owner_user_id"] == ""
    assert manifest["generic_discovery_enabled"] is False
    assert manifest["search_projection"] == {}

    generic_registry = CentralRegistry(JsonStore(central_system["paths"]))
    generic_registry.maintain_search_indexes()
    generic_search = generic_registry.search_resources(
        Identity(OWNER_ID, "device-a", team_id=TEAM_ID),
        query="Sidecar",
        limit=20,
    )
    assert canonical_resource_id not in {
        item["resource_id"] for item in generic_search["resources"]
    }
    generated_generic_search = generated.search_resources(
        principal(OWNER_ID),
        query="Sidecar",
        limit=20,
        route_scopes=("design_thinking",),
    )
    assert canonical_resource_id not in {
        item["resource_id"]
        for item in generated_generic_search["resources"]
    }
    with pytest.raises(
        GeneratedAssetAuthorizationError,
        match="public_project_work_requires_dedicated_reader",
    ):
        generated.read(
            principal(OWNER_ID),
            canonical_resource_id,
            requested_head="latest_shared",
        )

    context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
        filters={"status": "done"},
    )
    assert {
        item["object_kind"] for item in context["relevant_work_items"]
    } == {"feature", "work_package"}
    for item in context["relevant_work_items"]:
        assert validate_public_project_work_selector(
            item["exact_selector"],
            expected_project_id=PROJECT_ID,
        ) == item["exact_selector"]
    selected = next(
        item["exact_selector"]
        for item in context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert selected["note_revision"] == state["note_revision"]

    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="contribution-owner-b",
            contributor_role="primary_owner",
            source_id="owner-window-a",
            source_revision="revision-2",
            completion_claim=True,
            progress_delta="The final review fixes are included.",
        ),
    )
    service.process_pending(limit=20)
    with pytest.raises(PublicProjectWorkStaleError):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=selected,
            operation="summary",
        )


def reproject_project_scope(
    system: dict[str, Any],
    *,
    active: bool,
    access_principals: list[str] | None = None,
) -> Any:
    project: ProjectRecord = system["project"]
    project.status = "active" if active else "archived"
    if access_principals is not None:
        project.access_principals = list(access_principals)
    scope = GovernedScopeProjector(
        system["scope_directory"]
    ).project_project_record(project)
    system["scope"] = scope
    return scope


def test_scope_advance_recovers_orphaned_generated_head_with_dual_bases(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    generated: CentralGeneratedAssetRepository = central_system["generated"]
    old_scope = deepcopy(central_system["scope"])
    establish_catalog(central_system)
    drain_progress(service)
    with service.store.connect() as db:
        control_base = db.execute(
            """SELECT note_revision, note_content_hash,
                      canonical_resource_id
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()

    accepted = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="contribution-before-scope-advance",
            contributor_role="primary_owner",
            source_id="owner-window-scope-advance",
            source_revision="revision-1",
            progress_delta="The orphan recovery input is immutable.",
        ),
    )
    original_commit = generated.commit_project_collective_revision
    generated_receipts: list[dict[str, Any]] = []

    def advance_scope_after_generated_commit(**kwargs: Any) -> dict[str, Any]:
        receipt = original_commit(**kwargs)
        generated_receipts.append(deepcopy(receipt))
        reproject_project_scope(
            central_system,
            active=True,
            access_principals=[
                f"team:{TEAM_ID}",
                f"user:{REVIEWER_ID}",
            ],
        )
        return receipt

    monkeypatch.setattr(
        generated,
        "commit_project_collective_revision",
        advance_scope_after_generated_commit,
    )
    raced = service.process_pending(limit=20)

    assert raced["merge_units"] == {
        "claimed": 1,
        "completed": 0,
        "retryable": 0,
        "superseded": 1,
        "suspended": 0,
    }
    assert len(generated_receipts) == 1
    orphan_revision = int(
        generated_receipts[0]["accepted_canonical_revision"]
    )
    orphan_hash = str(
        generated_receipts[0]["accepted_canonical_content_hash"]
    )
    assert orphan_revision == int(control_base["note_revision"]) + 1
    new_scope = central_system["scope"]
    assert new_scope.scope_ref == old_scope.scope_ref
    assert new_scope.acl_version > old_scope.acl_version
    with service.store.connect() as db:
        old_merge = db.execute(
            "SELECT * FROM merge_units WHERE merge_unit_id=?",
            (accepted["merge_unit_id"],),
        ).fetchone()
        replacement = db.execute(
            """SELECT * FROM merge_units WHERE project_id=? AND feature_id=?
               AND work_package_id=? AND state='pending'""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        unchanged_control = db.execute(
            """SELECT note_revision, note_content_hash
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        old_control_receipt = db.execute(
            "SELECT 1 FROM terminal_receipts WHERE receipt_id=?",
            (accepted["merge_unit_id"],),
        ).fetchone()
    assert old_merge["state"] == "superseded"
    assert old_merge["generated_commit_started"] == 1
    assert replacement is not None
    assert replacement["merge_unit_id"] != accepted["merge_unit_id"]
    assert replacement["control_base_note_revision"] == control_base[
        "note_revision"
    ]
    assert replacement["control_base_note_content_hash"] == control_base[
        "note_content_hash"
    ]
    assert replacement["generated_base_note_revision"] == orphan_revision
    assert replacement["generated_base_note_content_hash"] == orphan_hash
    assert replacement["scope_acl_version"] == new_scope.acl_version
    assert replacement["scope_lifecycle_epoch"] == new_scope.lifecycle_epoch
    assert json.loads(str(replacement["access_principals_json"])) == sorted(
        new_scope.access_principals
    )
    assert unchanged_control["note_revision"] == control_base["note_revision"]
    assert unchanged_control["note_content_hash"] == control_base[
        "note_content_hash"
    ]
    assert old_control_receipt is None

    replacement_id = str(replacement["merge_unit_id"])
    monkeypatch.setattr(
        generated,
        "commit_project_collective_revision",
        original_commit,
    )
    converged = service.process_pending(limit=20)
    assert converged["merge_units"] == {
        "claimed": 1,
        "completed": 1,
        "retryable": 0,
        "superseded": 0,
        "suspended": 0,
    }
    with service.store.connect() as db:
        final_control = db.execute(
            """SELECT note_revision, note_content_hash
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        replacement_row = db.execute(
            "SELECT 1 FROM merge_units WHERE merge_unit_id=?",
            (replacement_id,),
        ).fetchone()
        replacement_receipt = db.execute(
            """SELECT receipt_json FROM terminal_receipts
               WHERE receipt_id=?""",
            (replacement_id,),
        ).fetchone()
    assert final_control["note_revision"] == orphan_revision + 1
    assert replacement_row is None
    assert json.loads(str(replacement_receipt["receipt_json"]))[
        "accepted_canonical_revision"
    ] == orphan_revision + 1
    manifest = generated.get_manifest(str(control_base["canonical_resource_id"]))
    heads = generated.get_heads(str(control_base["canonical_resource_id"]))
    assert manifest["latest_canonical_revision"] == orphan_revision + 1
    assert manifest["acl_partition"]["acl_version"] == new_scope.acl_version
    shared_head = next(iter(heads["latest_shared"].values()))
    assert shared_head["canonical_revision"] == orphan_revision + 1
    assert shared_head["acl_version"] == new_scope.acl_version


def test_generated_commit_suspends_while_scope_inactive_then_recovers(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    generated: CentralGeneratedAssetRepository = central_system["generated"]
    old_scope = deepcopy(central_system["scope"])
    establish_catalog(central_system)
    drain_progress(service)
    with service.store.connect() as db:
        control_base = db.execute(
            """SELECT note_revision, note_content_hash,
                      canonical_resource_id
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    accepted = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="contribution-before-scope-suspension",
            contributor_role="primary_owner",
            source_id="owner-window-scope-suspension",
            source_revision="revision-1",
            progress_delta="The suspended merge retains its orphan receipt.",
        ),
    )
    original_commit = generated.commit_project_collective_revision
    generated_receipts: list[dict[str, Any]] = []

    def revoke_after_generated_commit(**kwargs: Any) -> dict[str, Any]:
        receipt = original_commit(**kwargs)
        generated_receipts.append(deepcopy(receipt))
        reproject_project_scope(central_system, active=False)
        return receipt

    monkeypatch.setattr(
        generated,
        "commit_project_collective_revision",
        revoke_after_generated_commit,
    )
    suspended = service.process_pending(limit=20)
    assert suspended["merge_units"] == {
        "claimed": 1,
        "completed": 0,
        "retryable": 0,
        "superseded": 0,
        "suspended": 1,
    }
    inactive_scope = central_system["scope"]
    assert inactive_scope.lifecycle_status == "revoked"
    assert inactive_scope.acl_version > old_scope.acl_version
    assert inactive_scope.lifecycle_epoch > old_scope.lifecycle_epoch
    orphan_revision = int(
        generated_receipts[0]["accepted_canonical_revision"]
    )
    orphan_hash = str(
        generated_receipts[0]["accepted_canonical_content_hash"]
    )
    with service.store.connect() as db:
        parked = db.execute(
            "SELECT * FROM merge_units WHERE merge_unit_id=?",
            (accepted["merge_unit_id"],),
        ).fetchone()
        unchanged_control = db.execute(
            """SELECT note_revision, note_content_hash
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert parked["state"] == "suspended"
    assert parked["generated_commit_started"] == 1
    assert parked["control_base_note_revision"] == control_base[
        "note_revision"
    ]
    assert unchanged_control["note_revision"] == control_base["note_revision"]
    assert unchanged_control["note_content_hash"] == control_base[
        "note_content_hash"
    ]

    active_scope = reproject_project_scope(
        central_system,
        active=True,
        access_principals=[
            f"team:{TEAM_ID}",
            f"user:{CONTRIBUTOR_ID}",
        ],
    )
    assert active_scope.lifecycle_status == "active"
    assert active_scope.acl_version > inactive_scope.acl_version
    assert active_scope.lifecycle_epoch > inactive_scope.lifecycle_epoch
    refreshed = service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    package_view = next(
        item
        for item in refreshed["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    assert package_view["freshness"] == "pending_merge"
    with service.store.connect() as db:
        resumed = db.execute(
            "SELECT state FROM merge_units WHERE merge_unit_id=?",
            (accepted["merge_unit_id"],),
        ).fetchone()
    assert resumed["state"] == "pending"

    monkeypatch.setattr(
        generated,
        "commit_project_collective_revision",
        original_commit,
    )
    recovered = service.process_pending(limit=20)
    assert recovered["merge_units"]["superseded"] == 1
    with service.store.connect() as db:
        replacement = db.execute(
            """SELECT * FROM merge_units WHERE project_id=? AND feature_id=?
               AND work_package_id=? AND state='pending'""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert replacement["control_base_note_revision"] == control_base[
        "note_revision"
    ]
    assert replacement["control_base_note_content_hash"] == control_base[
        "note_content_hash"
    ]
    assert replacement["generated_base_note_revision"] == orphan_revision
    assert replacement["generated_base_note_content_hash"] == orphan_hash
    assert replacement["scope_acl_version"] == active_scope.acl_version
    assert replacement["scope_lifecycle_epoch"] == active_scope.lifecycle_epoch

    converged = service.process_pending(limit=20)
    assert converged["merge_units"]["completed"] == 1
    with service.store.connect() as db:
        final_control = db.execute(
            """SELECT note_revision FROM work_package_state
               WHERE project_id=? AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert final_control["note_revision"] == orphan_revision + 1
    manifest = generated.get_manifest(str(control_base["canonical_resource_id"]))
    assert manifest["latest_canonical_revision"] == orphan_revision + 1
    assert manifest["acl_partition"]["acl_version"] == active_scope.acl_version


def test_scope_recovery_fails_closed_when_generated_head_was_advanced(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    generated: CentralGeneratedAssetRepository = central_system["generated"]
    establish_catalog(central_system)
    drain_progress(service)
    with service.store.connect() as db:
        control_base = db.execute(
            """SELECT note_revision, note_content_hash,
                      canonical_resource_id
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    accepted = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="contribution-before-head-tamper",
            contributor_role="primary_owner",
            source_id="owner-window-head-tamper",
            source_revision="revision-1",
        ),
    )
    original_commit = generated.commit_project_collective_revision
    generated_revisions: list[int] = []

    def advance_head_before_scope_recovery(**kwargs: Any) -> dict[str, Any]:
        receipt = original_commit(**kwargs)
        generated_revisions.append(
            int(receipt["accepted_canonical_revision"])
        )
        tampered = dict(kwargs)
        tampered.update(
            {
                "merge_unit_id": "pwpmerge-tampered-head",
                "input_revision_set_digest": sha256_text(
                    "tampered-generated-head"
                ),
                "expected_canonical_revision": int(
                    receipt["accepted_canonical_revision"]
                ),
                "expected_canonical_content_hash": str(
                    receipt["accepted_canonical_content_hash"]
                ),
                "content": str(kwargs["content"])
                + "\n\nTampered head advance.",
            }
        )
        advanced_receipt = original_commit(**tampered)
        generated_revisions.append(
            int(advanced_receipt["accepted_canonical_revision"])
        )
        reproject_project_scope(
            central_system,
            active=True,
            access_principals=[
                f"team:{TEAM_ID}",
                f"user:{REVIEWER_ID}",
            ],
        )
        return receipt

    monkeypatch.setattr(
        generated,
        "commit_project_collective_revision",
        advance_head_before_scope_recovery,
    )
    failed_closed = service.process_pending(limit=20)

    assert generated_revisions == [
        int(control_base["note_revision"]) + 1,
        int(control_base["note_revision"]) + 2,
    ]
    assert failed_closed["merge_units"] == {
        "claimed": 1,
        "completed": 0,
        "retryable": 1,
        "superseded": 0,
        "suspended": 0,
    }
    with service.store.connect() as db:
        merge = db.execute(
            "SELECT * FROM merge_units WHERE merge_unit_id=?",
            (accepted["merge_unit_id"],),
        ).fetchone()
        unchanged_control = db.execute(
            """SELECT note_revision, note_content_hash
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        replacement_count = db.execute(
            """SELECT COUNT(*) FROM merge_units WHERE project_id=?
               AND feature_id=? AND work_package_id=?
               AND merge_unit_id<>?""",
            (
                PROJECT_ID,
                FEATURE_ID,
                WORK_PACKAGE_ID,
                accepted["merge_unit_id"],
            ),
        ).fetchone()[0]
    assert merge["state"] == "retryable"
    assert merge["generated_commit_started"] == 1
    assert unchanged_control["note_revision"] == control_base["note_revision"]
    assert unchanged_control["note_content_hash"] == control_base[
        "note_content_hash"
    ]
    assert replacement_count == 0
    manifest = generated.get_manifest(str(control_base["canonical_resource_id"]))
    assert manifest["latest_canonical_revision"] == generated_revisions[-1]


def test_merge_supersedes_same_version_inactive_scope_before_generated_commit(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    generated: CentralGeneratedAssetRepository = central_system["generated"]
    establish_catalog(central_system)
    drain_progress(service)
    accepted = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="contribution-before-scope-revocation",
            contributor_role="primary_owner",
            source_id="owner-window-scope-revocation",
            source_revision="revision-1",
        ),
    )
    assert accepted["merge_unit_id"]

    inactive_scope = deepcopy(central_system["scope"])
    inactive_scope.lifecycle_status = "revoked"
    commit_calls: list[str] = []
    original_commit = generated.commit_project_collective_revision

    def tracked_commit(**kwargs: Any) -> dict[str, Any]:
        commit_calls.append(str(kwargs["merge_unit_id"]))
        return original_commit(**kwargs)

    monkeypatch.setattr(
        central_system["scope_directory"],
        "get_governed_scope",
        lambda scope_ref: inactive_scope,
    )
    monkeypatch.setattr(
        generated,
        "commit_project_collective_revision",
        tracked_commit,
    )
    processed = service.process_pending(limit=20)

    assert processed["merge_units"] == {
        "claimed": 1,
        "completed": 0,
        "retryable": 0,
        "superseded": 1,
        "suspended": 0,
    }
    assert commit_calls == []
    with service.store.connect() as db:
        merge = db.execute(
            "SELECT state FROM merge_units WHERE merge_unit_id=?",
            (accepted["merge_unit_id"],),
        ).fetchone()
        work_state = db.execute(
            """SELECT note_revision FROM work_package_state
               WHERE project_id=? AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert merge["state"] == "superseded"
    assert work_state["note_revision"] == 0

    monkeypatch.setattr(
        central_system["scope_directory"],
        "get_governed_scope",
        lambda scope_ref: central_system["scope"],
    )
    service.context(
        principal(OWNER_ID), PROJECT_ID, query="", limit=20
    )
    with service.store.connect() as db:
        replacement = db.execute(
            """SELECT merge_unit_id, state FROM merge_units
               WHERE project_id=? AND feature_id=? AND work_package_id=?
                 AND state IN ('pending','leased','retryable','suspended')""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert replacement is not None
    assert replacement["merge_unit_id"] != accepted["merge_unit_id"]
    assert replacement["state"] == "pending"

    drain_progress(service)
    with service.store.connect() as db:
        converged = db.execute(
            """SELECT note_revision, note_contribution_high_watermark
               FROM work_package_state WHERE project_id=? AND feature_id=?
                 AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert converged["note_revision"] > 0
    assert converged["note_contribution_high_watermark"] == (
        accepted["ledger_revision"]
    )
    assert commit_calls == [replacement["merge_unit_id"]]


def test_generated_commit_rechecks_scope_after_merge_worker_precheck(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    generated: CentralGeneratedAssetRepository = central_system["generated"]
    scope_directory: GovernedScopeDirectory = central_system[
        "scope_directory"
    ]
    establish_catalog(central_system)
    drain_progress(service)
    accepted = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="contribution-scope-race",
            contributor_role="primary_owner",
            source_id="owner-window-scope-race",
            source_revision="revision-1",
        ),
    )
    original_commit = generated.commit_project_collective_revision

    def revoke_after_worker_precheck(**kwargs: Any) -> dict[str, Any]:
        current = scope_directory.get_governed_scope(
            str(kwargs["governed_scope_ref"])
        )
        assert current is not None
        revoked = deepcopy(current)
        revoked.lifecycle_status = "revoked"
        scope_directory._upsert_projected_scope(
            revoked,
            expected_acl_version=current.acl_version,
        )
        return original_commit(**kwargs)

    monkeypatch.setattr(
        generated,
        "commit_project_collective_revision",
        revoke_after_worker_precheck,
    )
    first = service.process_pending(limit=20)

    assert first["merge_units"] == {
        "claimed": 1,
        "completed": 0,
        "retryable": 1,
        "superseded": 0,
        "suspended": 0,
    }
    with service.store.connect() as db:
        state = db.execute(
            """SELECT note_revision FROM work_package_state
               WHERE project_id=? AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert state["note_revision"] == 0

    second = service.process_pending(limit=20)
    assert second["merge_units"] == {
        "claimed": 1,
        "completed": 0,
        "retryable": 0,
        "superseded": 0,
        "suspended": 1,
    }
    with service.store.connect() as db:
        merge = db.execute(
            "SELECT state FROM merge_units WHERE merge_unit_id=?",
            (accepted["merge_unit_id"],),
        ).fetchone()
    assert merge["state"] == "suspended"


def test_merge_reuses_generated_terminal_receipt_after_response_loss(
    central_system: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    generated: CentralGeneratedAssetRepository = central_system["generated"]
    establish_catalog(central_system)
    initial = service.process_pending(limit=20)
    assert initial["merge_units"]["retryable"] == 0
    with service.store.connect() as db:
        base_state = db.execute(
            """SELECT note_revision, canonical_resource_id
               FROM work_package_state
               WHERE project_id=? AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    base_note_revision = int(base_state["note_revision"])

    contribution_receipt = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="contribution-terminal-replay",
            contributor_role="primary_owner",
            source_id="owner-window-terminal-replay",
            source_revision="revision-1",
            progress_delta="The terminal replay contribution is durable.",
        ),
    )
    merge_unit_id = contribution_receipt["merge_unit_id"]
    original_commit = generated.commit_project_collective_revision
    commit_receipts: list[dict[str, Any]] = []

    def lose_first_response(**kwargs: Any) -> dict[str, Any]:
        receipt = original_commit(**kwargs)
        commit_receipts.append(deepcopy(receipt))
        if len(commit_receipts) == 1:
            raise RuntimeError("response_lost_after_terminal_commit")
        return receipt

    monkeypatch.setattr(
        generated,
        "commit_project_collective_revision",
        lose_first_response,
    )

    first = service.process_pending(limit=20)
    assert first["status"] == "partial"
    assert first["merge_units"] == {
        "claimed": 1,
        "completed": 0,
        "retryable": 1,
        "superseded": 0,
        "suspended": 0,
    }
    with service.store.connect() as db:
        failed = db.execute(
            "SELECT state FROM merge_units WHERE merge_unit_id=?",
            (merge_unit_id,),
        ).fetchone()
        unchanged_revision = db.execute(
            """SELECT note_revision FROM work_package_state
               WHERE project_id=? AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()[0]
    assert failed["state"] == "retryable"
    assert unchanged_revision == base_note_revision

    replayed = service.process_pending(limit=20)
    assert replayed["status"] == "ok"
    assert replayed["merge_units"] == {
        "claimed": 1,
        "completed": 1,
        "retryable": 0,
        "superseded": 0,
        "suspended": 0,
    }
    assert len(commit_receipts) == 2
    assert commit_receipts[1] == commit_receipts[0]
    with service.store.connect() as db:
        committed = db.execute(
            "SELECT state FROM merge_units WHERE merge_unit_id=?",
            (merge_unit_id,),
        ).fetchone()
        work_state = db.execute(
            """SELECT note_revision, note_content_hash,
                      note_contribution_high_watermark
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        terminal = db.execute(
            """SELECT receipt_json FROM terminal_receipts
               WHERE receipt_id=?""",
            (merge_unit_id,),
        ).fetchone()
    assert committed is None
    assert work_state["note_revision"] == base_note_revision + 1
    assert work_state["note_contribution_high_watermark"] == 1
    assert json.loads(str(terminal["receipt_json"]))["status"] == "committed"
    canonical_resource_id = str(base_state["canonical_resource_id"])
    manifest = generated.get_manifest(canonical_resource_id)
    heads = generated.get_heads(canonical_resource_id)
    assert manifest["latest_canonical_revision"] == base_note_revision + 1
    assert len(heads["latest_shared"]) == 1
    shared_head = next(iter(heads["latest_shared"].values()))
    assert shared_head["canonical_revision"] == base_note_revision + 1
    assert shared_head["canonical_content_hash"] == work_state[
        "note_content_hash"
    ]


def test_leased_merge_freezes_input_and_queues_later_contribution_without_loss(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    generated: CentralGeneratedAssetRepository = central_system["generated"]
    establish_catalog(central_system)
    initial = service.process_pending(limit=20)
    assert initial["merge_units"]["retryable"] == 0

    first_receipt = service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="contribution-frozen-first",
            contributor_role="primary_owner",
            source_id="owner-window-frozen",
            source_revision="revision-1",
            progress_delta="First frozen contribution marker.",
        ),
    )
    entered_commit = threading.Event()
    release_commit = threading.Event()
    original_commit = generated.commit_project_collective_revision

    def delayed_commit(**kwargs: Any) -> dict[str, Any]:
        entered_commit.set()
        if not release_commit.wait(timeout=20):
            raise TimeoutError("test_release_commit_timeout")
        return original_commit(**kwargs)

    generated.commit_project_collective_revision = delayed_commit  # type: ignore[method-assign]
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            processing = pool.submit(service.process_pending, 20)
            assert entered_commit.wait(timeout=10)
            second_receipt = service.submit_observation(
                principal(CONTRIBUTOR_ID),
                contribution(
                    central_system,
                    observation_id="contribution-frozen-second",
                    contributor_role="contributor",
                    source_id="member-window-frozen",
                    source_revision="revision-2",
                    progress_delta="Second contribution arrived after freeze.",
                ),
            )
            assert second_receipt["merge_unit_id"] == (
                first_receipt["merge_unit_id"]
            )
            with service.store.connect() as db:
                active_during_commit = db.execute(
                    """SELECT COUNT(*) FROM merge_units WHERE project_id=?
                       AND feature_id=? AND work_package_id=?
                       AND state IN ('pending','leased','retryable')""",
                    (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
                ).fetchone()[0]
                leased_watermark = db.execute(
                    """SELECT contribution_high_watermark FROM merge_units
                       WHERE merge_unit_id=?""",
                    (first_receipt["merge_unit_id"],),
                ).fetchone()[0]
            assert active_during_commit == 1
            assert leased_watermark == 1
            release_commit.set()
            first_processed = processing.result(timeout=20)
    finally:
        release_commit.set()
        generated.commit_project_collective_revision = original_commit  # type: ignore[method-assign]

    assert first_processed["merge_units"]["completed"] == 1
    with service.store.connect() as db:
        after_first = db.execute(
            """SELECT state, contribution_high_watermark FROM merge_units
               WHERE project_id=? AND feature_id=? AND work_package_id=?
               ORDER BY created_at, merge_unit_id""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchall()
        active_after_first = [
            row
            for row in after_first
            if row["state"] in {"pending", "leased", "retryable"}
        ]
    assert len(active_after_first) == 1
    assert active_after_first[0]["contribution_high_watermark"] == 2

    second_processed = service.process_pending(limit=20)
    assert second_processed["merge_units"]["completed"] == 1
    with service.store.connect() as db:
        final_state = db.execute(
            """SELECT contribution_high_watermark,
                      note_contribution_high_watermark
               FROM work_package_state WHERE project_id=? AND feature_id=?
               AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
        merge_states = db.execute(
            """SELECT state FROM merge_units WHERE project_id=?
               AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchall()
    assert final_state["contribution_high_watermark"] == 2
    assert final_state["note_contribution_high_watermark"] == 2
    assert all(row["state"] == "committed" for row in merge_states)

    context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
    )
    selector = next(
        item["exact_selector"]
        for item in context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    full_note = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        selector=selector,
        operation="full_text",
    )
    assert "First frozen contribution marker." in full_note["content"]
    assert "Second contribution arrived after freeze." in full_note["content"]


def test_scope_acl_change_rebinds_unchanged_note_to_a_new_revision(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    generated: CentralGeneratedAssetRepository = central_system["generated"]
    establish_catalog(central_system)
    service.process_pending(limit=20)
    service.submit_observation(
        principal(OWNER_ID),
        contribution(
            central_system,
            observation_id="contribution-before-acl-change",
            contributor_role="primary_owner",
            source_id="owner-window-acl-change",
            source_revision="revision-1",
            progress_delta="The ACL rebind scenario has stable note content.",
        ),
    )
    service.process_pending(limit=20)

    before_context = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
    )
    old_selector = next(
        item["exact_selector"]
        for item in before_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
    )
    with service.store.connect() as db:
        before_state = db.execute(
            """SELECT * FROM work_package_state WHERE project_id=?
               AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    old_revision = int(before_state["note_revision"])
    old_hash = str(before_state["note_content_hash"])
    canonical_resource_id = str(before_state["canonical_resource_id"])
    old_scope = central_system["scope"]

    project: ProjectRecord = central_system["project"]
    project.access_principals = [
        f"team:{TEAM_ID}",
        f"user:{CONTRIBUTOR_ID}",
    ]
    new_scope = GovernedScopeProjector(
        central_system["scope_directory"]
    ).project_project_record(project)
    assert new_scope.scope_ref == old_scope.scope_ref
    assert new_scope.acl_version > old_scope.acl_version

    refreshed = service.context(
        principal(OWNER_ID),
        PROJECT_ID,
        query="",
        limit=20,
    )
    assert refreshed["project"]["acl_version"] == new_scope.acl_version
    with pytest.raises(PublicProjectWorkStaleError):
        service.context(
            principal(OWNER_ID),
            PROJECT_ID,
            selector=old_selector,
            operation="summary",
        )

    rebound = service.process_pending(limit=20)
    assert rebound["merge_units"]["completed"] == 1
    with service.store.connect() as db:
        after_state = db.execute(
            """SELECT * FROM work_package_state WHERE project_id=?
               AND feature_id=? AND work_package_id=?""",
            (PROJECT_ID, FEATURE_ID, WORK_PACKAGE_ID),
        ).fetchone()
    assert after_state["note_revision"] == old_revision + 1
    assert after_state["note_content_hash"] == old_hash

    manifest = generated.get_manifest(canonical_resource_id)
    heads = generated.get_heads(canonical_resource_id)
    assert manifest["acl_partition"]["acl_version"] == new_scope.acl_version
    assert manifest["acl_partition"]["access_principals"] == sorted(
        project.access_principals
    )
    assert len(heads["latest_shared"]) == 1
    shared_head = next(iter(heads["latest_shared"].values()))
    assert shared_head["canonical_revision"] == old_revision + 1
    assert shared_head["canonical_content_hash"] == old_hash
    assert shared_head["acl_version"] == new_scope.acl_version
    assert shared_head["access_principals"] == sorted(
        project.access_principals
    )


def test_central_and_local_control_stores_are_wal_and_concurrent_first_open(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    count = 12
    barrier = threading.Barrier(count)

    def construct(_: int) -> tuple[Path, Path]:
        barrier.wait(timeout=10)
        return (
            PublicProjectWorkStore(paths).db_path,
            PublicProjectWorkProgressStore(paths).db_path,
        )

    with ThreadPoolExecutor(max_workers=count) as pool:
        stores = list(pool.map(construct, range(count)))

    assert len({str(item[0]) for item in stores}) == 1
    assert len({str(item[1]) for item in stores}) == 1
    for db_path, meta_table, schema_version in (
        (stores[0][0], "control_meta", PUBLIC_PROJECT_WORK_CONTROL_SCHEMA),
        (stores[0][1], "schema_meta", LOCAL_PROGRESS_SCHEMA_VERSION),
    ):
        with sqlite3.connect(db_path) as db:
            assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            assert db.execute(
                f"SELECT value FROM {meta_table} WHERE key='schema_version'"
            ).fetchone()[0] == schema_version
            assert db.execute(
                f"SELECT COUNT(*) FROM {meta_table} WHERE key='schema_version'"
            ).fetchone()[0] == 1


def test_query_index_retains_only_current_generation(
    central_system: dict[str, Any],
) -> None:
    service: PublicProjectWorkService = central_system["service"]
    establish_catalog(central_system)
    service.context(principal(OWNER_ID), PROJECT_ID, query="", limit=20)

    for offset in range(5):
        revision = 2 + offset
        service.submit_observation(
            principal(MAINTAINER_ID),
            catalog_change(
                central_system,
                observation_id=f"bounded-index-generation-{offset}",
                expected_revision=revision,
                target={
                    "target_kind": "feature",
                    "workstream_id": "",
                    "feature_id": FEATURE_ID,
                    "work_package_id": "",
                },
                set_fields={"planned_end": f"2026-08-{20 + offset:02d}"},
                change_kind="patch",
            ),
        )
        service.context(
            principal(OWNER_ID), PROJECT_ID, query="", limit=20
        )

    state = service.projection.state()
    generations = sorted(
        path.name
        for path in service.projection.generations.iterdir()
        if path.is_dir()
    )
    assert generations == [str(state["query_view_generation"])]
    with service.store.connect() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM projection_jobs").fetchone()[0]
            == 0
        )


def local_outbox_message(message_id: str = "observation-local-a") -> dict[str, Any]:
    payload = {
        "observation_id": message_id,
        "payload_hash": sha256_text(message_id),
    }
    return {
        "message_kind": "work_package_contribution",
        "payload": payload,
        "authority_acl_version": 1,
        "authority_lifecycle_epoch": 1,
        "authority_catalog_revision": 2,
        "authority_grant_revision": 1,
    }


def test_local_processing_effect_set_is_atomic_replayable_and_receipt_ordered(
    tmp_path: Path,
) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    common = {
        "processing_unit_id": "processing-unit-a",
        "owner_user_id": OWNER_ID,
        "workspace_id": "workspace-a",
        "project_id": PROJECT_ID,
        "source_kind": "conversation_window",
        "source_ref_id": "window-a",
        "source_revision": "cursor-1-2",
        "source_hash": DIGEST,
        "projection_digest": sha256_text("projection-a"),
    }
    with pytest.raises(ValueError, match="progress_outbox_message_kind_invalid"):
        store.record_processing_effects(
            **common,
            outbox_messages=[
                local_outbox_message(),
                {"message_kind": "intermediate_message", "payload": {}},
            ],
        )
    with store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM processing_units").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM progress_outbox").fetchone()[0] == 0
    assert set(store.schema_tables()) == {
        "schema_meta",
        "attention_items",
        "route_jobs",
        "document_sources",
        "processing_units",
        "llm_shards",
        "progress_outbox",
        "local_tombstones",
    }

    receipts = store.record_processing_effects(
        **common,
        outbox_messages=[local_outbox_message()],
    )
    replayed = store.record_processing_effects(
        **common,
        outbox_messages=[local_outbox_message()],
    )
    assert receipts == replayed
    assert receipts[0]["effect_kind"] == "durable_outbox"
    with store.transaction() as db:
        processing = db.execute("SELECT receipts_json FROM processing_units").fetchone()[0]
        outbox = db.execute("SELECT status FROM progress_outbox").fetchone()[0]
        assert processing
        assert outbox == "pending"


def test_local_llm_shard_replay_rejects_identity_and_result_conflicts(
    tmp_path: Path,
) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    common = {
        "shard_id": "llm-shard-a",
        "processing_unit_id": "processing-unit-a",
        "owner_user_id": OWNER_ID,
        "workspace_id": "workspace-a",
        "project_id": PROJECT_ID,
        "projection_digest": sha256_text("projection-a"),
        "phase": "work",
        "operation_id": "operation-a",
        "candidate_digest": sha256_text("candidate-a"),
    }
    result = {
        "effects": [
            {
                "matched_feature_id": FEATURE_ID,
                "matched_work_package_id": WORK_PACKAGE_ID,
            }
        ]
    }

    assert store.record_llm_shard(**common, result=result) == result
    assert store.record_llm_shard(**common, result=result) == result
    assert store.load_llm_shard(**common) == result

    conflicting_identity = {**common, "operation_id": "operation-b"}
    with pytest.raises(
        PublicProjectWorkProgressConflict,
        match="progress_llm_shard_identity_conflict",
    ):
        store.load_llm_shard(**conflicting_identity)
    with pytest.raises(
        PublicProjectWorkProgressConflict,
        match="progress_llm_shard_result_conflict",
    ):
        store.record_llm_shard(**common, result={"effects": []})

    with store.transaction() as db:
        db.execute(
            "UPDATE llm_shards SET result_json='[]' WHERE shard_id=?",
            (common["shard_id"],),
        )
    with pytest.raises(
        PublicProjectWorkProgressConflict,
        match="progress_llm_shard_result_invalid",
    ):
        store.load_llm_shard(**common)


def test_local_outbox_recovery_cursor_and_policy_suspend(
    tmp_path: Path,
) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    store.record_processing_effects(
        processing_unit_id="processing-unit-a",
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
        project_id=PROJECT_ID,
        source_kind="conversation_window",
        source_ref_id="window-a",
        source_revision="cursor-1-2",
        source_hash=DIGEST,
        projection_digest=sha256_text("projection-a"),
        outbox_messages=[local_outbox_message()],
    )
    first = store.claim_due_outbox(
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
        now_epoch=100,
    )[0]
    store.mark_outbox_awaiting_receipt(
        outbox_id=first["outbox_id"],
        lease_token=first["lease_token"],
        retry_after_epoch=101,
    )
    assert store.claim_due_outbox(
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
        now_epoch=100,
    ) == []
    recovered = store.claim_due_outbox(
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
        now_epoch=int(time.time()) + 1000,
    )[0]
    store.suspend_outbox(
        outbox_id=recovered["outbox_id"],
        lease_token=recovered["lease_token"],
        reason="share_disabled",
    )
    assert store.claim_due_outbox(
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
        now_epoch=int(time.time()) + 2000,
    ) == []
    suspended = store.suspended_outbox(
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
    )
    assert [item["outbox_id"] for item in suspended] == [recovered["outbox_id"]]
    assert store.rebind_suspended_outbox(
        outbox_id=recovered["outbox_id"],
    ) is True
    resumed = store.claim_due_outbox(
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
        now_epoch=int(time.time()) + 2000,
    )[0]
    assert resumed["authority_grant_revision"] == 1
    store.mark_outbox_terminal(
        outbox_id=resumed["outbox_id"],
        lease_token=resumed["lease_token"],
        terminal_status="accepted",
        receipt={"status": "accepted", "submission_id": resumed["message_id"]},
    )
    assert store.claim_due_outbox(
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
        now_epoch=int(time.time()) + 3000,
    ) == []

    first_document = store.record_document_observation(
        project_id=PROJECT_ID,
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
        work_package_id=WORK_PACKAGE_ID,
        relative_path="plans/adapter.md",
        content_hash=sha256_text("revision-1"),
    )
    same_document = store.record_document_observation(
        project_id=PROJECT_ID,
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
        work_package_id=WORK_PACKAGE_ID,
        relative_path="plans/adapter.md",
        content_hash=sha256_text("revision-1"),
    )
    next_document = store.record_document_observation(
        project_id=PROJECT_ID,
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
        work_package_id=WORK_PACKAGE_ID,
        relative_path="plans/adapter.md",
        content_hash=sha256_text("revision-2"),
    )
    assert first_document["observed_revision"] == 1
    assert same_document == {
        "changed": False,
        "observed_revision": 1,
        "content_hash": sha256_text("revision-1"),
        "expected_last_processed_revision": 0,
        "expected_last_processed_hash": "",
        "expected_authorization_baseline_required": False,
    }
    assert next_document["observed_revision"] == 2
    with pytest.raises(
        PublicProjectWorkProgressConflict,
        match="progress_document_revision_conflict",
    ):
        store.mark_document_processed(
            project_id=PROJECT_ID,
            owner_user_id=OWNER_ID,
            workspace_id="workspace-a",
            work_package_id=WORK_PACKAGE_ID,
            relative_path="plans/adapter.md",
            revision=1,
            content_hash=sha256_text("revision-1"),
            expected_last_processed_revision=int(
                next_document["expected_last_processed_revision"]
            ),
            expected_last_processed_hash=str(
                next_document["expected_last_processed_hash"]
            ),
            expected_authorization_baseline_required=bool(
                next_document[
                    "expected_authorization_baseline_required"
                ]
            ),
        )
    store.mark_document_processed(
        project_id=PROJECT_ID,
        owner_user_id=OWNER_ID,
        workspace_id="workspace-a",
        work_package_id=WORK_PACKAGE_ID,
        relative_path="plans/adapter.md",
        revision=2,
        content_hash=sha256_text("revision-2"),
        expected_last_processed_revision=int(
            next_document["expected_last_processed_revision"]
        ),
        expected_last_processed_hash=str(
            next_document["expected_last_processed_hash"]
        ),
        expected_authorization_baseline_required=bool(
            next_document["expected_authorization_baseline_required"]
        ),
    )


class ExplodingDependency:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"marker path called dependency:{name}")


class ShardCheckpointLLM:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def extract_work_package_contributions(
        self,
        *,
        material: dict[str, Any],
        attention_candidates: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        self.calls.append(
            {
                "operation_id": str(material["operation_id"]),
                "attention_candidates": deepcopy(attention_candidates),
            }
        )
        candidate = attention_candidates[0]
        return [
            {
                "matched_feature_id": str(candidate["feature_id"]),
                "matched_work_package_id": str(
                    candidate["work_package_id"]
                ),
                "observed_stage": "",
                "understanding_delta": "",
                "approach_delta": "",
                "execution_plan_delta": "",
                "progress_delta": (
                    f"Checkpointed {candidate['work_package_id']}."
                ),
                "blocker_delta": "",
                "next_action_delta": "",
                "completion_claim": False,
                "verification_claim": "",
                "evidence_ref_ids": [
                    str(material["evidence_refs"][0]["evidence_ref"])
                ],
                "promotion_kind": "stay_in_note",
                "promotion_title": "",
                "promotion_goal_and_boundary": "",
                "risk_flags": [],
            }
        ]


def test_llm_shards_resume_only_unfinished_batches_and_clear_on_completion(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    llm = ShardCheckpointLLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=ExplodingDependency(),  # type: ignore[arg-type]
        background_port=ExplodingDependency(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    project = ProjectAuthority(
        project_id=PROJECT_ID,
        governed_scope_ref=f"project:{PROJECT_ID}",
        acl_version=1,
        lifecycle_epoch=1,
        catalog_revision=2,
        role="member",
    )
    participation = ParticipationGrant(
        project_id=PROJECT_ID,
        principal_user_id=OWNER_ID,
        participation_mode="background_contribution",
        allowed_attention_modes=("contribute",),
        grant_revision=1,
        background_enabled=True,
        scope_binding_current=True,
    )
    attention = [
        AttentionItem(
            workstream_id="",
            feature_id=FEATURE_ID,
            work_package_id=f"work-package-{index}",
            title=f"Work package {index}",
            attention_state="hot",
            attention_modes=("contribute",),
            business_lifecycle="active",
            participant_roles=("contributor",),
            aliases=(),
            planned_stage_ids=(),
            bound_document_refs=(),
            target_selector={
                "selector_version": PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
                "project_id": PROJECT_ID,
                "governed_scope_ref": project.governed_scope_ref,
                "acl_version": project.acl_version,
                "lifecycle_epoch": project.lifecycle_epoch,
                "catalog_revision": project.catalog_revision,
                "feature_id": FEATURE_ID,
                "work_package_id": f"work-package-{index}",
            },
        )
        for index in range(5)
    ]
    snapshot = BackgroundSnapshot(
        status="ready",
        project=project,
        participation=participation,
        attention_items=tuple(attention),
    )
    identity = Identity(OWNER_ID, "device-owner", team_id=TEAM_ID)
    workspace = WorkspaceRecord(
        workspace_id="workspace-a",
        root_path=str(tmp_path / "project"),
        display_name="Project A",
    )
    projection_digest = sha256_text("five-batch-projection")
    common = {
        "processing_unit_id": "processing-unit-five-batches",
        "source_kind": "conversation_window",
        "source_ref_id": "opaque-window-five-batches",
        "source_revision": "cursor-1-5",
        "source_hash": sha256_text("five-batch-window"),
        "projection_digest": projection_digest,
        "material": {
            "projection_digest": projection_digest,
            "text": "Each recalled work package has a concrete update.",
            "projected_messages": [
                {
                    "cursor": 1,
                    "role": "user",
                    "text": (
                        "Each recalled work package has a concrete update."
                    ),
                    "content_hash": sha256_text(
                        "Each recalled work package has a concrete update."
                    ),
                    "timestamp": "2026-07-28T08:30:00+00:00",
                    "evidence_role": "owner_statement",
                    "evidence_ref": (
                        "conversation-message-evidence_checkpoint"
                    ),
                }
            ],
            "occurred_at": "2026-07-28T08:30:00+00:00",
            "evidence_refs": [
                {
                    "evidence_ref": (
                        "conversation-message-evidence_checkpoint"
                    ),
                    "evidence_kind": "conversation_message",
                    "digest": sha256_text(
                        "Each recalled work package has a concrete update."
                    ),
                    "observed_at": "2026-07-28T08:30:00+00:00",
                    "coverage": [
                        "evidence_role:owner_statement",
                        "speaker_role:user",
                    ],
                }
            ],
        },
        "identity": identity,
        "workspace": workspace,
        "snapshot": snapshot,
        "candidates": attention,
        "candidate_batches": [[item] for item in attention],
    }

    first_budget = ProgressLLMRunBudget()
    with pytest.raises(
        ProgressLLMContinuationRequired,
        match="progress_llm_calls_per_drain_exhausted",
    ):
        route._extract_work_effects(
            **common,
            llm_run_budget=first_budget,
        )
    assert first_budget.used == 4
    assert [
        call["attention_candidates"][0]["work_package_id"]
        for call in llm.calls
    ] == [f"work-package-{index}" for index in range(4)]
    with route.store.transaction() as db:
        checkpoint_rows = db.execute(
            """SELECT phase, operation_id, result_json
               FROM llm_shards
               WHERE processing_unit_id=?""",
            (common["processing_unit_id"],),
        ).fetchall()
        assert db.execute(
            "SELECT COUNT(*) FROM processing_units WHERE processing_unit_id=?",
            (common["processing_unit_id"],),
        ).fetchone()[0] == 0
    assert len(checkpoint_rows) == 4
    assert {row["phase"] for row in checkpoint_rows} == {"work"}
    assert len({row["operation_id"] for row in checkpoint_rows}) == 4
    assert all(
        json.loads(row["result_json"])["effects"]
        for row in checkpoint_rows
    )

    second_budget = ProgressLLMRunBudget()
    completed = route._extract_work_effects(
        **common,
        llm_run_budget=second_budget,
    )

    assert second_budget.used == 1
    assert len(completed["receipts"]) == 5
    assert [
        call["attention_candidates"][0]["work_package_id"]
        for call in llm.calls
    ] == [f"work-package-{index}" for index in range(5)]
    assert len({call["operation_id"] for call in llm.calls}) == 5
    with route.store.transaction() as db:
        assert db.execute(
            "SELECT COUNT(*) FROM llm_shards WHERE processing_unit_id=?",
            (common["processing_unit_id"],),
        ).fetchone()[0] == 0
        assert db.execute(
            "SELECT COUNT(*) FROM processing_units WHERE processing_unit_id=?",
            (common["processing_unit_id"],),
        ).fetchone()[0] == 1

    replay_budget = ProgressLLMRunBudget()
    replay = route._extract_work_effects(
        **common,
        llm_run_budget=replay_budget,
    )
    assert replay == completed
    assert replay_budget.used == 0
    assert len(llm.calls) == 5


class VerifyClaimOnlyLLM:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def extract_work_package_contributions(
        self,
        *,
        material: dict[str, Any],
        attention_candidates: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        self.calls.append(
            {
                "material": dict(material),
                "attention_candidates": deepcopy(attention_candidates),
            }
        )
        return [{
            "matched_feature_id": FEATURE_ID,
            "matched_work_package_id": WORK_PACKAGE_ID,
            "observed_stage": "",
            "understanding_delta": "",
            "approach_delta": "",
            "execution_plan_delta": "",
            "progress_delta": "",
            "blocker_delta": "",
            "next_action_delta": "",
            "completion_claim": False,
            "verification_claim": (
                "The local integration scenario passed in this window."
            ),
            "evidence_ref_ids": [
                str(material["evidence_refs"][0]["evidence_ref"])
            ],
            "promotion_kind": "stay_in_note",
            "promotion_title": "",
            "promotion_goal_and_boundary": "",
            "risk_flags": [],
        }]


def test_verify_only_background_participation_emits_claim_not_attestation(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    llm = VerifyClaimOnlyLLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=ExplodingDependency(),  # type: ignore[arg-type]
        background_port=ExplodingDependency(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    project = ProjectAuthority(
        project_id=PROJECT_ID,
        governed_scope_ref=f"project:{PROJECT_ID}",
        acl_version=1,
        lifecycle_epoch=1,
        catalog_revision=2,
        role="member",
    )
    participation = ParticipationGrant(
        project_id=PROJECT_ID,
        principal_user_id=TESTER_ID,
        participation_mode="background_contribution",
        allowed_attention_modes=("verify",),
        grant_revision=1,
        background_enabled=True,
        scope_binding_current=True,
    )
    attention = AttentionItem(
        workstream_id="",
        feature_id=FEATURE_ID,
        work_package_id=WORK_PACKAGE_ID,
        title="Verify the Sidecar adapter",
        attention_state="hot",
        attention_modes=("verify",),
        business_lifecycle="active",
        participant_roles=("tester",),
        aliases=(),
        planned_stage_ids=("verification",),
        bound_document_refs=(),
        target_selector={
            "selector_version": PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
            "project_id": PROJECT_ID,
            "governed_scope_ref": project.governed_scope_ref,
            "acl_version": project.acl_version,
            "lifecycle_epoch": project.lifecycle_epoch,
            "catalog_revision": project.catalog_revision,
            "feature_id": FEATURE_ID,
            "work_package_id": WORK_PACKAGE_ID,
        },
    )
    snapshot = BackgroundSnapshot(
        status="ready",
        project=project,
        participation=participation,
        attention_items=(attention,),
    )

    assert attention_background_authorized(snapshot, attention) is True
    assert eligible_background_attention(snapshot) == [attention]

    effects = route._extract_work_effects(
        processing_unit_id="processing-unit-verify-only",
        source_kind="conversation_window",
        source_ref_id="opaque-window-verify-only",
        source_revision="cursor-10-20",
        source_hash=sha256_text("verify-only-window"),
        projection_digest=sha256_text("verify-only-projection"),
        material={
            "projection_digest": sha256_text("verify-only-projection"),
            "text": "The integration scenario passed.",
            "work_package_affinity_ids": [WORK_PACKAGE_ID],
            "projected_messages": [
                {
                    "cursor": 10,
                    "role": "user",
                    "text": "The integration scenario passed.",
                    "content_hash": sha256_text(
                        "The integration scenario passed."
                    ),
                    "timestamp": "2026-07-27T08:30:00+00:00",
                    "evidence_role": "owner_statement",
                    "evidence_ref": (
                        "conversation-message-evidence_verify-only"
                    ),
                }
            ],
            "occurred_at": "2026-07-27T08:30:00+00:00",
            "evidence_refs": [
                {
                    "evidence_ref": (
                        "conversation-message-evidence_verify-only"
                    ),
                    "evidence_kind": "conversation_message",
                    "digest": sha256_text(
                        "The integration scenario passed."
                    ),
                    "observed_at": "2026-07-27T08:30:00+00:00",
                    "coverage": [
                        "evidence_role:owner_statement",
                        "speaker_role:user",
                    ],
                }
            ],
        },
        identity=Identity(TESTER_ID, "device-tester", team_id=TEAM_ID),
        workspace=WorkspaceRecord(
            workspace_id="workspace-a",
            root_path=str(tmp_path / "project"),
            display_name="Project A",
        ),
        snapshot=snapshot,
        candidates=[attention],
        persist=False,
        llm_run_budget=ProgressLLMRunBudget(),
    )

    assert len(llm.calls) == 1
    assert llm.calls[0]["attention_candidates"][0][
        "attention_modes"
    ] == ["verify"]
    assert len(effects["outbox_messages"]) == 1
    observation = effects["outbox_messages"][0]["payload"]
    assert observation["observation_kind"] == "work_package_contribution"
    assert observation["contributor_role"] == "tester"
    assert observation["observed_stage"] == ""
    assert observation["verification_claim"] == (
        "The local integration scenario passed in this window."
    )
    assert "attestation_action" not in observation
    assert "check_results" not in observation
    assert effects["outbox_messages"][0]["message_kind"] == (
        "work_package_contribution"
    )


def test_route_event_path_is_marker_only_and_never_calls_llm_or_central(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=ExplodingDependency(),  # type: ignore[arg-type]
        background_port=ExplodingDependency(),  # type: ignore[arg-type]
        llm=ExplodingDependency(),  # type: ignore[arg-type]
    )
    identity = Identity(OWNER_ID, "device-a", team_id=TEAM_ID)
    workspace = WorkspaceRecord(
        workspace_id="workspace-a",
        root_path=str(tmp_path / "project"),
        display_name="Project A",
    )
    event = ContextEvent(
        OWNER_ID,
        "explicit_refresh",
        "test",
        workspace_path=workspace.root_path,
        payload={
            "window_ref_id": "opaque-window-a",
            "raw_chat": "must-not-be-stored",
            "raw_text_included": True,
        },
    )

    result = route.run_event(event, identity, workspace, LocalPolicies())

    assert result["route_action"] == "register_progress_marker"
    assert result["runtime_summary"] == {
        "registered": 1,
        "llm_calls": 0,
        "central_calls": 0,
    }
    with route.store.transaction() as db:
        payload_json = db.execute(
            "SELECT payload_json FROM route_jobs"
        ).fetchone()[0]
    assert "must-not-be-stored" not in payload_json
    assert '"raw_text_included":false' in payload_json
