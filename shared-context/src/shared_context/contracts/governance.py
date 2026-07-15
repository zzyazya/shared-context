from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from pathlib import Path
import secrets
from typing import Any, Iterable

from .models import Identity, ProjectRecord
from .identity import validate_user_id
from .paths import ContextPaths
from .storage import JsonStore
from .utils import now_iso, stable_id, to_plain


USER_OWNER_SYNC_CONTRACT = "user_owner_sync.v1"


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
    member_user_ids: list[str]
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

    def __init__(self, paths: ContextPaths | Path):
        if isinstance(paths, ContextPaths):
            self.paths = paths
        else:
            self.paths = ContextPaths(Path(paths))
        self.store = JsonStore(self.paths)
        self.root = self.paths.team_root / "governed-scopes"
        self.catalog_path = self.root / "catalog.json"
        self.feed_path = self.root / "changes.jsonl"
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.catalog_path.exists():
            with self.store.lock():
                if not self.catalog_path.exists():
                    self.store.write_json(self.catalog_path, {"revision": 0, "scopes": []})

    def resolve_owner_private_scope(self, principal: AuthenticatedPrincipal) -> GovernedScopeRecord:
        self._require_principal(principal)
        scope_ref = stable_id("scope", f"owner-private:{principal.team_id}:{principal.user_id}")
        existing = self.get_governed_scope(scope_ref)
        if existing:
            self._authorize_record(principal, existing, "read", expected_acl_version=existing.acl_version)
            return existing
        record = GovernedScopeRecord(
            scope_ref=scope_ref,
            scope_type="owner_private_professional",
            subject_id=principal.user_id,
            owner_user_ids=[principal.user_id],
            member_user_ids=[principal.user_id],
            identity_fact_refs=[f"identity:{principal.user_id}", f"team:{principal.team_id}"],
            binding_source="authenticated_identity",
        )
        return self._upsert_projected_scope(record, expected_acl_version=0)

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
            members = set(record.owner_user_ids) | set(record.member_user_ids)
            if principal.user_id not in members:
                raise GovernanceAuthorizationError("governed_scope_snapshot_membership_invalid")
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
                    or set(record.member_user_ids) != {principal.user_id}
                    or f"team:{principal.team_id}" not in set(record.identity_fact_refs)
                ):
                    raise GovernanceConflictError("owner_private_scope_projection_invalid")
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
    ) -> GovernedScopeRecord:
        if not record.binding_source or not record.identity_fact_refs:
            raise GovernanceConflictError("scope_projection_fact_source_required")
        if record.lifecycle_status not in {"active", "revoked"}:
            raise ValueError("invalid_scope_lifecycle_status")
        with self.store.lock():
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
            self.store.write_json(self.catalog_path, {"revision": revision, "scopes": rows})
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
        members = set(record.owner_user_ids) | set(record.member_user_ids)
        if principal.user_id not in members:
            raise GovernanceAuthorizationError("governed_scope_membership_required")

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

    def project_project_record(self, project: ProjectRecord) -> GovernedScopeRecord:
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
            raise GovernanceConflictError("project_scope_membership_fact_required")
        member_ids = sorted(
            {
                *owner_ids,
                *(str(item).strip() for item in project.member_user_ids),
            }
            - {""}
        )
        scope_ref = self.project_scope_ref(project_id)
        current = self.directory.get_governed_scope(scope_ref)
        status = "active" if project.status == "active" else "revoked"
        record = GovernedScopeRecord(
            scope_ref=scope_ref,
            scope_type="project",
            subject_id=project_id,
            owner_user_ids=owner_ids,
            member_user_ids=member_ids,
            identity_fact_refs=[
                f"project:{project_id}",
                *(f"workspace:{item}" for item in sorted(set(project.workspace_ids)) if item),
                *(f"identity:{item}" for item in member_ids),
            ],
            binding_source="central_project_record",
            lifecycle_epoch=int(current.lifecycle_epoch if current else 1),
            lifecycle_status=status,
        )
        return self.directory._upsert_projected_scope(
            record,
            expected_acl_version=int(current.acl_version if current else 0),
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
        "member_user_ids": sorted(set(record.member_user_ids)),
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
    """Central endpoint credential registry.

    A central-machine administrator issues a short-lived, one-time enrollment
    credential that is bound to one user/team/endpoint tuple.  The HTTP
    deployment bearer remains a transport credential and can never mint or
    replace this enrollment authority.  After enrollment, requests authenticate
    only with the endpoint id and endpoint secret; request bodies never become
    identity facts.
    """

    SCHEMA = "authenticated_endpoints.v2"
    MAX_ENROLLMENT_TTL_SECONDS = 3600
    DEFAULT_ENROLLMENT_TTL_SECONDS = 900

    def __init__(self, paths: ContextPaths | Path):
        supplied_paths = (
            paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        )
        # The lock authority is derived only from the central team root.  A
        # central-local CLI may use a different SHARED_CONTEXT_HOME than the
        # Broker process, but issuance and HTTP consumption must still contend
        # on the exact same lock.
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
                            "enrollment_credentials": {},
                        },
                    )
        self._read_state()

    def _read_state(self) -> dict[str, Any]:
        data = self.store.read_json(self.path, {})
        if data.get("schema") != self.SCHEMA:
            raise EndpointCredentialError(
                "endpoint_credential_registry_schema_mismatch_reset_required"
            )
        if not isinstance(data.get("endpoints"), dict) or not isinstance(
            data.get("enrollment_credentials"), dict
        ):
            raise EndpointCredentialError(
                "endpoint_credential_registry_state_invalid"
            )
        return data

    def issue_enrollment_credential(
        self,
        *,
        endpoint_id: str,
        user_id: str,
        team_id: str,
        ttl_seconds: int = DEFAULT_ENROLLMENT_TTL_SECONDS,
    ) -> dict[str, Any]:
        """Issue an opaque credential from trusted central-machine code only."""

        normalized_endpoint_id = str(endpoint_id).strip()
        normalized_team_id = str(team_id).strip()
        normalized_user_id = validate_user_id(user_id)
        if not normalized_endpoint_id or not normalized_team_id:
            raise EndpointCredentialError("endpoint_enrollment_binding_incomplete")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
            raise EndpointCredentialError("endpoint_enrollment_ttl_integer_required")
        if ttl_seconds < 1 or ttl_seconds > self.MAX_ENROLLMENT_TTL_SECONDS:
            raise EndpointCredentialError("endpoint_enrollment_ttl_out_of_range")
        issued_at = datetime.now(timezone.utc)
        expires_at = issued_at + timedelta(seconds=ttl_seconds)
        credential = "sce_" + secrets.token_urlsafe(32)
        digest = enrollment_credential_digest(credential)
        with self.store.lock():
            data = self._read_state()
            credentials = dict(data.get("enrollment_credentials", {}))
            credentials[digest] = {
                "credential_digest": digest,
                "endpoint_id": normalized_endpoint_id,
                "user_id": normalized_user_id,
                "team_id": normalized_team_id,
                "status": "issued",
                "issued_at": issued_at.isoformat(timespec="seconds"),
                "expires_at": expires_at.isoformat(timespec="seconds"),
                "consumed_at": "",
            }
            self.store.write_json(
                self.path,
                {
                    "schema": self.SCHEMA,
                    "revision": int(data.get("revision", 0) or 0) + 1,
                    "endpoints": dict(data.get("endpoints", {})),
                    "enrollment_credentials": credentials,
                },
            )
        return {
            "status": "ok",
            "enrollment_credential": credential,
            "endpoint_id": normalized_endpoint_id,
            "user_id": normalized_user_id,
            "team_id": normalized_team_id,
            "expires_at": expires_at.isoformat(timespec="seconds"),
            "one_time": True,
        }

    def enroll(
        self,
        *,
        endpoint_id: str,
        user_id: str,
        team_id: str,
        endpoint_secret: str,
        enrollment_credential: str,
        roles: tuple[str, ...] = ("member",),
    ) -> AuthenticatedPrincipal:
        endpoint_id = str(endpoint_id).strip()
        team_id = str(team_id).strip()
        endpoint_secret = str(endpoint_secret)
        enrollment_credential = str(enrollment_credential).strip()
        if not endpoint_id or not user_id or not team_id or len(endpoint_secret) < 8:
            raise EndpointCredentialError("endpoint_enrollment_incomplete")
        if not enrollment_credential:
            raise EndpointCredentialError("endpoint_enrollment_credential_required")
        normalized_user_id = validate_user_id(user_id)
        incoming_secret_digest = endpoint_secret_digest(
            endpoint_id,
            endpoint_secret,
        )
        credential_digest = enrollment_credential_digest(enrollment_credential)
        with self.store.lock():
            data = self._read_state()
            endpoints = dict(data.get("endpoints", {}))
            current = dict(endpoints.get(endpoint_id, {}))
            credentials = dict(data.get("enrollment_credentials", {}))
            credential_record = dict(credentials.get(credential_digest, {}))
            if not credential_record:
                raise EndpointCredentialError("endpoint_enrollment_credential_invalid")
            if credential_record.get("status") != "issued":
                raise EndpointCredentialError("endpoint_enrollment_credential_replayed")
            expires_at = parse_credential_timestamp(
                str(credential_record.get("expires_at", ""))
            )
            if expires_at <= datetime.now(timezone.utc):
                raise EndpointCredentialError("endpoint_enrollment_credential_expired")
            if (
                credential_record.get("endpoint_id") != endpoint_id
                or credential_record.get("user_id") != normalized_user_id
                or credential_record.get("team_id") != team_id
            ):
                raise EndpointCredentialError("endpoint_enrollment_binding_mismatch")
            if current:
                raise EndpointCredentialError(
                    "endpoint_already_enrolled_use_authenticated_refresh"
                )
            endpoints[endpoint_id] = {
                "endpoint_id": endpoint_id,
                "user_id": normalized_user_id,
                "team_id": team_id,
                "roles": sorted(set(roles) | {"member"}),
                "secret_digest": incoming_secret_digest,
                "credential_generation": 1,
                "status": "active",
                "created_at": now_iso(),
                "updated_at": now_iso(),
            }
            credential_record["status"] = "consumed"
            credential_record["consumed_at"] = now_iso()
            credentials[credential_digest] = credential_record
            self.store.write_json(
                self.path,
                {
                    "schema": self.SCHEMA,
                    "revision": int(data.get("revision", 0) or 0) + 1,
                    "endpoints": endpoints,
                    "enrollment_credentials": credentials,
                },
            )
        return AuthenticatedPrincipal(
            user_id=normalized_user_id,
            endpoint_id=endpoint_id,
            team_id=team_id,
            roles=tuple(endpoints[endpoint_id]["roles"]),
        )

    def authenticate(self, endpoint_id: str, endpoint_secret: str) -> AuthenticatedPrincipal:
        data = self._read_state()
        current = dict(data.get("endpoints", {}).get(endpoint_id, {}))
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
                    "enrollment_credentials": dict(
                        data.get("enrollment_credentials", {})
                    ),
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


def endpoint_secret_digest(endpoint_id: str, endpoint_secret: str) -> str:
    return "sha256:" + hashlib.sha256(
        f"shared-context-endpoint.v1\n{endpoint_id}\n{endpoint_secret}".encode("utf-8")
    ).hexdigest()


def enrollment_credential_digest(enrollment_credential: str) -> str:
    return "sha256:" + hashlib.sha256(
        (
            "shared-context-endpoint-enrollment.v1\n"
            + str(enrollment_credential).strip()
        ).encode("utf-8")
    ).hexdigest()


def parse_credential_timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EndpointCredentialError(
            "endpoint_enrollment_credential_invalid_expiry"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
