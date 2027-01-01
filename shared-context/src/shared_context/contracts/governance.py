from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
from pathlib import Path
from typing import Any, Iterable

from .models import Identity, ProjectRecord
from .identity import validate_user_id
from .paths import ContextPaths
from .storage import JsonStore
from .utils import now_iso, stable_id, to_plain


USER_OWNER_SYNC_CONTRACT = "user_owner_sync.v1"


def owner_team_handbook_scope_ref(team_id: str, owner_user_id: str) -> str:
    """Return the one stable team Handbook scope for an authenticated owner."""

    team = str(team_id).strip()
    owner = validate_user_id(str(owner_user_id).strip())
    if not team:
        raise GovernanceAuthorizationError("owner_team_handbook_team_required")
    return stable_id("scope", f"owner-team-handbook:{team}:{owner}")


class GovernanceAuthorizationError(PermissionError):
    pass


class GovernanceConflictError(RuntimeError):
    pass


class EndpointCredentialError(GovernanceAuthorizationError):
    pass


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    user_id: str
    endpoint_id: str
    team_id: str
    roles: tuple[str, ...] = ()
    authenticated_at: str = field(default_factory=now_iso)

    @classmethod
    def from_identity(cls, identity: Identity, endpoint_id: str | None = None) -> "AuthenticatedPrincipal":
        user_id = identity.user_id.strip()
        endpoint = (endpoint_id or identity.local_device_id).strip()
        team_id = identity.team_id.strip()
        if not user_id or not endpoint or not team_id:
            raise GovernanceAuthorizationError("authenticated_principal_incomplete")
        return cls(user_id=user_id, endpoint_id=endpoint, team_id=team_id)


@dataclass
class GovernedScopeRecord:
    scope_ref: str
    scope_type: str
    subject_id: str
    owner_user_ids: list[str]
    access_principals: list[str]
    parent_refs: list[str] = field(default_factory=list)
    identity_fact_refs: list[str] = field(default_factory=list)
    binding_source: str = ""
    acl_version: int = 1
    lifecycle_epoch: int = 1
    lifecycle_status: str = "active"
    allowed_operations: list[str] = field(
        default_factory=lambda: [
            "discover",
            "read",
            "search",
            "propose",
            "confirm",
            "share",
            "unshare",
            "revoke",
            "delete",
        ]
    )
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)


class GovernedScopeDirectory:
    """Versioned, principal-first scope read model.

    Identity remains the source of truth. This directory only materializes opaque,
    versioned authorization records and a monotonic change feed.
    """

    def __init__(
        self,
        paths: ContextPaths | Path,
        *,
        storage_plane: str = "central_authority",
    ):
        if isinstance(paths, ContextPaths):
            self.paths = paths
        else:
            self.paths = ContextPaths(Path(paths))
        if storage_plane not in {"central_authority", "local_replica"}:
            raise ValueError("governed_scope_storage_plane_invalid")
        self.storage_plane = storage_plane
        self.store = JsonStore(self.paths)
        self.root = (
            self.paths.team_root / "governed-scopes"
            if storage_plane == "central_authority"
            else self.paths.runtime
            / "governance-sync"
            / "governed-scope-replica"
        )
        self.catalog_path = self.root / "catalog.json"
        self.feed_path = self.root / "changes.jsonl"
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.catalog_path.exists():
            with self.store.lock():
                if not self.catalog_path.exists():
                    self.store.write_json(
                        self.catalog_path,
                        {
                            "revision": 0,
                            "storage_plane": self.storage_plane,
                            "scopes": [],
                        },
                    )

    def resolve_owner_private_scope(self, principal: AuthenticatedPrincipal) -> GovernedScopeRecord:
        self._require_principal(principal)
        scope_ref = stable_id("scope", f"owner-private:{principal.team_id}:{principal.user_id}")
        # Resolution is a get-or-create authority operation.  Admission can
        # prepare several independent projections concurrently, so the read
        # and first insert must share one lock instead of racing on version 0.
        with self.store.lock():
            existing = self.get_governed_scope(scope_ref)
            if existing:
                self._authorize_record(
                    principal,
                    existing,
                    "read",
                    expected_acl_version=existing.acl_version,
                )
                return existing
            record = GovernedScopeRecord(
                scope_ref=scope_ref,
                scope_type="owner_private_professional",
                subject_id=principal.user_id,
                owner_user_ids=[principal.user_id],
                access_principals=[f"user:{principal.user_id}"],
                identity_fact_refs=[
                    f"identity:{principal.user_id}",
                    f"team:{principal.team_id}",
                ],
                binding_source="authenticated_identity",
            )
            return self._upsert_projected_scope(
                record,
                expected_acl_version=0,
                already_locked=True,
            )

    def resolve_owner_team_handbook_scope(
        self,
        principal: AuthenticatedPrincipal,
    ) -> GovernedScopeRecord:
        """Resolve the stable team-visible publication scope for one owner.

        Route 3 cards remain owner-governed canonical assets, but their normal
        consumption scope is the owner's whole authenticated team.  The local
        replica may only consume the centrally projected record; it never
        invents an ACL locally.
        """

        self._require_principal(principal)
        scope_ref = owner_team_handbook_scope_ref(
            principal.team_id,
            principal.user_id,
        )
        existing = self.get_governed_scope(scope_ref)
        if existing:
            self._authorize_record(
                principal,
                existing,
                "read",
                expected_acl_version=existing.acl_version,
                expected_lifecycle_epoch=existing.lifecycle_epoch,
            )
            return existing
        if self.storage_plane != "central_authority":
            raise GovernanceAuthorizationError(
                "owner_team_handbook_scope_not_projected"
            )
        with self.store.lock():
            existing = self.get_governed_scope(scope_ref)
            if existing:
                self._authorize_record(
                    principal,
                    existing,
                    "read",
                    expected_acl_version=existing.acl_version,
                    expected_lifecycle_epoch=existing.lifecycle_epoch,
                )
                return existing
            record = GovernedScopeRecord(
                scope_ref=scope_ref,
                scope_type="owner_team_handbook",
                subject_id=principal.user_id,
                owner_user_ids=[principal.user_id],
                access_principals=[f"team:{principal.team_id}"],
                identity_fact_refs=[
                    f"identity:{principal.user_id}",
                    f"team:{principal.team_id}",
                ],
                binding_source="authenticated_identity_team",
            )
            return self._upsert_projected_scope(
                record,
                expected_acl_version=0,
                already_locked=True,
            )

    def resolve_workspace_project_scope(
        self,
        principal: AuthenticatedPrincipal,
        workspace_id: str,
    ) -> GovernedScopeRecord:
        self._require_principal(principal)
        workspace_ref = f"workspace:{str(workspace_id).strip()}"
        if workspace_ref == "workspace:":
            raise GovernanceAuthorizationError("workspace_id_required")
        matches = [
            scope_from_dict(raw)
            for raw in self._catalog().get("scopes", [])
            if raw.get("scope_type") == "project"
            and workspace_ref in set(raw.get("identity_fact_refs", []))
        ]
        if not matches:
            raise GovernanceAuthorizationError("workspace_project_scope_not_projected")
        if len(matches) != 1:
            raise GovernanceConflictError("workspace_project_scope_ambiguous")
        record = matches[0]
        self._authorize_record(
            principal,
            record,
            "read",
            expected_acl_version=record.acl_version,
            expected_lifecycle_epoch=record.lifecycle_epoch,
        )
        return record

    def get_governed_scope(self, scope_ref: str) -> GovernedScopeRecord | None:
        for raw in self._catalog().get("scopes", []):
            if raw.get("scope_ref") == scope_ref:
                return scope_from_dict(raw)
        return None

    def authorize_governed_scope(
        self,
        principal: AuthenticatedPrincipal,
        scope_ref: str,
        operation: str,
        expected_acl_version: int,
        expected_lifecycle_epoch: int | None = None,
    ) -> GovernedScopeRecord:
        self._require_principal(principal)
        record = self.get_governed_scope(scope_ref)
        if record is None:
            raise GovernanceAuthorizationError("governed_scope_not_found")
        self._authorize_record(
            principal,
            record,
            operation,
            expected_acl_version=expected_acl_version,
            expected_lifecycle_epoch=expected_lifecycle_epoch,
        )
        return record

    def list_authorized_governed_scopes(
        self,
        principal: AuthenticatedPrincipal,
        operation: str,
        cursor: int = 0,
        limit: int = 100,
        expected_catalog_revision: int | None = None,
    ) -> dict[str, Any]:
        self._require_principal(principal)
        catalog = self._catalog()
        catalog_revision = int(catalog.get("revision", 0) or 0)
        if (
            expected_catalog_revision is not None
            and int(expected_catalog_revision) != catalog_revision
        ):
            raise GovernanceConflictError("governed_scope_catalog_revision_changed")
        records: list[GovernedScopeRecord] = []
        for raw in catalog.get("scopes", []):
            record = scope_from_dict(raw)
            try:
                self._authorize_record(principal, record, operation, expected_acl_version=record.acl_version)
            except GovernanceAuthorizationError:
                continue
            records.append(record)
        records.sort(key=lambda item: item.scope_ref)
        start = max(0, int(cursor))
        page = records[start : start + max(1, min(int(limit), 500))]
        next_cursor = start + len(page)
        return {
            "items": [to_plain(item) for item in page],
            "cursor": start,
            "next_cursor": next_cursor if next_cursor < len(records) else None,
            "catalog_revision": catalog_revision,
        }

    def collect_authorized_governed_scopes(
        self,
        principal: AuthenticatedPrincipal,
        operation: str,
        *,
        max_records: int = 5000,
    ) -> dict[str, Any]:
        """Read one revision-stable authorized snapshot with a hard bound.

        Internal authorization consumers must not silently treat the first
        page as the complete principal.  A changing catalog, repeated cursor,
        duplicate scope, or an account exceeding the explicit bound fails
        closed instead of dropping grants or returning a partial ACL view.
        """

        record_limit = max(1, min(int(max_records), 50_000))
        cursor = 0
        expected_revision: int | None = None
        items: list[dict[str, Any]] = []
        seen_refs: set[str] = set()
        while True:
            page = self.list_authorized_governed_scopes(
                principal,
                operation,
                cursor=cursor,
                limit=min(500, record_limit + 1),
                expected_catalog_revision=expected_revision,
            )
            revision = int(page.get("catalog_revision", -1))
            if revision < 0:
                raise GovernanceConflictError(
                    "governed_scope_catalog_revision_missing"
                )
            if expected_revision is None:
                expected_revision = revision
            elif revision != expected_revision:
                raise GovernanceConflictError(
                    "governed_scope_catalog_revision_changed"
                )
            for raw in page.get("items", []):
                scope_ref = str(raw.get("scope_ref", ""))
                if not scope_ref or scope_ref in seen_refs:
                    raise GovernanceConflictError(
                        "governed_scope_snapshot_identity_invalid"
                    )
                seen_refs.add(scope_ref)
                items.append(dict(raw))
                if len(items) > record_limit:
                    raise GovernanceConflictError(
                        "governed_scope_authorized_snapshot_limit_exceeded"
                    )
            next_cursor = page.get("next_cursor")
            if next_cursor is None:
                break
            parsed_cursor = int(next_cursor)
            if parsed_cursor <= cursor:
                raise GovernanceConflictError(
                    "governed_scope_catalog_cursor_invalid"
                )
            cursor = parsed_cursor
        return {
            "items": items,
            "catalog_revision": int(expected_revision or 0),
        }

    def replace_central_authorized_snapshot(
        self,
        principal: AuthenticatedPrincipal,
        records: Iterable[dict[str, Any]],
        *,
        source_catalog_revision: int,
    ) -> dict[str, Any]:
        """Replace the local authorization replica with one central snapshot.

        This is the only client-side import boundary.  It accepts exact central
        scope facts and never derives membership, scope ids, or ACL versions
        from a Route request, workspace path, or model output.
        """

        self._require_principal(principal)
        if self.storage_plane != "local_replica":
            raise GovernanceConflictError(
                "central_scope_authority_snapshot_replace_forbidden"
            )
        source_revision = int(source_catalog_revision)
        if source_revision < 0:
            raise GovernanceConflictError("governed_scope_source_revision_invalid")
        imported: list[GovernedScopeRecord] = []
        seen: set[str] = set()
        for raw in records:
            if not isinstance(raw, dict):
                raise GovernanceConflictError("governed_scope_snapshot_record_invalid")
            record = scope_from_dict(raw)
            if not record.scope_ref or record.scope_ref in seen:
                raise GovernanceConflictError("governed_scope_snapshot_identity_invalid")
            if record.lifecycle_status != "active":
                raise GovernanceConflictError("governed_scope_snapshot_active_only")
            if record.acl_version < 1 or record.lifecycle_epoch < 1:
                raise GovernanceConflictError("governed_scope_snapshot_version_invalid")
            if not self._principal_has_access(principal, record):
                raise GovernanceAuthorizationError(
                    "governed_scope_snapshot_access_required"
                )
            if record.scope_type == "owner_private_professional":
                expected_ref = stable_id(
                    "scope",
                    f"owner-private:{principal.team_id}:{principal.user_id}",
                )
                if (
                    record.scope_ref != expected_ref
                    or record.subject_id != principal.user_id
                    or record.binding_source != "authenticated_identity"
                    or set(record.owner_user_ids) != {principal.user_id}
                    or set(record.access_principals)
                    != {f"user:{principal.user_id}"}
                    or f"team:{principal.team_id}" not in set(record.identity_fact_refs)
                ):
                    raise GovernanceConflictError("owner_private_scope_projection_invalid")
            elif record.scope_type == "owner_team_handbook":
                expected_ref = stable_id(
                    "scope",
                    f"owner-team-handbook:{principal.team_id}:{record.subject_id}",
                )
                if (
                    record.scope_ref != expected_ref
                    or record.binding_source != "authenticated_identity_team"
                    or set(record.owner_user_ids) != {record.subject_id}
                    or set(record.access_principals)
                    != {f"team:{principal.team_id}"}
                    or f"identity:{record.subject_id}"
                    not in set(record.identity_fact_refs)
                    or f"team:{principal.team_id}"
                    not in set(record.identity_fact_refs)
                ):
                    raise GovernanceConflictError(
                        "owner_team_handbook_scope_projection_invalid"
                    )
            elif record.scope_type == "project":
                if (
                    record.scope_ref
                    != GovernedScopeProjector.project_scope_ref(record.subject_id)
                    or record.binding_source != "central_project_record"
                    or f"project:{record.subject_id}" not in set(record.identity_fact_refs)
                ):
                    raise GovernanceConflictError("project_scope_projection_invalid")
            else:
                raise GovernanceConflictError("governed_scope_snapshot_type_unsupported")
            seen.add(record.scope_ref)
            imported.append(record)

        imported.sort(key=lambda item: item.scope_ref)
        with self.store.lock():
            current = self.store.read_json(
                self.catalog_path,
                {"revision": 0, "central_source_revision": -1, "scopes": []},
            )
            current_rows = list(current.get("scopes", []))
            next_rows = [to_plain(item) for item in imported]
            if (
                current_rows == next_rows
                and int(current.get("central_source_revision", -1)) == source_revision
            ):
                return {
                    "status": "unchanged",
                    "scope_count": len(next_rows),
                    "source_catalog_revision": source_revision,
                    "local_catalog_revision": int(current.get("revision", 0) or 0),
                }
            local_revision = int(current.get("revision", 0) or 0) + 1
            self.store.write_json(
                self.catalog_path,
                {
                    "revision": local_revision,
                    "storage_plane": self.storage_plane,
                    "central_source_revision": source_revision,
                    "scopes": next_rows,
                },
            )
            old_by_ref = {
                str(item.get("scope_ref", "")): item
                for item in current_rows
                if item.get("scope_ref")
            }
            new_by_ref = {item.scope_ref: item for item in imported}
            for scope_ref in sorted(set(old_by_ref) | set(new_by_ref)):
                next_record = new_by_ref.get(scope_ref)
                old = old_by_ref.get(scope_ref, {})
                if next_record is not None and old == to_plain(next_record):
                    continue
                self.store.append_jsonl(
                    self.feed_path,
                    {
                        "cursor": len(self._feed_rows_unlocked()) + 1,
                        "scope_ref": scope_ref,
                        "acl_version": int(
                            next_record.acl_version
                            if next_record is not None
                            else old.get("acl_version", 0) or 0
                        ),
                        "lifecycle_epoch": int(
                            next_record.lifecycle_epoch
                            if next_record is not None
                            else old.get("lifecycle_epoch", 0) or 0
                        ),
                        "lifecycle_status": (
                            next_record.lifecycle_status
                            if next_record is not None
                            else "revoked"
                        ),
                        "changed_at": now_iso(),
                        "projection_source": "central_authorized_snapshot",
                    },
                )
        return {
            "status": "updated",
            "scope_count": len(imported),
            "source_catalog_revision": source_revision,
            "local_catalog_revision": local_revision,
        }

    def resolve_scope_change_feed(self, cursor: int = 0, limit: int = 200) -> dict[str, Any]:
        rows = self._feed_rows()
        start = max(0, int(cursor))
        page = rows[start : start + max(1, min(int(limit), 1000))]
        next_cursor = start + len(page)
        return {
            "changes": page,
            "cursor": start,
            "next_cursor": next_cursor if next_cursor < len(rows) else None,
            "high_watermark": len(rows),
        }

    def _upsert_projected_scope(
        self,
        record: GovernedScopeRecord,
        *,
        expected_acl_version: int,
        already_locked: bool = False,
    ) -> GovernedScopeRecord:
        if not record.binding_source or not record.identity_fact_refs:
            raise GovernanceConflictError("scope_projection_fact_source_required")
        if record.lifecycle_status not in {"active", "revoked"}:
            raise ValueError("invalid_scope_lifecycle_status")
        if already_locked:
            return self._upsert_projected_scope_unlocked(
                record,
                expected_acl_version=expected_acl_version,
            )
        with self.store.lock():
            return self._upsert_projected_scope_unlocked(
                record,
                expected_acl_version=expected_acl_version,
            )

    def _upsert_projected_scope_unlocked(
        self,
        record: GovernedScopeRecord,
        *,
        expected_acl_version: int,
    ) -> GovernedScopeRecord:
        catalog = self.store.read_json(self.catalog_path, {"revision": 0, "scopes": []})
        rows = list(catalog.get("scopes", []))
        current = next((scope_from_dict(row) for row in rows if row.get("scope_ref") == record.scope_ref), None)
        actual_version = current.acl_version if current else 0
        if actual_version != int(expected_acl_version):
            raise GovernanceConflictError(
                f"scope_acl_version_conflict:{record.scope_ref}:{expected_acl_version}:{actual_version}"
            )
        if current:
            if scope_projection_payload(current) == scope_projection_payload(record):
                return current
            record.created_at = current.created_at
            record.acl_version = current.acl_version + 1
            record.lifecycle_epoch = max(
                current.lifecycle_epoch + int(current.lifecycle_status != record.lifecycle_status),
                record.lifecycle_epoch,
            )
        else:
            record.acl_version = 1
            record.lifecycle_epoch = max(1, record.lifecycle_epoch)
        record.updated_at = now_iso()
        rows = [row for row in rows if row.get("scope_ref") != record.scope_ref]
        rows.append(to_plain(record))
        revision = int(catalog.get("revision", 0)) + 1
        self.store.write_json(
            self.catalog_path,
            {
                **catalog,
                "revision": revision,
                "storage_plane": self.storage_plane,
                "scopes": rows,
            },
        )
        self.store.append_jsonl(
            self.feed_path,
            {
                "cursor": len(self._feed_rows_unlocked()) + 1,
                "scope_ref": record.scope_ref,
                "acl_version": record.acl_version,
                "lifecycle_epoch": record.lifecycle_epoch,
                "lifecycle_status": record.lifecycle_status,
                "changed_at": record.updated_at,
            },
        )
        return record

    def _authorize_record(
        self,
        principal: AuthenticatedPrincipal,
        record: GovernedScopeRecord,
        operation: str,
        *,
        expected_acl_version: int,
        expected_lifecycle_epoch: int | None = None,
    ) -> None:
        if record.lifecycle_status != "active":
            raise GovernanceAuthorizationError("governed_scope_revoked")
        if int(expected_acl_version) != record.acl_version:
            raise GovernanceConflictError("governed_scope_acl_stale")
        if expected_lifecycle_epoch is not None and int(expected_lifecycle_epoch) != record.lifecycle_epoch:
            raise GovernanceConflictError("governed_scope_lifecycle_stale")
        if operation not in set(record.allowed_operations):
            raise GovernanceAuthorizationError("governed_scope_operation_forbidden")
        if not self._principal_has_access(principal, record):
            raise GovernanceAuthorizationError("governed_scope_access_required")

    @staticmethod
    def _principal_has_access(
        principal: AuthenticatedPrincipal,
        record: GovernedScopeRecord,
    ) -> bool:
        principals = set(record.access_principals)
        return bool(
            {
                f"user:{principal.user_id}",
                f"team:{principal.team_id}",
            }
            & principals
        )

    def _require_principal(self, principal: AuthenticatedPrincipal) -> None:
        if not principal.user_id or not principal.endpoint_id or not principal.team_id:
            raise GovernanceAuthorizationError("authenticated_principal_required")

    def _catalog(self) -> dict[str, Any]:
        return self.store.read_json(self.catalog_path, {"revision": 0, "scopes": []})

    def _feed_rows(self) -> list[dict[str, Any]]:
        if not self.feed_path.exists():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.feed_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            import json

            value = json.loads(line)
            if isinstance(value, dict):
                rows.append(value)
        return rows

    def _feed_rows_unlocked(self) -> list[dict[str, Any]]:
        return self._feed_rows()


class GovernedScopeProjector:
    """Trusted projection boundary for central Identity/Project facts.

    Routes receive only ``GovernedScopeDirectory``.  They can resolve and
    authorize existing scopes, but cannot mint project/team membership from a
    request body, workspace path, or model output.
    """

    def __init__(self, directory: GovernedScopeDirectory):
        self.directory = directory

    @staticmethod
    def project_scope_ref(project_id: str) -> str:
        project_key = str(project_id).strip()
        if not project_key:
            raise ValueError("project_id_required")
        return stable_id("scope", f"central-project:{project_key}")

    def project_project_record(
        self,
        project: ProjectRecord,
        *,
        already_locked: bool = False,
    ) -> GovernedScopeRecord:
        project_id = str(project.project_id).strip()
        if not project_id:
            raise ValueError("project_id_required")
        owner_ids = sorted(
            {
                str(project.created_by).strip(),
                *(str(item.user_id).strip() for item in project.maintainers),
            }
            - {""}
        )
        if not owner_ids:
            raise GovernanceConflictError("project_scope_owner_fact_required")
        access_principals = sorted(
            {
                str(item).strip()
                for item in project.access_principals
                if str(item).strip()
            }
        )
        if not access_principals:
            raise GovernanceConflictError("project_scope_access_fact_required")
        scope_ref = self.project_scope_ref(project_id)
        current = self.directory.get_governed_scope(scope_ref)
        status = "active" if project.status == "active" else "revoked"
        record = GovernedScopeRecord(
            scope_ref=scope_ref,
            scope_type="project",
            subject_id=project_id,
            owner_user_ids=owner_ids,
            access_principals=access_principals,
            identity_fact_refs=[
                f"project:{project_id}",
                *(f"workspace:{item}" for item in sorted(set(project.workspace_ids)) if item),
            ],
            binding_source="central_project_record",
            lifecycle_epoch=int(current.lifecycle_epoch if current else 1),
            lifecycle_status=status,
        )
        return self.directory._upsert_projected_scope(
            record,
            expected_acl_version=int(current.acl_version if current else 0),
            already_locked=already_locked,
        )

    def rebuild_projects(self, projects: Iterable[ProjectRecord]) -> list[GovernedScopeRecord]:
        projected: list[GovernedScopeRecord] = []
        active_refs: set[str] = set()
        for project in projects:
            record = self.project_project_record(project)
            projected.append(record)
            active_refs.add(record.scope_ref)
        for raw in self.directory._catalog().get("scopes", []):
            current = scope_from_dict(raw)
            if (
                current.scope_type != "project"
                or current.binding_source != "central_project_record"
                or current.scope_ref in active_refs
                or current.lifecycle_status == "revoked"
            ):
                continue
            current.lifecycle_status = "revoked"
            projected.append(
                self.directory._upsert_projected_scope(
                    current,
                    expected_acl_version=current.acl_version,
                )
            )
        return projected


def scope_from_dict(value: dict[str, Any]) -> GovernedScopeRecord:
    allowed = {field.name for field in GovernedScopeRecord.__dataclass_fields__.values()}
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(
            f"GovernedScopeRecord_unknown_fields:{','.join(unknown)}"
        )
    return GovernedScopeRecord(**value)


def scope_projection_payload(record: GovernedScopeRecord) -> dict[str, Any]:
    """Fields whose change represents a new ACL/lifecycle projection."""

    return {
        "scope_ref": record.scope_ref,
        "scope_type": record.scope_type,
        "subject_id": record.subject_id,
        "owner_user_ids": sorted(set(record.owner_user_ids)),
        "access_principals": sorted(set(record.access_principals)),
        "parent_refs": sorted(set(record.parent_refs)),
        "identity_fact_refs": sorted(set(record.identity_fact_refs)),
        "binding_source": record.binding_source,
        "lifecycle_status": record.lifecycle_status,
        "allowed_operations": sorted(set(record.allowed_operations)),
    }


def attest_scopes(
    directory: GovernedScopeDirectory,
    principal: AuthenticatedPrincipal,
    attestations: Iterable[dict[str, Any]],
    operation: str,
) -> list[GovernedScopeRecord]:
    """Validate every scope before any caller commits a proposal.

    This deliberately fails the whole set; callers must never silently drop a
    stale scope and thereby widen or change card semantics.
    """

    records: list[GovernedScopeRecord] = []
    for attestation in attestations:
        records.append(
            directory.authorize_governed_scope(
                principal,
                str(attestation.get("scope_ref", "")),
                operation,
                int(attestation.get("expected_acl_version", 0)),
                int(attestation.get("observed_scope_lifecycle_epoch", 0)),
            )
        )
    if not records:
        raise GovernanceAuthorizationError("scope_attestation_required")
    return records


class EndpointCredentialRegistry:
    """Central registry for automatically registered endpoint principals.

    The deployment bearer authorizes a member installation to create its first
    exact ``user_id + team_id + endpoint_id + endpoint_secret`` binding.  Every
    request after that uses the endpoint id and secret; an existing endpoint id
    can never be rebound or have its secret silently replaced.
    """

    SCHEMA = "authenticated_endpoints.v3"

    def __init__(self, paths: ContextPaths | Path):
        supplied_paths = (
            paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        )
        # The lock authority is derived only from the central team root so
        # concurrent first-use registration is atomic across Broker workers.
        self.paths = ContextPaths(
            supplied_paths.team_root.parent,
            supplied_paths.team_root,
        )
        self.store = JsonStore(self.paths)
        self.path = self.paths.team_root / "authenticated-endpoints.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            with self.store.lock():
                if not self.path.exists():
                    self.store.write_json(
                        self.path,
                        {
                            "schema": self.SCHEMA,
                            "revision": 0,
                            "endpoints": {},
                        },
                    )
        self._read_state()

    def _read_state(self) -> dict[str, Any]:
        data = self.store.read_json(self.path, {})
        if data.get("schema") != self.SCHEMA:
            raise EndpointCredentialError(
                "endpoint_credential_registry_schema_mismatch_reset_required"
            )
        if not isinstance(data.get("endpoints"), dict):
            raise EndpointCredentialError(
                "endpoint_credential_registry_state_invalid"
            )
        return data

    def register(
        self,
        *,
        endpoint_id: str,
        user_id: str,
        team_id: str,
        endpoint_secret: str,
        roles: tuple[str, ...] = ("member",),
    ) -> AuthenticatedPrincipal:
        endpoint_id = str(endpoint_id).strip()
        team_id = str(team_id).strip()
        endpoint_secret = str(endpoint_secret)
        if not endpoint_id or not user_id or not team_id or len(endpoint_secret) < 8:
            raise EndpointCredentialError("endpoint_registration_incomplete")
        normalized_user_id = validate_user_id(user_id)
        incoming_secret_digest = endpoint_secret_digest(
            endpoint_id,
            endpoint_secret,
        )
        with self.store.lock():
            data = self._read_state()
            endpoints = dict(data.get("endpoints", {}))
            current = dict(endpoints.get(endpoint_id, {}))
            if current:
                if current.get("status") == "revoked":
                    raise EndpointCredentialError("endpoint_revoked_reset_required")
                secret_matches = hmac.compare_digest(
                    str(current.get("secret_digest", "")),
                    incoming_secret_digest,
                )
                team_matches = current.get("team_id") == team_id
                exact_binding = (
                    current.get("user_id") == normalized_user_id
                    and team_matches
                    and secret_matches
                )
                renamed_binding = (
                    not exact_binding
                    and team_matches
                    and secret_matches
                    and current.get("previous_user_id") == normalized_user_id
                    and bool(str(current.get("user_id") or "").strip())
                )
                if not exact_binding and not renamed_binding:
                    raise EndpointCredentialError("endpoint_registration_conflict")
                if current.get("status") != "active":
                    raise EndpointCredentialError("endpoint_not_registered_or_inactive")
                resolved_user_id = str(current["user_id"])
            else:
                resolved_user_id = normalized_user_id
                endpoints[endpoint_id] = {
                    "endpoint_id": endpoint_id,
                    "user_id": resolved_user_id,
                    "team_id": team_id,
                    "roles": sorted(set(roles) | {"member"}),
                    "secret_digest": incoming_secret_digest,
                    "credential_generation": 1,
                    "status": "active",
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                }
                self.store.write_json(
                    self.path,
                    {
                        "schema": self.SCHEMA,
                        "revision": int(data.get("revision", 0) or 0) + 1,
                        "endpoints": endpoints,
                    },
                )
        return AuthenticatedPrincipal(
            user_id=resolved_user_id,
            endpoint_id=endpoint_id,
            team_id=team_id,
            roles=tuple(endpoints[endpoint_id]["roles"]),
        )

    def authenticate(self, endpoint_id: str, endpoint_secret: str) -> AuthenticatedPrincipal:
        data = self._read_state()
        current = dict(data.get("endpoints", {}).get(endpoint_id, {}))
        if current and current.get("status") == "revoked":
            raise EndpointCredentialError("endpoint_revoked_reset_required")
        if not current or current.get("status") != "active":
            raise EndpointCredentialError("endpoint_not_registered_or_inactive")
        actual = endpoint_secret_digest(endpoint_id, endpoint_secret)
        if not hmac.compare_digest(str(current.get("secret_digest", "")), actual):
            raise EndpointCredentialError("endpoint_credential_invalid")
        return AuthenticatedPrincipal(
            user_id=str(current["user_id"]),
            endpoint_id=endpoint_id,
            team_id=str(current["team_id"]),
            roles=tuple(current.get("roles", [])),
        )

    def active_endpoints_for_user(
        self,
        user_id: str,
        team_id: str = "",
        *,
        exclude_endpoint_id: str = "",
    ) -> list[dict[str, Any]]:
        normalized_user_id = validate_user_id(user_id)
        target_team = str(team_id or "").strip()
        excluded = str(exclude_endpoint_id or "").strip()
        data = self._read_state()
        matches: list[dict[str, Any]] = []
        for endpoint_id, value in sorted(data.get("endpoints", {}).items()):
            if not isinstance(value, dict):
                continue
            if excluded and endpoint_id == excluded:
                continue
            if value.get("status") != "active":
                continue
            if value.get("user_id") != normalized_user_id:
                continue
            if target_team and value.get("team_id") != target_team:
                continue
            matches.append(
                {
                    "endpoint_id": str(endpoint_id),
                    "user_id": str(value.get("user_id") or ""),
                    "team_id": str(value.get("team_id") or ""),
                    "status": str(value.get("status") or ""),
                    "created_at": str(value.get("created_at") or ""),
                    "updated_at": str(value.get("updated_at") or ""),
                }
            )
        return matches

    def list_endpoints(self, *, user_id: str = "") -> list[dict[str, Any]]:
        target_user = validate_user_id(user_id) if str(user_id or "").strip() else ""
        data = self._read_state()
        items: list[dict[str, Any]] = []
        for endpoint_id, value in sorted(data.get("endpoints", {}).items()):
            if not isinstance(value, dict):
                continue
            if target_user and value.get("user_id") != target_user:
                continue
            items.append(
                {
                    "endpoint_id": str(endpoint_id),
                    "user_id": str(value.get("user_id") or ""),
                    "team_id": str(value.get("team_id") or ""),
                    "status": str(value.get("status") or ""),
                    "revoked_reason": str(value.get("revoked_reason") or ""),
                    "created_at": str(value.get("created_at") or ""),
                    "updated_at": str(value.get("updated_at") or ""),
                }
            )
        return items

    def revoke_endpoint(
        self,
        endpoint_id: str,
        *,
        reason: str = "admin_revoked",
    ) -> dict[str, Any]:
        target = str(endpoint_id or "").strip()
        if not target:
            raise ValueError("endpoint_id_required")
        with self.store.lock():
            data = self._read_state()
            endpoints = dict(data.get("endpoints", {}))
            current = dict(endpoints.get(target, {}))
            stamp = now_iso()
            existed = bool(current)
            previous_user_id = str(current.get("user_id") or "")
            endpoints[target] = {
                "endpoint_id": target,
                "user_id": previous_user_id,
                "team_id": str(current.get("team_id") or ""),
                "roles": list(current.get("roles") or []),
                "secret_digest": "",
                "credential_generation": int(current.get("credential_generation") or 1),
                "status": "revoked",
                "revoked_reason": str(reason or "admin_revoked"),
                "revoked_at": stamp,
                "created_at": str(current.get("created_at") or stamp),
                "updated_at": stamp,
            }
            self.store.write_json(
                self.path,
                {
                    "schema": self.SCHEMA,
                    "revision": int(data.get("revision", 0) or 0) + 1,
                    "endpoints": endpoints,
                },
            )
        return {
            "status": "ok",
            "endpoint_id": target,
            "previous_user_id": previous_user_id,
            "existed": existed,
            "credential_status": "revoked",
            "reason": str(reason or "admin_revoked"),
        }

    def principal_for_registered_endpoint(self, endpoint_id: str) -> AuthenticatedPrincipal:
        """Resolve an already authenticated endpoint for an internal durable worker."""

        data = self._read_state()
        current = dict(data.get("endpoints", {}).get(endpoint_id, {}))
        if not current or current.get("status") != "active":
            raise EndpointCredentialError("endpoint_not_registered_or_inactive")
        return AuthenticatedPrincipal(
            user_id=str(current["user_id"]),
            endpoint_id=endpoint_id,
            team_id=str(current["team_id"]),
            roles=tuple(current.get("roles", [])),
        )

    def set_status(self, principal: AuthenticatedPrincipal, status: str) -> None:
        if status not in {"active", "revoked"}:
            raise ValueError("invalid_endpoint_status")
        with self.store.lock():
            data = self._read_state()
            endpoints = dict(data.get("endpoints", {}))
            current = dict(endpoints.get(principal.endpoint_id, {}))
            if not current or current.get("user_id") != principal.user_id:
                raise EndpointCredentialError("endpoint_principal_mismatch")
            current["status"] = status
            current["updated_at"] = now_iso()
            endpoints[principal.endpoint_id] = current
            self.store.write_json(
                self.path,
                {
                    "schema": self.SCHEMA,
                    "revision": int(data.get("revision", 0) or 0) + 1,
                    "endpoints": endpoints,
                },
            )

    def owner_endpoint_ids(self, user_id: str, *, include_revoked: bool = False) -> list[str]:
        data = self._read_state()
        return sorted(
            endpoint_id
            for endpoint_id, value in data.get("endpoints", {}).items()
            if value.get("user_id") == user_id
            and (include_revoked or value.get("status") != "revoked")
        )

    def rename_user(
        self,
        old_user_id: str,
        new_user_id: str,
        *,
        already_locked: bool = False,
    ) -> dict[str, Any]:
        old_id = validate_user_id(old_user_id)
        new_id = validate_user_id(new_user_id)
        if old_id == new_id:
            return {"status": "unchanged", "updated_endpoints": 0, "endpoint_ids": []}
        if not already_locked:
            with self.store.lock():
                return self.rename_user(old_id, new_id, already_locked=True)
        data = self._read_state()
        endpoints = dict(data.get("endpoints", {}))
        for ep_id, value in endpoints.items():
            if (
                isinstance(value, dict)
                and value.get("status") == "active"
                and value.get("user_id") == new_id
            ):
                raise EndpointCredentialError("target_user_id_already_exists")
        stamp = now_iso()
        updated_ids: list[str] = []
        for ep_id, value in list(endpoints.items()):
            if not isinstance(value, dict):
                continue
            if value.get("user_id") == old_id:
                next_entry = dict(value)
                next_entry["user_id"] = new_id
                next_entry["previous_user_id"] = old_id
                next_entry["updated_at"] = stamp
                endpoints[ep_id] = next_entry
                updated_ids.append(str(ep_id))
        if updated_ids:
            self.store.write_json(
                self.path,
                {
                    "schema": self.SCHEMA,
                    "revision": int(data.get("revision", 0) or 0) + 1,
                    "endpoints": endpoints,
                },
            )
        return {
            "status": "ok",
            "updated_endpoints": len(updated_ids),
            "endpoint_ids": sorted(updated_ids),
        }


def endpoint_secret_digest(endpoint_id: str, endpoint_secret: str) -> str:
    return "sha256:" + hashlib.sha256(
        f"shared-context-endpoint.v1\n{endpoint_id}\n{endpoint_secret}".encode("utf-8")
    ).hexdigest()
