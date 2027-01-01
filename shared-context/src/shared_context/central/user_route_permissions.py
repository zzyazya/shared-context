from __future__ import annotations

from pathlib import Path
from typing import Any

from ..contracts.governance import AuthenticatedPrincipal
from ..contracts.paths import ContextPaths
from ..contracts.storage import JsonStore
from ..contracts.utils import now_iso


USER_DISTILLATION_ROUTE_PERMISSION_SCHEMA = (
    "user_distillation_route_permission.v1"
)


class UserDistillationRoutePermissionStore:
    """Central owner-level switch for publishing and consuming Route 3 cards."""

    def __init__(self, paths: ContextPaths | Path) -> None:
        self.paths = (
            paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        )
        self.store = JsonStore(self.paths)
        self.path = (
            self.paths.team_root
            / "user-distillation"
            / "route-permissions.json"
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def set_enabled(
        self,
        principal: AuthenticatedPrincipal,
        enabled: bool,
    ) -> dict[str, Any]:
        self._require_principal(principal)
        if not isinstance(enabled, bool):
            raise ValueError("user_distillation_route_permission_boolean_required")
        with self.store.lock():
            catalog = self.store.read_json(
                self.path,
                {
                    "schema_version": USER_DISTILLATION_ROUTE_PERMISSION_SCHEMA,
                    "revision": 0,
                    "permissions": [],
                },
            )
            rows = [
                dict(item)
                for item in catalog.get("permissions", [])
                if isinstance(item, dict)
                and not (
                    item.get("owner_user_id") == principal.user_id
                    and item.get("team_id") == principal.team_id
                )
            ]
            current = self.get(principal.user_id, principal.team_id)
            changed = current is None or bool(current["enabled"]) != enabled
            revision = int(catalog.get("revision", 0) or 0) + (1 if changed else 0)
            row = {
                "owner_user_id": principal.user_id,
                "team_id": principal.team_id,
                "enabled": enabled,
                "revision": revision,
                "updated_by_endpoint_id": principal.endpoint_id,
                "updated_at": now_iso(),
            }
            rows.append(row)
            rows.sort(
                key=lambda item: (
                    str(item.get("team_id", "")),
                    str(item.get("owner_user_id", "")),
                )
            )
            self.store.write_json(
                self.path,
                {
                    "schema_version": USER_DISTILLATION_ROUTE_PERMISSION_SCHEMA,
                    "revision": revision,
                    "permissions": rows,
                },
            )
        return {
            "status": "updated" if changed else "unchanged",
            **row,
        }

    def get(self, owner_user_id: str, team_id: str) -> dict[str, Any] | None:
        catalog = self.store.read_json(
            self.path,
            {
                "schema_version": USER_DISTILLATION_ROUTE_PERMISSION_SCHEMA,
                "revision": 0,
                "permissions": [],
            },
        )
        for item in catalog.get("permissions", []):
            if (
                isinstance(item, dict)
                and item.get("owner_user_id") == owner_user_id
                and item.get("team_id") == team_id
            ):
                return dict(item)
        return None

    def status(self, principal: AuthenticatedPrincipal) -> dict[str, Any]:
        self._require_principal(principal)
        current = self.get(principal.user_id, principal.team_id)
        return {
            "status": "ok",
            "owner_user_id": principal.user_id,
            "team_id": principal.team_id,
            "enabled": bool(current and current.get("enabled") is True),
            "revision": int((current or {}).get("revision", 0) or 0),
            "updated_at": str((current or {}).get("updated_at", "")),
        }

    def is_enabled(self, owner_user_id: str, team_id: str) -> bool:
        current = self.get(str(owner_user_id), str(team_id))
        return bool(current and current.get("enabled") is True)

    @staticmethod
    def _require_principal(principal: AuthenticatedPrincipal) -> None:
        if not principal.user_id or not principal.endpoint_id or not principal.team_id:
            raise PermissionError("authenticated_principal_required")

    def migrate_user(self, old_user_id: str, new_user_id: str) -> int:
        old_id = str(old_user_id or "").strip()
        new_id = str(new_user_id or "").strip()
        if not old_id or not new_id or old_id == new_id:
            return 0
        with self.store.lock():
            catalog = self.store.read_json(
                self.path,
                {
                    "schema_version": USER_DISTILLATION_ROUTE_PERMISSION_SCHEMA,
                    "revision": 0,
                    "permissions": [],
                },
            )
            rows: list[dict[str, Any]] = []
            migrated = 0
            for item in catalog.get("permissions", []):
                if not isinstance(item, dict):
                    continue
                entry = dict(item)
                if entry.get("owner_user_id") == old_id:
                    entry["owner_user_id"] = new_id
                    entry["updated_at"] = now_iso()
                    migrated += 1
                rows.append(entry)
            if migrated:
                rows.sort(
                    key=lambda item: (
                        str(item.get("team_id", "")),
                        str(item.get("owner_user_id", "")),
                    )
                )
                self.store.write_json(
                    self.path,
                    {
                        "schema_version": USER_DISTILLATION_ROUTE_PERMISSION_SCHEMA,
                        "revision": int(catalog.get("revision", 0) or 0) + 1,
                        "permissions": rows,
                    },
                )
            return migrated


__all__ = [
    "USER_DISTILLATION_ROUTE_PERMISSION_SCHEMA",
    "UserDistillationRoutePermissionStore",
]
