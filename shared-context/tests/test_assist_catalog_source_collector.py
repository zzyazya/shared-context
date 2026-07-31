from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

import shared_context.mcp.server as mcp_server
from helpers import call_fastmcp_tool
from shared_context.contracts.models import Identity, WorkspaceRecord
from shared_context.contracts.utils import sha256_text
from shared_context.mcp.server import (
    tool_descriptions,
    tool_registry,
    tool_schemas,
    validate_mcp_tool_arguments,
)
from shared_context.plugin.assist_runtime.adapters.catalog_composer_local_authority import (
    ComposerSourceAuthorityError,
    SQLiteComposerSourceAuthority,
)
from shared_context.plugin.assist_runtime.adapters.catalog_composer_sources import (
    SidecarPrincipalContext,
)
from shared_context.plugin.assist_runtime.adapters.catalog_source_collector import (
    AGENT_CURRENT_TURN_DECLARATION_SCHEMA,
    WORK_CATALOG_SOURCE_COLLECTION_RESULT_SCHEMA,
    WORK_CATALOG_SOURCE_COLLECTION_SCHEMA,
    WorkCatalogSourceCollectionRequest,
    WorkCatalogSourceCollector,
    WorkCatalogSourceCollectorError,
)
from shared_context.plugin.assist_runtime.composer import (
    AUTHORIZED_SOURCE_HANDLE_SCHEMA,
    AuthorizedSourceHandle,
    ResolveContext,
)
from shared_context.plugin.sidecar import LocalSidecar


WORKSPACE_ID = "workspace_collector"
PROJECT_ID = "project_collector"
SCOPE_REF = "scope_project_collector"
NOW = "2026-07-29T10:00:00+00:00"
CURRENT_EPOCH = 100
ORIGIN_WINDOW = sha256_text("collector-window")
PROJECTION_DIGEST = sha256_text("collector-projection")


class _State:
    def __init__(self, workspace_root: Path) -> None:
        self.identity = Identity(
            user_id="user_collector",
            team_id="team_collector",
            local_device_id="endpoint_collector",
        )
        self.workspace = WorkspaceRecord(
            workspace_id=WORKSPACE_ID,
            root_path=str(workspace_root),
            display_name="Collector",
            enabled=True,
        )

    def get_identity(self) -> Identity:
        return self.identity

    def find_workspace(
        self, workspace_id: str | None = None, **_: Any
    ) -> WorkspaceRecord | None:
        return self.workspace if workspace_id == WORKSPACE_ID else None


class _ConversationRuntime:
    def __init__(self, candidates: list[dict[str, Any]]) -> None:
        self.candidates = candidates
        self.calls: list[dict[str, Any]] = []

    def composer_projection_candidates(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(dict(kwargs))
        return deepcopy(self.candidates)


class _Sidecar:
    def __init__(
        self,
        workspace_root: Path,
        candidates: list[dict[str, Any]],
    ) -> None:
        self.state = _State(workspace_root)
        self.paths = SimpleNamespace(runtime=workspace_root / ".runtime")
        self.conversation_runtime = _ConversationRuntime(candidates)

    def get_public_project_work_context(self, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["workspace_path"] == self.state.workspace.root_path
        assert kwargs["include_authorized_source_handles"] is False
        return {
            "status": "ok",
            "route_scope": "public_project_work_progress",
            "project": {
                "project_id": PROJECT_ID,
                "display_name": "Collector Project",
                "role": "maintainer",
                "governed_scope_ref": SCOPE_REF,
                "acl_version": 2,
                "lifecycle_epoch": 3,
            },
            "catalog_revision": 4,
            "relevant_work_items": [],
            "principal_capabilities": {
                "can_read": True,
                "can_manage_catalog": True,
            },
        }


class _ArtifactIssuer:
    def __init__(self, principal_fingerprint: str) -> None:
        self.principal_fingerprint = principal_fingerprint
        self.calls: list[dict[str, Any]] = []

    def issue_artifact_view(self, **kwargs: Any) -> AuthorizedSourceHandle:
        self.calls.append(deepcopy(kwargs))
        return AuthorizedSourceHandle.from_dict(
            {
                "handle_schema": AUTHORIZED_SOURCE_HANDLE_SCHEMA,
                "handle_kind": "artifact_view",
                "handle_id": "source_handle_artifact_collector",
                "principal_fingerprint": self.principal_fingerprint,
                "project_binding": PROJECT_ID,
                "authorization_basis": "artifact_exact_view_grant",
                "actor_attribution_basis": "authenticated_attachment",
                "version_fence": {
                    "local_artifact_id": "lart_collector",
                    "artifact_view_id": "aview_collector",
                    "artifact_view_revision": 1,
                    "record_revision": 1,
                    "binding_id": "binding_collector",
                    "grant_id": "grant_collector",
                    "grant_revision": 1,
                    "scope_ref": SCOPE_REF,
                    "acl_version": 2,
                    "lifecycle_epoch": 3,
                    "canonical_resource_id": "resource_collector",
                    "canonical_view_id": "view_collector",
                    "canonical_view_revision": 1,
                    "route_scope": "design_thinking",
                    "governed_scope_ref": SCOPE_REF,
                },
                "content_digest": sha256_text("artifact-content"),
                "allowed_ranges": deepcopy(kwargs["allowed_ranges"]),
                "created_at": NOW,
            }
        )


def _conversation_candidate(
    *, retention_expires_at_epoch: int = 300
) -> dict[str, Any]:
    return {
        "route_scope": "design_thinking",
        "observed_at": NOW,
        "version_fence": {
            "source_ref_id": "conversation_source_collector",
            "source_generation": 2,
            "cursor_from": 4,
            "cursor_to": 9,
            "origin_window_id_hash": ORIGIN_WINDOW,
            "projection_digest": PROJECTION_DIGEST,
        },
        "content": {
            "projection": {
                "work_facts": [
                    {"title": "Safe Conversation projection"}
                ]
            },
            "source_ref_id": "conversation_source_collector",
            "source_generation": 2,
            "projection_digest": PROJECTION_DIGEST,
            "origin_window_id_hash": ORIGIN_WINDOW,
            "coverage": {"workspace_id": WORKSPACE_ID},
            "retention_expires_at_epoch": retention_expires_at_epoch,
        },
        "source_retention_expires_at_epoch": retention_expires_at_epoch,
    }


def _empty_current_turn() -> dict[str, Any]:
    return {
        "declaration_schema": AGENT_CURRENT_TURN_DECLARATION_SCHEMA,
        "task_goal": "",
        "reported_requirements": [],
        "reported_constraints": [],
        "reported_deliverables": [],
        "reported_assignments": [],
        "reported_acceptance_conditions": [],
        "uncertainties": [],
    }


def _payload() -> dict[str, Any]:
    current = _empty_current_turn()
    current.update(
        {
            "task_goal": "Create the final Catalog source collection chain.",
            "reported_requirements": [
                "Use only sealed, locally authorized sources."
            ],
            "reported_constraints": ["Do not accept source paths."],
            "reported_deliverables": ["One complete Catalog proposal."],
            "reported_assignments": ["Alice may own the collector review."],
            "reported_acceptance_conditions": [
                "All source handles pass exact preflight."
            ],
            "uncertainties": ["The assignment still needs confirmation."],
        }
    )
    return {
        "schema": WORK_CATALOG_SOURCE_COLLECTION_SCHEMA,
        "request_id": "collect_sources_request_1",
        "workspace_ref": {
            "workspace_id": WORKSPACE_ID,
            "project_id": PROJECT_ID,
        },
        "current_turn_source": current,
        "include_conversation_projections": True,
        "origin_window_id_hash": ORIGIN_WINDOW,
        "artifact_views": [
            {
                "local_artifact_view_id": "aview_collector",
                "allowed_ranges": [
                    {
                        "range_kind": "line_range",
                        "range_ref": "lines:2-8",
                        "start": 2,
                        "end": 8,
                    }
                ],
            }
        ],
    }


def _collector(
    tmp_path: Path,
    *,
    candidates: list[dict[str, Any]] | None = None,
) -> tuple[
    WorkCatalogSourceCollector,
    _Sidecar,
    SQLiteComposerSourceAuthority,
    _ArtifactIssuer,
]:
    sidecar = _Sidecar(tmp_path, candidates or [])
    authority = SQLiteComposerSourceAuthority(
        tmp_path / "catalog-source-authority.sqlite3",
        clock=lambda: NOW,
        epoch_clock=lambda: CURRENT_EPOCH,
    )
    principal = SidecarPrincipalContext.load(sidecar)
    artifact_issuer = _ArtifactIssuer(principal.fingerprint)
    collector = WorkCatalogSourceCollector(
        sidecar,
        source_authority=authority,
        artifact_issuer=artifact_issuer,  # type: ignore[arg-type]
        clock=lambda: NOW,
        epoch_clock=lambda: CURRENT_EPOCH,
    )
    return collector, sidecar, authority, artifact_issuer


def test_collector_issues_three_directly_composable_handle_arrays(
    tmp_path: Path,
) -> None:
    collector, sidecar, authority, artifact_issuer = _collector(
        tmp_path,
        candidates=[_conversation_candidate()],
    )
    result = collector.collect(_payload())

    assert result["schema"] == WORK_CATALOG_SOURCE_COLLECTION_RESULT_SCHEMA
    assert result["status"] == "ok"
    assert len(result["current_turn_anchors"]) == 1
    assert len(result["conversation_slice_handles"]) == 1
    assert len(result["artifact_view_handles"]) == 1
    assert sidecar.conversation_runtime.calls == [
        {
            "owner_user_id": "user_collector",
            "workspace_id": WORKSPACE_ID,
            "origin_window_id_hash": ORIGIN_WINDOW,
            "limit": 4,
            "now_epoch": CURRENT_EPOCH,
        }
    ]
    assert artifact_issuer.calls == [
        {
            "workspace_id": WORKSPACE_ID,
            "project_id": PROJECT_ID,
            "artifact_view_id": "aview_collector",
            "allowed_ranges": [
                {
                    "range_kind": "line_range",
                    "range_ref": "lines:2-8",
                    "start": 2,
                    "end": 8,
                }
            ],
        }
    ]

    principal = SidecarPrincipalContext.load(sidecar)
    context = ResolveContext(
        principal.fingerprint,
        WORKSPACE_ID,
        PROJECT_ID,
        "resolve_collected_sources",
    )
    current = AuthorizedSourceHandle.from_dict(
        result["current_turn_anchors"][0]
    )
    current_read = authority.resolve_current_turn_anchor(current, context)
    assert current.authorization_basis == "agent_declared_user_input"
    assert current.actor_attribution_basis == "agent_report"
    assert current_read["authority_class"] == "agent_report"
    assert current_read["actor_user_id"] == ""
    assert current_read["content"] == _payload()["current_turn_source"]

    conversation = AuthorizedSourceHandle.from_dict(
        result["conversation_slice_handles"][0]
    )
    conversation_read = authority.resolve_conversation_slice(
        conversation, context
    )
    assert conversation_read["authority_class"] == "supporting_only"
    assert conversation_read["content"]["projection"] == (
        _conversation_candidate()["content"]["projection"]
    )

    validate_mcp_tool_arguments(
        "assist_compose_work_catalog_tool",
        {
            "schema": "assist_work_catalog_composition.v1",
            "request_id": "compose_collected_sources_1",
            "operation": "compose",
            "workspace_ref": result["workspace_ref"],
            "composition_session_id": "",
            "expected_composition_revision": 0,
            "current_turn_anchors": result["current_turn_anchors"],
            "conversation_slice_handles": result[
                "conversation_slice_handles"
            ],
            "artifact_view_handles": result["artifact_view_handles"],
            "central_resource_handles": [],
            "progress_item_handles": [],
            "decision_answers": [],
            "limits": {"max_sources": 8, "max_evidence_chars": 32000},
        },
    )


def test_all_empty_collection_request_fails_closed(
    tmp_path: Path,
) -> None:
    collector, sidecar, _, artifact_issuer = _collector(
        tmp_path,
        candidates=[_conversation_candidate()],
    )
    payload = _payload()
    payload["current_turn_source"] = _empty_current_turn()
    payload["include_conversation_projections"] = False
    payload["origin_window_id_hash"] = ""
    payload["artifact_views"] = []

    with pytest.raises(
        WorkCatalogSourceCollectorError,
        match="source_required",
    ):
        collector.collect(payload)
    assert sidecar.conversation_runtime.calls == []
    assert artifact_issuer.calls == []


def test_same_collection_request_replays_first_handle_without_ttl_renewal(
    tmp_path: Path,
) -> None:
    epoch = [CURRENT_EPOCH]
    observed_at = [NOW]
    sidecar = _Sidecar(tmp_path, [])
    authority = SQLiteComposerSourceAuthority(
        tmp_path / "catalog-source-authority-retry.sqlite3",
        clock=lambda: observed_at[0],
        epoch_clock=lambda: epoch[0],
    )
    principal = SidecarPrincipalContext.load(sidecar)
    artifact_issuer = _ArtifactIssuer(principal.fingerprint)
    collector = WorkCatalogSourceCollector(
        sidecar,
        source_authority=authority,
        artifact_issuer=artifact_issuer,  # type: ignore[arg-type]
        clock=lambda: observed_at[0],
        epoch_clock=lambda: epoch[0],
    )
    payload = _payload()
    payload["include_conversation_projections"] = False
    payload["origin_window_id_hash"] = ""
    payload["artifact_views"] = []

    first = collector.collect(payload)
    first_handle = first["current_turn_anchors"][0]
    with sqlite3.connect(authority.database_path) as db:
        first_expiry = db.execute(
            "SELECT expires_at_epoch FROM sealed_sources WHERE handle_id=?",
            (first_handle["handle_id"],),
        ).fetchone()[0]

    epoch[0] += 120
    observed_at[0] = "2026-07-29T10:02:00+00:00"
    replay = collector.collect(payload)
    assert replay["current_turn_anchors"][0] == first_handle
    with sqlite3.connect(authority.database_path) as db:
        assert db.execute(
            "SELECT expires_at_epoch FROM sealed_sources WHERE handle_id=?",
            (first_handle["handle_id"],),
        ).fetchone()[0] == first_expiry

    epoch[0] = int(first_expiry)
    with pytest.raises(
        ComposerSourceAuthorityError,
        match="request_replay_stale_new_request_required",
    ):
        collector.collect(payload)
    pruned = authority.prune_expired(limit=16)
    assert pruned["sealed_sources_deleted"] == 1
    assert pruned["collection_receipts_deleted"] == 0
    with pytest.raises(
        ComposerSourceAuthorityError,
        match="request_replay_stale_new_request_required",
    ):
        collector.collect(payload)


def test_collection_request_replays_entire_result_without_requerying_dynamic_sources(
    tmp_path: Path,
) -> None:
    first_candidate = _conversation_candidate()
    collector, sidecar, _, artifact_issuer = _collector(
        tmp_path,
        candidates=[first_candidate],
    )
    payload = _payload()

    first = collector.collect(payload)
    replacement = _conversation_candidate()
    replacement["version_fence"]["projection_digest"] = sha256_text(
        "replacement-projection"
    )
    replacement["content"]["projection_digest"] = replacement[
        "version_fence"
    ]["projection_digest"]
    replacement["content"]["projection"] = {
        "work_facts": [{"title": "A later dynamic projection"}]
    }
    sidecar.conversation_runtime.candidates = [replacement]

    replay = collector.collect(payload)

    assert replay == first
    assert len(sidecar.conversation_runtime.calls) == 1
    assert len(artifact_issuer.calls) == 1
    assert replay["conversation_slice_handles"][0] == first[
        "conversation_slice_handles"
    ][0]


def test_sidecar_reports_expired_replay_as_stale() -> None:
    class _ExpiredCollector:
        @staticmethod
        def collect(_: Mapping[str, Any]) -> dict[str, Any]:
            raise ComposerSourceAuthorityError(
                "composer_source_authority_request_replay_stale_new_request_required"
            )

    sidecar = LocalSidecar.__new__(LocalSidecar)
    sidecar.assist_catalog_source_collector = _ExpiredCollector()

    result = sidecar.assist_collect_work_catalog_sources({})

    assert result["status"] == "stale"
    assert result["retryable"] is False
    assert result["reason"].endswith(
        "request_replay_stale_new_request_required"
    )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value["workspace_ref"].update(
            {"workspace_path": "D:/private/project"}
        ),
        lambda value: value["current_turn_source"].update(
            {"chat_summary": "arbitrary prior chat"}
        ),
        lambda value: value["current_turn_source"].update(
            {"authority_class": "maintainer_explicit"}
        ),
        lambda value: value["artifact_views"][0].update(
            {"resource_id": "central_resource_forbidden"}
        ),
        lambda value: value.update(
            {
                "include_conversation_projections": False,
                "origin_window_id_hash": ORIGIN_WINDOW,
            }
        ),
    ],
)
def test_collector_rejects_paths_chat_authority_and_bare_resource_ids(
    mutate: Any,
) -> None:
    payload = _payload()
    mutate(payload)
    with pytest.raises(WorkCatalogSourceCollectorError):
        WorkCatalogSourceCollectionRequest.from_payload(payload)


def test_mcp_surface_is_closed_and_forwards_only_collection_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    class _McpSidecar:
        def assist_collect_work_catalog_sources(
            self, payload: Mapping[str, Any]
        ) -> dict[str, Any]:
            calls.append(deepcopy(dict(payload)))
            return {
                "schema": WORK_CATALOG_SOURCE_COLLECTION_RESULT_SCHEMA,
                "status": "ok",
                "current_turn_anchors": [],
                "conversation_slice_handles": [],
                "artifact_view_handles": [],
            }

    monkeypatch.setattr(mcp_server, "sidecar", lambda: _McpSidecar())
    registry = tool_registry()
    descriptions = tool_descriptions()
    schemas = tool_schemas()
    tool_name = "assist_collect_work_catalog_sources_tool"

    assert tool_name in registry
    assert "agent_report" in descriptions[tool_name]
    tool_schema = schemas[tool_name]
    assert tool_schema["additionalProperties"] is False
    assert tool_schema["properties"]["workspace_ref"][
        "additionalProperties"
    ] is False
    assert "workspace_path" not in tool_schema["properties"][
        "workspace_ref"
    ]["properties"]
    assert "resource_id" not in str(tool_schema)
    assert "authority_class" not in str(tool_schema)
    assert "chat_summary" not in str(tool_schema)

    arguments = _payload()
    response = call_fastmcp_tool(tool_name, arguments)
    assert response["status"] == "ok"
    assert calls == [arguments]

    forbidden = deepcopy(arguments)
    forbidden["workspace_ref"]["workspace_path"] = "D:/private/project"
    with pytest.raises(ValueError, match="additionalProperties"):
        call_fastmcp_tool(tool_name, forbidden)
    assert len(calls) == 1
