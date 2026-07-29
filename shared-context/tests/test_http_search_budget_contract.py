from __future__ import annotations

import threading
from pathlib import Path

import pytest

from shared_context.central.broker import TeamBroker
from shared_context.central.http_server import (
    apply_design_search_judgment,
    design_judgment_representatives,
    design_search_plane_limit,
    make_broker_server,
)
from shared_context.central.steward_llm import (
    CentralStewardLLMUnavailable,
)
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
from shared_context.contracts.utils import sha256_text


def test_exact_current_design_query_ignores_intent_ngrams_and_skips_llm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_llm(*_args, **_kwargs):
        raise AssertionError("exact current design lookup must not call LLM")

    monkeypatch.setattr(
        "shared_context.central.http_server.central_design_search_json",
        unexpected_llm,
    )
    resources = [
        {
            "resource_id": "cview_aimc2",
            "resource_type": "design_artifact",
            "title": "AIMC2 局面态势与能力路由框架",
            "score": 3.0,
            "updated_at": "2026-07-17T18:19:27+08:00",
            "source": {
                "metadata": {
                    "canonical_name": "AIMC2 局面态势与能力路由框架",
                    "design_object_key": (
                        "aimc2-situation-ability-routing-framework"
                    ),
                    "module_terms": ["StagePack", "AbilityPlan"],
                }
            },
        },
        {
            "resource_id": "cview_multiplayer",
            "resource_type": "design_artifact",
            "title": "多人小局 AI 应用系统",
            "score": 2.0,
            "updated_at": "2026-07-17T18:17:41+08:00",
            "source": {
                "metadata": {
                    "canonical_name": "多人小局 AI 应用系统",
                    "design_object_key": (
                        "multiplayer-round-ai-application-system"
                    ),
                    "module_terms": ["AIMC", "AIHOST"],
                }
            },
        },
    ]
    query_plan = {
        "terms": [
            "aimc2",
            "plan",
            "为什么",
            "决策",
            "前设",
            "前设计",
            "前设计方",
            "当前设",
            "当前设计",
            "当前设计方案",
            "方案",
            "规划",
            "计划",
            "计方",
            "计方案",
            "设计",
            "设计方",
            "设计方案",
        ],
        "question_types": ["current_solution"],
    }

    ranked, judgment = apply_design_search_judgment(
        query="AIMC2 当前设计方案",
        query_plan=query_plan,
        resources=resources,
        rerank="auto",
        permission_version="permission-v1",
        cache_root=tmp_path / "cache",
        cache_store=object(),
    )

    assert [item["resource_id"] for item in ranked] == [
        "cview_aimc2",
        "cview_multiplayer",
    ]
    assert judgment == {
        "status": "skipped",
        "reason": "engineering_exact_design_object_match",
        "semantic_judgment_completed": False,
        "candidate_count": 2,
    }


def test_design_search_timeout_keeps_current_spec_and_evolution_together(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timeout(*_args, **_kwargs):
        raise CentralStewardLLMUnavailable(
            "design_search_failed:TimeoutError"
        )

    monkeypatch.setattr(
        "shared_context.central.http_server.central_design_search_json",
        timeout,
    )
    key = "shared-context-event-routing-contract"
    scope_ref = "project:shared-context"
    resources = [
        {
            "resource_id": "local_event_evolution",
            "resource_type": "design_evolution",
            "title": "事件路由演进本机投影",
            "score": 9.0,
            "source": {
                "metadata": {
                    "design_object_key": key,
                    "governed_scope_ref": scope_ref,
                }
            },
        },
        {
            "resource_id": "canonical_event_evolution",
            "resource_type": "design_evolution",
            "title": "事件路由演进中央版本",
            "score": 9.0,
            "source": {
                "metadata": {
                    "design_object_key": key,
                    "governed_scope_ref": scope_ref,
                }
            },
        },
        {
            "resource_id": "cview_event_spec",
            "resource_type": "design_artifact",
            "title": "共享上下文通用事件与路由调度契约",
            "score": 8.0,
            "source": {
                "metadata": {
                    "design_object_key": key,
                    "governed_scope_ref": scope_ref,
                }
            },
        },
        *[
            {
                "resource_id": f"canonical_other_{index}",
                "resource_type": "design_evolution",
                "title": f"其它设计 {index}",
                "score": 1.0,
                "source": {
                    "metadata": {
                        "design_object_key": f"other-{index}",
                        "governed_scope_ref": scope_ref,
                    }
                },
            }
            for index in range(10)
        ],
    ]

    representatives = design_judgment_representatives(
        resources,
        limit=8,
    )
    ids = [item["resource_id"] for item in representatives]
    assert "canonical_event_evolution" in ids
    assert "local_event_evolution" not in ids
    assert "cview_event_spec" in ids
    assert design_search_plane_limit(
        8,
        "这个架构经历了什么变化，当前方案是什么？",
        {"question_types": []},
    ) == 24

    cache_store = JsonStore(
        ContextPaths(tmp_path / "home", tmp_path / "team")
    )
    ranked, judgment = apply_design_search_judgment(
        query="事件驱动多 Route 架构经历了什么变化，当前方案是什么？",
        query_plan={
            "terms": ["事件", "路由", "变化", "当前方案"],
            "question_types": [],
        },
        resources=resources,
        rerank="auto",
        permission_version="permission-v1",
        cache_root=tmp_path / "cache",
        cache_store=cache_store,
    )

    assert [item["resource_id"] for item in ranked[:2]] == [
        "canonical_event_evolution",
        "cview_event_spec",
    ]
    assert judgment["reason"] == "design_search_failed:TimeoutError"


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
            last_known_hash=sha256_text(resource_id),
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
            "status": "shared",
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

    # This unit replaces the immutable search readers with an in-memory
    # candidate set, but the public read path still requires an activated
    # generation.  Recovery of a missing pointer is maintenance work and is
    # covered separately.
    active_root = tmp_path / "active-search-generation"
    active_root.mkdir(parents=True)
    paths.team_search_current.parent.mkdir(parents=True, exist_ok=True)
    paths.team_search_current.write_text("{}", encoding="utf-8")
    registry._generic_authority_state = "materialized"
    registry.store.write_json(
        active_root / "version.json",
        {
            "catalog_version": "test-catalog",
            "permission_version": "test-permission",
        },
    )

    monkeypatch.setattr(registry, "list_projects", lambda: [])
    monkeypatch.setattr(registry, "_user_aliases", lambda: {})
    monkeypatch.setattr(registry, "_search_query_context", lambda _root: ([], {}))
    monkeypatch.setattr(registry, "_search_docs_snapshot", lambda *_args: docs)
    monkeypatch.setattr(
        registry,
        "_candidate_ids_for_query",
        lambda *_args, **_kwargs: (
            list(docs)[:CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT],
            {
                "term": min(
                    len(docs),
                    CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT,
                )
            },
            len(docs) > CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT,
        ),
    )
    monkeypatch.setattr(
        registry,
        "_active_search_root",
        lambda: active_root,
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
    assert result["manifest_hydrated_count"] == (
        CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT
    )
    assert len(reviewed) == 2 * CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT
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
        registered = post_json(
            base_url + "/owner-endpoints/register",
            {
                "endpoint_id": endpoint_id,
                "owner_user_id": owner_user_id,
                "team_id": team_id,
                "token": endpoint_secret,
                "status": "online",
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
            "index_kind": "central_search.v9",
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
            "index_kind": "generated_route_search.v9",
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
            assert response["reason"] == ""
            assert response["retryable"] is False
            assert response["partial_reasons"] == []
            assert response["truncated"] is (truncated_source is not None)
            assert response["source_statistics"] == {
                    "generic": {
                        "status": "ok",
                        "reason": "",
                        "retryable": False,
                        "candidate_scan_budget": 240,
                    "candidate_scanned": 11,
                    "truncated": truncated_source == "generic",
                    "index_kind": "central_search.v9",
                },
                    "artifact": {
                        "status": "ok",
                        "reason": "",
                        "retryable": False,
                    "candidate_scan_budget": 256,
                    "candidate_scanned": 17,
                    "truncated": truncated_source == "artifact",
                    "index_kind": "artifact_search_postings.v1",
                },
                    "generated": {
                        "status": "ok",
                        "reason": "",
                        "retryable": False,
                    "candidate_scan_budget": 256,
                    "candidate_scanned": 19,
                    "truncated": truncated_source == "generated",
                        "index_kind": "generated_route_search.v9",
                    "candidate_total_hint": 23,
                },
            }
            assert set(response) == {
                "status",
                "reason",
                "retryable",
                "partial_reasons",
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

        artifact["resources"] = [
            {
                "resource_id": "healthy-artifact",
                "title": "Healthy Artifact",
                "score": 1.0,
            }
        ]

        def generated_unavailable(*_args, **_kwargs):
            raise RuntimeError("generated index offline")

        monkeypatch.setattr(
            control.generated_repository,
            "search_resources",
            generated_unavailable,
        )
        partial = post_json(
            base_url + "/resources/search",
            payload,
            token="broker-token",
            extra_headers=headers,
        )
        assert partial["status"] == "partial"
        assert partial["reason"] == "central_search_planes_partial"
        assert partial["retryable"] is True
        assert partial["partial_reasons"] == [
            "generated:generated_search_unavailable:RuntimeError"
        ]
        assert [item["resource_id"] for item in partial["resources"]] == [
            "healthy-artifact"
        ]
        assert partial["source_statistics"]["artifact"]["status"] == "ok"
        assert partial["source_statistics"]["generated"] == {
            "status": "index_unavailable",
            "reason": "generated_search_unavailable:RuntimeError",
            "retryable": True,
            "candidate_scan_budget": 256,
            "candidate_scanned": 0,
            "truncated": False,
            "index_kind": "generated_route_search.v9",
            "candidate_total_hint": 0,
        }

        monkeypatch.setattr(
            TeamBroker,
            "search_meta",
            lambda *_args, **_kwargs: {
                "status": "ok",
                "reason": "",
                "retryable": False,
                "catalog_version": "generic-meta",
                "permission_version": "generic-permission",
                "schema_version": "central_search.v9",
            },
        )

        def artifact_meta_unavailable(*_args, **_kwargs):
            raise RuntimeError("artifact meta offline")

        monkeypatch.setattr(
            control.artifact_registry,
            "search_meta",
            artifact_meta_unavailable,
        )
        monkeypatch.setattr(
            control.generated_repository,
            "search_meta",
            lambda *_args, **_kwargs: {
                "status": "ok",
                "reason": "",
                "retryable": False,
                "catalog_version": "generated-meta",
                "permission_version": "generated-permission",
                "index_kind": "generated_route_search.v9",
            },
        )
        meta = post_json(
            base_url + "/resources/search-meta",
            {"workspace": None},
            token="broker-token",
            extra_headers=headers,
        )
        assert meta["status"] == "partial"
        assert meta["reason"] == "central_search_meta_planes_partial"
        assert meta["retryable"] is True
        assert meta["partial_reasons"] == [
            "artifact:artifact_search_meta_unavailable:RuntimeError"
        ]
        assert meta["planes"]["generic"]["status"] == "ok"
        assert meta["planes"]["generated"]["status"] == "ok"
        assert meta["planes"]["artifact"] == {
            "status": "index_unavailable",
            "reason": "artifact_search_meta_unavailable:RuntimeError",
            "retryable": True,
            "catalog_version": "",
            "permission_version": "",
            "index_kind": "sqlite_sparse_token_postings.v1",
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
