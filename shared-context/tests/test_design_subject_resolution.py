from __future__ import annotations

import copy
import sqlite3
import threading
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest

from shared_context.central.artifact_registry import (
    AuthenticatedArtifactPrincipal,
)
from shared_context.central.broker import TeamBroker
from shared_context.central.design_subject_resolution import (
    resolve_design_subjects,
)
from shared_context.central.http_server import make_broker_server
from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GENERATED_SEARCH_INDEX_SCHEMA,
    GeneratedAssetConflictError,
)
from shared_context.contracts.design_subject_resolution import (
    validate_design_subject_resolution_response,
)
from shared_context.contracts.governance import AuthenticatedPrincipal
from shared_context.contracts.models import (
    Identity,
    ProjectMaintainer,
    ProjectRecord,
    WorkspaceRecord,
)
from shared_context.plugin.central_client import HttpTeamBrokerClient


SCOPE_REF = "scope_design_workspace"


def _artifact_principal() -> AuthenticatedArtifactPrincipal:
    return AuthenticatedArtifactPrincipal(
        user_id="reader",
        endpoint_id="endpoint-reader",
        scope_grants=frozenset({SCOPE_REF}),
        scope_acl_versions={SCOPE_REF: 3},
        scope_lifecycle_epochs={SCOPE_REF: 7},
    )


def _artifact_record(
    *,
    view_id: str = "cview_design_a",
    object_key: str = "design-object-a",
    canonical_name: str = "Design A",
    aliases: tuple[str, ...] = ("late governed alias",),
) -> dict:
    return {
        "canonical_resource_id": f"cart_{view_id}",
        "canonical_record_revision": 2,
        "full_content_digest": "sha256:" + "a" * 64,
        "lifecycle_status": "active",
        "views": [
            {
                "canonical_view_id": view_id,
                "route_scope": "design_thinking",
                "governed_scope_ref": SCOPE_REF,
                "lifecycle_status": "active",
                "view_revision": 4,
                "manifest": {
                    "artifact_role": "design_artifact",
                    "resource_type": "design_artifact",
                    "design_object_key": object_key,
                    "canonical_name": canonical_name,
                    "object_aliases": list(aliases),
                    "document_role": "current_spec",
                    "lifecycle_state": "active",
                },
            }
        ],
    }


def _generated_resource(
    *,
    resource_id: str = "canonical_note_a",
    object_key: str = "design-object-a",
    canonical_name: str = "Design A",
    aliases: tuple[str, ...] = ("late governed alias",),
) -> dict:
    return {
        "resource_id": resource_id,
        "resource_type": "design_evolution",
        "governed_scope_ref": SCOPE_REF,
        "design_object_key": object_key,
        "canonical_name": canonical_name,
        "object_aliases": list(aliases),
        "source": {
            "metadata": {
                "governed_scope_ref": SCOPE_REF,
                "design_object_key": object_key,
                "canonical_name": canonical_name,
                "object_aliases": list(aliases),
                "document_role": "decision_note",
                "lifecycle_state": "active",
            }
        },
        "exact_selector": {
            "selector_version": "exact_resource_selector.v1",
            "plane": "generated",
            "resource_id": resource_id,
            "canonical_resource_id": resource_id,
            "canonical_revision": 5,
            "content_digest": "sha256:" + "b" * 64,
            "scope_ref": SCOPE_REF,
            "grant_id": "grant_design_a",
        },
    }


class _ArtifactCatalog:
    def __init__(self, records: list[dict], *, change_after: bool = False):
        self.records = records
        self.change_after = change_after
        self.meta_calls = 0
        self.catalog_calls = 0

    def search_resources(self, *_args, **_kwargs):  # pragma: no cover
        raise AssertionError("sparse Artifact Recall must not be used")

    def search_meta(self, _principal):
        self.meta_calls += 1
        high = 10 if self.change_after and self.meta_calls > 1 else 9
        return {
            "status": "ok",
            "reason": "",
            "retryable": False,
            "catalog_version": f"artifact:{high}",
            "permission_version": "artifact-permission",
            "index_kind": "sparse-index-is-not-authority",
        }

    def catalog_reconcile(self, _principal, **kwargs):
        self.catalog_calls += 1
        assert kwargs["limit"] == 500
        return {
            "items": copy.deepcopy(self.records),
            "next_cursor": (
                self.records[-1]["canonical_resource_id"]
                if self.records
                else ""
            ),
            "has_more": False,
            "catalog_snapshot_id": "artifact-snapshot-1",
            "reconciliation_high_watermark": 9,
        }


class _GeneratedCatalog:
    def __init__(self, resources: list[dict], *, fail: bool = False):
        self.resources = resources
        self.fail = fail
        self.calls = 0

    def search_resources(self, *_args, **_kwargs):  # pragma: no cover
        raise AssertionError("sparse Generated Recall must not be used")

    def resolve_design_subject_identity_catalog(self, _principal, **kwargs):
        self.calls += 1
        assert kwargs["governed_scope_ref"] == SCOPE_REF
        if self.fail:
            raise GeneratedAssetConflictError("generation_changed")
        return {
            "status": "ok",
            "reason": "",
            "resources": copy.deepcopy(self.resources),
            "candidate_scanned": len(self.resources),
            "candidate_total_hint": len(self.resources),
            "truncated": False,
            "catalog_version": "generated:design:7:9",
            "permission_version": "generated-permission",
            "index_kind": GENERATED_SEARCH_INDEX_SCHEMA,
            "index_generation": "generated:design:generation-1",
            "scope_fence": {
                "scope_catalog_revision": 11,
                "scope_ref": SCOPE_REF,
                "acl_version": 3,
                "lifecycle_epoch": 7,
            },
        }


def _resolve(
    subjects: tuple[str, ...],
    *,
    artifacts: list[dict] | None = None,
    generated: list[dict] | None = None,
    scope_refs: tuple[str, ...] = (SCOPE_REF,),
    artifact_catalog: _ArtifactCatalog | None = None,
    generated_catalog: _GeneratedCatalog | None = None,
):
    artifact_catalog = artifact_catalog or _ArtifactCatalog(artifacts or [])
    generated_catalog = generated_catalog or _GeneratedCatalog(generated or [])
    return resolve_design_subjects(
        artifact_registry=artifact_catalog,
        generated_repository=generated_catalog,
        artifact_principal=_artifact_principal(),
        generated_principal=AuthenticatedPrincipal(
            user_id="reader",
            endpoint_id="endpoint-reader",
            team_id="team-a",
        ),
        subjects=subjects,
        required_governed_scope_refs=scope_refs,
    )


def test_complete_catalog_resolves_alias_that_sparse_recall_could_omit() -> None:
    response = _resolve(
        ("late governed alias",),
        artifacts=[_artifact_record()],
    )

    frontier = response["frontiers"][0]
    assert response["status"] == "ok"
    assert frontier["status"] == "unique"
    assert frontier["coverage_complete"] is True
    assert frontier["canonical_object"]["canonical_object_key"] == (
        "design-object-a"
    )
    assert frontier["candidates"][0]["authority_fence"][
        "snapshot_fence_digest"
    ] == response["snapshot"]["fence_digest"]


def test_artifact_and_generated_same_object_form_one_unique_frontier() -> None:
    response = _resolve(
        ("late governed alias",),
        artifacts=[_artifact_record()],
        generated=[_generated_resource()],
    )

    frontier = response["frontiers"][0]
    assert frontier["status"] == "unique"
    assert {
        item["resource_kind"] for item in frontier["candidates"]
    } == {"design_artifact", "design_evolution"}


def test_same_alias_for_two_object_keys_is_ambiguous_with_visible_frontier() -> None:
    response = _resolve(
        ("shared alias",),
        artifacts=[
            _artifact_record(
                view_id="cview_a",
                object_key="object-a",
                canonical_name="Object A",
                aliases=("shared alias",),
            ),
            _artifact_record(
                view_id="cview_b",
                object_key="object-b",
                canonical_name="Object B",
                aliases=("shared alias",),
            ),
        ],
    )

    frontier = response["frontiers"][0]
    assert frontier["status"] == "ambiguous"
    assert frontier["canonical_object"] == {}
    assert {
        item["identity_projection"]["canonical_object_key"]
        for item in frontier["candidates"]
    } == {"object-a", "object-b"}


def test_complete_zero_match_is_not_obtained() -> None:
    response = _resolve(("missing design",))

    frontier = response["frontiers"][0]
    assert response["status"] == "ok"
    assert frontier["status"] == "not_obtained"
    assert frontier["coverage_complete"] is True


@pytest.mark.parametrize("scope_refs", [(), (SCOPE_REF, "scope-other")])
def test_workspace_scope_must_resolve_to_exactly_one_scope(
    scope_refs: tuple[str, ...],
) -> None:
    artifact = _ArtifactCatalog([_artifact_record()])
    generated = _GeneratedCatalog([_generated_resource()])

    response = _resolve(
        ("Design A",),
        scope_refs=scope_refs,
        artifact_catalog=artifact,
        generated_catalog=generated,
    )

    assert response["status"] == "partial"
    assert response["frontiers"][0]["status"] == "partial"
    assert response["frontiers"][0]["reasons"] == [
        "workspace_scope_unresolved"
    ]
    assert artifact.catalog_calls == 0
    assert generated.calls == 0


def test_any_incomplete_plane_makes_every_subject_partial() -> None:
    generated = _GeneratedCatalog([], fail=True)
    response = _resolve(
        ("Design A", "Design B"),
        artifacts=[_artifact_record()],
        generated_catalog=generated,
    )

    assert response["status"] == "partial"
    assert {item["status"] for item in response["frontiers"]} == {
        "partial"
    }


def test_artifact_snapshot_change_is_partial_not_not_obtained() -> None:
    response = _resolve(
        ("missing design",),
        artifact_catalog=_ArtifactCatalog([], change_after=True),
    )

    assert response["status"] == "partial"
    assert response["frontiers"][0]["status"] == "partial"


def test_same_object_key_with_conflicting_canonical_names_is_partial() -> None:
    response = _resolve(
        ("shared alias",),
        artifacts=[
            _artifact_record(
                view_id="cview_a",
                canonical_name="Name A",
                aliases=("shared alias",),
            )
        ],
        generated=[
            _generated_resource(
                canonical_name="Name B",
                aliases=("shared alias",),
            )
        ],
    )

    assert response["status"] == "partial"
    assert response["frontiers"][0]["reasons"] == [
        "design_subject_identity_projection_conflict"
    ]


def test_contract_rejects_tampered_identity_and_authority_fence() -> None:
    response = _resolve(
        ("Design A",),
        artifacts=[_artifact_record()],
    )
    tampered_identity = copy.deepcopy(response)
    tampered_identity["frontiers"][0]["candidates"][0][
        "identity_projection"
    ]["canonical_name"] = "forged"
    with pytest.raises(ValueError, match="projection_digest_invalid"):
        validate_design_subject_resolution_response(
            tampered_identity,
            expected_subjects=("Design A",),
        )

    tampered_fence = copy.deepcopy(response)
    tampered_fence["frontiers"][0]["candidates"][0][
        "authority_fence"
    ]["snapshot_fence_digest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="authority_fence_invalid"):
        validate_design_subject_resolution_response(
            tampered_fence,
            expected_subjects=("Design A",),
        )


class _ScopeDirectory:
    def __init__(self, *, change_after_first: bool = False):
        self.calls = 0
        self.change_after_first = change_after_first

    def collect_authorized_governed_scopes(self, *_args, **_kwargs):
        self.calls += 1
        revision = 12 if self.change_after_first and self.calls > 1 else 11
        return {
            "catalog_revision": revision,
            "items": [
                {
                    "scope_ref": SCOPE_REF,
                    "acl_version": 3,
                    "lifecycle_epoch": 7,
                }
            ],
        }


def _generated_repository_for_identity_scan(
    tmp_path: Path,
    *,
    change_scope_after_first: bool = False,
    change_pointer_after_first: bool = False,
    include_hidden_resource: bool = False,
) -> CentralGeneratedAssetRepository:
    generation_id = "generation_" + "1" * 32
    resource_id = "canonical_note_a"
    index_path = tmp_path / "postings.sqlite3"
    connection = sqlite3.connect(index_path)
    try:
        connection.executescript(
            """
            CREATE TABLE search_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE resource_partitions(
                partition_key TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                PRIMARY KEY(partition_key, resource_id)
            );
            """
        )
        connection.executemany(
            "INSERT INTO search_meta(key,value) VALUES(?,?)",
            [
                ("index_schema_version", GENERATED_SEARCH_INDEX_SCHEMA),
                ("route_scope", "design_thinking"),
                ("generation_id", generation_id),
            ],
        )
        connection.execute(
            "INSERT INTO resource_partitions(partition_key,resource_id) "
            "VALUES(?,?)",
            (
                f"scope:{SCOPE_REF}:acl:3:lifecycle:7",
                resource_id,
            ),
        )
        if include_hidden_resource:
            connection.execute(
                "INSERT INTO resource_partitions(partition_key,resource_id) "
                "VALUES(?,?)",
                ("owner:hidden-user", "canonical_hidden_note"),
            )
        connection.commit()
    finally:
        connection.close()

    repository = object.__new__(CentralGeneratedAssetRepository)
    repository.scope_directory = _ScopeDirectory(
        change_after_first=change_scope_after_first
    )
    repository.coordinator = SimpleNamespace(
        resolve_committed_target=lambda _target: index_path
    )
    document_count = 2 if include_hidden_resource else 1
    pointer = {
        "index_schema_version": GENERATED_SEARCH_INDEX_SCHEMA,
        "route_scope": "design_thinking",
        "generation_id": generation_id,
        "document_count": document_count,
        "catalog_high_watermark": 9,
    }
    entry = {
        "canonical_resource_id": resource_id,
        "route_scope": "design_thinking",
        "resource_type": "design_evolution",
        "lifecycle_status": "active",
        "latest_canonical_revision": 5,
    }
    catalog_entries = [entry]
    if include_hidden_resource:
        catalog_entries.append(
            {
                **entry,
                "canonical_resource_id": "canonical_hidden_note",
            }
        )
    catalog = {
        "route_scope": "design_thinking",
        "catalog_revision": 7,
        "high_watermark": 9,
        "entries": catalog_entries,
    }
    document = {
        "canonical_resource_id": resource_id,
        "route_scope": "design_thinking",
        "resource_type": "design_evolution",
        "canonical_revision": 5,
        "canonical_content_hash": "sha256:" + "b" * 64,
        "design_object_key": "design-object-a",
        "canonical_name": "Design A",
        # No postings table exists and this alias is still resolved.
        "object_aliases": ["late governed alias"],
    }
    generation = {
        "index_schema_version": GENERATED_SEARCH_INDEX_SCHEMA,
        "route_scope": "design_thinking",
        "generation_id": generation_id,
        "document_count": document_count,
    }
    revision_metadata = {
        "canonical_content_hash": "sha256:" + "b" * 64,
        "revision_manifest_snapshot": {
            "route_scope": "design_thinking",
            "resource_type": "design_evolution",
            "design_object_key": "design-object-a",
            "canonical_name": "Design A",
            "object_aliases": ["late governed alias"],
        },
    }

    pointer_reads = {"count": 0}

    def read_json(_self, target, default):
        if target.endswith("/current.json"):
            pointer_reads["count"] += 1
            selected = copy.deepcopy(pointer)
            if change_pointer_after_first and pointer_reads["count"] > 1:
                selected["generation_id"] = "generation_" + "2" * 32
            return selected
        if target.endswith("/generation.json"):
            return copy.deepcopy(generation)
        if "/docs/" in target:
            return copy.deepcopy(document)
        return copy.deepcopy(default)

    repository._catalog = MethodType(
        lambda _self, _route: copy.deepcopy(catalog), repository
    )
    repository._read_active_json = MethodType(read_json, repository)
    repository.get_manifest = MethodType(
        lambda _self, _resource_id: copy.deepcopy(entry), repository
    )
    repository.get_revision_metadata = MethodType(
        lambda _self, _resource_id, _revision: copy.deepcopy(
            revision_metadata
        ),
        repository,
    )
    repository._search_selectors_for_entry = MethodType(
        lambda _self, _principal, _entry: [
            {
                "requested_head": "latest_shared",
                "scope_ref": SCOPE_REF,
                "grant_id": "grant_design_a",
                "exact_revision": 5,
                "content_hash": "sha256:" + "b" * 64,
                "visibility": "workspace",
            }
        ],
        repository,
    )
    return repository


def test_generated_identity_catalog_scans_acl_partition_without_postings(
    tmp_path: Path,
) -> None:
    repository = _generated_repository_for_identity_scan(tmp_path)
    result = repository.resolve_design_subject_identity_catalog(
        AuthenticatedPrincipal(
            user_id="reader",
            endpoint_id="endpoint-reader",
            team_id="team-a",
        ),
        governed_scope_ref=SCOPE_REF,
    )

    assert result["status"] == "ok"
    assert result["candidate_scanned"] == 1
    assert result["resources"][0]["object_aliases"] == [
        "late governed alias"
    ]


def test_generated_identity_catalog_does_not_leak_hidden_same_plane_resource(
    tmp_path: Path,
) -> None:
    repository = _generated_repository_for_identity_scan(
        tmp_path,
        include_hidden_resource=True,
    )
    result = repository.resolve_design_subject_identity_catalog(
        AuthenticatedPrincipal(
            user_id="reader",
            endpoint_id="endpoint-reader",
            team_id="team-a",
        ),
        governed_scope_ref=SCOPE_REF,
    )

    assert [item["resource_id"] for item in result["resources"]] == [
        "canonical_note_a"
    ]
    assert result["candidate_total_hint"] == 1


def test_generated_identity_catalog_rejects_scope_fence_change(
    tmp_path: Path,
) -> None:
    repository = _generated_repository_for_identity_scan(
        tmp_path,
        change_scope_after_first=True,
    )

    with pytest.raises(
        GeneratedAssetConflictError,
        match="scope_fence_changed|generation_changed",
    ):
        repository.resolve_design_subject_identity_catalog(
            AuthenticatedPrincipal(
                user_id="reader",
                endpoint_id="endpoint-reader",
                team_id="team-a",
            ),
            governed_scope_ref=SCOPE_REF,
        )


def test_generated_identity_catalog_rejects_pointer_change(
    tmp_path: Path,
) -> None:
    repository = _generated_repository_for_identity_scan(
        tmp_path,
        change_pointer_after_first=True,
    )

    with pytest.raises(
        GeneratedAssetConflictError,
        match="generation_changed",
    ):
        repository.resolve_design_subject_identity_catalog(
            AuthenticatedPrincipal(
                user_id="reader",
                endpoint_id="endpoint-reader",
                team_id="team-a",
            ),
            governed_scope_ref=SCOPE_REF,
        )


def test_http_resolve_endpoint_returns_closed_complete_frontier(
    tmp_path: Path,
) -> None:
    team_home = tmp_path / "team"
    actor = Identity(
        user_id="gz1001",
        local_device_id="endpoint-reader",
        team_id="team-a",
    )
    broker = TeamBroker(team_home)
    created = broker.upsert_project(
        ProjectRecord(
            project_id="project-a",
            display_name="Project A",
            workspace_ids=["workspace-a"],
            governance_state="private",
            maintainers=[ProjectMaintainer(user_id=actor.user_id)],
            member_user_ids=[actor.user_id],
            created_by=actor.user_id,
        ),
        actor,
    )
    assert created["status"] == "ok"
    server = make_broker_server(
        "127.0.0.1",
        0,
        team_home,
        token="deployment-token",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    client = HttpTeamBrokerClient(base_url, "deployment-token")
    try:
        registered = client.register_owner_endpoint(
            "endpoint-reader",
            "gz1001",
            "team-a",
            token="endpoint-secret",
        )
        assert registered["status"] == "ok", registered
        client.bind_endpoint_principal(
            "endpoint-reader",
            "endpoint-secret",
            "gz1001",
            "team-a",
        )
        response = client.resolve_design_subjects(
            actor,
            WorkspaceRecord(
                workspace_id="workspace-a",
                root_path="C:/workspace-a",
                display_name="Workspace A",
            ),
            subjects=("missing design",),
        )
        assert response["status"] == "ok"
        assert response["frontiers"][0]["status"] == "not_obtained"
        assert response["frontiers"][0]["coverage_complete"] is True
    finally:
        server.shutdown()
        server.server_close()
