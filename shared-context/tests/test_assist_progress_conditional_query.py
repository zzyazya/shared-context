from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

import pytest

from shared_context.central.generated_assets import CentralGeneratedAssetRepository
from shared_context.central.http_server import (
    require_closed_public_project_work_http_payload,
)
from shared_context.central.public_project_work import PublicProjectWorkService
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
        limit=8,
        focus={"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        known_work_view_token=None,
    )

    assert first["status"] == "changed"
    assert first["schema_version"] == (
        "assist_public_project_work_delta_response.v3"
    )
    assert first["coverage"] == {
        "complete": True,
        "reasons": [],
        "page_offset": 0,
        "total_items": 0,
        "next_continuation": None,
        "continuation_reset": False,
    }
    assert first["work_view_token"]["project_id"] == PROJECT_ID
    assert first["pending"]["projection"] is False

    def forbidden_projection_query(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("matching conditional token must not query projection")

    monkeypatch.setattr(service.projection, "query", forbidden_projection_query)
    second = service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="当前工作",
        limit=8,
        focus={"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        known_work_view_token=first["work_view_token"],
    )

    assert second["status"] == "not_modified"
    assert second["work_view_token"] == first["work_view_token"]
    assert second["relevant_work_items"] == []


def test_conditional_query_refreshes_token_with_explicit_pending_freshness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, principal = _service(tmp_path)
    first = service.query_assist_delta(
        principal,
        PROJECT_ID,
        query="",
        limit=4,
        focus={"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        known_work_view_token=None,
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
        limit=4,
        focus={"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        known_work_view_token=first["work_view_token"],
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


def test_internal_delta_http_contract_is_closed() -> None:
    payload = {
        "schema_version": "assist_public_project_work_delta_request.v3",
        "project_id": PROJECT_ID,
        "query": "",
        "limit": 3,
        "page_size": 3,
        "focus": {"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        "known_work_view_token": None,
        "continuation": None,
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
        focus_digest=sha256_text("focus"),
        visible_object_digest=sha256_text("visible"),
    )
    captured: dict[str, Any] = {}

    def delta_callback(**payload: Any) -> Mapping[str, Any]:
        captured.update(payload)
        return {
            "schema_version": "assist_public_project_work_delta_response.v3",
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
                "next_continuation": None,
                "continuation_reset": False,
            },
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
            limit=3,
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
        "limit": 3,
        "page_size": 3,
        "continuation": None,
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
            limit=3,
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
        "schema_version": "assist_public_project_work_delta_request.v3",
        "project_id": PROJECT_ID,
        "query": "",
        "limit": 3,
        "page_size": 3,
        "focus": {"workstream_ids": [], "feature_ids": [], "work_package_ids": []},
        "known_work_view_token": None,
        "continuation": None,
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
        limit=3,
    )

    assert result == {"status": "not_modified"}
    assert captured == {
        "schema_version": "assist_public_project_work_delta_request.v3",
        "project_id": PROJECT_ID,
        "query": "实现 Route4",
        "limit": 3,
        "page_size": 3,
        "focus": {
            "workstream_ids": ["stream-1"],
            "feature_ids": ["feature-1"],
            "work_package_ids": ["wp-1"],
        },
        "known_work_view_token": None,
        "continuation": None,
    }
