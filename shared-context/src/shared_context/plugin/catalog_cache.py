from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ..contracts.models import Identity, ResourceManifest, WorkspaceRecord
from ..contracts.serde import manifest_from_dict
from ..contracts.storage import JsonStore
from ..contracts.utils import now_iso, safe_name, to_plain


DEFAULT_VISIBLE_CATALOG_TTL_SECONDS = 300


class VisibleCatalogCache:
    """使用端可见目录缓存。

    只缓存用户可见的 Manifest 安全字段和版本信息，不缓存正文，也不替代
    get_context_pack / read-through 的权限判断。
    """

    def __init__(self, store: JsonStore, ttl_seconds: int = DEFAULT_VISIBLE_CATALOG_TTL_SECONDS):
        self.store = store
        self.paths = store.paths
        self.ttl_seconds = ttl_seconds

    def key(self, identity: Identity, workspace: WorkspaceRecord | None, scope: str = "all") -> str:
        workspace_id = workspace.workspace_id if workspace else "no-workspace"
        return safe_name(f"{identity.team_id}_{identity.user_id}_{workspace_id}_{scope}", "visible_catalog")

    def read(
        self,
        key: str,
        expected_catalog_version: str = "",
        expected_permission_version: str = "",
        allow_stale: bool = False,
    ) -> tuple[list[ResourceManifest], dict[str, Any]]:
        path = self._path(key)
        if not path.exists():
            return [], {"status": "miss", "reason": "cache_missing"}
        data = self.store.read_json(path, {})
        versions_match = (
            not expected_catalog_version
            or data.get("catalog_version") == expected_catalog_version
        ) and (
            not expected_permission_version
            or data.get("permission_version") == expected_permission_version
        )
        expired = float(data.get("expires_at_epoch", 0)) <= time.time()
        if not versions_match:
            return [], {"status": "stale", "reason": "version_changed"}
        if expired and not allow_stale:
            return [], {"status": "stale", "reason": "ttl_expired"}
        resources = [manifest_from_dict(item) for item in data.get("resources", [])]
        return resources, {
            "status": "hit" if not expired else "stale_hit",
            "cache_key": key,
            "catalog_version": data.get("catalog_version", ""),
            "permission_version": data.get("permission_version", ""),
            "generated_at": data.get("generated_at", ""),
            "expires_at": data.get("expires_at", ""),
            "reason": "ok" if not expired else "ttl_expired_but_allowed",
        }

    def write(
        self,
        key: str,
        resources: list[ResourceManifest],
        catalog_version: str = "",
        permission_version: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        payload = {
            "cache_key": key,
            "generated_at": now_iso(),
            "generated_at_epoch": now,
            "expires_at_epoch": now + self.ttl_seconds,
            "ttl_seconds": self.ttl_seconds,
            "catalog_version": catalog_version,
            "permission_version": permission_version,
            "resources": [safe_manifest(item) for item in resources],
            "does_not_cache_raw_text": True,
        }
        self.store.write_json(self._path(key), payload)
        return {
            "status": "stored",
            "cache_key": key,
            "resource_count": len(resources),
            "catalog_version": catalog_version,
            "permission_version": permission_version,
            "ttl_seconds": self.ttl_seconds,
        }

    def _path(self, key: str) -> Path:
        return self.paths.visible_catalog_cache / f"{safe_name(key, 'visible_catalog')}.json"


def safe_manifest(resource: ResourceManifest) -> dict[str, Any]:
    data = to_plain(resource)
    source = data.get("source", {})
    data["source"] = {
        "source_type": source.get("source_type", ""),
        "locator": "",
        "path_display": source.get("path_display", ""),
        "repo_fingerprint": source.get("repo_fingerprint", ""),
        "relative_path": source.get("relative_path", ""),
        "owner_endpoint_id": source.get("owner_endpoint_id", ""),
        "last_known_hash": source.get("last_known_hash", ""),
        "last_seen_at": source.get("last_seen_at", ""),
        "metadata": {
            "cached_manifest_only": True,
            "source_locator_removed": bool(source.get("locator")),
        },
    }
    return data
