from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

import pytest

from shared_context.central.generated_assets import CentralGeneratedAssetRepository
from shared_context.central.http_server import (
    require_closed_public_project_work_http_payload,
)
from shared_context.central.public_project_work import (
    PublicProjectWorkContractError,
    PublicProjectWorkService,
)
from shared_context.contracts.assist_public_work import (
    PUBLIC_WORK_EMPTY_PREFIX_DIGEST,
    public_work_consumed_prefix_digest,
    public_work_focus_digest,
)
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernedScopeProjector,
)
from shared_context.contracts.models import ProjectMaintainer, ProjectRecord
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.assist_runtime.domain.work_view_token import WorkViewToken
from shared_context.plugin.assist_runtime.ports.consumption import (
    CallableProgressQueryPort,
    ProgressDeltaRequest,
)
from shared_context.plugin.central_client import HttpTeamBrokerClient
from shared_context.plugin.sidecar import LocalSidecar


PROJECT_ID = "共享上下文能力推荐插件"
USER_ID = "gz1270"
TEAM_ID = "team-a"


def _seal_query_closure(value: Mapping[str, Any]) -> dict[str, Any]:
    closure = dict(value)
    closure.pop("proof_digest", None)
    closure["proof_digest"] = sha256_text(
        json.dumps(
            closure,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return closure


def _service(tmp_path: Path) -> tuple[PublicProjectWorkService, AuthenticatedPrincipal]:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    project = ProjectRecord(
        project_id=PROJECT_ID,
        display_name=PROJECT_ID,
        workspace_ids=["workspace-a"],
        governance_state="public",
        access_principals=[f"team:{TEAM_ID}"],
        maintainers=[ProjectMaintainer(USER_ID)],
        member_user_ids=[USER_ID],
        created_by=USER_ID,
    )
    scopes = GovernedScopeDirectory(paths)
    GovernedScopeProjector(scopes).project_project_record(project)
    service = PublicProjectWorkService(
        paths,
        scope_directory=scopes,
        project_provider=lambda project_id: project if project_id == PROJECT_ID else None,
        generated_repository=CentralGeneratedAssetRepository(
            paths,
            scope_directory=scopes,
        ),
    )
    principal = AuthenticatedPrincipal(
        user_id=USER_ID,
        endpoint_id="endpoint-gz1270",
        team_id=TEAM_ID,
    )
    return service, principal


def test_central_conditional_query_fast_path_does_not_materialize_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, principal = _service(tmp_path)
    first = service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="当前工作",
        max_total_items=8,
        result_extent="bounded",
        focus={"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        known_work_view_token=None,
        baseline_mode="establish",
    )

    assert first["status"] == "changed"
    assert first["schema_version"] == (
        "assist_public_project_work_delta_response.v5"
    )
    assert first["query_closure"] == {}
    assert first["coverage"] == {
        "complete": True,
        "reasons": [],
        "page_offset": 0,
        "total_items": 0,
        "consumed_prefix_digest": PUBLIC_WORK_EMPTY_PREFIX_DIGEST,
        "next_continuation": None,
        "continuation_reset": False,
    }
    assert first["work_view_token"]["project_id"] == PROJECT_ID
    assert first["work_view_token"]["focus_digest"] == public_work_focus_digest(
        query="当前工作",
        max_total_items=8,
        result_extent="bounded",
        focus={
            "workstream_ids": (),
            "feature_ids": (),
            "work_package_ids": (),
        },
        analysis_kind="none",
    )
    assert first["pending"]["projection"] is False

    def forbidden_projection_query(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("matching conditional token must not query projection")

    monkeypatch.setattr(service.projection, "query", forbidden_projection_query)
    second = service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="当前工作",
        max_total_items=8,
        result_extent="bounded",
        focus={"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        known_work_view_token=first["work_view_token"],
        baseline_mode="recheck",
    )

    assert second["status"] == "not_modified"
    assert second["work_view_token"] == first["work_view_token"]
    assert second["relevant_work_items"] == []


def test_central_recheck_rejects_scope_mismatch_before_materialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, principal = _service(tmp_path)
    first = service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="当前工作",
        max_total_items=8,
        result_extent="bounded",
        focus={"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        known_work_view_token=None,
        baseline_mode="establish",
    )

    def forbidden_materialization(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError(
            "scope mismatch must fail before projection or Work item materialization"
        )

    monkeypatch.setattr(service.projection, "query", forbidden_materialization)
    monkeypatch.setattr(service, "context", forbidden_materialization)

    with pytest.raises(
        PublicProjectWorkContractError,
        match="assist_public_project_work_delta_recheck_scope_mismatch",
    ):
        service.query_assist_delta(
            principal,
            PROJECT_ID,
            query="另一个查询范围",
            max_total_items=8,
            result_extent="bounded",
            focus={
                "workstream_ids": [],
                "feature_ids": [],
                "work_package_ids": [],
            },
            known_work_view_token=first["work_view_token"],
            baseline_mode="recheck",
        )


def test_conditional_query_refreshes_token_with_explicit_pending_freshness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, principal = _service(tmp_path)
    first = service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="",
        max_total_items=4,
        result_extent="bounded",
        focus={"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        known_work_view_token=None,
        baseline_mode="establish",
    )
    with service.store.transaction() as db:
        db.execute(
            """UPDATE project_state
               SET source_generation=source_generation+1
               WHERE project_id=?""",
            (PROJECT_ID,),
        )
    monkeypatch.setattr(service, "_process_projection_once", lambda: None)

    pending = service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="",
        max_total_items=4,
        result_extent="bounded",
        focus={"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        known_work_view_token=first["work_view_token"],
        baseline_mode="recheck",
    )

    assert pending["status"] == "changed"
    assert pending["freshness"] == "pending"
    assert pending["reason"] == "projection_pending"
    assert pending["pending"]["projection"] is True
    assert pending["work_view_token"]["source_generation"] == (
        first["work_view_token"]["source_generation"] + 1
    )
    assert pending["work_view_token"]["query_view_generation"] == (
        first["work_view_token"]["query_view_generation"]
    )
    assert all(
        item["freshness"] == "pending_merge"
        for item in pending["relevant_work_items"]
    )


def test_progress_port_accepts_central_priority_entry_closure(
    tmp_path: Path,
) -> None:
    service, authenticated = _service(tmp_path)

    def delta_callback(**payload: Any) -> Mapping[str, Any]:
        return service.query_assist_delta(
            authenticated,
            PROJECT_ID,
            query=str(payload["query"]),
            max_total_items=int(payload["max_total_items"]),
            result_extent=str(payload["result_extent"]),
            focus={
                "workstream_ids": list(payload["focus_workstream_ids"]),
                "feature_ids": list(payload["focus_feature_ids"]),
                "work_package_ids": list(payload["focus_work_package_ids"]),
            },
            known_work_view_token=payload["known_work_view_token"],
            page_size=int(payload["page_size"]),
            continuation=payload["continuation"],
            analysis_kind=str(payload["analysis_kind"]),
            baseline_mode=str(payload["baseline_mode"]),
        )

    result = CallableProgressQueryPort(
        delta_callback,
        lambda **_kwargs: {},
    ).query_delta(
        ProgressDeltaRequest(
            workspace_path="D:/workspace",
            query="",
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=(),
            known_work_view_token=None,
            max_total_items=3,
            result_extent="bounded",
            baseline_mode="establish",
            analysis_kind="priority_entry",
        )
    )

    assert result.status == "changed"
    assert result.query_closure["schema"] == "public_work_query_closure.v2"
    assert result.query_closure["analysis_kind"] == "priority_entry"
    assert result.query_closure["coverage_complete"] is True
    assert result.query_closure["answer_ready"] is False
    assert result.query_closure["total_work_packages"] == 0


@pytest.mark.parametrize(
    "fallback_item",
    (
        {
            "object_kind": "work_package",
            "work_package_id": "wp-unrelated-fallback",
        },
        {"work_package_id": "wp-unrelated-fallback"},
        {
            "object_kind": "feature",
            "work_package_id": "wp-unrelated-fallback",
        },
    ),
)
def test_progress_port_rejects_priority_entry_fallback_outside_root_set(
    tmp_path: Path,
    fallback_item: dict[str, str],
) -> None:
    service, authenticated = _service(tmp_path)

    def delta_callback(**payload: Any) -> Mapping[str, Any]:
        result = service.query_assist_delta(
            authenticated,
            PROJECT_ID,
            query=str(payload["query"]),
            max_total_items=int(payload["max_total_items"]),
            result_extent=str(payload["result_extent"]),
            focus={
                "workstream_ids": list(payload["focus_workstream_ids"]),
                "feature_ids": list(payload["focus_feature_ids"]),
                "work_package_ids": list(payload["focus_work_package_ids"]),
            },
            known_work_view_token=payload["known_work_view_token"],
            page_size=int(payload["page_size"]),
            continuation=payload["continuation"],
            analysis_kind=str(payload["analysis_kind"]),
            baseline_mode=str(payload["baseline_mode"]),
        )
        return {
            **result,
            "relevant_work_items": [fallback_item],
        }

    result = CallableProgressQueryPort(
        delta_callback,
        lambda **_kwargs: {},
    ).query_delta(
        ProgressDeltaRequest(
            workspace_path="D:/workspace",
            query="",
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=(),
            known_work_view_token=None,
            max_total_items=3,
            result_extent="bounded",
            baseline_mode="establish",
            analysis_kind="priority_entry",
        )
    )

    assert result.status == "invalid_response"
    assert result.reason == (
        "assist_public_work_priority_entry_items_inconsistent"
    )
    assert result.relevant_items == ()


@pytest.mark.parametrize(
    "mutation",
    (
        "incomplete_unique_entry",
        "malformed_successor",
        "duplicate_roots",
        "root_has_blocking_dependency",
        "successor_dependency_outside_declared",
        "unknown_status",
        "unknown_verification",
        "passed_without_done",
        "done_successor_with_blocker",
        "status_count_mismatch",
    ),
)
def test_progress_port_rejects_internally_inconsistent_priority_closure(
    tmp_path: Path,
    mutation: str,
) -> None:
    service, authenticated = _service(tmp_path)

    def delta_callback(**payload: Any) -> Mapping[str, Any]:
        result = service.query_assist_delta(
            authenticated,
            PROJECT_ID,
            query=str(payload["query"]),
            max_total_items=int(payload["max_total_items"]),
            result_extent=str(payload["result_extent"]),
            focus={
                "workstream_ids": list(payload["focus_workstream_ids"]),
                "feature_ids": list(payload["focus_feature_ids"]),
                "work_package_ids": list(payload["focus_work_package_ids"]),
            },
            known_work_view_token=payload["known_work_view_token"],
            page_size=int(payload["page_size"]),
            continuation=payload["continuation"],
            analysis_kind=str(payload["analysis_kind"]),
            baseline_mode=str(payload["baseline_mode"]),
        )
        closure = dict(result["query_closure"])
        relevant_items: list[dict[str, str]] = []
        if mutation == "duplicate_roots":
            closure.update(
                {
                    "answer_ready": False,
                    "total_work_packages": 2,
                    "unfinished_work_packages": 2,
                    "formal_status_counts": {"blocked": 2},
                    "dependency_root_count": 2,
                    "dependency_root_ids": ["wp_root", "wp_root"],
                    "unique_entry": {},
                    "direct_successors": [],
                }
            )
        else:
            unique_entry: dict[str, Any] = {
                "work_package_id": "wp_root",
                "title": "Root",
                "status": "in_progress",
                "goal_summary": "Define the root model.",
                "declared_dependency_ids": [],
                "current_blocking_dependency_ids": [],
                "verification_status": "missing",
            }
            successors: list[dict[str, Any]] = []
            if mutation == "incomplete_unique_entry":
                unique_entry = {"work_package_id": "wp_root"}
            elif mutation in {
                "malformed_successor",
                "successor_dependency_outside_declared",
                "done_successor_with_blocker",
            }:
                successors = [
                    {
                        "work_package_id": "wp_next",
                        "title": "Next",
                        "status": (
                            "done"
                            if mutation == "done_successor_with_blocker"
                            else "blocked"
                        ),
                        "business_lifecycle": "active",
                        "declared_dependency_ids": ["wp_root"],
                        "current_blocking_dependency_ids": (
                            ["wp_root", "wp_ghost"]
                            if mutation
                            == "successor_dependency_outside_declared"
                            else ["wp_root"]
                        ),
                        "remaining_blocking_dependency_ids_after_entry": (
                            ["wp_ghost"]
                            if mutation
                            == "successor_dependency_outside_declared"
                            else []
                        ),
                        "has_reported_blocker": False,
                        "dependency_gate_cleared_after_entry": (
                            "yes"
                            if mutation == "malformed_successor"
                            else mutation
                            != "successor_dependency_outside_declared"
                        ),
                        "becomes_actionable_after_entry": (
                            mutation
                            not in {
                                "successor_dependency_outside_declared",
                                "done_successor_with_blocker",
                            }
                        ),
                        "actionability_after_entry": (
                            "remaining_dependencies"
                            if mutation
                            == "successor_dependency_outside_declared"
                            else "already_done"
                            if mutation == "done_successor_with_blocker"
                            else "actionable"
                        ),
                    }
                ]
            elif mutation == "root_has_blocking_dependency":
                unique_entry["declared_dependency_ids"] = ["wp_dep"]
                unique_entry["current_blocking_dependency_ids"] = [
                    "wp_dep"
                ]
            elif mutation == "unknown_status":
                unique_entry["status"] = "mystery"
            elif mutation == "unknown_verification":
                unique_entry["verification_status"] = "mystery"
            elif mutation == "passed_without_done":
                unique_entry["verification_status"] = "passed"
            closure.update(
                {
                    "answer_ready": True,
                    "total_work_packages": 1,
                    "unfinished_work_packages": 1,
                    "formal_status_counts": (
                        {"blocked": 1}
                        if mutation == "status_count_mismatch"
                        else {"in_progress": 1}
                    ),
                    "dependency_root_count": 1,
                    "dependency_root_ids": ["wp_root"],
                    "unique_entry": unique_entry,
                    "direct_successors": successors,
                }
            )
            relevant_items = [
                {
                    "object_kind": "work_package",
                    "work_package_id": "wp_root",
                }
            ]
        closure = _seal_query_closure(closure)
        return {
            **result,
            "query_closure": closure,
            "relevant_work_items": relevant_items,
        }

    result = CallableProgressQueryPort(
        delta_callback,
        lambda **_kwargs: {},
    ).query_delta(
        ProgressDeltaRequest(
            workspace_path="D:/workspace",
            query="",
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=(),
            known_work_view_token=None,
            max_total_items=3,
            result_extent="bounded",
            baseline_mode="establish",
            analysis_kind="priority_entry",
        )
    )

    assert result.status == "invalid_response"
    assert result.reason == "assist_public_work_query_closure_invalid"
    assert result.relevant_items == ()


@pytest.mark.parametrize(
    "mutation",
    (
        "catalog_revision",
        "query_view_generation",
        "proof_content",
        "coverage_mismatch",
    ),
)
def test_progress_port_rejects_priority_closure_from_another_snapshot(
    tmp_path: Path,
    mutation: str,
) -> None:
    service, authenticated = _service(tmp_path)

    def delta_callback(**payload: Any) -> Mapping[str, Any]:
        result = service.query_assist_delta(
            authenticated,
            PROJECT_ID,
            query=str(payload["query"]),
            max_total_items=int(payload["max_total_items"]),
            result_extent=str(payload["result_extent"]),
            focus={
                "workstream_ids": list(payload["focus_workstream_ids"]),
                "feature_ids": list(payload["focus_feature_ids"]),
                "work_package_ids": list(payload["focus_work_package_ids"]),
            },
            known_work_view_token=payload["known_work_view_token"],
            page_size=int(payload["page_size"]),
            continuation=payload["continuation"],
            analysis_kind=str(payload["analysis_kind"]),
            baseline_mode=str(payload["baseline_mode"]),
        )
        closure = dict(result["query_closure"])
        coverage = dict(result["coverage"])
        if mutation == "proof_content":
            closure["reasons"] = ["tampered_after_seal"]
        elif mutation == "coverage_mismatch":
            coverage["complete"] = False
            coverage["reasons"] = ["priority_entry_state_missing"]
        else:
            closure[mutation] = int(closure[mutation]) + 1
            closure = _seal_query_closure(closure)
        return {
            **result,
            "query_closure": closure,
            "coverage": coverage,
        }

    result = CallableProgressQueryPort(
        delta_callback,
        lambda **_kwargs: {},
    ).query_delta(
        ProgressDeltaRequest(
            workspace_path="D:/workspace",
            query="",
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=(),
            known_work_view_token=None,
            max_total_items=3,
            result_extent="bounded",
            baseline_mode="establish",
            analysis_kind="priority_entry",
        )
    )

    assert result.status == "invalid_response"
    assert result.reason == (
        "assist_public_work_delta_fence_invalid"
        if mutation == "coverage_mismatch"
        else "assist_public_work_query_closure_invalid"
    )


def test_progress_port_preserves_known_missing_state_as_partial_coverage(
    tmp_path: Path,
) -> None:
    service, authenticated = _service(tmp_path)

    def delta_callback(**payload: Any) -> Mapping[str, Any]:
        result = service.query_assist_delta(
            authenticated,
            PROJECT_ID,
            query=str(payload["query"]),
            max_total_items=int(payload["max_total_items"]),
            result_extent=str(payload["result_extent"]),
            focus={
                "workstream_ids": list(payload["focus_workstream_ids"]),
                "feature_ids": list(payload["focus_feature_ids"]),
                "work_package_ids": list(payload["focus_work_package_ids"]),
            },
            known_work_view_token=payload["known_work_view_token"],
            page_size=int(payload["page_size"]),
            continuation=payload["continuation"],
            analysis_kind=str(payload["analysis_kind"]),
            baseline_mode=str(payload["baseline_mode"]),
        )
        closure = dict(result["query_closure"])
        closure.update(
            {
                "coverage_complete": False,
                "answer_ready": False,
                "total_work_packages": 1,
                "unfinished_work_packages": 1,
                "formal_status_counts": {"missing": 1},
                "dependency_root_count": 0,
                "dependency_root_ids": [],
                "unique_entry": {},
                "direct_successors": [],
                "reasons": ["work_package_state_missing"],
            }
        )
        coverage = dict(result["coverage"])
        coverage.update(
            {
                "complete": False,
                "reasons": ["priority_entry_state_missing"],
            }
        )
        return {
            **result,
            "query_closure": _seal_query_closure(closure),
            "coverage": coverage,
        }

    result = CallableProgressQueryPort(
        delta_callback,
        lambda **_kwargs: {},
    ).query_delta(
        ProgressDeltaRequest(
            workspace_path="D:/workspace",
            query="",
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=(),
            known_work_view_token=None,
            max_total_items=3,
            result_extent="bounded",
            baseline_mode="establish",
            analysis_kind="priority_entry",
        )
    )

    assert result.status == "changed"
    assert result.coverage_complete is False
    assert result.query_closure["coverage_complete"] is False


@pytest.mark.parametrize(
    "mutation",
    (
        "wrong_project",
        "wrong_work_package",
        "wrong_catalog_revision",
        "wrong_query_view_generation",
        "wrong_acl_version",
        "wrong_lifecycle_epoch",
        "missing_selector",
        "incomplete_selector",
        "duplicate_item",
        "valid",
        "valid_blocked_root",
    ),
)
def test_progress_port_binds_unique_entry_to_its_exact_selector(
    tmp_path: Path,
    mutation: str,
) -> None:
    service, authenticated = _service(tmp_path)

    def delta_callback(**payload: Any) -> Mapping[str, Any]:
        result = service.query_assist_delta(
            authenticated,
            PROJECT_ID,
            query=str(payload["query"]),
            max_total_items=int(payload["max_total_items"]),
            result_extent=str(payload["result_extent"]),
            focus={
                "workstream_ids": list(payload["focus_workstream_ids"]),
                "feature_ids": list(payload["focus_feature_ids"]),
                "work_package_ids": list(payload["focus_work_package_ids"]),
            },
            known_work_view_token=payload["known_work_view_token"],
            page_size=int(payload["page_size"]),
            continuation=payload["continuation"],
            analysis_kind=str(payload["analysis_kind"]),
            baseline_mode=str(payload["baseline_mode"]),
        )
        token = dict(result["work_view_token"])
        closure = dict(result["query_closure"])
        closure.update(
            {
                "answer_ready": True,
                "total_work_packages": 1,
                "unfinished_work_packages": 1,
                "formal_status_counts": {"in_progress": 1},
                "dependency_root_count": 1,
                "dependency_root_ids": ["wp_root"],
                "unique_entry": {
                    "work_package_id": "wp_root",
                    "title": "Root",
                    "status": "in_progress",
                    "goal_summary": "Define the root model.",
                    "declared_dependency_ids": [],
                    "current_blocking_dependency_ids": [],
                    "verification_status": "missing",
                },
                "direct_successors": [],
                "reasons": [],
            }
        )
        if mutation == "valid_blocked_root":
            closure["formal_status_counts"] = {"blocked": 1}
            closure["unique_entry"] = {
                **dict(closure["unique_entry"]),
                "status": "blocked",
            }
        closure = _seal_query_closure(closure)
        selector: dict[str, Any] = {
            "selector_version": "public_project_work_selector.v1",
            "object_kind": "work_package",
            "project_id": token["project_id"],
            "governed_scope_ref": "governed:project:test",
            "acl_version": token["acl_version"],
            "lifecycle_epoch": token["scope_lifecycle_epoch"],
            "work_package_id": "wp_root",
            "catalog_revision": token["catalog_revision"],
            "feature_id": "feature_root",
            "note_canonical_resource_id": "",
            "note_revision": 0,
            "note_content_hash": "",
            "feature_progress_revision": 0,
            "input_note_revision_set_digest": "",
            "object_read_digest": sha256_text("wp_root_read"),
            "query_view_generation": token["query_view_generation"],
        }
        if mutation == "wrong_project":
            selector["project_id"] = "another_project"
        elif mutation == "wrong_work_package":
            selector["work_package_id"] = "wp_other"
        elif mutation == "wrong_catalog_revision":
            selector["catalog_revision"] = int(
                token["catalog_revision"]
            ) + 1
        elif mutation == "wrong_query_view_generation":
            selector["query_view_generation"] = int(
                token["query_view_generation"]
            ) + 1
        elif mutation == "wrong_acl_version":
            selector["acl_version"] = int(token["acl_version"]) + 1
        elif mutation == "wrong_lifecycle_epoch":
            selector["lifecycle_epoch"] = int(
                token["scope_lifecycle_epoch"]
            ) + 1
        item: dict[str, Any] = {
            "object_kind": "work_package",
            "work_package_id": "wp_root",
            "exact_selector": selector,
        }
        if mutation == "missing_selector":
            item.pop("exact_selector")
        elif mutation == "incomplete_selector":
            item["exact_selector"] = {
                "project_id": token["project_id"],
                "work_package_id": "wp_root",
                "catalog_revision": token["catalog_revision"],
            }
        items = [item, dict(item)] if mutation == "duplicate_item" else [item]
        coverage = dict(result["coverage"])
        coverage["total_items"] = 1
        coverage["consumed_prefix_digest"] = (
            public_work_consumed_prefix_digest(
                PUBLIC_WORK_EMPTY_PREFIX_DIGEST,
                0,
                items,
            )
        )
        return {
            **result,
            "query_closure": closure,
            "relevant_work_items": items,
            "coverage": coverage,
        }

    result = CallableProgressQueryPort(
        delta_callback,
        lambda **_kwargs: {},
    ).query_delta(
        ProgressDeltaRequest(
            workspace_path="D:/workspace",
            query="",
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=(),
            known_work_view_token=None,
            max_total_items=3,
            result_extent="bounded",
            baseline_mode="establish",
            analysis_kind="priority_entry",
        )
    )

    if mutation in {"valid", "valid_blocked_root"}:
        assert result.status == "changed"
        assert result.relevant_items[0]["work_package_id"] == "wp_root"
    else:
        assert result.status == "invalid_response"
        assert result.reason == (
            "assist_public_work_priority_entry_items_inconsistent"
        )


def test_internal_delta_http_contract_is_closed() -> None:
    payload = {
        "schema_version": "assist_public_project_work_delta_request.v6",
        "project_id": PROJECT_ID,
        "query": "",
        "max_total_items": 3,
        "result_extent": "bounded",
        "page_size": 3,
        "focus": {"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        "known_work_view_token": None,
        "continuation": None,
        "analysis_kind": "none",
        "baseline_mode": "establish",
    }
    require_closed_public_project_work_http_payload(payload, "assist_delta")

    with pytest.raises(ValueError, match="schema_invalid"):
        require_closed_public_project_work_http_payload(
            {**payload, "schema_version": "assist_public_project_work_delta_request.v2"},
            "assist_delta",
        )
    with pytest.raises(ValueError, match="focus_contract_invalid"):
        require_closed_public_project_work_http_payload(
            {**payload, "focus": {"work_package_ids": []}},
            "assist_delta",
        )

    with pytest.raises(ValueError, match="unknown_fields"):
        require_closed_public_project_work_http_payload(
            {**payload, "legacy_cursor": "cursor-1"},
            "assist_delta",
        )


def test_progress_port_forwards_token_and_focus_without_local_recomputation() -> None:
    token = WorkViewToken(
        project_id=PROJECT_ID,
        principal_fingerprint=sha256_text("principal"),
        scope_lifecycle_epoch=2,
        acl_version=3,
        catalog_revision=4,
        source_generation=6,
        query_view_generation=6,
        focus_digest=public_work_focus_digest(
            query="实现 Route4",
            max_total_items=3,
            result_extent="bounded",
            focus={
                "workstream_ids": ("stream-1",),
                "feature_ids": ("feature-1",),
                "work_package_ids": ("wp-1",),
            },
            analysis_kind="none",
        ),
        visible_object_digest=sha256_text("visible"),
    )
    captured: dict[str, Any] = {}

    def delta_callback(**payload: Any) -> Mapping[str, Any]:
        captured.update(payload)
        return {
            "schema_version": "assist_public_project_work_delta_response.v5",
            "status": "not_modified",
            "freshness": "current",
            "reason": "",
            "work_view_token": token.to_dict(),
            "context": {"status": "ok", "project": {"project_id": PROJECT_ID}},
            "relevant_work_items": [],
            "focus_closure": {
                "workstream_ids": ["stream-1"],
                "work_package_ids": ["wp-1"],
                "feature_ids": ["feature-1"],
                "dependency_work_package_ids": [],
            },
            "coverage": {
                "complete": True,
                "reasons": [],
                "page_offset": 0,
                "total_items": 0,
                "consumed_prefix_digest": "",
                "next_continuation": None,
                "continuation_reset": False,
            },
            "query_closure": {},
            "pending": {
                "projection": False,
                "source_generation": 6,
                "query_view_generation": 6,
            },
        }

    port = CallableProgressQueryPort(delta_callback, lambda **_kwargs: {})
    result = port.query_delta(
        ProgressDeltaRequest(
            workspace_path="D:/workspace",
            query="实现 Route4",
            focus_workstream_ids=("stream-1",),
            focus_feature_ids=("feature-1",),
            focus_work_package_ids=("wp-1",),
            known_work_view_token=token,
            max_total_items=3,
            result_extent="bounded",
            baseline_mode="recheck",
        )
    )

    assert result.status == "not_modified"
    assert result.work_view_token == token
    assert captured == {
        "workspace_path": "D:/workspace",
        "query": "实现 Route4",
        "focus_workstream_ids": ("stream-1",),
        "focus_feature_ids": ("feature-1",),
        "focus_work_package_ids": ("wp-1",),
        "known_work_view_token": token.to_dict(),
        "max_total_items": 3,
        "result_extent": "bounded",
        "page_size": 3,
        "continuation": None,
        "analysis_kind": "none",
        "baseline_mode": "recheck",
    }


def test_progress_port_rejects_v1_response_without_fallback() -> None:
    port = CallableProgressQueryPort(
        lambda **_payload: {
            "schema_version": "assist_public_project_work_delta_response.v1",
            "status": "not_modified",
        },
        lambda **_kwargs: {},
    )
    result = port.query_delta(
        ProgressDeltaRequest(
            workspace_path="D:/workspace",
            query="",
            focus_workstream_ids=(),
            focus_feature_ids=(),
            focus_work_package_ids=(),
            known_work_view_token=None,
            max_total_items=3,
            result_extent="bounded",
            baseline_mode="establish",
        )
    )
    assert result.status == "invalid_response"
    assert result.reason == "assist_public_work_delta_schema_invalid"


def test_http_client_uses_internal_delta_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = HttpTeamBrokerClient("http://central.example")
    captured: dict[str, Any] = {}

    def post(url: str, payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        captured.update({"url": url, "payload": payload})
        return {"status": "not_modified"}

    monkeypatch.setattr(client, "_authenticated_post", post)
    payload = {
        "schema_version": "assist_public_project_work_delta_request.v6",
        "project_id": PROJECT_ID,
        "query": "",
        "max_total_items": 3,
        "result_extent": "bounded",
        "page_size": 3,
        "focus": {"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        "known_work_view_token": None,
        "continuation": None,
        "analysis_kind": "none",
        "baseline_mode": "establish",
    }

    assert client.query_public_project_work_assist_delta(payload) == {
        "status": "not_modified"
    }
    assert captured == {
        "url": "http://central.example/public-project-work/assist/delta",
        "payload": payload,
    }


def test_sidecar_builds_only_closed_internal_delta_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sidecar = LocalSidecar(tmp_path / "sidecar-local", tmp_path / "sidecar-team")
    sidecar.state.register_identity(USER_ID, team_id=TEAM_ID)
    sidecar.state.enable_workspace(workspace, workspace_id="workspace-a")
    project = ProjectRecord(
        project_id=PROJECT_ID,
        display_name=PROJECT_ID,
        workspace_ids=["workspace-a"],
        governance_state="public",
        access_principals=[f"team:{TEAM_ID}"],
        maintainers=[ProjectMaintainer(USER_ID)],
        member_user_ids=[USER_ID],
        created_by=USER_ID,
    )
    captured: dict[str, Any] = {}

    class Team:
        def list_projects(self) -> list[ProjectRecord]:
            return [project]

        def query_public_project_work_assist_delta(
            self, payload: Mapping[str, Any]
        ) -> dict[str, Any]:
            captured.update(dict(payload))
            return {"status": "not_modified"}

    sidecar.team = Team()  # type: ignore[assignment]
    monkeypatch.setattr(
        sidecar,
        "_register_owner_endpoint",
        lambda _identity: {"status": "ok"},
    )

    result = sidecar.query_public_project_work_delta(
        workspace_path=str(workspace),
        query="实现 Route4",
        focus_workstream_ids=("stream-1",),
        focus_feature_ids=("feature-1",),
        focus_work_package_ids=("wp-1",),
        known_work_view_token=None,
        max_total_items=3,
        result_extent="bounded",
        baseline_mode="establish",
    )

    assert result == {"status": "not_modified"}
    assert captured == {
        "schema_version": "assist_public_project_work_delta_request.v6",
        "project_id": PROJECT_ID,
        "query": "实现 Route4",
        "max_total_items": 3,
        "result_extent": "bounded",
        "page_size": 3,
        "focus": {
            "workstream_ids": ["stream-1"],
            "feature_ids": ["feature-1"],
            "work_package_ids": ["wp-1"],
        },
        "known_work_view_token": None,
        "continuation": None,
        "analysis_kind": "none",
        "baseline_mode": "establish",
    }
