from __future__ import annotations

import threading
from pathlib import Path

import pytest

from shared_context.central.broker import TeamBroker
from shared_context.central.http_server import make_broker_server
from shared_context.central.registry import (
    CENTRAL_SEARCH_INDEX_KIND,
    CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT,
    CentralRegistry,
)
from shared_context.contracts.http_client import post_json
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    ResourceManifest,
    ResourceSource,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.storage import JsonStore


def _generic_manifest(resource_id: str, owner: Identity) -> ResourceManifest:
    return ResourceManifest(
        resource_id=resource_id,
        resource_type="workflow",
        title=f"Workflow {resource_id}",
        owner_user_id=owner.user_id,
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="synthetic_catalog_resource",
            owner_endpoint_id=owner.local_device_id,
            last_known_hash=f"sha256:{resource_id}",
        ),
        content_strategy=ContentStrategy(
            mode="reference_only",
            snapshot_policy="summary_only",
        ),
        access=AccessPolicy(
            discover=[f"team:{owner.team_id}"],
            read=[f"team:{owner.team_id}"],
            publish_state="shared",
        ),
        content_index=ContentIndex(
            summary="A reusable workflow.",
            tags=["workflow"],
        ),
        status="shared",
    )


@pytest.mark.parametrize(
    ("candidate_count", "expected_truncated"),
    (
        (CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT, False),
        (CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT + 1, True),
    ),
)
def test_generic_search_reports_actual_fixed_manifest_review_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    candidate_count: int,
    expected_truncated: bool,
) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    registry = CentralRegistry(JsonStore(paths))
    owner = Identity("gz1001", "endpoint-owner", team_id="team-a")
    manifests = {
        f"res_{index:04d}": _generic_manifest(f"res_{index:04d}", owner)
        for index in range(candidate_count)
    }
    docs = {
        resource_id: {
            "resource_id": resource_id,
            "title": manifest.title,
            "summary_short": "A reusable workflow.",
            "resource_type": "workflow",
            "owner_user_id": owner.user_id,
            "quality": 0.8,
            "updated_at": f"2026-07-15T00:{index // 60:02d}:{index % 60:02d}Z",
            "tags": ["workflow"],
            "intents": [],
            "examples": [],
            "entities": [],
            "question_types": ["capability_search"],
            "discover_principals": [f"team:{owner.team_id}"],
        }
        for index, (resource_id, manifest) in enumerate(manifests.items())
    }
    reviewed: list[str] = []

    monkeypatch.setattr(registry, "list_projects", lambda: [])
    monkeypatch.setattr(registry, "_user_aliases", lambda: {})
    monkeypatch.setattr(registry, "_search_docs_snapshot", lambda: docs)
    monkeypatch.setattr(
        registry,
        "_candidate_ids_for_query",
        lambda *_args: (set(docs), {"term": len(docs)}),
    )

    def find_resource(resource_id: str) -> ResourceManifest | None:
        reviewed.append(resource_id)
        return manifests.get(resource_id)

    monkeypatch.setattr(registry, "find_resource", find_resource)

    result = registry.search_resources(
        owner,
        query="workflow",
        scope="all",
        limit=10,
        rerank="off",
    )

    assert result["candidate_scan_budget"] == (
        CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT
    )
    assert result["candidate_scanned"] == (
        CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT
    )
    assert result["manifest_hydrated_count"] == len(reviewed)
    assert len(set(reviewed)) == CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT
    assert result["truncated"] is expected_truncated
    assert result["index_kind"] == CENTRAL_SEARCH_INDEX_KIND


def test_http_search_reports_per_source_statistics_without_fake_totals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    team = tmp_path / "team"
    server = make_broker_server(
        "127.0.0.1",
        0,
        team,
        token="broker-token",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    endpoint_id = "endpoint-owner"
    endpoint_secret = "endpoint-secret"
    owner_user_id = "gz1001"
    team_id = "team-a"
    try:
        control = server.governance_control_plane  # type: ignore[attr-defined]
        enrollment = control.endpoint_credentials.issue_enrollment_credential(
            endpoint_id=endpoint_id,
            user_id=owner_user_id,
            team_id=team_id,
        )["enrollment_credential"]
        registered = post_json(
            base_url + "/owner-endpoints/register",
            {
                "endpoint_id": endpoint_id,
                "owner_user_id": owner_user_id,
                "team_id": team_id,
                "token": endpoint_secret,
                "status": "online",
                "enrollment_credential": enrollment,
            },
            token="broker-token",
        )
        assert registered["status"] == "ok"

        generic = {
            "status": "ok",
            "resources": [],
            "query_plan": {
                "query": "workflow",
                "terms": ["workflow"],
                "question_types": ["general_context"],
            },
            "candidate_scan_budget": 240,
            "candidate_scanned": 11,
            "truncated": False,
            "index_kind": "central_search.v4",
            "catalog_version": "generic-catalog",
            "permission_version": "generic-permission",
        }
        artifact = {
            "status": "ok",
            "resources": [],
            "candidate_scan_budget": 256,
            "candidate_scanned": 17,
            "truncated": False,
            "index_kind": "artifact_search_postings.v1",
            "catalog_version": "artifact-catalog",
            "permission_version": "artifact-permission",
        }
        generated = {
            "status": "ok",
            "resources": [],
            "candidate_scan_budget": 256,
            "candidate_scanned": 19,
            "candidate_total_hint": 23,
            "truncated": False,
            "index_kind": "generated_route_search.v2",
            "catalog_version": "generated-catalog",
            "permission_version": "generated-permission",
        }

        monkeypatch.setattr(
            TeamBroker,
            "search_resources",
            lambda *_args, **_kwargs: dict(generic),
        )
        monkeypatch.setattr(
            control.artifact_registry,
            "search_resources",
            lambda *_args, **_kwargs: dict(artifact),
        )
        monkeypatch.setattr(
            control.generated_repository,
            "search_resources",
            lambda *_args, **_kwargs: dict(generated),
        )
        headers = {
            "X-Shared-Context-Endpoint": endpoint_id,
            "X-Shared-Context-Endpoint-Token": endpoint_secret,
        }
        payload = {
            "identity": {
                "user_id": owner_user_id,
                "local_device_id": endpoint_id,
                "team_id": team_id,
            },
            "workspace": None,
            "query": "workflow",
            "scope": "all",
            "limit": 10,
            "rerank": "off",
        }

        for truncated_source in ("generic", "artifact", "generated", None):
            generic["truncated"] = truncated_source == "generic"
            artifact["truncated"] = truncated_source == "artifact"
            generated["truncated"] = truncated_source == "generated"
            response = post_json(
                base_url + "/resources/search",
                payload,
                token="broker-token",
                extra_headers=headers,
            )

            assert response["status"] == "ok"
            assert response["truncated"] is (truncated_source is not None)
            assert response["source_statistics"] == {
                "generic": {
                    "candidate_scan_budget": 240,
                    "candidate_scanned": 11,
                    "truncated": truncated_source == "generic",
                    "index_kind": "central_search.v4",
                },
                "artifact": {
                    "candidate_scan_budget": 256,
                    "candidate_scanned": 17,
                    "truncated": truncated_source == "artifact",
                    "index_kind": "artifact_search_postings.v1",
                },
                "generated": {
                    "candidate_scan_budget": 256,
                    "candidate_scanned": 19,
                    "truncated": truncated_source == "generated",
                    "index_kind": "generated_route_search.v2",
                    "candidate_total_hint": 23,
                },
            }
            assert set(response) == {
                "status",
                "resources",
                "query_plan",
                "does_not_return_raw_text",
                "search_engine",
                "catalog_version",
                "permission_version",
                "source_statistics",
                "truncated",
                "design_evolution_judgment",
            }
            for removed_top_level_field in (
                "candidate_pool_size",
                "compact_candidate_pool_size",
                "manifest_hydrated_count",
                "candidate_scan_budget",
                "candidate_scanned",
                "candidate_total_hint",
                "index_kind",
                "index_hit_counts",
            ):
                assert removed_top_level_field not in response
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
