from __future__ import annotations

import time
from pathlib import Path

from shared_context.contracts.models import Identity
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.storage import JsonStore
from shared_context.plugin.search_cache import CentralSearchResultCache


def test_central_search_cache_persists_fingerprint_but_not_raw_query(
    tmp_path: Path,
) -> None:
    store = JsonStore(ContextPaths(tmp_path / "local", tmp_path / "team"))
    cache = CentralSearchResultCache(store)
    identity = Identity("gz1270", "endpoint-a", team_id="team-a")
    query = "这个项目开发时要遵守什么规则"
    key = cache.key(identity, None, query, "all", 10, "auto")

    cache.write(
        key,
        {
            "status": "ok",
            "catalog_version": "catalog-1",
            "permission_version": "permission-1",
            "query_plan": {"query": query, "terms": ["项目", "规则"]},
            "resources": [{"resource_id": "resource-a", "summary": "规则摘要"}],
        },
    )

    persisted = cache._path(key).read_text(encoding="utf-8")
    assert query not in persisted
    assert '"query"' not in persisted
    assert '"does_not_cache_query": true' in persisted
    cached, status = cache.read(key, "catalog-1", "permission-1")
    assert status["status"] == "hit"
    assert cached is not None
    assert cached["query_plan"] == {"terms": ["项目", "规则"]}
    assert not (store.paths.central_search_cache / "candidates").exists()


def test_expired_central_search_cache_file_is_deleted(tmp_path: Path) -> None:
    store = JsonStore(ContextPaths(tmp_path / "local", tmp_path / "team"))
    cache = CentralSearchResultCache(store, ttl_seconds=1)
    identity = Identity("gz1270", "endpoint-a", team_id="team-a")
    key = cache.key(identity, None, "规则", "all", 10, "auto")
    cache.write(
        key,
        {
            "status": "ok",
            "catalog_version": "catalog-1",
            "permission_version": "permission-1",
            "resources": [],
        },
    )
    path = cache._path(key)
    payload = store.read_json(path, {})
    payload["expires_at_epoch"] = time.time() - 1
    store.write_json(path, payload)

    cached, status = cache.read(key, "catalog-1", "permission-1")
    assert cached is None
    assert status == {"status": "stale", "reason": "ttl_expired"}
    assert not path.exists()


def test_partial_central_search_result_is_never_persisted(tmp_path: Path) -> None:
    store = JsonStore(ContextPaths(tmp_path / "local", tmp_path / "team"))
    cache = CentralSearchResultCache(store)
    identity = Identity("gz1270", "endpoint-a", team_id="team-a")
    key = cache.key(identity, None, "规则", "all", 10, "auto")

    result = cache.write(
        key,
        {
            "status": "partial",
            "reason": "central_search_planes_partial",
            "catalog_version": "catalog-1",
            "permission_version": "permission-1",
            "resources": [{"resource_id": "healthy-plane-result"}],
        },
    )

    assert result == {
        "status": "skipped",
        "reason": "non_authoritative_result_not_cacheable",
        "cache_key": key,
    }
    assert not cache._path(key).exists()


def test_central_search_cache_separates_fast_and_semantic_rerank(
    tmp_path: Path,
) -> None:
    store = JsonStore(ContextPaths(tmp_path / "local", tmp_path / "team"))
    cache = CentralSearchResultCache(store)
    identity = Identity("gz1270", "endpoint-a", team_id="team-a")

    fast = cache.key(identity, None, "规则", "all", 10, "off")
    semantic = cache.key(identity, None, "规则", "all", 10, "auto")

    assert fast != semantic
