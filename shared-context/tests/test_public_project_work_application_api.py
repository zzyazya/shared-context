from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

from shared_context.central.generated_assets import CentralGeneratedAssetRepository
from shared_context.central.public_project_work import (
    PublicProjectWorkAuthorizationError,
    PublicProjectWorkService,
    PublicProjectWorkStaleError,
)
from shared_context.contracts.assist_public_work import (
    ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA,
)
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernedScopeProjector,
)
from shared_context.contracts.models import ProjectMaintainer, ProjectRecord
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.public_project_work import (
    PublicProjectWorkContractError,
)
from shared_context.contracts.utils import sha256_text
from shared_context.mcp.server import validate_mcp_tool_arguments
from shared_context.mcp.surface import CONSUMER_MCP_TOOL_NAMES
from shared_context.plugin.public_project_work_progress.models import (
    coerce_background_snapshot,
)
from shared_context.plugin.public_project_work_progress.route import (
    ProgressLLMRunBudget,
    PublicProjectWorkProgressRoute,
)
from shared_context.plugin.sidecar import LocalSidecar


PROJECT_ID = "共享上下文能力推荐插件"
MAINTAINER_ID = "gz1270"
TESTER_ID = "gz1271"
TEAM_ID = "team-a"


def principal(user_id: str) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        user_id=user_id,
        endpoint_id=f"endpoint-{user_id}",
        team_id=TEAM_ID,
        roles=(),
    )


class BoundProjectTeam:
    def __init__(
        self,
        service: PublicProjectWorkService,
        project: ProjectRecord,
        user_id: str,
    ) -> None:
        self.service = service
        self.project = project
        self.authenticated_principal = principal(user_id)
        self.commands: list[dict[str, Any]] = []

    def list_projects(self) -> list[ProjectRecord]:
        return [self.project]

    def public_project_work_context(
        self, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self.service.context(
            self.authenticated_principal,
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

    def _apply(
        self,
        command: dict[str, Any],
        handler: Callable[
            [AuthenticatedPrincipal, dict[str, Any]], dict[str, Any]
        ],
    ) -> dict[str, Any]:
        self.commands.append(dict(command))
        try:
            return handler(self.authenticated_principal, command)
        except PublicProjectWorkAuthorizationError as exc:
            return {"status": "request_rejected", "reason": str(exc)}

    def apply_public_project_work_catalog(
        self, command: dict[str, Any]
    ) -> dict[str, Any]:
        return self._apply(command, self.service.apply_catalog_transaction)

    def submit_public_project_work_contribution(
        self, command: dict[str, Any]
    ) -> dict[str, Any]:
        return self._apply(command, self.service.submit_contribution_command)

    def submit_public_project_work_verification(
        self, command: dict[str, Any]
    ) -> dict[str, Any]:
        return self._apply(command, self.service.submit_verification_command)

    def set_public_project_work_participation(
        self, command: dict[str, Any]
    ) -> dict[str, Any]:
        return self._apply(command, self.service.set_participation_command)


@pytest.fixture
def application_system(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    paths = ContextPaths(tmp_path / "central-local", tmp_path / "central-team")
    project = ProjectRecord(
        project_id=PROJECT_ID,
        display_name=PROJECT_ID,
        workspace_ids=["workspace-a"],
        governance_state="public",
        access_principals=[f"team:{TEAM_ID}"],
        maintainers=[ProjectMaintainer(MAINTAINER_ID)],
        member_user_ids=[MAINTAINER_ID, TESTER_ID],
        created_by=MAINTAINER_ID,
    )
    scope_directory = GovernedScopeDirectory(paths)
    GovernedScopeProjector(scope_directory).project_project_record(project)
    service = PublicProjectWorkService(
        paths,
        scope_directory=scope_directory,
        project_provider=lambda project_id: (
            project if project_id == PROJECT_ID else None
        ),
        generated_repository=CentralGeneratedAssetRepository(
            paths,
            scope_directory=scope_directory,
        ),
    )
    workspace_root = tmp_path / "真实中文项目"
    workspace_root.mkdir()

    def make_sidecar(user_id: str) -> tuple[LocalSidecar, BoundProjectTeam]:
        sidecar = LocalSidecar(
            tmp_path / f"sidecar-{user_id}",
            tmp_path / f"sidecar-team-{user_id}",
        )
        sidecar.state.register_identity(user_id, team_id=TEAM_ID)
        sidecar.state.enable_workspace(
            workspace_root,
            workspace_id="workspace-a",
        )
        team = BoundProjectTeam(service, project, user_id)
        sidecar.team = team  # type: ignore[assignment]
        monkeypatch.setattr(
            sidecar,
            "_register_owner_endpoint",
            lambda _identity: {"status": "ok"},
        )
        return sidecar, team

    maintainer_sidecar, maintainer_team = make_sidecar(MAINTAINER_ID)
    tester_sidecar, tester_team = make_sidecar(TESTER_ID)
    return {
        "paths": paths,
        "project": project,
        "service": service,
        "workspace_root": workspace_root,
        "maintainer_sidecar": maintainer_sidecar,
        "maintainer_team": maintainer_team,
        "tester_sidecar": tester_sidecar,
        "tester_team": tester_team,
    }


def full_demo_business_catalog() -> dict[str, list[dict[str, Any]]]:
    features: list[dict[str, Any]] = []
    work_packages: list[dict[str, Any]] = []
    package_number = 0
    for feature_number in range(1, 8):
        feature_ref = f"feature-{feature_number}"
        features.append(
            {
                "client_ref": feature_ref,
                "title": f"功能 {feature_number}",
                "goal_and_boundary": f"完整交付功能 {feature_number}。",
                "primary_owner_user_id": MAINTAINER_ID,
                "participant_user_ids": [MAINTAINER_ID, TESTER_ID],
                "coordinator_user_ids": [MAINTAINER_ID],
                "dependency_feature_refs": (
                    [f"feature-{feature_number - 1}"]
                    if feature_number > 1
                    else []
                ),
                "business_lifecycle": (
                    "active" if feature_number == 1 else "planned"
                ),
            }
        )
        previous_package_ref = ""
        count = 4 if feature_number == 1 else 3
        for local_number in range(1, count + 1):
            package_number += 1
            package_ref = f"work-package-{package_number}"
            work_packages.append(
                {
                    "client_ref": package_ref,
                    "parent_feature_ref": feature_ref,
                    "title": f"工作包 {feature_number}.{local_number}",
                    "goal_and_boundary": "完成开发、测试与验收闭环。",
                    "primary_owner_user_id": MAINTAINER_ID,
                    "contributor_user_ids": [MAINTAINER_ID],
                    "tester_user_ids": [TESTER_ID],
                    "acceptance_owner_user_ids": [TESTER_ID],
                    "dependency_work_package_refs": (
                        [previous_package_ref] if previous_package_ref else []
                    ),
                    "required": True,
                    "business_lifecycle": (
                        "active"
                        if feature_number == 1 and local_number == 1
                        else "planned"
                    ),
                }
            )
            previous_package_ref = package_ref
    assert len(features) == 7
    assert len(work_packages) == 22
    return {
        "feature_creates": features,
        "work_package_creates": work_packages,
    }


def test_sidecar_catalog_business_command_is_one_transaction_with_stable_ids(
    application_system: dict[str, Any],
) -> None:
    sidecar: LocalSidecar = application_system["maintainer_sidecar"]
    team: BoundProjectTeam = application_system["maintainer_team"]
    service: PublicProjectWorkService = application_system["service"]
    workspace_path = str(application_system["workspace_root"])
    business_catalog = full_demo_business_catalog()

    preview = sidecar.apply_public_project_work_catalog(
        workspace_path=workspace_path,
        expected_catalog_revision=0,
        confirmed_by_user=False,
        dry_run=True,
        **business_catalog,
    )
    assert preview["status"] == "no_op", preview
    assert preview["committed_revision"] == 0
    assert len(preview["created_or_updated_object_mappings"]) == 29
    assert service.store.current_catalog(PROJECT_ID)["catalog_revision"] == 0

    committed = sidecar.apply_public_project_work_catalog(
        workspace_path=workspace_path,
        expected_catalog_revision=0,
        confirmed_by_user=True,
        **business_catalog,
    )
    assert committed["status"] == "committed"
    assert committed["base_revision"] == 0
    assert committed["committed_revision"] == 1
    assert committed["created_or_updated_object_mappings"] == preview[
        "created_or_updated_object_mappings"
    ]
    catalog = service.store.current_catalog(PROJECT_ID)
    assert catalog["catalog_revision"] == 1
    assert len(catalog["features"]) == 7
    assert len(catalog["work_packages"]) == 22
    assert len(team.commands) == 2
    assert len(team.commands[0]["changes"]) == 29
    assert len(team.commands[1]["changes"]) == 29
    assert team.commands[0]["dry_run"] is True
    assert team.commands[1]["dry_run"] is False
    assert all(command["project_id"] == PROJECT_ID for command in team.commands)

    first_progress_page = sidecar.get_public_project_work_context(
        workspace_path=workspace_path,
        query="",
        filters={"owner_user_id": MAINTAINER_ID},
        limit=20,
    )
    assert first_progress_page["query_summary"]["matched_total"] == 29
    assert first_progress_page["page"]["returned_count"] == 20
    assert first_progress_page["page"]["has_more"] is True
    assert first_progress_page["page"]["next_cursor"] is not None
    assert "authorized_source_handle_count" not in first_progress_page
    assert all(
        "authorized_source_handle" not in item
        for item in first_progress_page["relevant_work_items"]
    )
    assert len(
        json.dumps(
            first_progress_page, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    ) < 64 * 1024

    generation = first_progress_page["query_view_generation"]
    current_index = service.projection.generation_db_path(generation)
    legacy_index = current_index.parent.parent / "index.sqlite3"
    current_index.replace(legacy_index)
    rebuilt = sidecar.get_public_project_work_context(
        workspace_path=workspace_path,
        query="",
        filters={"owner_user_id": MAINTAINER_ID},
        limit=20,
    )
    assert rebuilt["query_view_generation"] == generation
    assert rebuilt["query_summary"]["matched_total"] == 29
    assert current_index.is_file()
    assert not legacy_index.exists()

    replay = sidecar.apply_public_project_work_catalog(
        workspace_path=workspace_path,
        expected_catalog_revision=0,
        confirmed_by_user=True,
        **business_catalog,
    )
    assert replay == {**committed, "idempotent": True}
    assert service.store.current_catalog(PROJECT_ID)["catalog_revision"] == 1


def test_assist_conditional_query_returns_bounded_focus_closure(
    application_system: dict[str, Any],
) -> None:
    sidecar: LocalSidecar = application_system["maintainer_sidecar"]
    service: PublicProjectWorkService = application_system["service"]
    receipt = sidecar.apply_public_project_work_catalog(
        workspace_path=str(application_system["workspace_root"]),
        expected_catalog_revision=0,
        confirmed_by_user=True,
        **full_demo_business_catalog(),
    )
    work_package_id = next(
        item["work_package_id"]
        for item in receipt["created_or_updated_object_mappings"]
        if item["object_kind"] == "work_package"
    )

    first = service.query_assist_delta(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="this text is ignored for an explicit focus closure",
        max_total_items=3,
        result_extent="bounded",
        focus={
            "workstream_ids": [],
            "feature_ids": [],
            "work_package_ids": [work_package_id],
        },
        known_work_view_token=None,
        baseline_mode="establish",
    )

    assert first["status"] == "changed"
    assert len(first["relevant_work_items"]) <= 3
    assert first["relevant_work_items"][0]["work_package_id"] == work_package_id
    assert first["focus_closure"]["work_package_ids"] == [work_package_id]
    assert first["focus_closure"]["feature_ids"]

    second = service.query_assist_delta(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="query changes do not alter explicit focus mode",
        max_total_items=3,
        result_extent="bounded",
        focus={
            "workstream_ids": [],
            "feature_ids": [],
            "work_package_ids": [work_package_id],
        },
        known_work_view_token=first["work_view_token"],
        baseline_mode="recheck",
    )
    assert second["status"] == "not_modified"
    assert second["relevant_work_items"] == []


def test_assist_focus_v2_expands_workstream_feature_and_dependency_closures(
    application_system: dict[str, Any],
) -> None:
    sidecar: LocalSidecar = application_system["maintainer_sidecar"]
    service: PublicProjectWorkService = application_system["service"]
    receipt = sidecar.apply_public_project_work_catalog(
        workspace_path=str(application_system["workspace_root"]),
        expected_catalog_revision=0,
        confirmed_by_user=True,
        workstream_creates=[
            {
                "client_ref": "stream-focus",
                "title": "Focus stream",
                "goal_and_boundary": "Deliver the focused stream.",
                "business_lifecycle": "active",
            }
        ],
        feature_creates=[
            {
                "client_ref": "feature-main",
                "workstream_ref": "stream-focus",
                "title": "Main feature",
                "goal_and_boundary": "Deliver the main feature.",
                "primary_owner_user_id": MAINTAINER_ID,
                "participant_user_ids": [MAINTAINER_ID, TESTER_ID],
                "coordinator_user_ids": [MAINTAINER_ID],
                "dependency_feature_refs": [],
                "business_lifecycle": "active",
            },
            {
                "client_ref": "feature-dependency",
                "workstream_ref": "stream-focus",
                "title": "Dependency feature",
                "goal_and_boundary": "Provide a dependency.",
                "primary_owner_user_id": MAINTAINER_ID,
                "participant_user_ids": [MAINTAINER_ID, TESTER_ID],
                "coordinator_user_ids": [MAINTAINER_ID],
                "dependency_feature_refs": [],
                "business_lifecycle": "active",
            },
        ],
        work_package_creates=[
            {
                "client_ref": "wp-dependency",
                "parent_feature_ref": "feature-dependency",
                "title": "Dependency package",
                "goal_and_boundary": "Provide the dependency output.",
                "primary_owner_user_id": MAINTAINER_ID,
                "contributor_user_ids": [MAINTAINER_ID],
                "tester_user_ids": [TESTER_ID],
                "acceptance_owner_user_ids": [TESTER_ID],
                "dependency_work_package_refs": [],
                "required": True,
                "business_lifecycle": "active",
            },
            {
                "client_ref": "wp-main",
                "parent_feature_ref": "feature-main",
                "title": "Main package",
                "goal_and_boundary": "Consume the dependency output.",
                "primary_owner_user_id": MAINTAINER_ID,
                "contributor_user_ids": [MAINTAINER_ID],
                "tester_user_ids": [TESTER_ID],
                "acceptance_owner_user_ids": [TESTER_ID],
                "dependency_work_package_refs": ["wp-dependency"],
                "required": True,
                "business_lifecycle": "active",
            },
        ],
    )
    assert receipt["status"] == "committed"
    by_ref = {
        item["client_ref"]: item
        for item in receipt["created_or_updated_object_mappings"]
    }
    workstream_id = by_ref["stream-focus"]["workstream_id"]
    feature_id = by_ref["feature-main"]["feature_id"]
    main_package_id = by_ref["wp-main"]["work_package_id"]
    dependency_package_id = by_ref["wp-dependency"]["work_package_id"]

    stream_view = service.query_assist_delta(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="ignored explicit focus text",
        max_total_items=8,
        result_extent="bounded",
        focus={
            "workstream_ids": [workstream_id],
            "feature_ids": [],
            "work_package_ids": [],
        },
        known_work_view_token=None,
        baseline_mode="establish",
    )
    assert stream_view["schema_version"] == (
        ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA
    )
    assert stream_view["query_closure"] == {}
    assert stream_view["focus_closure"]["workstream_ids"] == [workstream_id]
    assert feature_id in stream_view["focus_closure"]["feature_ids"]
    assert main_package_id in stream_view["focus_closure"]["work_package_ids"]

    first_page = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        filters={"workstream_id": workstream_id},
        limit=2,
    )
    assert first_page["query_summary"]["matched_total"] == 4
    assert first_page["query_summary"]["object_kind_counts"] == {
        "feature": 2,
        "work_package": 2,
    }
    assert first_page["query_summary"]["workstream_count"] == 1
    assert first_page["query_summary"]["workstream_summaries"] == [
        {
            "workstream_id": workstream_id,
            "title": "Focus stream",
            "matched_object_count": 4,
            "feature_count": 2,
            "work_package_count": 2,
            "formal_done_work_package_count": 0,
            "implementation_reported_complete_count": 0,
            "verification_pending_after_completion_claim_count": 0,
        }
    ]
    assert first_page["page"]["returned_count"] == 2
    assert first_page["page"]["matched_total"] == 4
    assert first_page["page"]["has_more"] is True
    cursor = first_page["page"]["next_cursor"]
    assert cursor is not None

    second_page = service.context(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="",
        filters={"workstream_id": workstream_id},
        limit=2,
        cursor=cursor,
    )
    assert second_page["query_summary"] == first_page["query_summary"]
    assert second_page["page"]["returned_count"] == 2
    assert second_page["page"]["has_more"] is False
    assert second_page["page"]["next_cursor"] is None
    first_ids = {
        (item["object_kind"], item["feature_id"], item["work_package_id"])
        for item in first_page["relevant_work_items"]
    }
    second_ids = {
        (item["object_kind"], item["feature_id"], item["work_package_id"])
        for item in second_page["relevant_work_items"]
    }
    assert len(first_ids | second_ids) == 4
    assert first_ids.isdisjoint(second_ids)

    with pytest.raises(
        PublicProjectWorkStaleError,
        match="public_project_work_query_cursor_stale",
    ):
        service.context(
            principal(MAINTAINER_ID),
            PROJECT_ID,
            query="different query",
            filters={"workstream_id": workstream_id},
            limit=2,
            cursor=cursor,
        )
    with pytest.raises(
        PublicProjectWorkContractError,
        match="public_project_work_query_cursor_seal_invalid",
    ):
        service.context(
            principal(MAINTAINER_ID),
            PROJECT_ID,
            query="",
            filters={"workstream_id": workstream_id},
            limit=2,
            cursor={**cursor, "seal": "sha256:" + "0" * 64},
        )

    feature_view = service.query_assist_delta(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="also ignored",
        max_total_items=8,
        result_extent="bounded",
        focus={
            "workstream_ids": [],
            "feature_ids": [feature_id],
            "work_package_ids": [],
        },
        known_work_view_token=None,
        baseline_mode="establish",
    )
    assert feature_view["focus_closure"]["feature_ids"] == [feature_id]
    assert main_package_id in feature_view["focus_closure"]["work_package_ids"]
    assert dependency_package_id in feature_view["focus_closure"][
        "dependency_work_package_ids"
    ]

    same = service.query_assist_delta(
        principal(MAINTAINER_ID),
        PROJECT_ID,
        query="query text still ignored",
        max_total_items=8,
        result_extent="bounded",
        focus={
            "workstream_ids": [],
            "feature_ids": [feature_id],
            "work_package_ids": [],
        },
        known_work_view_token=feature_view["work_view_token"],
        baseline_mode="recheck",
    )
    assert same["status"] == "not_modified"
    assert same["relevant_work_items"] == []


def test_business_permissions_and_participation_preview_are_closed(
    application_system: dict[str, Any],
) -> None:
    maintainer: LocalSidecar = application_system["maintainer_sidecar"]
    tester: LocalSidecar = application_system["tester_sidecar"]
    workspace_path = str(application_system["workspace_root"])
    business_catalog = full_demo_business_catalog()
    catalog_receipt = maintainer.apply_public_project_work_catalog(
        workspace_path=workspace_path,
        expected_catalog_revision=0,
        confirmed_by_user=True,
        **business_catalog,
    )
    target = next(
        item["submission_target_selector"]
        for item in catalog_receipt["created_or_updated_object_mappings"]
        if item["object_kind"] == "work_package"
    )

    contribution = maintainer.submit_public_project_work_contribution(
        workspace_path=workspace_path,
        submission_target_selector=target,
        progress_delta="任务实现已完成。",
        next_actions=["进入测试与验收。"],
        completion_claim=True,
    )
    assert contribution["status"] == "committed"
    tester_contribution = tester.submit_public_project_work_contribution(
        workspace_path=workspace_path,
        submission_target_selector=target,
        progress_delta="不应以 tester 身份写普通开发进度。",
    )
    assert tester_contribution == {
        "status": "rejected",
        "reason": "public_project_work_contributor_role_not_authorized",
        "current_roles": ["acceptance_owner", "tester"],
    }

    passed_checks = [
        {
            "check_id": check_id,
            "result": "passed",
            "summary": "已通过。",
        }
        for check_id in (
            "implementation-complete",
            "tests-pass",
            "acceptance-confirmed",
        )
    ]
    maintainer_verification = maintainer.submit_public_project_work_verification(
        workspace_path=workspace_path,
        action="attest",
        submission_target_selector=target,
        expected_verification_revision=0,
        delivery_subject_selector={
            "subject_kind": "commit",
            "subject_id": "commit-demo-a",
            "subject_revision": "1",
            "subject_digest": sha256_text("commit-demo-a"),
            "source_system": "git",
        },
        check_results=passed_checks,
    )
    assert maintainer_verification["status"] == "request_rejected"
    assert maintainer_verification["reason"] == (
        "public_project_work_verification_role_not_authorized"
    )
    tester_verification = tester.submit_public_project_work_verification(
        workspace_path=workspace_path,
        action="attest",
        submission_target_selector=target,
        expected_verification_revision=0,
        delivery_subject_selector={
            "subject_kind": "commit",
            "subject_id": "commit-demo-a",
            "subject_revision": "1",
            "subject_digest": sha256_text("commit-demo-a"),
            "source_system": "git",
        },
        check_results=passed_checks,
    )
    assert tester_verification["status"] == "committed"

    preview = maintainer.set_public_project_work_participation(
        workspace_path=workspace_path,
        target_mode="background_contribution",
        allowed_attention_modes=["contribute"],
        dry_run=True,
    )
    assert preview["status"] == "preview"
    stale = maintainer.set_public_project_work_participation(
        workspace_path=workspace_path,
        target_mode="background_contribution",
        allowed_attention_modes=["verify"],
        dry_run=False,
        confirmed_by_user=True,
        participation_preview_selector=preview[
            "participation_preview_selector"
        ],
    )
    assert stale["status"] == "conflict"
    assert stale["reason"] == "participation_preview_stale"
    committed_participation = maintainer.set_public_project_work_participation(
        workspace_path=workspace_path,
        target_mode="background_contribution",
        allowed_attention_modes=["contribute"],
        dry_run=False,
        confirmed_by_user=True,
        participation_preview_selector=preview[
            "participation_preview_selector"
        ],
    )
    assert committed_participation["status"] == "committed"
    assert committed_participation["normalized_business_result"][
        "grant_revision"
    ] == 1
    replaying_old_preview = maintainer.set_public_project_work_participation(
        workspace_path=workspace_path,
        target_mode="background_contribution",
        allowed_attention_modes=["contribute"],
        dry_run=False,
        confirmed_by_user=True,
        participation_preview_selector=preview[
            "participation_preview_selector"
        ],
    )
    assert replaying_old_preview["status"] == "conflict"
    assert replaying_old_preview["reason"] == "participation_preview_stale"


def test_default_consumer_surface_closes_existing_work_package_write_handoff(
    application_system: dict[str, Any],
) -> None:
    enabled = set(CONSUMER_MCP_TOOL_NAMES)
    assert {
        "get_public_project_work_context_tool",
        "read_public_project_work_item_tool",
        "submit_public_project_work_contribution_tool",
        "submit_public_project_work_verification_tool",
    }.issubset(enabled)

    maintainer: LocalSidecar = application_system["maintainer_sidecar"]
    tester: LocalSidecar = application_system["tester_sidecar"]
    workspace_path = str(application_system["workspace_root"])
    catalog_receipt = maintainer.apply_public_project_work_catalog(
        workspace_path=workspace_path,
        expected_catalog_revision=0,
        confirmed_by_user=True,
        **full_demo_business_catalog(),
    )
    assert catalog_receipt["status"] == "committed"

    context = maintainer.get_public_project_work_context(
        workspace_path=workspace_path,
        query="工作包 1.1",
        limit=20,
    )
    queried_item = next(
        item
        for item in context["relevant_work_items"]
        if item["object_kind"] == "work_package"
        and item["compact"]["title"] == "工作包 1.1"
    )
    queried_target = dict(queried_item["submission_target_selector"])
    exact = maintainer.read_public_project_work_item(
        selector=queried_item["exact_selector"],
        workspace_path=workspace_path,
        operation="summary",
        query="",
    )
    assert exact["status"] == "readable_now"
    assert exact["submission_target_selector"] == queried_target
    assert exact["verification_revision"] == 0

    contribution_arguments = {
        "workspace_path": workspace_path,
        "submission_target_selector": queried_target,
        "progress_delta": "实现已完成，等待独立验证。",
        "next_actions": ["执行正式验证。"],
        "completion_claim": True,
    }
    validate_mcp_tool_arguments(
        "submit_public_project_work_contribution_tool",
        contribution_arguments,
    )
    contribution = maintainer.submit_public_project_work_contribution(
        **contribution_arguments
    )
    assert contribution["status"] == "committed"

    check_results = [
        {
            "check_id": check_id,
            "result": "passed",
            "summary": "已通过。",
        }
        for check_id in (
            "implementation-complete",
            "tests-pass",
            "acceptance-confirmed",
        )
    ]
    verification_arguments = {
        "workspace_path": workspace_path,
        "action": "attest",
        "submission_target_selector": exact[
            "submission_target_selector"
        ],
        "expected_verification_revision": exact["verification_revision"],
        "delivery_subject_selector": {
            "subject_kind": "commit",
            "subject_id": "consumer-surface-handoff",
            "subject_revision": "1",
            "subject_digest": sha256_text("consumer-surface-handoff"),
            "source_system": "git",
        },
        "check_results": check_results,
    }
    validate_mcp_tool_arguments(
        "submit_public_project_work_verification_tool",
        verification_arguments,
    )
    verification = tester.submit_public_project_work_verification(
        **verification_arguments
    )
    assert verification["status"] == "committed"


def test_listened_conversation_progress_reaches_owner_query_and_exact_note(
    application_system: dict[str, Any],
) -> None:
    """Exercise the production Route -> central merge -> owner read closure."""

    maintainer: LocalSidecar = application_system["maintainer_sidecar"]
    service: PublicProjectWorkService = application_system["service"]
    workspace_path = str(application_system["workspace_root"])
    catalog_receipt = maintainer.apply_public_project_work_catalog(
        workspace_path=workspace_path,
        expected_catalog_revision=0,
        confirmed_by_user=True,
        **full_demo_business_catalog(),
    )
    target_mapping = next(
        item
        for item in catalog_receipt["created_or_updated_object_mappings"]
        if item["object_kind"] == "work_package"
    )
    target = dict(target_mapping["submission_target_selector"])

    preview = maintainer.set_public_project_work_participation(
        workspace_path=workspace_path,
        target_mode="background_contribution",
        allowed_attention_modes=["contribute"],
        dry_run=True,
    )
    participation = maintainer.set_public_project_work_participation(
        workspace_path=workspace_path,
        target_mode="background_contribution",
        allowed_attention_modes=["contribute"],
        dry_run=False,
        confirmed_by_user=True,
        participation_preview_selector=preview[
            "participation_preview_selector"
        ],
    )
    assert participation["status"] == "committed"

    class DirectBackgroundPort:
        def fetch_background_snapshot(self, **_kwargs: Any) -> dict[str, Any]:
            return service.fetch_background_snapshot(
                principal(MAINTAINER_ID), PROJECT_ID
            )

        def submit_catalog_proposal(
            self, proposal: dict[str, Any]
        ) -> dict[str, Any]:
            return service.submit_catalog_proposal(
                principal(MAINTAINER_ID), proposal
            )

        def submit_work_package_contribution(
            self, observation: dict[str, Any]
        ) -> dict[str, Any]:
            return service.submit_work_package_contribution(
                principal(MAINTAINER_ID), observation
            )

        def get_submission_receipt(
            self,
            *,
            project_id: str,
            message_id: str,
            payload_hash: str,
        ) -> dict[str, Any]:
            return service.get_submission_receipt(
                principal(MAINTAINER_ID),
                project_id,
                message_id,
                payload_hash,
            )

    owner_request = (
        "继续完成工作包 1.1，并在完成后汇报实现、测试、阻塞和下一步。"
    )
    agent_report = (
        "工作包 1.1 的任务路由字段校验与非法缓存重抽已经实现，"
        "任务路由专项 249 项测试全部通过。当前阶段是 verification。"
        "真实运行态验收尚未完成，阻塞在 MCP 服务尚未重启；"
        "下一步重启服务，再由负责人查询中央任务进度并验收。"
    )
    occurred_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    projection_digest = sha256_text(owner_request + "\n" + agent_report)
    projection = {
        "processing_unit_id": "real-progress-processing-unit",
        "lease_token": "real-progress-lease",
        "source_ref_id": "real-gz1270-conversation-window",
        "cursor_range": "101:102",
        "projection_digest": projection_digest,
        "occurred_at": occurred_at,
        "text": owner_request,
        "coverage": {
            "work_package_affinity_ids": [target["work_package_id"]],
        },
        "projected_messages": [
            {
                "cursor": 101,
                "role": "user",
                "text": owner_request,
                "content_hash": sha256_text(owner_request),
                "timestamp": occurred_at,
                "evidence_role": "owner_statement",
            },
            {
                "cursor": 102,
                "role": "assistant",
                "text": agent_report,
                "content_hash": sha256_text(agent_report),
                "timestamp": occurred_at,
                "evidence_role": "agent_progress_report",
            }
        ],
    }

    class OneProjectionRuntime:
        def __init__(self) -> None:
            self.committed_receipts: list[dict[str, Any]] = []

        def due_projection_work(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "status": "due",
                "due_count": 1,
                "pending_count": 1,
                "next_due_at_epoch": 0,
            }

        def claim_projection_batch(
            self, **_kwargs: Any
        ) -> list[dict[str, Any]]:
            return [dict(projection)]

        def projection_batch_lease(
            self, _batch: list[dict[str, Any]], **_kwargs: Any
        ) -> Any:
            return nullcontext(lambda: None)

        def validate_claimed_projection(
            self, claimed: dict[str, Any], **_kwargs: Any
        ) -> None:
            assert claimed["projection_digest"] == projection_digest

        def commit_processing_unit(
            self, *, target_receipts: list[dict[str, Any]], **_kwargs: Any
        ) -> None:
            self.committed_receipts = list(target_receipts)

    class DeterministicProgressLLM:
        def __init__(self) -> None:
            self.work_material = ""
            self.agent_evidence_ref = ""

        def extract_catalog_proposals(self, **_kwargs: Any) -> list[Any]:
            return []

        def extract_work_package_contributions(
            self,
            *,
            material: dict[str, Any],
            attention_candidates: list[dict[str, Any]],
        ) -> list[dict[str, Any]]:
            assert any(
                item["work_package_id"] == target["work_package_id"]
                for item in attention_candidates
            )
            agent_message = next(
                item
                for item in material["projected_messages"]
                if item["evidence_role"] == "agent_progress_report"
            )
            self.work_material = str(agent_message["text"])
            self.agent_evidence_ref = str(agent_message["evidence_ref"])
            return [
                {
                    "matched_feature_id": target["feature_id"],
                    "matched_work_package_id": target["work_package_id"],
                    "observed_stage": "verification",
                    "understanding_delta": (
                        "任务路由必须把真实开发记录转成可治理的任务进度。"
                    ),
                    "approach_delta": (
                        "对 Catalog 输出做字段白名单校验，并在最终业务对象"
                        "验证失败时丢弃非法 LLM shard 后重新抽取。"
                    ),
                    "execution_plan_delta": (
                        "先完成代码与专项测试，再重启服务做真实运行态验收。"
                    ),
                    "progress_delta": (
                        "字段校验和非法缓存重抽已经实现；任务路由专项 249 项"
                        "测试全部通过。"
                    ),
                    "blocker_delta": "MCP 服务尚未重启，真实运行态验收未完成。",
                    "next_action_delta": (
                        "重启服务，并由负责人查询中央任务进度后完成验收。"
                    ),
                    "completion_claim": True,
                    "verification_claim": "",
                    "evidence_ref_ids": [self.agent_evidence_ref],
                    "promotion_kind": "stay_in_note",
                    "promotion_title": "",
                    "promotion_goal_and_boundary": "",
                    "risk_flags": [],
                }
            ]

    port = DirectBackgroundPort()
    runtime = OneProjectionRuntime()
    llm = DeterministicProgressLLM()
    identity = maintainer.state.get_identity()
    workspace = maintainer.state.find_workspace(
        workspace_path=Path(workspace_path), exact=True
    )
    assert identity is not None
    assert workspace is not None
    snapshot = coerce_background_snapshot(
        port.fetch_background_snapshot(workspace=workspace)
    )
    listened_item = next(
        item
        for item in snapshot.hot_attention
        if item.work_package_id == target["work_package_id"]
    )
    assert "contribute" in listened_item.attention_modes
    assert "primary_owner" in listened_item.participant_roles

    route = PublicProjectWorkProgressRoute(
        maintainer.state,
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=port,  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    route.store.apply_snapshot(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        snapshot=snapshot,
        active_work_package_ids=[target["work_package_id"]],
    )
    extracted = route._drain_projections(
        identity,
        workspace,
        snapshot,
        reactivation_boundaries={},
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )
    assert extracted["status"] == "ok", extracted
    assert len(extracted["processed"]) == 1
    assert runtime.committed_receipts
    assert "专项 249 项测试全部通过" in llm.work_material

    submitted = route._drain_outbox(
        identity,
        workspace,
        snapshot,
        policies=maintainer.state.get_policies(),
        execution_guard=lambda: None,
    )
    assert submitted["claimed"] == 1, submitted
    assert len(submitted["terminal"]) == 1
    assert submitted["terminal"][0]["terminal_status"] == "accepted"

    merged = service.process_pending(limit=20)
    assert merged["status"] == "ok", merged
    assert merged["merge_units"]["completed"] == 1

    owner_context = maintainer.get_public_project_work_context(
        workspace_path=workspace_path,
        query="工作包 1.1",
        limit=20,
    )
    assert owner_context["status"] == "ok", owner_context
    owner_item = next(
        item
        for item in owner_context["relevant_work_items"]
        if item["object_kind"] == "work_package"
        and item["work_package_id"] == target["work_package_id"]
    )
    assert owner_item["status"] == "blocked"
    assert owner_item["exact_selector"]["note_revision"] >= 1
    assert owner_item["compact"]["progress_provenance"] == {
        "kind": "agent_reported",
        "agent_reported_current_heads": 1,
        "member_reported_current_heads": 0,
        "agent_completion_unverified": True,
    }
    assert owner_item["compact"]["delivery_state"] == {
        "formal_status": "blocked",
        "implementation_status": "blocked",
        "implementation_reported_complete": True,
        "completion_claim_provenance": "agent_reported_unverified",
        "verification_status": "missing",
        "catalog_stage_id": "planning",
        "observed_stage_ids": ["verification"],
        "blocked_reason_types": ["reported_blocker"],
        "blocking_dependency_ids": [],
        "has_progress_observation": True,
        "has_reported_blocker": True,
        "declared_dependencies": [],
        "blocking_dependencies": [],
    }
    assert "字段校验和非法缓存重抽已经实现" in owner_item["compact"][
        "latest_progress"
    ]
    assert "MCP 服务尚未重启" in owner_item["compact"]["current_blocker"]
    assert "由负责人查询中央任务进度" in owner_item["compact"][
        "next_action"
    ]
    assert owner_context["query_summary"]["work_package_progress_counts"][
        "implementation_reported_complete"
    ] == 1
    assert owner_context["query_summary"]["work_package_progress_counts"][
        "verification_pending_after_completion_claim"
    ] == 1
    feature_summary = owner_context["query_summary"]["feature_summaries"][0]
    completed_items = feature_summary["notable_work_packages"][
        "implementation_reported_complete"
    ]
    assert [item["work_package_id"] for item in completed_items] == [
        target["work_package_id"]
    ]
    assert "字段校验和非法缓存重抽已经实现" in completed_items[0][
        "latest_progress"
    ]
    assert feature_summary["notable_work_packages"]["reported_blocker"][0][
        "current_blocker"
    ] == "MCP 服务尚未重启，真实运行态验收未完成。"
    assert owner_context["query_summary"]["observation_coverage"]["covers"] == (
        "central_accepted_route4_facts"
    )
    assert owner_context["query_summary"]["observation_coverage"][
        "current_active_windows_fully_observed"
    ] == "unknown"
    assert owner_context["status_semantics"][
        "missing_verification_does_not_mean_not_implemented"
    ] is True
    assert owner_context["page"]["matched_total"] >= 1
    assert "authorized_source_handle_count" not in owner_context

    exact_note = maintainer.read_public_project_work_item(
        selector=owner_item["exact_selector"],
        workspace_path=workspace_path,
        operation="summary",
        query="",
    )
    assert exact_note["status"] == "readable_now", exact_note
    note = exact_note["content"]
    assert "字段校验和非法缓存重抽已经实现" in note
    assert "MCP 服务尚未重启" in note
    assert "由负责人查询中央任务进度后完成验收" in note
    assert "Progress provenance: `agent_reported`" in note
    assert "agent_reported_unverified" in note
    assert "agent_reported_progress" in note
