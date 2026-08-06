from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ..contracts.models import Identity, WorkspaceRecord
from ..contracts.storage import JsonStore
from ..contracts.utils import now_iso, safe_name, sha256_text

DEFAULT_CENTRAL_SEARCH_TTL_SECONDS = 300


class CentralSearchResultCache:
    """短期缓存中央服 /resources/search 结果。

    只缓存 compact candidates 和版本，不缓存同事正文，也不替代中央服搜索。
    """

    def __init__(self, store: JsonStore, ttl_seconds: int = DEFAULT_CENTRAL_SEARCH_TTL_SECONDS):
        self.store = store
        self.paths = store.paths
        self.ttl_seconds = ttl_seconds

    def key(
        self,
        identity: Identity,
        workspace: WorkspaceRecord | None,
        query: str,
        scope: str,
        limit: int,
        rerank: str,
    ) -> str:
        workspace_id = workspace.workspace_id if workspace else "no-workspace"
        fingerprint = sha256_text(
            f"{identity.team_id}|{identity.user_id}|{workspace_id}|"
            f"{scope}|{limit}|{rerank}|{query}"
        )[:32]
        return safe_name(f"central_search_{fingerprint}", "central_search")

    def read(self, key: str, expected_catalog_version: str = "", expected_permission_version: str = "") -> tuple[dict[str, Any] | None, dict[str, Any]]:
        path = self._path(key)
        if not path.exists():
            return None, {"status": "miss", "reason": "cache_missing"}
        data = self.store.read_json(path, {})
        versions_match = (
            not expected_catalog_version
            or data.get("catalog_version") == expected_catalog_version
        ) and (
            not expected_permission_version
            or data.get("permission_version") == expected_permission_version
        )
        if not versions_match:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return None, {"status": "stale", "reason": "version_changed"}
        if float(data.get("expires_at_epoch", 0)) <= time.time():
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return None, {"status": "stale", "reason": "ttl_expired"}
        cached_result = strip_raw_search_query(data.get("result", {}))
        if not isinstance(cached_result, dict) or cached_result.get(
            "status"
        ) != "ok":
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return None, {
                "status": "stale",
                "reason": "non_authoritative_result_not_cacheable",
            }
        return cached_result, {
            "status": "hit",
            "cache_key": key,
            "catalog_version": data.get("catalog_version", ""),
            "permission_version": data.get("permission_version", ""),
            "generated_at": data.get("generated_at", ""),
        }

    def write(self, key: str, result: dict[str, Any]) -> dict[str, Any]:
        if result.get("status") != "ok":
            return {
                "status": "skipped",
                "reason": "non_authoritative_result_not_cacheable",
                "cache_key": key,
            }
        now = time.time()
        cached_result = strip_raw_search_query(result)
        payload = {
            "cache_key": key,
            "generated_at": now_iso(),
            "generated_at_epoch": now,
            "expires_at_epoch": now + self.ttl_seconds,
            "ttl_seconds": self.ttl_seconds,
            "catalog_version": result.get("catalog_version", ""),
            "permission_version": result.get("permission_version", ""),
            "result": {
                **cached_result,
                "does_not_return_raw_text": True,
            },
            "does_not_cache_raw_text": True,
            "does_not_cache_query": True,
        }
        self.store.write_json(self._path(key), payload)
        return {
            "status": "stored",
            "cache_key": key,
            "catalog_version": result.get("catalog_version", ""),
            "permission_version": result.get("permission_version", ""),
            "resource_count": len(result.get("resources", [])),
            "ttl_seconds": self.ttl_seconds,
        }

    def _path(self, key: str) -> Path:
        return self.paths.central_search_results_cache / f"{safe_name(key, 'central_search')}.json"


def strip_raw_search_query(value: Any) -> Any:
    """Remove caller-authored query text before a search result is persisted."""

    if isinstance(value, dict):
        return {
            key: strip_raw_search_query(item)
            for key, item in value.items()
            if key not in {"query", "raw_query"}
        }
    if isinstance(value, list):
        return [strip_raw_search_query(item) for item in value]
    return value
