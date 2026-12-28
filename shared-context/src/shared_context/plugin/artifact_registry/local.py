from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence
from uuid import uuid4

from ...contracts.artifact_access import (
    artifact_read_grant_directive_digest,
    artifact_read_grant_withdrawal_digest,
    artifact_read_installation_proof_digest,
)
from ...contracts.sqlite_runtime import (
    ensure_runtime_sqlite_wal,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ...contracts.utils import now_iso, sha256_text
from .models import (
    ArtifactCommandHandle,
    ArtifactHandle,
    ArtifactObservation,
    ArtifactPermissionDenied,
    ArtifactPrincipal,
    ArtifactRecordConflict,
    ArtifactRouteClaim,
    ArtifactRouteView,
    ArtifactStableReadError,
    ArtifactVersion,
    ReadThroughDecision,
)
from .workspace import (
    CENTRAL_GOVERNED_ARTIFACT_VIEW_AUTHORITY,
    LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY,
    LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX,
    WORKSPACE_FILE_RESOLVER_KIND,
    is_local_workspace_artifact_view,
    is_safe_workspace_relative_path,
    local_workspace_artifact_view_ref,
    workspace_file_namespace,
)


SCHEMA_VERSION = "local_artifact_registry.v13"
READ_OPERATIONS = frozenset({"summary", "search", "line_range", "full_text"})
MOVE_PROOFS = frozenset({"move_event", "file_id", "vcs_rename", "case_only"})
NON_TERMINAL_COMMAND_STATUSES = frozenset({"queued", "leased", "retryable", "review_required"})
TERMINAL_COMMAND_STATUSES = frozenset({"completed", "rejected", "conflict", "cancelled"})
MAX_COMPOSER_ARTIFACT_SEAL_PRUNE_BATCH_SIZE = 10_000


class LocalArtifactRegistry:
    """The only local identity, locator, version, grant, and command writer for Artifacts.

    SQLite/WAL is intentional: record, locator-vault binding, route claim, command outbox,
    receipt marker, and sync cursor changes must have one real transaction boundary.
    """

    def __init__(
        self,
        root: Path,
        *,
        epoch_clock: Callable[[], int] | None = None,
    ):
        self.root = Path(root).expanduser().resolve()
        self.registry_root = self.root / "registry"
        self.registry_root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.registry_root / "artifacts.db"
        if epoch_clock is not None and not callable(epoch_clock):
            raise ArtifactRecordConflict(
                "artifact_registry_epoch_clock_invalid"
            )
        self._epoch_clock = epoch_clock or (lambda: int(time.time()))
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return open_runtime_sqlite(self.db_path, foreign_keys=True)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with runtime_sqlite_transaction(
            self.db_path,
            foreign_keys=True,
        ) as connection:
            yield connection

    def _initialize(self) -> None:
        ensure_runtime_sqlite_wal(self.db_path)
        with self._transaction() as db:
            # Clean cutover must reject an older Registry before any v13 DDL
            # references columns that do not exist in that database.
            db.execute(
                """CREATE TABLE IF NOT EXISTS registry_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )"""
            )
            installed = db.execute(
                "SELECT value FROM registry_meta WHERE key='schema_version'"
            ).fetchone()
            if (
                installed is not None
                and str(installed["value"]) != SCHEMA_VERSION
            ):
                raise ArtifactRecordConflict(
                    "artifact_registry_schema_mismatch"
                )
            statements = (
                """CREATE TABLE IF NOT EXISTS registry_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS artifact_records (
                    local_artifact_id TEXT PRIMARY KEY,
                    principal_user_id TEXT NOT NULL,
                    principal_endpoint_id TEXT NOT NULL,
                    source_kind TEXT NOT NULL,
                    lifecycle_status TEXT NOT NULL,
                    record_revision INTEGER NOT NULL,
                    full_content_digest TEXT NOT NULL DEFAULT '',
                    bytes_hashed INTEGER NOT NULL DEFAULT 0,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    mtime_ns INTEGER NOT NULL DEFAULT 0,
                    stable_read_proof TEXT NOT NULL DEFAULT '',
                    file_identity_key TEXT NOT NULL DEFAULT '',
                    canonical_resource_id TEXT NOT NULL DEFAULT '',
                    canonical_record_revision INTEGER NOT NULL DEFAULT 0,
                    canonical_content_digest TEXT NOT NULL DEFAULT '',
                    canonical_local_record_revision INTEGER NOT NULL DEFAULT 0,
                    canonical_source_binding_id TEXT NOT NULL DEFAULT '',
                    canonical_source_binding_revision INTEGER NOT NULL DEFAULT 0,
                    canonical_binding_status TEXT NOT NULL DEFAULT 'unbound',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS artifact_bindings (
                    binding_id TEXT PRIMARY KEY,
                    local_artifact_id TEXT NOT NULL REFERENCES artifact_records(local_artifact_id) ON DELETE CASCADE,
                    lookup_key TEXT NOT NULL UNIQUE,
                    resolver_kind TEXT NOT NULL,
                    source_namespace_id TEXT NOT NULL,
                    locator TEXT NOT NULL,
                    locator_key_hash TEXT NOT NULL,
                    binding_display TEXT NOT NULL,
                    binding_status TEXT NOT NULL,
                    move_proof TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS artifact_route_claims (
                    local_artifact_id TEXT NOT NULL REFERENCES artifact_records(local_artifact_id) ON DELETE CASCADE,
                    route_scope TEXT NOT NULL,
                    claim_type TEXT NOT NULL,
                    claim_json TEXT NOT NULL,
                    claim_revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(local_artifact_id, route_scope)
                )""",
                """CREATE TABLE IF NOT EXISTS artifact_route_views (
                    artifact_view_id TEXT PRIMARY KEY,
                    local_artifact_id TEXT NOT NULL REFERENCES artifact_records(local_artifact_id) ON DELETE CASCADE,
                    route_scope TEXT NOT NULL,
                    scope_ref TEXT NOT NULL,
                    view_json TEXT NOT NULL,
                    view_revision INTEGER NOT NULL,
                    source_record_revision INTEGER NOT NULL,
                    full_content_digest TEXT NOT NULL,
                    lifecycle_status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(local_artifact_id, route_scope, scope_ref)
                )""",
                """CREATE TABLE IF NOT EXISTS artifact_commands (
                    command_id TEXT PRIMARY KEY,
                    command_sequence INTEGER NOT NULL UNIQUE,
                    command_payload_hash TEXT NOT NULL,
                    dedupe_key TEXT NOT NULL UNIQUE,
                    local_artifact_id TEXT NOT NULL REFERENCES artifact_records(local_artifact_id) ON DELETE CASCADE,
                    operation TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    lease_owner TEXT NOT NULL DEFAULT '',
                    lease_expires_at REAL NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS artifact_canonical_views (
                    artifact_view_id TEXT PRIMARY KEY REFERENCES artifact_route_views(artifact_view_id) ON DELETE CASCADE,
                    artifact_view_revision INTEGER NOT NULL,
                    local_artifact_id TEXT NOT NULL REFERENCES artifact_records(local_artifact_id) ON DELETE CASCADE,
                    route_scope TEXT NOT NULL,
                    view_scope_ref TEXT NOT NULL,
                    canonical_resource_id TEXT NOT NULL,
                    canonical_view_id TEXT NOT NULL,
                    canonical_record_revision INTEGER NOT NULL,
                    canonical_view_revision INTEGER NOT NULL,
                    canonical_content_digest TEXT NOT NULL,
                    accepted_local_record_revision INTEGER NOT NULL,
                    source_binding_id TEXT NOT NULL,
                    source_binding_revision INTEGER NOT NULL,
                    binding_status TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS artifact_command_receipts (
                    command_id TEXT PRIMARY KEY REFERENCES artifact_commands(command_id) ON DELETE CASCADE,
                    command_payload_hash TEXT NOT NULL,
                    terminal_status TEXT NOT NULL,
                    receipt_json TEXT NOT NULL,
                    sync_cursor INTEGER NOT NULL,
                    local_projection_status TEXT NOT NULL,
                    local_projection_reason TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS artifact_scope_grants (
                    grant_id TEXT PRIMARY KEY,
                    grant_revision INTEGER NOT NULL,
                    canonical_resource_id TEXT NOT NULL,
                    canonical_view_id TEXT NOT NULL,
                    canonical_view_revision INTEGER NOT NULL,
                    artifact_view_id TEXT NOT NULL REFERENCES artifact_route_views(artifact_view_id) ON DELETE CASCADE,
                    artifact_view_revision INTEGER NOT NULL,
                    route_scope TEXT NOT NULL,
                    governed_scope_ref TEXT NOT NULL,
                    local_artifact_id TEXT NOT NULL REFERENCES artifact_records(local_artifact_id) ON DELETE CASCADE,
                    binding_id TEXT NOT NULL REFERENCES artifact_bindings(binding_id) ON DELETE CASCADE,
                    source_binding_id TEXT NOT NULL,
                    source_binding_revision INTEGER NOT NULL,
                    scope_ref TEXT NOT NULL,
                    acl_version INTEGER NOT NULL,
                    scope_lifecycle_epoch INTEGER NOT NULL,
                    operations_json TEXT NOT NULL,
                    record_revision INTEGER NOT NULL,
                    full_content_digest TEXT NOT NULL,
                    state TEXT NOT NULL,
                    directive_digest TEXT NOT NULL,
                    command_id TEXT NOT NULL,
                    command_payload_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(artifact_view_id, binding_id, scope_ref)
                )""",
                """CREATE TABLE IF NOT EXISTS artifact_composer_handle_seals (
                    handle_id TEXT PRIMARY KEY,
                    artifact_view_id TEXT NOT NULL REFERENCES artifact_route_views(artifact_view_id) ON DELETE CASCADE,
                    principal_fingerprint TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    handle_digest TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at_epoch INTEGER NOT NULL CHECK(expires_at_epoch > 0)
                )""",
                """CREATE INDEX IF NOT EXISTS artifact_bindings_by_record
                    ON artifact_bindings(local_artifact_id, binding_status)""",
                """CREATE INDEX IF NOT EXISTS artifact_commands_by_status
                    ON artifact_commands(status, command_sequence)""",
                """CREATE INDEX IF NOT EXISTS artifact_route_views_by_record
                    ON artifact_route_views(local_artifact_id, route_scope, scope_ref)""",
                """CREATE INDEX IF NOT EXISTS artifact_canonical_views_by_cview
                    ON artifact_canonical_views(canonical_view_id, artifact_view_id)""",
                """CREATE INDEX IF NOT EXISTS artifact_receipts_by_cursor
                    ON artifact_command_receipts(sync_cursor)""",
                """CREATE INDEX IF NOT EXISTS artifact_composer_handle_seals_by_expiry
                    ON artifact_composer_handle_seals(expires_at_epoch, handle_id)""",
            )
            for statement in statements:
                db.execute(statement)
            db.execute(
                "INSERT OR IGNORE INTO registry_meta(key, value) VALUES('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
            current = db.execute("SELECT value FROM registry_meta WHERE key='schema_version'").fetchone()
            if current is None or str(current["value"]) != SCHEMA_VERSION:
                raise ArtifactRecordConflict("artifact_registry_schema_mismatch")
            db.execute(
                "INSERT OR IGNORE INTO registry_meta(key, value) VALUES('sync_cursor', '0')"
            )
            db.execute(
                "INSERT OR IGNORE INTO registry_meta(key, value) VALUES('command_sequence', '0')"
            )
            self._validate_schema(db)

    def _validate_schema(self, db: sqlite3.Connection) -> None:
        required = {
            "artifact_records": {
                "local_artifact_id", "principal_user_id", "principal_endpoint_id", "source_kind",
                "lifecycle_status", "record_revision", "full_content_digest", "bytes_hashed",
                "file_size", "mtime_ns", "stable_read_proof",
                "file_identity_key", "canonical_resource_id",
                "canonical_record_revision", "canonical_content_digest",
                "canonical_local_record_revision", "canonical_source_binding_id",
                "canonical_source_binding_revision", "canonical_binding_status",
                "created_at", "updated_at",
            },
            "artifact_bindings": {
                "binding_id", "local_artifact_id", "lookup_key", "resolver_kind", "source_namespace_id",
                "locator", "locator_key_hash", "binding_display", "binding_status", "move_proof",
                "created_at", "updated_at",
            },
            "artifact_route_claims": {
                "local_artifact_id", "route_scope", "claim_type", "claim_json", "claim_revision", "updated_at",
            },
            "artifact_route_views": {
                "artifact_view_id", "local_artifact_id", "route_scope",
                "scope_ref", "view_json", "view_revision",
                "source_record_revision", "full_content_digest",
                "lifecycle_status", "created_at", "updated_at",
            },
            "artifact_commands": {
                "command_id", "command_sequence", "command_payload_hash", "dedupe_key", "local_artifact_id", "operation",
                "status", "payload_json", "lease_owner", "lease_expires_at", "created_at", "updated_at",
            },
            "artifact_canonical_views": {
                "artifact_view_id", "artifact_view_revision",
                "local_artifact_id", "route_scope",
                "view_scope_ref", "canonical_resource_id",
                "canonical_view_id", "canonical_record_revision",
                "canonical_view_revision", "canonical_content_digest",
                "accepted_local_record_revision", "source_binding_id",
                "source_binding_revision", "binding_status", "updated_at",
            },
            "artifact_command_receipts": {
                "command_id", "command_payload_hash", "terminal_status",
                "receipt_json", "sync_cursor", "local_projection_status",
                "local_projection_reason", "applied_at",
            },
            "artifact_scope_grants": {
                "grant_id", "grant_revision", "canonical_resource_id",
                "canonical_view_id", "canonical_view_revision",
                "artifact_view_id", "artifact_view_revision", "route_scope",
                "governed_scope_ref",
                "local_artifact_id",
                "binding_id", "source_binding_id", "source_binding_revision",
                "scope_ref", "acl_version", "scope_lifecycle_epoch",
                "operations_json", "record_revision", "full_content_digest", "state",
                "directive_digest", "command_id", "command_payload_hash", "created_at", "updated_at",
            },
            "artifact_composer_handle_seals": {
                "handle_id", "artifact_view_id", "principal_fingerprint",
                "project_id", "handle_digest", "created_at",
                "expires_at_epoch",
            },
        }
        for table, expected_columns in required.items():
            actual_columns = {str(row["name"]) for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
            if not expected_columns.issubset(actual_columns):
                raise ArtifactRecordConflict(f"artifact_registry_schema_invalid:{table}")

    def resolve_or_register(
        self,
        observation: ArtifactObservation,
        version: ArtifactVersion,
        claim: ArtifactRouteClaim,
    ) -> ArtifactHandle:
        _validate_observation(observation)
        _validate_version(version)
        _validate_claim(claim)
        lookup_key = _binding_lookup_key(observation)
        locator_key_hash = sha256_text(_portable_locator_key(observation.locator))
        now = now_iso()
        with self._transaction() as db:
            binding = db.execute(
                "SELECT * FROM artifact_bindings WHERE lookup_key=?",
                (lookup_key,),
            ).fetchone()
            move_proof = ""
            if binding is None:
                move_candidate = self._unique_file_identity_move_candidate(
                    db,
                    observation,
                    version.file_identity_key,
                )
                if move_candidate is not None:
                    candidate_proof = _confirmed_file_identity_move_proof(
                        str(move_candidate["locator"]),
                        observation.locator,
                    )
                    if candidate_proof:
                        binding = move_candidate
                        move_proof = candidate_proof
            if binding is None:
                local_artifact_id = _random_id("lart")
                binding_id = _random_id("bind")
                db.execute(
                    """INSERT INTO artifact_records(
                        local_artifact_id, principal_user_id, principal_endpoint_id, source_kind,
                        lifecycle_status, record_revision, full_content_digest, bytes_hashed,
                        file_size, mtime_ns, stable_read_proof,
                        file_identity_key, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        local_artifact_id,
                        observation.principal.user_id,
                        observation.principal.endpoint_id,
                        observation.source_kind,
                        "active",
                        1,
                        version.full_content_digest,
                        version.bytes_hashed,
                        version.file_size,
                        version.mtime_ns,
                        version.stable_read_proof,
                        version.file_identity_key,
                        now,
                        now,
                    ),
                )
                db.execute(
                    """INSERT INTO artifact_bindings(
                        binding_id, local_artifact_id, lookup_key, resolver_kind, source_namespace_id,
                        locator, locator_key_hash, binding_display, binding_status, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        binding_id,
                        local_artifact_id,
                        lookup_key,
                        observation.resolver_kind,
                        _observation_namespace(observation),
                        str(Path(observation.locator).expanduser().resolve()),
                        locator_key_hash,
                        observation.binding_display,
                        "active",
                        now,
                        now,
                    ),
                )
                self._upsert_claim(db, local_artifact_id, claim, claim_revision=1, now=now)
                return ArtifactHandle(
                    local_artifact_id,
                    1,
                    binding_id,
                    version.full_content_digest,
                    "created",
                )

            local_artifact_id = str(binding["local_artifact_id"])
            record = self._record_row(db, local_artifact_id)
            if (
                str(record["principal_user_id"]) != observation.principal.user_id
                or str(record["principal_endpoint_id"]) != observation.principal.endpoint_id
            ):
                raise ArtifactPermissionDenied("artifact_binding_principal_mismatch")
            existing_claim = db.execute(
                "SELECT claim_type, claim_json FROM artifact_route_claims WHERE local_artifact_id=? AND route_scope=?",
                (local_artifact_id, claim.route_scope),
            ).fetchone()
            claim_json = _canonical_json(claim.metadata)
            changed = (
                str(record["full_content_digest"]) != version.full_content_digest
                or int(record["bytes_hashed"]) != version.bytes_hashed
                or int(record["file_size"]) != version.file_size
                or int(record["mtime_ns"]) != version.mtime_ns
                or str(record["stable_read_proof"]) != version.stable_read_proof
                or str(record["file_identity_key"])
                != version.file_identity_key
                or str(record["lifecycle_status"]) != "active"
                or str(binding["binding_status"]) != "active"
                or str(binding["lookup_key"]) != lookup_key
                or str(binding["binding_display"]) != observation.binding_display
                or existing_claim is None
                or str(existing_claim["claim_type"]) != claim.claim_type
                or str(existing_claim["claim_json"]) != claim_json
            )
            revision = int(record["record_revision"]) + (1 if changed else 0)
            if changed:
                db.execute(
                    """UPDATE artifact_records SET lifecycle_status='active', record_revision=?,
                        full_content_digest=?, bytes_hashed=?, file_size=?, mtime_ns=?,
                        stable_read_proof=?, file_identity_key=?, updated_at=?
                        WHERE local_artifact_id=?""",
                    (
                        revision,
                        version.full_content_digest,
                        version.bytes_hashed,
                        version.file_size,
                        version.mtime_ns,
                        version.stable_read_proof,
                        version.file_identity_key,
                        now,
                        local_artifact_id,
                    ),
                )
                db.execute(
                    """UPDATE artifact_bindings SET lookup_key=?,
                        resolver_kind=?, source_namespace_id=?, locator=?,
                        locator_key_hash=?, binding_display=?,
                        binding_status='active', move_proof=?, updated_at=?
                        WHERE binding_id=?""",
                    (
                        lookup_key,
                        observation.resolver_kind,
                        _observation_namespace(observation),
                        str(Path(observation.locator).expanduser().resolve()),
                        locator_key_hash,
                        observation.binding_display,
                        move_proof or str(binding["move_proof"]),
                        now,
                        str(binding["binding_id"]),
                    ),
                )
                self._upsert_claim(db, local_artifact_id, claim, claim_revision=revision, now=now)
                self._deactivate_stale_grants(db, local_artifact_id, revision, version.full_content_digest, now)
            return ArtifactHandle(
                local_artifact_id,
                revision,
                str(binding["binding_id"]),
                version.full_content_digest,
                (
                    "move_binding"
                    if move_proof
                    else "updated"
                    if changed
                    else "unchanged"
                ),
            )

    @staticmethod
    def _unique_file_identity_move_candidate(
        db: sqlite3.Connection,
        observation: ArtifactObservation,
        file_identity_key: str,
    ) -> sqlite3.Row | None:
        if not file_identity_key:
            return None
        rows = db.execute(
            """SELECT binding.*
               FROM artifact_bindings AS binding
               JOIN artifact_records AS record
                 ON record.local_artifact_id=binding.local_artifact_id
               WHERE record.principal_user_id=?
                 AND record.principal_endpoint_id=?
                 AND record.source_kind=?
                 AND record.file_identity_key=?
                 AND binding.resolver_kind=?
                 AND binding.source_namespace_id=?
                 AND binding.binding_status IN ('active','missing')
               ORDER BY binding.binding_id
               LIMIT 2""",
            (
                observation.principal.user_id,
                observation.principal.endpoint_id,
                observation.source_kind,
                file_identity_key,
                observation.resolver_kind,
                _observation_namespace(observation),
            ),
        ).fetchall()
        return rows[0] if len(rows) == 1 else None

    def observe_version(
        self,
        handle: ArtifactHandle,
        version: ArtifactVersion,
        expected_record_revision: int | None = None,
    ) -> ArtifactHandle:
        _validate_version(version)
        now = now_iso()
        with self._transaction() as db:
            record = self._record_row(db, handle.local_artifact_id)
            expected = handle.record_revision if expected_record_revision is None else expected_record_revision
            if int(record["record_revision"]) != expected:
                raise ArtifactRecordConflict("artifact_record_revision_conflict")
            if (
                str(record["full_content_digest"])
                == version.full_content_digest
                and int(record["bytes_hashed"]) == version.bytes_hashed
                and int(record["file_size"]) == version.file_size
                and int(record["mtime_ns"]) == version.mtime_ns
                and str(record["stable_read_proof"])
                == version.stable_read_proof
                and str(record["file_identity_key"])
                == version.file_identity_key
                and str(record["lifecycle_status"]) == "active"
            ):
                return ArtifactHandle(
                    handle.local_artifact_id,
                    expected,
                    handle.binding_id,
                    version.full_content_digest,
                )
            revision = expected + 1
            db.execute(
                """UPDATE artifact_records SET lifecycle_status='active', record_revision=?,
                    full_content_digest=?, bytes_hashed=?, file_size=?,
                    mtime_ns=?, stable_read_proof=?, file_identity_key=?,
                    updated_at=? WHERE local_artifact_id=?""",
                (
                    revision,
                    version.full_content_digest,
                    version.bytes_hashed,
                    version.file_size,
                    version.mtime_ns,
                    version.stable_read_proof,
                    version.file_identity_key,
                    now,
                    handle.local_artifact_id,
                ),
            )
            self._deactivate_stale_grants(
                db,
                handle.local_artifact_id,
                revision,
                version.full_content_digest,
                now,
            )
            return ArtifactHandle(handle.local_artifact_id, revision, handle.binding_id, version.full_content_digest)

    def attach_route_claim(
        self,
        handle: ArtifactHandle,
        claim: ArtifactRouteClaim,
        expected_record_revision: int | None = None,
    ) -> ArtifactHandle:
        _validate_claim(claim)
        now = now_iso()
        with self._transaction() as db:
            record = self._record_row(db, handle.local_artifact_id)
            expected = handle.record_revision if expected_record_revision is None else expected_record_revision
            if int(record["record_revision"]) != expected:
                raise ArtifactRecordConflict("artifact_record_revision_conflict")
            existing = db.execute(
                "SELECT claim_type, claim_json FROM artifact_route_claims WHERE local_artifact_id=? AND route_scope=?",
                (handle.local_artifact_id, claim.route_scope),
            ).fetchone()
            claim_json = _canonical_json(claim.metadata)
            if existing and str(existing["claim_type"]) == claim.claim_type and str(existing["claim_json"]) == claim_json:
                return handle
            revision = expected + 1
            self._upsert_claim(db, handle.local_artifact_id, claim, claim_revision=revision, now=now)
            db.execute(
                "UPDATE artifact_records SET record_revision=?, updated_at=? WHERE local_artifact_id=?",
                (revision, now, handle.local_artifact_id),
            )
            self._deactivate_stale_grants(
                db,
                handle.local_artifact_id,
                revision,
                str(record["full_content_digest"]),
                now,
            )
            return ArtifactHandle(handle.local_artifact_id, revision, handle.binding_id, str(record["full_content_digest"]))

    def upsert_route_view(
        self,
        handle: ArtifactHandle,
        view: ArtifactRouteView,
        *,
        replace_local_workspace_view: bool = False,
    ) -> dict[str, Any]:
        """Persist a route/scope projection without replacing sibling views.

        Route 1 may atomically promote its local-only workspace view to the
        exact central GovernedScope view.  No other sibling view is replaced.
        """

        _validate_route_view(view, handle.local_artifact_id)
        now = now_iso()
        with self._transaction() as db:
            record = self._record_row(db, handle.local_artifact_id)
            current_revision = int(record["record_revision"])
            current_digest = str(record["full_content_digest"])
            if current_digest != handle.full_content_digest:
                raise ArtifactRecordConflict("artifact_route_view_source_version_stale")
            if view.scope_ref.startswith(
                LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX
            ):
                source = dict(view.projection.get("source", {}))
                if (
                    str(view.projection.get("owner_user_id", ""))
                    != str(record["principal_user_id"])
                    or str(source.get("owner_endpoint_id", ""))
                    != str(record["principal_endpoint_id"])
                ):
                    raise ArtifactRecordConflict(
                        "artifact_local_workspace_view_principal_invalid"
                    )
            binding = db.execute(
                """SELECT binding_id FROM artifact_bindings
                   WHERE binding_id=? AND local_artifact_id=?""",
                (handle.binding_id, handle.local_artifact_id),
            ).fetchone()
            if binding is None:
                raise ArtifactRecordConflict("artifact_binding_not_found")
            claim = db.execute(
                """SELECT route_scope, claim_json FROM artifact_route_claims
                   WHERE local_artifact_id=? AND route_scope=?""",
                (handle.local_artifact_id, view.route_scope),
            ).fetchone()
            if claim is None:
                raise ArtifactRecordConflict("artifact_route_view_claim_required")
            if replace_local_workspace_view:
                if (
                    view.route_scope != "project_context_assets"
                    or view.scope_ref.startswith(
                        LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX
                    )
                ):
                    raise ArtifactRecordConflict(
                        "artifact_local_workspace_view_promotion_invalid"
                    )
                workspace_id = str(
                    view.projection.get("workspace_id", "")
                ).strip()
                if not workspace_id:
                    raise ArtifactRecordConflict(
                        "artifact_local_workspace_view_promotion_workspace_required"
                    )
                source = dict(view.projection.get("source", {}))
                metadata = dict(source.get("metadata", {}))
                strategy = dict(
                    view.projection.get("content_strategy", {})
                )
                max_bytes = strategy.get("max_bytes")
                grant_acl_version = metadata.get("grant_acl_version")
                grant_lifecycle_epoch = metadata.get(
                    "grant_scope_lifecycle_epoch"
                )
                claim_metadata = json.loads(str(claim["claim_json"]))
                claim_workspace_id = str(
                    claim_metadata.get("workspace_id", "")
                )
                expected_access = {
                    "discover": [
                        f"user:{record['principal_user_id']}",
                        f"workspace:{workspace_id}",
                    ],
                    "read": [
                        f"user:{record['principal_user_id']}",
                        f"workspace:{workspace_id}",
                    ],
                    "publish_state": "shared",
                    "permission_hint": "artifact_registry_grant_required",
                    "expires_at": "",
                }
                if (
                    not view.scope_ref.startswith("scope_")
                    or workspace_id != claim_workspace_id
                    or str(view.projection.get("owner_user_id", ""))
                    != str(record["principal_user_id"])
                    or view.projection.get("space") != "workspace"
                    or view.projection.get("visibility") != "workspace"
                    or view.projection.get("status") != "shared"
                    or view.projection.get("access") != expected_access
                    or strategy.get("mode") != "source_read"
                    or strategy.get("snapshot_policy") != "none"
                    or strategy.get("allowed_load_modes")
                    != ["summary", "search", "line_range", "full_text"]
                    or isinstance(max_bytes, bool)
                    or not isinstance(max_bytes, int)
                    or max_bytes < 1
                    or max_bytes > 1_048_576
                    or source.get("source_type") != "local_artifact"
                    or str(source.get("owner_endpoint_id", ""))
                    != str(record["principal_endpoint_id"])
                    or not is_safe_workspace_relative_path(
                        str(source.get("relative_path", "")),
                        str(source.get("path_display", "")),
                    )
                    or str(source.get("locator", ""))
                    or metadata.get("artifact_view_authority")
                    != CENTRAL_GOVERNED_ARTIFACT_VIEW_AUTHORITY
                    or str(metadata.get("grant_scope_ref", ""))
                    != view.scope_ref
                    or isinstance(grant_acl_version, bool)
                    or not isinstance(grant_acl_version, int)
                    or grant_acl_version < 1
                    or isinstance(grant_lifecycle_epoch, bool)
                    or not isinstance(grant_lifecycle_epoch, int)
                    or grant_lifecycle_epoch < 1
                    or "local_workspace_id" in metadata
                    or "local_workspace_view_ref" in metadata
                ):
                    raise ArtifactRecordConflict(
                        "artifact_governed_view_promotion_authority_invalid"
                    )
                replaced_scope_ref = local_workspace_artifact_view_ref(
                    workspace_id
                )
                local_row = db.execute(
                    """SELECT artifact_view_id, scope_ref, view_json
                       FROM artifact_route_views
                       WHERE local_artifact_id=? AND route_scope=?
                         AND scope_ref=?""",
                    (
                        handle.local_artifact_id,
                        view.route_scope,
                        replaced_scope_ref,
                    ),
                ).fetchone()
                if local_row is not None:
                    projection = json.loads(str(local_row["view_json"]))
                    if not is_local_workspace_artifact_view(
                        str(local_row["scope_ref"]),
                        projection,
                    ):
                        raise ArtifactRecordConflict(
                            "artifact_local_workspace_view_authority_invalid"
                        )
                    db.execute(
                        "DELETE FROM artifact_route_views "
                        "WHERE artifact_view_id=?",
                        (str(local_row["artifact_view_id"]),),
                    )
            artifact_view_id = artifact_route_view_id(
                handle.local_artifact_id,
                view.route_scope,
                view.scope_ref,
            )
            view_json = _canonical_json(
                _route_view_projection(
                    view.projection,
                    local_artifact_id=handle.local_artifact_id,
                    artifact_view_id=artifact_view_id,
                    route_scope=view.route_scope,
                    scope_ref=view.scope_ref,
                    source_record_revision=current_revision,
                    full_content_digest=current_digest,
                )
            )
            existing = db.execute(
                """SELECT * FROM artifact_route_views
                   WHERE artifact_view_id=?""",
                (artifact_view_id,),
            ).fetchone()
            if (
                existing is not None
                and _route_view_semantic_projection(
                    json.loads(str(existing["view_json"]))
                )
                == _route_view_semantic_projection(
                    json.loads(view_json)
                )
                and int(existing["source_record_revision"]) == current_revision
                and str(existing["full_content_digest"]) == current_digest
                and str(existing["lifecycle_status"]) == "active"
            ):
                return self._route_view_dict(existing)
            view_revision = (
                int(existing["view_revision"]) + 1 if existing is not None else 1
            )
            created_at = str(existing["created_at"]) if existing is not None else now
            db.execute(
                """INSERT INTO artifact_route_views(
                    artifact_view_id, local_artifact_id, route_scope, scope_ref,
                    view_json, view_revision, source_record_revision,
                    full_content_digest, lifecycle_status, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(artifact_view_id) DO UPDATE SET
                    view_json=excluded.view_json,
                    view_revision=excluded.view_revision,
                    source_record_revision=excluded.source_record_revision,
                    full_content_digest=excluded.full_content_digest,
                    lifecycle_status='active', updated_at=excluded.updated_at""",
                (
                    artifact_view_id,
                    handle.local_artifact_id,
                    view.route_scope,
                    view.scope_ref,
                    view_json,
                    view_revision,
                    current_revision,
                    current_digest,
                    "active",
                    created_at,
                    now,
                ),
            )
            db.execute(
                """UPDATE artifact_scope_grants
                   SET state='needs_refresh', updated_at=?
                   WHERE artifact_view_id=?
                     AND artifact_view_revision<>?""",
                (now, artifact_view_id, view_revision),
            )
            stored = db.execute(
                "SELECT * FROM artifact_route_views WHERE artifact_view_id=?",
                (artifact_view_id,),
            ).fetchone()
            return self._route_view_dict(stored)

    def remove_route_views(
        self,
        local_artifact_id: str,
        route_scope: str,
        scope_ref: str | None = None,
    ) -> int:
        if not local_artifact_id or not route_scope:
            raise ArtifactRecordConflict("artifact_route_view_identity_required")
        with self._transaction() as db:
            self._record_row(db, local_artifact_id)
            if scope_ref is None:
                cursor = db.execute(
                    "DELETE FROM artifact_route_views WHERE local_artifact_id=? AND route_scope=?",
                    (local_artifact_id, route_scope),
                )
            else:
                cursor = db.execute(
                    """DELETE FROM artifact_route_views
                       WHERE local_artifact_id=? AND route_scope=? AND scope_ref=?""",
                    (local_artifact_id, route_scope, scope_ref),
                )
            return max(0, int(cursor.rowcount))

    def detach_route_claim(
        self,
        handle: ArtifactHandle,
        route_scope: str,
    ) -> ArtifactHandle:
        """Remove one Route's semantics while keeping the physical Artifact."""

        if not route_scope:
            raise ArtifactRecordConflict("artifact_route_scope_required")
        now = now_iso()
        with self._transaction() as db:
            record = self._record_row(db, handle.local_artifact_id)
            if int(record["record_revision"]) != handle.record_revision:
                raise ArtifactRecordConflict("artifact_record_revision_conflict")
            removed = db.execute(
                """DELETE FROM artifact_route_claims
                   WHERE local_artifact_id=? AND route_scope=?""",
                (handle.local_artifact_id, route_scope),
            ).rowcount
            db.execute(
                """DELETE FROM artifact_route_views
                   WHERE local_artifact_id=? AND route_scope=?""",
                (handle.local_artifact_id, route_scope),
            )
            if not removed:
                return handle
            revision = handle.record_revision + 1
            db.execute(
                """UPDATE artifact_records SET record_revision=?, updated_at=?
                   WHERE local_artifact_id=?""",
                (revision, now, handle.local_artifact_id),
            )
            self._deactivate_stale_grants(
                db,
                handle.local_artifact_id,
                revision,
                str(record["full_content_digest"]),
                now,
            )
            return ArtifactHandle(
                handle.local_artifact_id,
                revision,
                handle.binding_id,
                str(record["full_content_digest"]),
            )

    def move_binding(
        self,
        handle: ArtifactHandle,
        observation: ArtifactObservation,
        proof: str,
    ) -> ArtifactHandle:
        _validate_observation(observation)
        if proof not in MOVE_PROOFS:
            raise ArtifactRecordConflict("artifact_move_proof_required")
        lookup_key = _binding_lookup_key(observation)
        now = now_iso()
        with self._transaction() as db:
            record = self._record_row(db, handle.local_artifact_id)
            if int(record["record_revision"]) != handle.record_revision:
                raise ArtifactRecordConflict("artifact_record_revision_conflict")
            collision = db.execute(
                "SELECT binding_id FROM artifact_bindings WHERE lookup_key=? AND binding_id<>?",
                (lookup_key, handle.binding_id),
            ).fetchone()
            if collision:
                raise ArtifactRecordConflict("artifact_locator_collision")
            revision = handle.record_revision + 1
            db.execute(
                """UPDATE artifact_bindings SET lookup_key=?, resolver_kind=?, source_namespace_id=?,
                    locator=?, locator_key_hash=?, binding_display=?, binding_status='active', move_proof=?,
                    updated_at=? WHERE binding_id=? AND local_artifact_id=?""",
                (
                    lookup_key,
                    observation.resolver_kind,
                    _observation_namespace(observation),
                    str(Path(observation.locator).expanduser().resolve()),
                    sha256_text(_portable_locator_key(observation.locator)),
                    observation.binding_display,
                    proof,
                    now,
                    handle.binding_id,
                    handle.local_artifact_id,
                ),
            )
            db.execute(
                "UPDATE artifact_records SET lifecycle_status='active', record_revision=?, updated_at=? WHERE local_artifact_id=?",
                (revision, now, handle.local_artifact_id),
            )
            self._deactivate_stale_grants(
                db,
                handle.local_artifact_id,
                revision,
                str(record["full_content_digest"]),
                now,
            )
            return ArtifactHandle(handle.local_artifact_id, revision, handle.binding_id, str(record["full_content_digest"]))

    def copy_as_new(
        self,
        observation: ArtifactObservation,
        version: ArtifactVersion,
        claim: ArtifactRouteClaim,
    ) -> ArtifactHandle:
        if self.find_by_observation(observation) is not None:
            raise ArtifactRecordConflict("artifact_copy_locator_already_registered")
        return self.resolve_or_register(observation, version, claim)

    def ensure_missing_with_unregister(
        self,
        handle: ArtifactHandle,
        principal: ArtifactPrincipal,
        payload: dict[str, Any],
    ) -> tuple[ArtifactHandle, ArtifactCommandHandle]:
        """Atomically make a binding missing and persist its central unregister.

        The registry is the recovery authority for deletion convergence.  A
        retry after the transaction committed is idempotent; a failure before
        commit leaves both the lifecycle and outbox unchanged.
        """

        if _contains_locator_field(payload):
            raise ArtifactRecordConflict("artifact_command_locator_forbidden")
        now = now_iso()
        with self._transaction() as db:
            missing_handle = self._mark_missing_in_transaction(
                db, handle, principal, now
            )
            command = self._enqueue_command_in_transaction(
                db,
                missing_handle,
                "unregister_binding",
                principal,
                payload,
                now,
            )
            return missing_handle, command

    def ensure_missing_local_only(
        self,
        handle: ArtifactHandle,
        principal: ArtifactPrincipal,
    ) -> ArtifactHandle:
        """Mark a local-only Artifact missing without inventing an outbox row.

        A closed local-workspace Route 1 view is deleted in the same
        transaction.  Any central/governed sibling view or any command keeps
        the stricter unregister requirement.
        """

        now = now_iso()
        with self._transaction() as db:
            views = db.execute(
                """SELECT artifact_view_id, scope_ref, view_json
                   FROM artifact_route_views WHERE local_artifact_id=?""",
                (handle.local_artifact_id,),
            ).fetchall()
            command_count = int(
                db.execute(
                    """SELECT COUNT(*) FROM artifact_commands
                       WHERE local_artifact_id=?""",
                    (handle.local_artifact_id,),
                ).fetchone()[0]
            )
            if command_count:
                raise ArtifactRecordConflict(
                    "artifact_unregister_command_required"
                )
            for view in views:
                projection = json.loads(str(view["view_json"]))
                if not is_local_workspace_artifact_view(
                    str(view["scope_ref"]),
                    projection,
                ):
                    raise ArtifactRecordConflict(
                        "artifact_unregister_command_required"
                    )
            db.execute(
                "DELETE FROM artifact_route_views "
                "WHERE local_artifact_id=?",
                (handle.local_artifact_id,),
            )
            return self._mark_missing_in_transaction(
                db, handle, principal, now
            )

    def _mark_missing_in_transaction(
        self,
        db: sqlite3.Connection,
        handle: ArtifactHandle,
        principal: ArtifactPrincipal,
        now: str,
    ) -> ArtifactHandle:
        record = self._record_row(db, handle.local_artifact_id)
        if (
            str(record["principal_user_id"]) != principal.user_id
            or str(record["principal_endpoint_id"]) != principal.endpoint_id
        ):
            raise ArtifactPermissionDenied(
                "artifact_command_principal_mismatch"
            )
        binding = db.execute(
            """SELECT binding_id, binding_status FROM artifact_bindings
               WHERE binding_id=? AND local_artifact_id=?""",
            (handle.binding_id, handle.local_artifact_id),
        ).fetchone()
        if binding is None:
            raise ArtifactRecordConflict("artifact_binding_not_found")
        lifecycle = str(record["lifecycle_status"])
        current_revision = int(record["record_revision"])
        full_digest = str(record["full_content_digest"])
        if lifecycle == "active":
            if current_revision != handle.record_revision:
                raise ArtifactRecordConflict(
                    "artifact_record_revision_conflict"
                )
            current_revision += 1
            db.execute(
                """UPDATE artifact_records SET lifecycle_status='missing',
                   record_revision=?, updated_at=?
                   WHERE local_artifact_id=?""",
                (current_revision, now, handle.local_artifact_id),
            )
            db.execute(
                """UPDATE artifact_bindings SET binding_status='missing',
                   updated_at=? WHERE local_artifact_id=?""",
                (now, handle.local_artifact_id),
            )
            db.execute(
                """UPDATE artifact_scope_grants SET state='needs_refresh',
                   updated_at=? WHERE local_artifact_id=?""",
                (now, handle.local_artifact_id),
            )
            db.execute(
                """UPDATE artifact_route_views SET lifecycle_status='missing',
                   updated_at=? WHERE local_artifact_id=?""",
                (now, handle.local_artifact_id),
            )
        elif lifecycle == "missing":
            if handle.full_content_digest != full_digest:
                raise ArtifactRecordConflict(
                    "artifact_full_digest_conflict"
                )
        else:
            raise ArtifactRecordConflict(
                "artifact_missing_transition_invalid"
            )
        return ArtifactHandle(
            handle.local_artifact_id,
            current_revision,
            handle.binding_id,
            full_digest,
        )

    def enqueue_command(
        self,
        handle: ArtifactHandle,
        operation: str,
        principal: ArtifactPrincipal,
        payload: dict[str, Any] | None = None,
    ) -> ArtifactCommandHandle:
        now = now_iso()
        with self._transaction() as db:
            return self._enqueue_command_in_transaction(
                db,
                handle,
                operation,
                principal,
                dict(payload or {}),
                now,
            )

    def _enqueue_command_in_transaction(
        self,
        db: sqlite3.Connection,
        handle: ArtifactHandle,
        operation: str,
        principal: ArtifactPrincipal,
        payload: dict[str, Any],
        now: str,
    ) -> ArtifactCommandHandle:
        if operation not in {
            "publish_manifest",
            "observe_version",
            "move_binding",
            "unregister_binding",
            "revoke_canonical",
        }:
            raise ArtifactRecordConflict("artifact_command_operation_invalid")
        if _contains_locator_field(payload):
            raise ArtifactRecordConflict("artifact_command_locator_forbidden")
        record = self._record_row(db, handle.local_artifact_id)
        if int(record["record_revision"]) != handle.record_revision:
            raise ArtifactRecordConflict("artifact_record_revision_conflict")
        if (
            str(record["principal_user_id"]) != principal.user_id
            or str(record["principal_endpoint_id"]) != principal.endpoint_id
        ):
            raise ArtifactPermissionDenied("artifact_command_principal_mismatch")
        early_protected = {
            "local_artifact_id": handle.local_artifact_id,
            "local_binding_id": handle.binding_id,
            "local_record_revision": handle.record_revision,
            "full_content_digest": str(record["full_content_digest"]),
            "principal_user_id": principal.user_id,
            "principal_endpoint_id": principal.endpoint_id,
        }
        for key, expected_value in early_protected.items():
            if key in payload and payload[key] != expected_value:
                raise ArtifactRecordConflict(
                    f"artifact_command_protected_field_conflict:{key}"
                )
        if operation in {"publish_manifest", "observe_version"}:
            manifest = dict(payload.get("manifest", {}))
            route_scope = str(
                payload.get("route_scope", "")
                or manifest.get("route_scope", "")
            ).strip()
            if not route_scope:
                claims = db.execute(
                    """SELECT route_scope FROM artifact_route_claims
                       WHERE local_artifact_id=? ORDER BY route_scope""",
                    (handle.local_artifact_id,),
                ).fetchall()
                if len(claims) != 1:
                    raise ArtifactRecordConflict(
                        "artifact_command_route_scope_required"
                    )
                route_scope = str(claims[0]["route_scope"])
            read_scopes = sorted(
                {
                    str(item).strip()
                    for item in payload.get("read_scopes", [])
                    if str(item).strip()
                }
            )
            view_scope_ref = str(
                payload.get("view_scope_ref", "")
                or (read_scopes[0] if len(read_scopes) == 1 else "")
            )
            if not view_scope_ref:
                raise ArtifactRecordConflict(
                    "artifact_command_view_scope_required"
                )
            expected_view_id = artifact_route_view_id(
                handle.local_artifact_id,
                route_scope,
                view_scope_ref,
            )
            supplied_view_id = str(payload.get("artifact_view_id", ""))
            if not supplied_view_id:
                raise ArtifactRecordConflict(
                    "artifact_command_exact_view_required"
                )
            if supplied_view_id != expected_view_id:
                raise ArtifactRecordConflict(
                    "artifact_command_view_identity_conflict"
                )
            route_view = db.execute(
                """SELECT * FROM artifact_route_views
                   WHERE artifact_view_id=? AND local_artifact_id=?
                     AND route_scope=? AND scope_ref=?
                     AND lifecycle_status='active'""",
                (
                    supplied_view_id,
                    handle.local_artifact_id,
                    route_scope,
                    view_scope_ref,
                ),
            ).fetchone()
            if route_view is None:
                raise ArtifactRecordConflict(
                    "artifact_command_active_view_required"
                )
            if (
                int(route_view["source_record_revision"])
                != handle.record_revision
                or str(route_view["full_content_digest"])
                != str(record["full_content_digest"])
            ):
                raise ArtifactRecordConflict(
                    "artifact_command_view_source_version_stale"
                )
            current_view_revision = int(route_view["view_revision"])
            supplied_view_revision = int(
                payload.get("artifact_view_revision", 0) or 0
            )
            if (
                supplied_view_revision
                and supplied_view_revision != current_view_revision
            ):
                raise ArtifactRecordConflict(
                    "artifact_command_view_revision_conflict"
                )
            payload.update(
                {
                    "artifact_view_id": supplied_view_id,
                    "artifact_view_revision": current_view_revision,
                    "route_scope": route_scope,
                    "view_scope_ref": view_scope_ref,
                }
            )
        protected_payload = {
            "operation": operation,
            "local_artifact_id": handle.local_artifact_id,
            "local_binding_id": handle.binding_id,
            "local_record_revision": handle.record_revision,
            "full_content_digest": str(record["full_content_digest"]),
            "canonical_resource_id": str(record["canonical_resource_id"]),
            "base_canonical_record_revision": int(
                record["canonical_record_revision"]
            ),
            "base_canonical_content_digest": str(
                record["canonical_content_digest"]
            ),
            "principal_user_id": principal.user_id,
            "principal_endpoint_id": principal.endpoint_id,
        }
        for key, expected_value in protected_payload.items():
            if key in payload and payload[key] != expected_value:
                raise ArtifactRecordConflict(
                    f"artifact_command_protected_field_conflict:{key}"
                )
        command_payload = {**payload, **protected_payload}
        payload_json = _canonical_json(command_payload)
        payload_hash = sha256_text(payload_json)
        dedupe_key = sha256_text(
            f"{operation}:{handle.local_artifact_id}:"
            f"{handle.record_revision}:{record['full_content_digest']}:"
            f"{payload_hash}"
        )
        existing = db.execute(
            "SELECT * FROM artifact_commands WHERE dedupe_key=?",
            (dedupe_key,),
        ).fetchone()
        if existing:
            return ArtifactCommandHandle(
                str(existing["command_id"]),
                str(existing["command_payload_hash"]),
                str(existing["status"]),
                handle.local_artifact_id,
            )
        command_id = _random_id("acmd")
        command_sequence = self._next_command_sequence(db)
        db.execute(
            """INSERT INTO artifact_commands(
                command_id, command_sequence, command_payload_hash,
                dedupe_key, local_artifact_id, operation, status,
                payload_json, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                command_id,
                command_sequence,
                payload_hash,
                dedupe_key,
                handle.local_artifact_id,
                operation,
                "queued",
                payload_json,
                now,
                now,
            ),
        )
        return ArtifactCommandHandle(
            command_id,
            payload_hash,
            "queued",
            handle.local_artifact_id,
        )

    def update_command_status(
        self,
        command_id: str,
        payload_hash: str,
        status: str,
        lease_owner: str = "",
        lease_seconds: int = 0,
    ) -> ArtifactCommandHandle:
        if status not in NON_TERMINAL_COMMAND_STATUSES:
            raise ArtifactRecordConflict("artifact_command_non_terminal_status_invalid")
        with self._transaction() as db:
            row = self._command_row(db, command_id, payload_hash)
            expires = time.time() + max(0, lease_seconds) if lease_owner else 0
            db.execute(
                "UPDATE artifact_commands SET status=?, lease_owner=?, lease_expires_at=?, updated_at=? WHERE command_id=?",
                (status, lease_owner, expires, now_iso(), command_id),
            )
            return ArtifactCommandHandle(command_id, payload_hash, status, str(row["local_artifact_id"]))

    def reclaim_expired_commands(self, now_epoch: float | None = None) -> list[str]:
        now_value = time.time() if now_epoch is None else now_epoch
        with self._transaction() as db:
            rows = db.execute(
                "SELECT command_id FROM artifact_commands WHERE status='leased' AND lease_expires_at>0 AND lease_expires_at<=?",
                (now_value,),
            ).fetchall()
            ids = [str(item["command_id"]) for item in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                db.execute(
                    f"UPDATE artifact_commands SET status='retryable', lease_owner='', lease_expires_at=0, updated_at=? WHERE command_id IN ({placeholders})",
                    (now_iso(), *ids),
                )
            return ids

    def apply_terminal_receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        canonical_receipt = dict(receipt)
        # These fields are local application state, never part of the
        # immutable central receipt.
        canonical_receipt.pop("sync_cursor", None)
        canonical_receipt.pop("local_projection_status", None)
        canonical_receipt.pop("local_projection_reason", None)
        if "status" in canonical_receipt:
            raise ArtifactRecordConflict(
                "artifact_terminal_receipt_removed_status_alias"
            )
        command_id = str(canonical_receipt.get("command_id", ""))
        payload_hash = str(canonical_receipt.get("command_payload_hash", ""))
        terminal_status = str(canonical_receipt.get("terminal_status", ""))
        if not command_id or not payload_hash or terminal_status not in TERMINAL_COMMAND_STATUSES:
            raise ArtifactRecordConflict("artifact_terminal_receipt_invalid")
        now = now_iso()
        with self._transaction() as db:
            command = self._command_row(db, command_id, payload_hash)
            _validate_terminal_receipt_shape(
                canonical_receipt,
                str(command["operation"]),
            )
            existing = db.execute(
                """SELECT receipt_json, sync_cursor,
                          local_projection_status, local_projection_reason
                   FROM artifact_command_receipts WHERE command_id=?""",
                (command_id,),
            ).fetchone()
            receipt_json = _canonical_json(canonical_receipt)
            if existing:
                if str(existing["receipt_json"]) != receipt_json:
                    raise ArtifactRecordConflict("artifact_terminal_receipt_conflict")
                result = json.loads(str(existing["receipt_json"]))
                result["sync_cursor"] = int(existing["sync_cursor"])
                result["local_projection_status"] = str(
                    existing["local_projection_status"]
                )
                result["local_projection_reason"] = str(
                    existing["local_projection_reason"]
                )
                return result
            cursor = self._next_sync_cursor(db)
            local_projection_status = "not_applicable"
            local_projection_reason = f"terminal_{terminal_status}"
            db.execute(
                """INSERT INTO artifact_command_receipts(
                    command_id, command_payload_hash, terminal_status,
                    receipt_json, sync_cursor, local_projection_status,
                    local_projection_reason, applied_at
                ) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    command_id,
                    payload_hash,
                    terminal_status,
                    receipt_json,
                    cursor,
                    "pending_validation",
                    "pending_validation",
                    now,
                ),
            )
            db.execute(
                "UPDATE artifact_commands SET status=?, lease_owner='', lease_expires_at=0, updated_at=? WHERE command_id=?",
                (terminal_status, now, command_id),
            )
            if terminal_status == "completed":
                local_projection_status = "applied"
                local_projection_reason = "exact_local_selector_current"
                local_record_revision = 0
                local_receipt_superseded = False
                operation = str(command["operation"])
                command_payload = json.loads(str(command["payload_json"]))
                action = str(canonical_receipt.get("action", ""))
                allowed_actions = {
                    "publish_manifest": {"create", "touch", "mirror", "update"},
                    "observe_version": {"create", "touch", "mirror", "update"},
                    "move_binding": {"move"},
                    "unregister_binding": {"unregister_binding"},
                    "revoke_canonical": {"revoke_canonical"},
                }
                if action not in allowed_actions.get(operation, set()):
                    raise ArtifactRecordConflict("artifact_completed_receipt_action_mismatch")
                if operation != "revoke_canonical":
                    record = self._record_row(db, str(command["local_artifact_id"]))
                    local_record_revision = int(command_payload.get("local_record_revision", 0) or 0)
                    local_binding_id = str(command_payload.get("local_binding_id", ""))
                    if (
                        local_record_revision <= 0
                        or not local_binding_id
                    ):
                        raise ArtifactRecordConflict("artifact_terminal_receipt_local_version_stale")
                    current_local_revision = int(record["record_revision"])
                    if current_local_revision < local_record_revision:
                        raise ArtifactRecordConflict(
                            "artifact_terminal_receipt_local_version_regressed"
                        )
                    if (
                        current_local_revision == local_record_revision
                        and str(record["full_content_digest"])
                        != str(command_payload.get("full_content_digest", ""))
                    ):
                        raise ArtifactRecordConflict(
                            "artifact_terminal_receipt_local_version_stale"
                        )
                    local_receipt_superseded = (
                        current_local_revision > local_record_revision
                    )
                    if local_receipt_superseded:
                        local_projection_status = "skipped_superseded"
                        local_projection_reason = (
                            "newer_local_record_revision_preserved"
                        )
                    if (
                        int(canonical_receipt.get("accepted_local_record_revision", 0) or 0)
                        != local_record_revision
                        or str(canonical_receipt.get("local_artifact_id", "")) != str(command["local_artifact_id"])
                        or str(canonical_receipt.get("local_binding_id", "")) != local_binding_id
                    ):
                        raise ArtifactRecordConflict("artifact_terminal_receipt_local_binding_mismatch")
                canonical_id = str(canonical_receipt.get("canonical_resource_id", ""))
                canonical_revision = int(canonical_receipt.get("accepted_canonical_record_revision", 0) or 0)
                canonical_digest = str(canonical_receipt.get("accepted_full_content_digest", ""))
                source_binding_id = str(
                    canonical_receipt.get("source_binding_id", "")
                )
                source_binding_revision = int(
                    canonical_receipt.get("binding_revision", 0) or 0
                )
                if not canonical_id or canonical_revision <= 0 or not canonical_digest.startswith("sha256:"):
                    raise ArtifactRecordConflict("artifact_completed_receipt_binding_missing")
                if operation != "revoke_canonical" and (
                    not source_binding_id or source_binding_revision < 1
                ):
                    raise ArtifactRecordConflict(
                        "artifact_completed_receipt_source_binding_missing"
                    )
                binding_action = str(canonical_receipt.get("binding_action", ""))
                binding_status = {
                    "created": "bound",
                    "bound": "bound",
                    "unchanged": "bound",
                    "unregistered": "unregistered",
                    "revoked": "revoked",
                }.get(binding_action)
                if binding_status is None:
                    raise ArtifactRecordConflict("artifact_completed_receipt_binding_action_invalid")
                artifact_view_id = str(
                    canonical_receipt.get("artifact_view_id", "")
                )
                command_view_id = str(
                    command_payload.get("artifact_view_id", "")
                )
                if operation in {"publish_manifest", "observe_version"}:
                    artifact_view_revision = int(
                        command_payload.get("artifact_view_revision", 0) or 0
                    )
                    accepted_artifact_view_revision = int(
                        canonical_receipt.get(
                            "accepted_artifact_view_revision", 0
                        )
                        or 0
                    )
                    route_scope = str(
                        command_payload.get("route_scope", "")
                    )
                    view_scope_ref = str(
                        command_payload.get("view_scope_ref", "")
                    )
                    canonical_view_id = str(
                        canonical_receipt.get("canonical_view_id", "")
                    )
                    canonical_view_revision = int(
                        canonical_receipt.get(
                            "accepted_canonical_view_revision", 0
                        )
                        or 0
                    )
                    if (
                        not artifact_view_id
                        or artifact_view_id != command_view_id
                        or artifact_view_revision < 1
                        or accepted_artifact_view_revision
                        != artifact_view_revision
                        or not route_scope
                        or not view_scope_ref
                        or str(canonical_receipt.get("route_scope", ""))
                        != route_scope
                        or str(canonical_receipt.get("view_scope_ref", ""))
                        != view_scope_ref
                        or not canonical_view_id
                        or canonical_view_revision < 1
                        or canonical_digest
                        != str(command_payload["full_content_digest"])
                    ):
                        raise ArtifactRecordConflict(
                            "artifact_terminal_receipt_view_mismatch"
                        )
                    if not local_receipt_superseded:
                        current_route_view = db.execute(
                            """SELECT view_revision, source_record_revision,
                                      full_content_digest, lifecycle_status
                               FROM artifact_route_views
                               WHERE artifact_view_id=? AND local_artifact_id=?
                                 AND route_scope=? AND scope_ref=?""",
                            (
                                artifact_view_id,
                                str(command["local_artifact_id"]),
                                route_scope,
                                view_scope_ref,
                            ),
                        ).fetchone()
                        if (
                            current_route_view is not None
                            and str(current_route_view["lifecycle_status"])
                            == "active"
                            and int(current_route_view["view_revision"])
                            > artifact_view_revision
                            and int(
                                current_route_view[
                                    "source_record_revision"
                                ]
                            )
                            >= local_record_revision
                            and str(
                                current_route_view["full_content_digest"]
                            )
                            == str(command_payload["full_content_digest"])
                        ):
                            local_receipt_superseded = True
                            local_projection_status = "skipped_superseded"
                            local_projection_reason = (
                                "newer_local_artifact_view_revision_preserved"
                            )
                    if not local_receipt_superseded:
                        route_view = db.execute(
                            """SELECT * FROM artifact_route_views
                               WHERE artifact_view_id=? AND local_artifact_id=?
                                 AND route_scope=? AND scope_ref=?
                                 AND view_revision=?
                                 AND source_record_revision=?
                                 AND full_content_digest=?
                                 AND lifecycle_status='active'""",
                            (
                                artifact_view_id,
                                str(command["local_artifact_id"]),
                                route_scope,
                                view_scope_ref,
                                artifact_view_revision,
                                local_record_revision,
                                str(command_payload["full_content_digest"]),
                            ),
                        ).fetchone()
                        if route_view is None:
                            raise ArtifactRecordConflict(
                                "artifact_terminal_receipt_local_view_stale"
                            )
                        db.execute(
                            """INSERT INTO artifact_canonical_views(
                                artifact_view_id, artifact_view_revision,
                                local_artifact_id, route_scope, view_scope_ref,
                                canonical_resource_id,
                                canonical_view_id, canonical_record_revision,
                                canonical_view_revision, canonical_content_digest,
                                accepted_local_record_revision, source_binding_id,
                                source_binding_revision, binding_status, updated_at
                            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(artifact_view_id) DO UPDATE SET
                                artifact_view_revision=excluded.artifact_view_revision,
                                canonical_resource_id=excluded.canonical_resource_id,
                                canonical_view_id=excluded.canonical_view_id,
                                canonical_record_revision=excluded.canonical_record_revision,
                                canonical_view_revision=excluded.canonical_view_revision,
                                canonical_content_digest=excluded.canonical_content_digest,
                                accepted_local_record_revision=excluded.accepted_local_record_revision,
                                source_binding_id=excluded.source_binding_id,
                                source_binding_revision=excluded.source_binding_revision,
                                binding_status=excluded.binding_status,
                                updated_at=excluded.updated_at""",
                            (
                                artifact_view_id,
                                artifact_view_revision,
                                str(command["local_artifact_id"]),
                                route_scope,
                                view_scope_ref,
                                canonical_id,
                                canonical_view_id,
                                canonical_revision,
                                canonical_view_revision,
                                canonical_digest,
                                local_record_revision,
                                source_binding_id,
                                source_binding_revision,
                                binding_status,
                                now,
                            ),
                        )
                        db.execute(
                            """UPDATE artifact_scope_grants
                               SET state='needs_refresh', updated_at=?
                               WHERE artifact_view_id=?
                                 AND state IN ('prepared','active')
                                 AND (
                                     artifact_view_revision<>?
                                     OR canonical_resource_id<>?
                                     OR canonical_view_id<>?
                                     OR canonical_view_revision<>?
                                     OR source_binding_id<>?
                                     OR source_binding_revision<>?
                                 )""",
                            (
                                now,
                                artifact_view_id,
                                artifact_view_revision,
                                canonical_id,
                                canonical_view_id,
                                canonical_view_revision,
                                source_binding_id,
                                source_binding_revision,
                            ),
                        )
                if not local_receipt_superseded:
                    db.execute(
                        """UPDATE artifact_records SET canonical_resource_id=?, canonical_record_revision=?,
                            canonical_content_digest=?, canonical_local_record_revision=?,
                            canonical_source_binding_id=?, canonical_source_binding_revision=?,
                            canonical_binding_status=?, updated_at=?
                            WHERE local_artifact_id=?""",
                        (
                            canonical_id,
                            canonical_revision,
                            canonical_digest,
                            local_record_revision,
                            source_binding_id,
                            source_binding_revision,
                            binding_status,
                            now,
                            str(command["local_artifact_id"]),
                        ),
                    )
            db.execute(
                """UPDATE artifact_command_receipts
                   SET local_projection_status=?, local_projection_reason=?
                   WHERE command_id=?""",
                (
                    local_projection_status,
                    local_projection_reason,
                    command_id,
                ),
            )
            result = dict(canonical_receipt)
            result["sync_cursor"] = cursor
            result["local_projection_status"] = local_projection_status
            result["local_projection_reason"] = local_projection_reason
            return result

    def list_commands(self, statuses: Sequence[str] | None = None) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = db.execute(
                    f"SELECT * FROM artifact_commands WHERE status IN ({placeholders}) ORDER BY command_sequence",
                    tuple(statuses),
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM artifact_commands ORDER BY command_sequence").fetchall()
            return [_command_to_dict(row) for row in rows]

    def get_command(self, command_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM artifact_commands WHERE command_id=?", (command_id,)).fetchone()
            return _command_to_dict(row) if row else None

    def latest_command_payload(
        self,
        local_artifact_id: str,
        operation: str,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT payload_json FROM artifact_commands
                   WHERE local_artifact_id=? AND operation=?
                   ORDER BY command_sequence DESC LIMIT 1""",
                (local_artifact_id, operation),
            ).fetchone()
            return json.loads(str(row["payload_json"])) if row else None

    def accepted_canonical_key(
        self,
        local_artifact_id: str,
    ) -> str:
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT command.payload_json
                   FROM artifact_commands AS command
                   JOIN artifact_command_receipts AS receipt
                     ON receipt.command_id=command.command_id
                   WHERE command.local_artifact_id=?
                     AND command.operation IN (
                         'publish_manifest','observe_version'
                     )
                     AND receipt.terminal_status='completed'
                   ORDER BY command.command_sequence DESC
                   LIMIT 1""",
                (local_artifact_id,),
            ).fetchone()
            if row is None:
                return ""
            return str(
                json.loads(str(row["payload_json"])).get(
                    "canonical_key", ""
                )
            )

    def canonical_key_for_publish(
        self,
        local_artifact_id: str,
    ) -> str:
        """Return the immutable canonical key chosen for a local Artifact.

        A receipt is authoritative once one exists.  Before the first receipt,
        the earliest durable publish command is the identity decision.  This
        matters when a file is renamed while its initial publish is still in
        the outbox: a later observation must not derive a second canonical key
        from the new display path.
        """

        accepted = self.accepted_canonical_key(local_artifact_id)
        if accepted:
            return accepted
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT payload_json FROM artifact_commands
                   WHERE local_artifact_id=?
                     AND operation IN (
                         'publish_manifest','observe_version'
                     )
                   ORDER BY command_sequence""",
                (local_artifact_id,),
            ).fetchall()
            for row in rows:
                canonical_key = str(
                    json.loads(str(row["payload_json"])).get(
                        "canonical_key", ""
                    )
                )
                if canonical_key:
                    return canonical_key
        return ""

    def list_receipts(self, after_cursor: int = 0, limit: int = 100) -> dict[str, Any]:
        page_limit = max(1, min(500, int(limit)))
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM artifact_command_receipts WHERE sync_cursor>? ORDER BY sync_cursor LIMIT ?",
                (max(0, after_cursor), page_limit + 1),
            ).fetchall()
            has_more = len(rows) > page_limit
            page = rows[:page_limit]
            items = []
            for row in page:
                item = json.loads(str(row["receipt_json"]))
                item["sync_cursor"] = int(row["sync_cursor"])
                item["local_projection_status"] = str(
                    row["local_projection_status"]
                )
                item["local_projection_reason"] = str(
                    row["local_projection_reason"]
                )
                items.append(item)
            next_cursor = int(page[-1]["sync_cursor"]) if page else max(0, after_cursor)
            return {"items": items, "next_cursor": next_cursor, "has_more": has_more}

    def get_receipt(self, command_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT receipt_json, sync_cursor,
                          local_projection_status, local_projection_reason
                   FROM artifact_command_receipts WHERE command_id=?""",
                (command_id,),
            ).fetchone()
            if row is None:
                return None
            value = json.loads(str(row["receipt_json"]))
            value["sync_cursor"] = int(row["sync_cursor"])
            value["local_projection_status"] = str(
                row["local_projection_status"]
            )
            value["local_projection_reason"] = str(
                row["local_projection_reason"]
            )
            return value

    @staticmethod
    def _exact_view_binding_error(
        db: sqlite3.Connection,
        record: sqlite3.Row,
        *,
        canonical_resource_id: str,
        canonical_view_id: str,
        canonical_view_revision: int,
        artifact_view_id: str,
        artifact_view_revision: int,
        route_scope: str,
        governed_scope_ref: str,
        source_binding_id: str,
        source_binding_revision: int,
    ) -> str:
        local_artifact_id = str(record["local_artifact_id"])
        if (
            not canonical_resource_id
            or not canonical_view_id
            or canonical_view_revision < 1
            or not artifact_view_id
            or artifact_view_revision < 1
            or not route_scope
            or not governed_scope_ref
            or not source_binding_id
            or source_binding_revision < 1
        ):
            return "artifact_exact_view_required"
        route_view = db.execute(
            """SELECT * FROM artifact_route_views
               WHERE artifact_view_id=?""",
            (artifact_view_id,),
        ).fetchone()
        rebound_view = False
        if route_view is not None:
            try:
                rebound_view = bool(
                    json.loads(str(route_view["view_json"] or "{}")).get(
                        "rebound_from_orphan_grant"
                    )
                )
            except (TypeError, ValueError):
                rebound_view = False
        if not rebound_view and artifact_view_id != artifact_route_view_id(
            local_artifact_id,
            route_scope,
            governed_scope_ref,
        ):
            return "artifact_view_identity_mismatch"
        if route_view is None or str(route_view["lifecycle_status"]) != "active":
            return "artifact_view_not_active"
        if (
            str(route_view["local_artifact_id"]) != local_artifact_id
            or str(route_view["route_scope"]) != route_scope
            or str(route_view["scope_ref"]) != governed_scope_ref
        ):
            return "artifact_view_binding_mismatch"
        if int(route_view["view_revision"]) != artifact_view_revision:
            return "artifact_view_revision_stale"
        if (
            int(route_view["source_record_revision"])
            != int(record["record_revision"])
            or str(route_view["full_content_digest"])
            != str(record["full_content_digest"])
        ):
            return "artifact_view_source_version_stale"
        canonical_view = db.execute(
            """SELECT * FROM artifact_canonical_views
               WHERE artifact_view_id=?""",
            (artifact_view_id,),
        ).fetchone()
        if (
            canonical_view is None
            or str(canonical_view["binding_status"]) != "bound"
        ):
            return "artifact_canonical_view_not_bound"
        if (
            int(canonical_view["artifact_view_revision"])
            != artifact_view_revision
            or str(canonical_view["local_artifact_id"])
            != local_artifact_id
            or str(canonical_view["route_scope"]) != route_scope
            or str(canonical_view["view_scope_ref"])
            != governed_scope_ref
            or str(canonical_view["canonical_resource_id"])
            != canonical_resource_id
            or str(canonical_view["canonical_view_id"])
            != canonical_view_id
            or int(canonical_view["canonical_view_revision"])
            != canonical_view_revision
        ):
            return "artifact_canonical_view_binding_mismatch"
        if (
            int(canonical_view["accepted_local_record_revision"])
            != int(record["record_revision"])
            or str(canonical_view["canonical_content_digest"])
            != str(record["canonical_content_digest"])
            or str(canonical_view["canonical_content_digest"])
            != str(record["full_content_digest"])
            or int(canonical_view["canonical_record_revision"])
            != int(record["canonical_record_revision"])
        ):
            return "artifact_canonical_view_version_stale"
        if (
            str(canonical_view["source_binding_id"])
            != source_binding_id
            or int(canonical_view["source_binding_revision"])
            != source_binding_revision
            or str(record["canonical_source_binding_id"])
            != source_binding_id
            or int(record["canonical_source_binding_revision"])
            != source_binding_revision
        ):
            return "artifact_source_binding_stale"
        if (
            str(record["canonical_binding_status"]) != "bound"
            or str(record["canonical_resource_id"])
            != canonical_resource_id
            or int(record["canonical_local_record_revision"])
            != int(record["record_revision"])
        ):
            return "artifact_canonical_record_binding_stale"
        return ""

    def install_scope_read_grant(
        self,
        handle: ArtifactHandle,
        *,
        grant_id: str,
        grant_revision: int,
        canonical_resource_id: str,
        canonical_view_id: str,
        canonical_view_revision: int,
        artifact_view_id: str,
        artifact_view_revision: int,
        route_scope: str,
        governed_scope_ref: str,
        source_binding_id: str,
        source_binding_revision: int,
        scope_ref: str,
        acl_version: int,
        scope_lifecycle_epoch: int,
        operations: Sequence[str],
        directive_digest: str,
        command_id: str,
        command_payload_hash: str,
        workspace_index_enabled: bool,
        artifact_index_enabled: bool,
        owner_read_through_enabled: bool,
    ) -> dict[str, Any]:
        if not (
            workspace_index_enabled
            and artifact_index_enabled
            and owner_read_through_enabled
        ):
            raise ArtifactPermissionDenied(
                "artifact_read_through_policy_disabled"
            )
        normalized = sorted(set(str(item) for item in operations))
        if (
            not grant_id
            or grant_revision < 1
            or not canonical_resource_id
            or not canonical_view_id
            or canonical_view_revision < 1
            or not artifact_view_id
            or artifact_view_revision < 1
            or not route_scope
            or not governed_scope_ref
            or not source_binding_id
            or source_binding_revision < 1
            or not scope_ref
            or acl_version < 1
            or scope_lifecycle_epoch < 1
            or not directive_digest.startswith("sha256:")
            or not command_id
            or not command_payload_hash.startswith("sha256:")
        ):
            raise ArtifactPermissionDenied("artifact_scope_grant_incomplete")
        if not normalized or any(
            item not in READ_OPERATIONS for item in normalized
        ):
            raise ArtifactPermissionDenied(
                "artifact_read_through_operation_invalid"
            )
        now = now_iso()
        with self._transaction() as db:
            record = self._record_row(db, handle.local_artifact_id)
            if int(record["record_revision"]) != handle.record_revision:
                raise ArtifactRecordConflict(
                    "artifact_record_revision_conflict"
                )
            if (
                str(record["full_content_digest"])
                != handle.full_content_digest
            ):
                raise ArtifactRecordConflict("artifact_full_digest_conflict")
            binding = db.execute(
                """SELECT * FROM artifact_bindings
                   WHERE binding_id=? AND local_artifact_id=?
                     AND binding_status='active'""",
                (handle.binding_id, handle.local_artifact_id),
            ).fetchone()
            if binding is None:
                raise ArtifactPermissionDenied(
                    "artifact_active_binding_required"
                )
            view_error = self._exact_view_binding_error(
                db,
                record,
                canonical_resource_id=canonical_resource_id,
                canonical_view_id=canonical_view_id,
                canonical_view_revision=canonical_view_revision,
                artifact_view_id=artifact_view_id,
                artifact_view_revision=artifact_view_revision,
                route_scope=route_scope,
                governed_scope_ref=governed_scope_ref,
                source_binding_id=source_binding_id,
                source_binding_revision=source_binding_revision,
            )
            if view_error:
                raise ArtifactPermissionDenied(view_error)
            expected_directive_digest = artifact_read_grant_directive_digest(
                grant_id=grant_id,
                grant_revision=grant_revision,
                canonical_resource_id=canonical_resource_id,
                canonical_view_id=canonical_view_id,
                canonical_view_revision=canonical_view_revision,
                artifact_view_id=artifact_view_id,
                expected_artifact_view_revision=artifact_view_revision,
                route_scope=route_scope,
                governed_scope_ref=governed_scope_ref,
                source_binding_id=source_binding_id,
                owner_endpoint_id=str(record["principal_endpoint_id"]),
                scope_ref=scope_ref,
                acl_version=acl_version,
                scope_lifecycle_epoch=scope_lifecycle_epoch,
                operations=normalized,
                expected_source_binding_revision=source_binding_revision,
                expected_local_record_revision=handle.record_revision,
                expected_full_content_digest=handle.full_content_digest,
            )
            if directive_digest != expected_directive_digest:
                raise ArtifactPermissionDenied(
                    "artifact_scope_grant_directive_digest_mismatch"
                )
            existing = db.execute(
                "SELECT * FROM artifact_scope_grants WHERE grant_id=?",
                (grant_id,),
            ).fetchone()
            desired = {
                "canonical_resource_id": canonical_resource_id,
                "canonical_view_id": canonical_view_id,
                "canonical_view_revision": int(canonical_view_revision),
                "artifact_view_id": artifact_view_id,
                "artifact_view_revision": int(artifact_view_revision),
                "route_scope": route_scope,
                "governed_scope_ref": governed_scope_ref,
                "local_artifact_id": handle.local_artifact_id,
                "binding_id": handle.binding_id,
                "source_binding_id": source_binding_id,
                "source_binding_revision": int(source_binding_revision),
                "scope_ref": scope_ref,
                "acl_version": int(acl_version),
                "scope_lifecycle_epoch": int(scope_lifecycle_epoch),
                "operations_json": _canonical_json(normalized),
                "record_revision": int(handle.record_revision),
                "full_content_digest": handle.full_content_digest,
                "directive_digest": directive_digest,
            }
            if existing:
                if int(existing["grant_revision"]) > grant_revision:
                    raise ArtifactRecordConflict(
                        "artifact_scope_grant_revision_regressed"
                    )
                if int(existing["grant_revision"]) == grant_revision:
                    for key, value in desired.items():
                        if str(existing[key]) != str(value):
                            raise ArtifactRecordConflict(
                                "artifact_scope_grant_revision_conflict"
                            )
                    if str(existing["state"]) in {"prepared", "active"}:
                        return self._scope_grant_proof(existing)
                    raise ArtifactRecordConflict(
                        "artifact_scope_grant_revision_state_conflict"
                    )
            db.execute(
                """INSERT INTO artifact_scope_grants(
                   grant_id, grant_revision, canonical_resource_id,
                   canonical_view_id, canonical_view_revision,
                   artifact_view_id, artifact_view_revision, route_scope,
                   governed_scope_ref,
                   local_artifact_id, binding_id, source_binding_id,
                   source_binding_revision, scope_ref, acl_version,
                   scope_lifecycle_epoch, operations_json, record_revision,
                   full_content_digest, state, directive_digest, command_id,
                   command_payload_hash, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'prepared',?,?,?,?,?)
                   ON CONFLICT(grant_id) DO UPDATE SET
                   grant_revision=excluded.grant_revision,
                   canonical_resource_id=excluded.canonical_resource_id,
                   canonical_view_id=excluded.canonical_view_id,
                   canonical_view_revision=excluded.canonical_view_revision,
                   artifact_view_id=excluded.artifact_view_id,
                   artifact_view_revision=excluded.artifact_view_revision,
                   route_scope=excluded.route_scope,
                   governed_scope_ref=excluded.governed_scope_ref,
                   local_artifact_id=excluded.local_artifact_id,
                   binding_id=excluded.binding_id,
                   source_binding_id=excluded.source_binding_id,
                   source_binding_revision=excluded.source_binding_revision,
                   scope_ref=excluded.scope_ref,
                   acl_version=excluded.acl_version,
                   scope_lifecycle_epoch=excluded.scope_lifecycle_epoch,
                   operations_json=excluded.operations_json,
                   record_revision=excluded.record_revision,
                   full_content_digest=excluded.full_content_digest,
                   state='prepared', directive_digest=excluded.directive_digest,
                   command_id=excluded.command_id,
                   command_payload_hash=excluded.command_payload_hash,
                   updated_at=excluded.updated_at""",
                (
                    grant_id,
                    grant_revision,
                    canonical_resource_id,
                    canonical_view_id,
                    canonical_view_revision,
                    artifact_view_id,
                    artifact_view_revision,
                    route_scope,
                    governed_scope_ref,
                    handle.local_artifact_id,
                    handle.binding_id,
                    source_binding_id,
                    source_binding_revision,
                    scope_ref,
                    acl_version,
                    scope_lifecycle_epoch,
                    _canonical_json(normalized),
                    handle.record_revision,
                    handle.full_content_digest,
                    directive_digest,
                    command_id,
                    command_payload_hash,
                    now,
                    now,
                ),
            )
            stored = db.execute(
                "SELECT * FROM artifact_scope_grants WHERE grant_id=?",
                (grant_id,),
            ).fetchone()
            return self._scope_grant_proof(stored)

    def activate_scope_read_grant(
        self,
        *,
        grant_id: str,
        grant_revision: int,
        canonical_resource_id: str,
        canonical_view_id: str,
        canonical_view_revision: int,
        artifact_view_id: str,
        artifact_view_revision: int,
        route_scope: str,
        governed_scope_ref: str,
        directive_digest: str,
    ) -> dict[str, Any]:
        """Activate a prepared local gate only after central completion."""

        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM artifact_scope_grants WHERE grant_id=?",
                (grant_id,),
            ).fetchone()
            if row is None:
                raise ArtifactRecordConflict("artifact_scope_grant_not_found")
            if (
                int(row["grant_revision"]) != int(grant_revision)
                or str(row["directive_digest"]) != directive_digest
                or str(row["canonical_resource_id"])
                != canonical_resource_id
                or str(row["canonical_view_id"]) != canonical_view_id
                or int(row["canonical_view_revision"])
                != int(canonical_view_revision)
                or str(row["artifact_view_id"]) != artifact_view_id
                or int(row["artifact_view_revision"])
                != int(artifact_view_revision)
                or str(row["route_scope"]) != route_scope
                or str(row["governed_scope_ref"])
                != governed_scope_ref
            ):
                raise ArtifactRecordConflict(
                    "artifact_scope_grant_activation_conflict"
                )
            record = self._record_row(db, str(row["local_artifact_id"]))
            if (
                int(row["record_revision"])
                != int(record["record_revision"])
                or str(row["full_content_digest"])
                != str(record["full_content_digest"])
            ):
                raise ArtifactRecordConflict(
                    "artifact_scope_grant_base_version_stale"
                )
            binding = db.execute(
                """SELECT 1 FROM artifact_bindings
                   WHERE binding_id=? AND local_artifact_id=?
                     AND binding_status='active'""",
                (str(row["binding_id"]), str(row["local_artifact_id"])),
            ).fetchone()
            if binding is None:
                raise ArtifactRecordConflict(
                    "artifact_scope_grant_local_binding_stale"
                )
            view_error = self._exact_view_binding_error(
                db,
                record,
                canonical_resource_id=canonical_resource_id,
                canonical_view_id=canonical_view_id,
                canonical_view_revision=canonical_view_revision,
                artifact_view_id=artifact_view_id,
                artifact_view_revision=artifact_view_revision,
                route_scope=route_scope,
                governed_scope_ref=governed_scope_ref,
                source_binding_id=str(row["source_binding_id"]),
                source_binding_revision=int(
                    row["source_binding_revision"]
                ),
            )
            if view_error:
                raise ArtifactRecordConflict(view_error)
            if str(row["state"]) == "active":
                return self._scope_grant_proof(row)
            if str(row["state"]) != "prepared":
                raise ArtifactRecordConflict(
                    "artifact_scope_grant_not_prepared"
                )
            db.execute(
                """UPDATE artifact_scope_grants SET state='active', updated_at=?
                   WHERE grant_id=?""",
                (now_iso(), grant_id),
            )
            stored = db.execute(
                "SELECT * FROM artifact_scope_grants WHERE grant_id=?",
                (grant_id,),
            ).fetchone()
            return self._scope_grant_proof(stored)

    def withdraw_scope_read_grant(
        self,
        *,
        grant_id: str,
        grant_revision: int,
        canonical_resource_id: str,
        canonical_view_id: str,
        canonical_view_revision: int,
        artifact_view_id: str,
        artifact_view_revision: int,
        route_scope: str,
        governed_scope_ref: str,
        directive_digest: str,
    ) -> dict[str, Any]:
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM artifact_scope_grants WHERE grant_id=?",
                (grant_id,),
            ).fetchone()
            if row is None:
                raise ArtifactRecordConflict("artifact_scope_grant_not_found")
            if (
                str(row["canonical_resource_id"])
                != canonical_resource_id
                or str(row["canonical_view_id"]) != canonical_view_id
                or int(row["canonical_view_revision"])
                != int(canonical_view_revision)
                or str(row["artifact_view_id"]) != artifact_view_id
                or int(row["artifact_view_revision"])
                != int(artifact_view_revision)
                or str(row["route_scope"]) != route_scope
                or str(row["governed_scope_ref"])
                != governed_scope_ref
            ):
                raise ArtifactRecordConflict(
                    "artifact_scope_grant_withdrawal_identity_conflict"
                )
            record = self._record_row(db, str(row["local_artifact_id"]))
            expected_digest = artifact_read_grant_withdrawal_digest(
                grant_id=grant_id,
                grant_revision=grant_revision,
                canonical_resource_id=canonical_resource_id,
                canonical_view_id=canonical_view_id,
                canonical_view_revision=canonical_view_revision,
                artifact_view_id=artifact_view_id,
                artifact_view_revision=artifact_view_revision,
                route_scope=route_scope,
                governed_scope_ref=governed_scope_ref,
                scope_ref=str(row["scope_ref"]),
                source_binding_id=str(row["source_binding_id"]),
                owner_endpoint_id=str(record["principal_endpoint_id"]),
            )
            if directive_digest != expected_digest:
                raise ArtifactRecordConflict(
                    "artifact_scope_grant_withdrawal_digest_mismatch"
                )
            if int(row["grant_revision"]) > grant_revision:
                raise ArtifactRecordConflict(
                    "artifact_scope_grant_revision_regressed"
                )
            if int(row["grant_revision"]) == grant_revision:
                if (
                    str(row["directive_digest"]) != directive_digest
                    or str(row["state"]) != "withdrawn"
                ):
                    raise ArtifactRecordConflict(
                        "artifact_scope_grant_revision_conflict"
                    )
                return self._scope_grant_proof(row)
            db.execute(
                """UPDATE artifact_scope_grants SET grant_revision=?,
                   state='withdrawn', directive_digest=?, updated_at=?
                   WHERE grant_id=?""",
                (grant_revision, directive_digest, now_iso(), grant_id),
            )
            stored = db.execute(
                "SELECT * FROM artifact_scope_grants WHERE grant_id=?",
                (grant_id,),
            ).fetchone()
            return self._scope_grant_proof(stored)

    def authorize_read(
        self,
        local_artifact_id: str,
        operation: str,
        scope_ref: str,
        acl_version: int,
        scope_lifecycle_epoch: int,
        grant_id: str,
        grant_revision: int,
        *,
        canonical_resource_id: str,
        canonical_view_id: str,
        canonical_view_revision: int,
        artifact_view_id: str,
        artifact_view_revision: int,
        route_scope: str,
        governed_scope_ref: str,
        workspace_index_enabled: bool,
        artifact_index_enabled: bool,
        owner_read_through_enabled: bool,
    ) -> ReadThroughDecision:
        def decision(
            allowed: bool,
            reason: str,
            *,
            binding_id: str = "",
            full_content_digest: str = "",
        ) -> ReadThroughDecision:
            return ReadThroughDecision(
                allowed=allowed,
                reason=reason,
                canonical_resource_id=canonical_resource_id,
                canonical_view_id=canonical_view_id,
                canonical_view_revision=int(canonical_view_revision),
                artifact_view_id=artifact_view_id,
                artifact_view_revision=int(artifact_view_revision),
                route_scope=route_scope,
                governed_scope_ref=governed_scope_ref,
                grant_scope_ref=scope_ref,
                binding_id=binding_id,
                full_content_digest=full_content_digest,
                grant_id=grant_id,
                grant_revision=int(grant_revision),
                scope_lifecycle_epoch=int(scope_lifecycle_epoch),
            )

        if not (workspace_index_enabled and artifact_index_enabled and owner_read_through_enabled):
            return decision(False, "artifact_read_through_policy_disabled")
        if operation not in READ_OPERATIONS:
            return decision(False, "artifact_read_through_operation_invalid")
        if (
            not local_artifact_id
            or not scope_ref
            or acl_version < 1
            or scope_lifecycle_epoch < 1
            or not grant_id
            or grant_revision < 1
            or not canonical_resource_id
            or not canonical_view_id
            or canonical_view_revision < 1
            or not artifact_view_id
            or artifact_view_revision < 1
            or not route_scope
            or not governed_scope_ref
        ):
            return decision(False, "artifact_exact_view_required")
        with closing(self._connect()) as db:
            record = db.execute("SELECT * FROM artifact_records WHERE local_artifact_id=?", (local_artifact_id,)).fetchone()
            if record is None or str(record["lifecycle_status"]) != "active":
                return decision(False, "artifact_not_active")
            grant = db.execute(
                """SELECT * FROM artifact_scope_grants
                   WHERE local_artifact_id=? AND grant_id=? AND grant_revision=?
                      AND scope_ref=? AND acl_version=?
                      AND scope_lifecycle_epoch=? AND state='active'
                      AND canonical_resource_id=? AND canonical_view_id=?
                       AND canonical_view_revision=? AND artifact_view_id=?
                       AND artifact_view_revision=? AND route_scope=?
                       AND governed_scope_ref=?""",
                (
                    local_artifact_id,
                    grant_id,
                    grant_revision,
                    scope_ref,
                    acl_version,
                    scope_lifecycle_epoch,
                    canonical_resource_id,
                    canonical_view_id,
                    canonical_view_revision,
                    artifact_view_id,
                    artifact_view_revision,
                    route_scope,
                    governed_scope_ref,
                ),
            ).fetchone()
            if grant is None:
                return decision(False, "artifact_grant_missing")
            if operation not in set(
                str(item) for item in json.loads(str(grant["operations_json"]))
            ):
                return decision(False, "artifact_grant_operation_missing")
            if str(grant["full_content_digest"]) != str(record["full_content_digest"]):
                return decision(False, "artifact_grant_version_stale")
            if int(grant["record_revision"]) != int(record["record_revision"]):
                return decision(
                    False, "artifact_grant_record_revision_stale"
                )
            binding = db.execute(
                "SELECT * FROM artifact_bindings WHERE binding_id=? AND local_artifact_id=? AND binding_status='active'",
                (str(grant["binding_id"]), local_artifact_id),
            ).fetchone()
            if binding is None:
                return decision(False, "artifact_binding_unavailable")
            view_error = self._exact_view_binding_error(
                db,
                record,
                canonical_resource_id=canonical_resource_id,
                canonical_view_id=canonical_view_id,
                canonical_view_revision=canonical_view_revision,
                artifact_view_id=artifact_view_id,
                artifact_view_revision=artifact_view_revision,
                route_scope=route_scope,
                governed_scope_ref=governed_scope_ref,
                source_binding_id=str(grant["source_binding_id"]),
                source_binding_revision=int(
                    grant["source_binding_revision"]
                ),
            )
            if view_error:
                return decision(False, view_error)
            return decision(
                True,
                "allowed",
                binding_id=str(binding["binding_id"]),
                full_content_digest=str(record["full_content_digest"]),
            )

    @staticmethod
    def _scope_grant_proof(row: sqlite3.Row) -> dict[str, Any]:
        proof = {
            "grant_id": str(row["grant_id"]),
            "grant_revision": int(row["grant_revision"]),
            "canonical_resource_id": str(row["canonical_resource_id"]),
            "canonical_view_id": str(row["canonical_view_id"]),
            "canonical_view_revision": int(
                row["canonical_view_revision"]
            ),
            "artifact_view_id": str(row["artifact_view_id"]),
            "artifact_view_revision": int(
                row["artifact_view_revision"]
            ),
            "route_scope": str(row["route_scope"]),
            "governed_scope_ref": str(row["governed_scope_ref"]),
            "source_binding_id": str(row["source_binding_id"]),
            "source_binding_revision": int(row["source_binding_revision"]),
            "local_artifact_id": str(row["local_artifact_id"]),
            "local_binding_id": str(row["binding_id"]),
            "scope_ref": str(row["scope_ref"]),
            "acl_version": int(row["acl_version"]),
            "scope_lifecycle_epoch": int(row["scope_lifecycle_epoch"]),
            "operations": [
                str(item)
                for item in json.loads(str(row["operations_json"]))
            ],
            "local_record_revision": int(row["record_revision"]),
            "full_content_digest": str(row["full_content_digest"]),
            "installation_state": str(row["state"]),
            "directive_digest": str(row["directive_digest"]),
        }
        proof["installation_proof_digest"] = (
            artifact_read_installation_proof_digest(proof)
        )
        return proof

    def resolve_locator(self, local_artifact_id: str, binding_id: str = "") -> str:
        with closing(self._connect()) as db:
            if binding_id:
                row = db.execute(
                    "SELECT locator FROM artifact_bindings WHERE local_artifact_id=? AND binding_id=? AND binding_status='active'",
                    (local_artifact_id, binding_id),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT locator FROM artifact_bindings WHERE local_artifact_id=? AND binding_status='active' ORDER BY updated_at DESC LIMIT 1",
                    (local_artifact_id,),
                ).fetchone()
            return str(row["locator"]) if row else ""

    def find_by_observation(self, observation: ArtifactObservation) -> ArtifactHandle | None:
        lookup_key = _binding_lookup_key(observation)
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT b.binding_id, r.local_artifact_id, r.record_revision, r.full_content_digest
                    FROM artifact_bindings b JOIN artifact_records r USING(local_artifact_id)
                    WHERE b.lookup_key=?""",
                (lookup_key,),
            ).fetchone()
            if row is None:
                return None
            return ArtifactHandle(
                str(row["local_artifact_id"]),
                int(row["record_revision"]),
                str(row["binding_id"]),
                str(row["full_content_digest"]),
            )

    def get_record(self, local_artifact_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            record = db.execute("SELECT * FROM artifact_records WHERE local_artifact_id=?", (local_artifact_id,)).fetchone()
            if record is None:
                return None
            return self._public_record(db, record)

    def rebind_orphan_grant_record(
        self,
        *,
        expected_full_content_digest: str,
        canonical_resource_id: str,
        canonical_view_id: str,
        canonical_view_revision: int,
        artifact_view_id: str,
        artifact_view_revision: int,
        route_scope: str,
        governed_scope_ref: str,
        source_binding_id: str,
        source_binding_revision: int,
        canonical_record_revision: int = 1,
    ) -> tuple[dict[str, Any], str] | None:
        """Self-heal an orphaned Central grant directive after local state reset.

        Matches a unique active local artifact record strictly by exact
        ``full_content_digest`` and re-establishes canonical view bindings
        atomically so the grant can be installed and ACKed without manual reset.
        """

        digest = str(expected_full_content_digest or "").strip()
        if not digest.startswith("sha256:") or not artifact_view_id or not canonical_resource_id:
            return None
        now = now_iso()
        with self._transaction() as db:
            candidates = db.execute(
                """SELECT * FROM artifact_records
                   WHERE lifecycle_status='active'
                     AND full_content_digest=?
                   ORDER BY created_at DESC, local_artifact_id ASC""",
                (digest,),
            ).fetchall()
            if len(candidates) != 1:
                return None
            record_row = candidates[0]
            local_id = str(record_row["local_artifact_id"])
            rec_rev = int(record_row["record_revision"] or 1)
            binding_rows = db.execute(
                """SELECT binding_id FROM artifact_bindings
                   WHERE local_artifact_id=? AND binding_status='active'
                   ORDER BY created_at DESC, binding_id ASC""",
                (local_id,),
            ).fetchall()
            if not binding_rows:
                return None
            active_binding_id = str(binding_rows[0]["binding_id"])

            existing_by_id = db.execute(
                "SELECT * FROM artifact_route_views WHERE artifact_view_id=?",
                (artifact_view_id,),
            ).fetchone()
            existing_by_scope = db.execute(
                """SELECT * FROM artifact_route_views
                   WHERE local_artifact_id=? AND route_scope=? AND scope_ref=?""",
                (local_id, route_scope, governed_scope_ref),
            ).fetchone()
            if existing_by_scope is not None and str(existing_by_scope["artifact_view_id"]) != artifact_view_id:
                db.execute(
                    "DELETE FROM artifact_route_views WHERE artifact_view_id=?",
                    (str(existing_by_scope["artifact_view_id"]),),
                )
                existing_by_scope = None
            if existing_by_id is None and existing_by_scope is None:
                db.execute(
                    """INSERT INTO artifact_route_views(
                           artifact_view_id, local_artifact_id, route_scope, scope_ref,
                           view_json, view_revision, source_record_revision,
                           full_content_digest, lifecycle_status, created_at, updated_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        artifact_view_id,
                        local_id,
                        route_scope,
                        governed_scope_ref,
                        json.dumps({"rebound_from_orphan_grant": True}, separators=(",", ":")),
                        max(1, int(artifact_view_revision)),
                        rec_rev,
                        digest,
                        "active",
                        now,
                        now,
                    ),
                )
            else:
                db.execute(
                    """UPDATE artifact_route_views
                       SET local_artifact_id=?, route_scope=?, scope_ref=?,
                           view_revision=?, source_record_revision=?,
                           full_content_digest=?, lifecycle_status='active', updated_at=?
                       WHERE artifact_view_id=?""",
                    (
                        local_id,
                        route_scope,
                        governed_scope_ref,
                        max(1, int(artifact_view_revision)),
                        rec_rev,
                        digest,
                        now,
                        artifact_view_id,
                    ),
                )

            db.execute(
                """UPDATE artifact_records
                   SET canonical_resource_id=?,
                       canonical_record_revision=?,
                       canonical_content_digest=?,
                       canonical_local_record_revision=?,
                       canonical_source_binding_id=?,
                       canonical_source_binding_revision=?,
                       canonical_binding_status='bound',
                       updated_at=?
                   WHERE local_artifact_id=?""",
                (
                    canonical_resource_id,
                    max(1, int(canonical_record_revision or 1)),
                    digest,
                    rec_rev,
                    source_binding_id,
                    max(1, int(source_binding_revision or 1)),
                    now,
                    local_id,
                ),
            )
            db.execute(
                """INSERT INTO artifact_canonical_views(
                       artifact_view_id, artifact_view_revision, local_artifact_id,
                       route_scope, view_scope_ref, canonical_resource_id,
                       canonical_view_id, canonical_record_revision, canonical_view_revision,
                       canonical_content_digest, accepted_local_record_revision,
                       source_binding_id, source_binding_revision, binding_status, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(artifact_view_id) DO UPDATE SET
                       artifact_view_revision=excluded.artifact_view_revision,
                       local_artifact_id=excluded.local_artifact_id,
                       route_scope=excluded.route_scope,
                       view_scope_ref=excluded.view_scope_ref,
                       canonical_resource_id=excluded.canonical_resource_id,
                       canonical_view_id=excluded.canonical_view_id,
                       canonical_record_revision=excluded.canonical_record_revision,
                       canonical_view_revision=excluded.canonical_view_revision,
                       canonical_content_digest=excluded.canonical_content_digest,
                       accepted_local_record_revision=excluded.accepted_local_record_revision,
                       source_binding_id=excluded.source_binding_id,
                       source_binding_revision=excluded.source_binding_revision,
                       binding_status='bound',
                       updated_at=excluded.updated_at""",
                (
                    artifact_view_id,
                    max(1, int(artifact_view_revision)),
                    local_id,
                    route_scope,
                    governed_scope_ref,
                    canonical_resource_id,
                    canonical_view_id,
                    max(1, int(canonical_record_revision or 1)),
                    max(1, int(canonical_view_revision)),
                    digest,
                    rec_rev,
                    source_binding_id,
                    max(1, int(source_binding_revision or 1)),
                    "bound",
                    now,
                ),
            )
            refreshed = db.execute(
                "SELECT * FROM artifact_records WHERE local_artifact_id=?",
                (local_id,),
            ).fetchone()
            return self._public_record(db, refreshed), active_binding_id

    def get_source_snapshots(
        self,
        local_artifact_ids: list[str],
    ) -> dict[str, dict[str, Any]]:
        normalized = list(dict.fromkeys(local_artifact_ids))
        if not normalized:
            return {}
        snapshots: dict[str, dict[str, Any]] = {}
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            for offset in range(0, len(normalized), 400):
                page = normalized[offset : offset + 400]
                placeholders = ",".join("?" for _ in page)
                rows = db.execute(
                    """SELECT record.local_artifact_id, record.record_revision,
                              record.lifecycle_status, record.full_content_digest,
                              binding.binding_id, binding.locator
                       FROM artifact_records AS record
                       LEFT JOIN artifact_bindings AS binding
                         ON binding.local_artifact_id=record.local_artifact_id
                        AND binding.binding_status='active'
                       WHERE record.local_artifact_id IN ("""
                    + placeholders
                    + ") ORDER BY record.local_artifact_id, binding.updated_at DESC",
                    tuple(page),
                ).fetchall()
                for row in rows:
                    local_id = str(row["local_artifact_id"])
                    snapshot = snapshots.setdefault(local_id, {
                        "record_revision": int(row["record_revision"]),
                        "lifecycle_status": str(row["lifecycle_status"]),
                        "full_content_digest": str(row["full_content_digest"]),
                        "default_locator": str(row["locator"] or ""),
                        "binding_locators": {},
                    })
                    if row["binding_id"] is not None:
                        snapshot["binding_locators"][str(row["binding_id"])] = str(row["locator"])
        return snapshots

    def get_route_view(self, artifact_view_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM artifact_route_views WHERE artifact_view_id=?",
                (artifact_view_id,),
            ).fetchone()
            return self._route_view_dict(row) if row is not None else None

    def get_canonical_view_binding(
        self,
        artifact_view_id: str,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT * FROM artifact_canonical_views
                   WHERE artifact_view_id=?""",
                (artifact_view_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "artifact_view_id": str(row["artifact_view_id"]),
                "artifact_view_revision": int(
                    row["artifact_view_revision"]
                ),
                "local_artifact_id": str(row["local_artifact_id"]),
                "route_scope": str(row["route_scope"]),
                "view_scope_ref": str(row["view_scope_ref"]),
                "canonical_resource_id": str(
                    row["canonical_resource_id"]
                ),
                "canonical_view_id": str(row["canonical_view_id"]),
                "canonical_record_revision": int(
                    row["canonical_record_revision"]
                ),
                "canonical_view_revision": int(
                    row["canonical_view_revision"]
                ),
                "canonical_content_digest": str(
                    row["canonical_content_digest"]
                ),
                "accepted_local_record_revision": int(
                    row["accepted_local_record_revision"]
                ),
                "source_binding_id": str(row["source_binding_id"]),
                "source_binding_revision": int(
                    row["source_binding_revision"]
                ),
                "status": str(row["binding_status"]),
                "updated_at": str(row["updated_at"]),
            }

    def get_active_scope_read_grant(
        self,
        artifact_view_id: str,
        *,
        governed_scope_ref: str,
        acl_version: int,
        scope_lifecycle_epoch: int,
        required_operations: Sequence[str],
    ) -> dict[str, Any] | None:
        """Return the one current active grant for an exact Artifact view.

        This is a read-only authority lookup for trusted local adapters.  It
        deliberately accepts an Artifact view id rather than a locator or a
        caller-assembled version fence.  The joins make stale grants,
        withdrawn grants, inactive bindings, and grants detached from the
        current record/view/canonical binding invisible to the caller.
        """

        operations = sorted(set(str(item) for item in required_operations))
        if (
            not artifact_view_id
            or not governed_scope_ref
            or isinstance(acl_version, bool)
            or not isinstance(acl_version, int)
            or acl_version < 1
            or isinstance(scope_lifecycle_epoch, bool)
            or not isinstance(scope_lifecycle_epoch, int)
            or scope_lifecycle_epoch < 1
            or not operations
            or any(item not in READ_OPERATIONS for item in operations)
        ):
            raise ArtifactPermissionDenied(
                "artifact_exact_scope_grant_query_invalid"
            )
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT g.*
                   FROM artifact_scope_grants g
                   JOIN artifact_records r
                     ON r.local_artifact_id=g.local_artifact_id
                   JOIN artifact_bindings b
                     ON b.binding_id=g.binding_id
                    AND b.local_artifact_id=g.local_artifact_id
                   JOIN artifact_route_views v
                     ON v.artifact_view_id=g.artifact_view_id
                    AND v.local_artifact_id=g.local_artifact_id
                   JOIN artifact_canonical_views c
                     ON c.artifact_view_id=g.artifact_view_id
                    AND c.local_artifact_id=g.local_artifact_id
                   WHERE g.artifact_view_id=?
                     AND g.state='active'
                     AND g.scope_ref=?
                     AND g.governed_scope_ref=?
                     AND g.acl_version=?
                     AND g.scope_lifecycle_epoch=?
                     AND r.lifecycle_status='active'
                     AND b.binding_status='active'
                     AND v.lifecycle_status='active'
                     AND c.binding_status='bound'
                     AND g.record_revision=r.record_revision
                     AND g.full_content_digest=r.full_content_digest
                     AND g.artifact_view_revision=v.view_revision
                     AND v.source_record_revision=r.record_revision
                     AND v.full_content_digest=r.full_content_digest
                     AND g.route_scope=v.route_scope
                     AND g.governed_scope_ref=v.scope_ref
                     AND c.artifact_view_revision=v.view_revision
                     AND c.route_scope=v.route_scope
                     AND c.view_scope_ref=v.scope_ref
                     AND c.canonical_resource_id=g.canonical_resource_id
                     AND c.canonical_view_id=g.canonical_view_id
                     AND c.canonical_view_revision=g.canonical_view_revision
                     AND c.canonical_content_digest=r.full_content_digest
                     AND c.accepted_local_record_revision=r.record_revision
                     AND c.source_binding_id=g.source_binding_id
                     AND c.source_binding_revision=g.source_binding_revision
                     AND r.canonical_binding_status='bound'
                     AND r.canonical_resource_id=g.canonical_resource_id
                     AND r.canonical_record_revision=c.canonical_record_revision
                     AND r.canonical_content_digest=r.full_content_digest
                     AND r.canonical_local_record_revision=r.record_revision
                     AND r.canonical_source_binding_id=g.source_binding_id
                     AND r.canonical_source_binding_revision=g.source_binding_revision
                   ORDER BY g.grant_revision DESC, g.updated_at DESC""",
                (
                    artifact_view_id,
                    governed_scope_ref,
                    governed_scope_ref,
                    acl_version,
                    scope_lifecycle_epoch,
                ),
            ).fetchall()
            matching = [
                row
                for row in rows
                if set(operations).issubset(
                    {
                        str(item)
                        for item in json.loads(str(row["operations_json"]))
                    }
                )
            ]
            if not matching:
                return None
            if len(matching) != 1:
                raise ArtifactRecordConflict(
                    "artifact_active_scope_grant_ambiguous"
                )
            return self._scope_grant_proof(matching[0])

    def seal_composer_artifact_handle(
        self,
        *,
        handle_id: str,
        artifact_view_id: str,
        principal_fingerprint: str,
        project_id: str,
        handle_digest: str,
        expires_at_epoch: int,
    ) -> None:
        """Persist or renew one exact server-issued Artifact handle seal."""

        if (
            not handle_id
            or not artifact_view_id
            or not principal_fingerprint.startswith("sha256:")
            or not project_id
            or not handle_digest.startswith("sha256:")
            or isinstance(expires_at_epoch, bool)
            or not isinstance(expires_at_epoch, int)
        ):
            raise ArtifactPermissionDenied(
                "artifact_composer_handle_seal_invalid"
            )
        with self._transaction() as db:
            if expires_at_epoch <= self._current_epoch():
                raise ArtifactPermissionDenied(
                    "artifact_composer_handle_seal_invalid"
                )
            view = db.execute(
                "SELECT 1 FROM artifact_route_views WHERE artifact_view_id=?",
                (artifact_view_id,),
            ).fetchone()
            if view is None:
                raise ArtifactRecordConflict(
                    "artifact_composer_handle_view_not_found"
                )
            existing = db.execute(
                """SELECT artifact_view_id, principal_fingerprint,
                          project_id, handle_digest, expires_at_epoch
                   FROM artifact_composer_handle_seals WHERE handle_id=?""",
                (handle_id,),
            ).fetchone()
            values = {
                "artifact_view_id": artifact_view_id,
                "principal_fingerprint": principal_fingerprint,
                "project_id": project_id,
                "handle_digest": handle_digest,
            }
            if existing is not None:
                if any(
                    str(existing[key]) != value
                    for key, value in values.items()
                ):
                    raise ArtifactRecordConflict(
                        "artifact_composer_handle_id_conflict"
                    )
                db.execute(
                    """UPDATE artifact_composer_handle_seals
                          SET expires_at_epoch=MAX(expires_at_epoch, ?)
                        WHERE handle_id=?""",
                    (expires_at_epoch, handle_id),
                )
                return
            db.execute(
                """INSERT INTO artifact_composer_handle_seals(
                       handle_id, artifact_view_id, principal_fingerprint,
                       project_id, handle_digest, created_at,
                       expires_at_epoch
                   ) VALUES(?,?,?,?,?,?,?)""",
                (
                    handle_id,
                    artifact_view_id,
                    principal_fingerprint,
                    project_id,
                    handle_digest,
                    now_iso(),
                    expires_at_epoch,
                ),
            )

    def verify_composer_artifact_handle(
        self,
        *,
        handle_id: str,
        artifact_view_id: str,
        principal_fingerprint: str,
        project_id: str,
        handle_digest: str,
    ) -> bool:
        """Verify an Artifact handle against its exact issuance payload."""

        if (
            not handle_id
            or not artifact_view_id
            or not principal_fingerprint.startswith("sha256:")
            or not project_id
            or not handle_digest.startswith("sha256:")
        ):
            return False
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT 1 FROM artifact_composer_handle_seals
                   WHERE handle_id=? AND artifact_view_id=?
                     AND principal_fingerprint=? AND project_id=?
                     AND handle_digest=? AND expires_at_epoch>?""",
                (
                    handle_id,
                    artifact_view_id,
                    principal_fingerprint,
                    project_id,
                    handle_digest,
                    self._current_epoch(),
                ),
            ).fetchone()
            return row is not None

    def prune_composer_artifact_handle_seals(
        self,
        *,
        limit: int = 1_000,
    ) -> dict[str, int]:
        """Delete only a bounded batch of expired Composer Artifact seals."""

        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
        ):
            raise ArtifactRecordConflict(
                "artifact_composer_handle_seal_prune_limit_invalid"
            )
        if limit > MAX_COMPOSER_ARTIFACT_SEAL_PRUNE_BATCH_SIZE:
            raise ArtifactRecordConflict(
                "artifact_composer_handle_seal_prune_limit_too_large"
            )
        with self._transaction() as db:
            rows = db.execute(
                """SELECT handle_id
                     FROM artifact_composer_handle_seals
                    WHERE expires_at_epoch<=?
                    ORDER BY expires_at_epoch, handle_id
                    LIMIT ?""",
                (self._current_epoch(), limit),
            ).fetchall()
            handle_ids = [str(row["handle_id"]) for row in rows]
            for handle_id in handle_ids:
                db.execute(
                    "DELETE FROM artifact_composer_handle_seals WHERE handle_id=?",
                    (handle_id,),
                )
        return {"artifact_seals_deleted": len(handle_ids)}

    def _current_epoch(self) -> int:
        value = self._epoch_clock()
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
        ):
            raise ArtifactRecordConflict(
                "artifact_registry_epoch_clock_invalid"
            )
        return value

    def get_exact_canonical_view_bindings(
        self,
        artifact_view_ids: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Bulk-load canonical bindings together with their current local view.

        Recommendation fusion must not issue SQLite lookups for every
        local/central candidate pair.  The caller receives enough local view
        state to validate the binding entirely in memory.
        """

        normalized = list(
            dict.fromkeys(
                str(item).strip()
                for item in artifact_view_ids
                if str(item).strip()
            )
        )
        if not normalized:
            return {}
        bindings: dict[str, dict[str, Any]] = {}
        with closing(self._connect()) as db:
            for offset in range(0, len(normalized), 400):
                page = normalized[offset : offset + 400]
                placeholders = ",".join("?" for _ in page)
                rows = db.execute(
                    """SELECT canonical.*, route.view_revision AS local_view_revision,
                              route.source_record_revision AS local_source_record_revision,
                              route.full_content_digest AS local_content_digest,
                              route.lifecycle_status AS local_view_lifecycle_status
                       FROM artifact_canonical_views AS canonical
                       JOIN artifact_route_views AS route
                         ON route.artifact_view_id=canonical.artifact_view_id
                       WHERE canonical.artifact_view_id IN ("""
                    + placeholders
                    + ")",
                    tuple(page),
                ).fetchall()
                for row in rows:
                    artifact_view_id = str(row["artifact_view_id"])
                    bindings[artifact_view_id] = {
                        "artifact_view_id": artifact_view_id,
                        "artifact_view_revision": int(
                            row["artifact_view_revision"]
                        ),
                        "local_artifact_id": str(row["local_artifact_id"]),
                        "route_scope": str(row["route_scope"]),
                        "view_scope_ref": str(row["view_scope_ref"]),
                        "canonical_resource_id": str(
                            row["canonical_resource_id"]
                        ),
                        "canonical_view_id": str(row["canonical_view_id"]),
                        "canonical_record_revision": int(
                            row["canonical_record_revision"]
                        ),
                        "canonical_view_revision": int(
                            row["canonical_view_revision"]
                        ),
                        "canonical_content_digest": str(
                            row["canonical_content_digest"]
                        ),
                        "accepted_local_record_revision": int(
                            row["accepted_local_record_revision"]
                        ),
                        "source_binding_id": str(row["source_binding_id"]),
                        "source_binding_revision": int(
                            row["source_binding_revision"]
                        ),
                        "status": str(row["binding_status"]),
                        "updated_at": str(row["updated_at"]),
                        "local_view_revision": int(
                            row["local_view_revision"]
                        ),
                        "local_source_record_revision": int(
                            row["local_source_record_revision"]
                        ),
                        "local_content_digest": str(
                            row["local_content_digest"]
                        ),
                        "local_view_lifecycle_status": str(
                            row["local_view_lifecycle_status"]
                        ),
                    }
        return bindings

    def get_exact_local_bindings_by_canonical_view_ids(
        self,
        canonical_view_ids: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Resolve current local aviews for exact central cview selectors.

        This is used only to prefer native Agent file tools when a central
        Design member is also present on this endpoint. Ambiguous local
        mirrors are deliberately omitted instead of choosing one path.
        """

        normalized = list(
            dict.fromkeys(
                str(item).strip()
                for item in canonical_view_ids
                if str(item).strip().startswith("cview_")
            )
        )
        if not normalized:
            return {}
        bindings: dict[str, dict[str, Any]] = {}
        ambiguous: set[str] = set()
        with closing(self._connect()) as db:
            for offset in range(0, len(normalized), 400):
                page = normalized[offset : offset + 400]
                placeholders = ",".join("?" for _ in page)
                rows = db.execute(
                    """SELECT canonical.*,
                              route.view_revision AS local_view_revision,
                              route.source_record_revision
                                  AS local_source_record_revision,
                              route.full_content_digest
                                  AS local_content_digest,
                              route.lifecycle_status
                                  AS local_view_lifecycle_status
                       FROM artifact_canonical_views AS canonical
                       JOIN artifact_route_views AS route
                         ON route.artifact_view_id=
                            canonical.artifact_view_id
                       WHERE canonical.canonical_view_id IN ("""
                    + placeholders
                    + ") ORDER BY canonical.canonical_view_id, "
                    "canonical.artifact_view_id",
                    tuple(page),
                ).fetchall()
                for row in rows:
                    canonical_view_id = str(row["canonical_view_id"])
                    if canonical_view_id in ambiguous:
                        continue
                    if canonical_view_id in bindings:
                        bindings.pop(canonical_view_id, None)
                        ambiguous.add(canonical_view_id)
                        continue
                    bindings[canonical_view_id] = {
                        "artifact_view_id": str(row["artifact_view_id"]),
                        "artifact_view_revision": int(
                            row["artifact_view_revision"]
                        ),
                        "local_artifact_id": str(
                            row["local_artifact_id"]
                        ),
                        "route_scope": str(row["route_scope"]),
                        "view_scope_ref": str(row["view_scope_ref"]),
                        "canonical_resource_id": str(
                            row["canonical_resource_id"]
                        ),
                        "canonical_view_id": canonical_view_id,
                        "canonical_record_revision": int(
                            row["canonical_record_revision"]
                        ),
                        "canonical_view_revision": int(
                            row["canonical_view_revision"]
                        ),
                        "canonical_content_digest": str(
                            row["canonical_content_digest"]
                        ),
                        "accepted_local_record_revision": int(
                            row["accepted_local_record_revision"]
                        ),
                        "source_binding_id": str(
                            row["source_binding_id"]
                        ),
                        "source_binding_revision": int(
                            row["source_binding_revision"]
                        ),
                        "status": str(row["binding_status"]),
                        "updated_at": str(row["updated_at"]),
                        "local_view_revision": int(
                            row["local_view_revision"]
                        ),
                        "local_source_record_revision": int(
                            row["local_source_record_revision"]
                        ),
                        "local_content_digest": str(
                            row["local_content_digest"]
                        ),
                        "local_view_lifecycle_status": str(
                            row["local_view_lifecycle_status"]
                        ),
                    }
        return bindings

    def resolve_route_view(
        self,
        local_artifact_id: str,
        route_scope: str,
        scope_ref: str | None = None,
    ) -> dict[str, Any] | None:
        if not local_artifact_id or not route_scope:
            raise ArtifactRecordConflict("artifact_route_view_identity_required")
        with closing(self._connect()) as db:
            if scope_ref is None:
                rows = db.execute(
                    """SELECT * FROM artifact_route_views
                       WHERE local_artifact_id=? AND route_scope=?
                         AND lifecycle_status='active'
                       ORDER BY scope_ref""",
                    (local_artifact_id, route_scope),
                ).fetchall()
                if len(rows) > 1:
                    raise ArtifactRecordConflict(
                        "artifact_route_view_scope_ref_required"
                    )
                row = rows[0] if rows else None
            else:
                row = db.execute(
                    """SELECT * FROM artifact_route_views
                       WHERE local_artifact_id=? AND route_scope=? AND scope_ref=?
                         AND lifecycle_status='active'""",
                    (local_artifact_id, route_scope, scope_ref),
                ).fetchone()
            return self._route_view_dict(row) if row is not None else None

    def list_route_views(
        self,
        *,
        local_artifact_id: str = "",
        route_scope: str = "",
        scope_ref: str | None = None,
        include_inactive: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if local_artifact_id:
            clauses.append("local_artifact_id=?")
            values.append(local_artifact_id)
        if route_scope:
            clauses.append("route_scope=?")
            values.append(route_scope)
        if scope_ref is not None:
            clauses.append("scope_ref=?")
            values.append(scope_ref)
        if not include_inactive:
            clauses.append("lifecycle_status='active'")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM artifact_route_views"
                + where
                + " ORDER BY local_artifact_id, route_scope, scope_ref",
                tuple(values),
            ).fetchall()
            return [self._route_view_dict(row) for row in rows]

    def list_records(self, cursor: str = "", limit: int = 100) -> dict[str, Any]:
        page_limit = max(1, min(500, int(limit)))
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM artifact_records WHERE local_artifact_id>? ORDER BY local_artifact_id LIMIT ?",
                (cursor, page_limit + 1),
            ).fetchall()
            has_more = len(rows) > page_limit
            page = rows[:page_limit]
            items = [self._public_record(db, row) for row in page]
            return {
                "items": items,
                "next_cursor": str(page[-1]["local_artifact_id"]) if page else cursor,
                "has_more": has_more,
            }

    def _public_record(self, db: sqlite3.Connection, record: sqlite3.Row) -> dict[str, Any]:
        local_id = str(record["local_artifact_id"])
        bindings = db.execute(
            """SELECT binding_id, resolver_kind, source_namespace_id,
                binding_display, binding_status, move_proof, created_at, updated_at
                FROM artifact_bindings WHERE local_artifact_id=? ORDER BY binding_id""",
            (local_id,),
        ).fetchall()
        claims = db.execute(
            "SELECT route_scope, claim_type, claim_json, claim_revision, updated_at FROM artifact_route_claims WHERE local_artifact_id=?",
            (local_id,),
        ).fetchall()
        views = db.execute(
            """SELECT * FROM artifact_route_views
               WHERE local_artifact_id=?
               ORDER BY route_scope, scope_ref""",
            (local_id,),
        ).fetchall()
        canonical_views = db.execute(
            """SELECT * FROM artifact_canonical_views
               WHERE local_artifact_id=? ORDER BY route_scope, view_scope_ref""",
            (local_id,),
        ).fetchall()
        return {
            "schema_version": SCHEMA_VERSION,
            "local_artifact_id": local_id,
            "principal_user_id": str(record["principal_user_id"]),
            "principal_endpoint_id": str(record["principal_endpoint_id"]),
            "source_kind": str(record["source_kind"]),
            "lifecycle_status": str(record["lifecycle_status"]),
            "record_revision": int(record["record_revision"]),
            "source_version": {
                "full_content_digest": str(record["full_content_digest"]),
                "bytes_hashed": int(record["bytes_hashed"]),
                "file_size": int(record["file_size"]),
                "mtime_ns": int(record["mtime_ns"]),
                "stable_read_proof": str(record["stable_read_proof"]),
                "file_identity_key": str(record["file_identity_key"]),
            },
            "canonical_binding": {
                "canonical_resource_id": str(record["canonical_resource_id"]),
                "canonical_record_revision": int(record["canonical_record_revision"]),
                "canonical_content_digest": str(record["canonical_content_digest"]),
                "accepted_local_record_revision": int(
                    record["canonical_local_record_revision"]
                ),
                "source_binding_id": str(
                    record["canonical_source_binding_id"]
                ),
                "source_binding_revision": int(
                    record["canonical_source_binding_revision"]
                ),
                "status": str(record["canonical_binding_status"]),
            },
            "bindings": [dict(item) for item in bindings],
            "route_claims": {
                str(item["route_scope"]): {
                    "claim_type": str(item["claim_type"]),
                    "metadata": json.loads(str(item["claim_json"])),
                    "claim_revision": int(item["claim_revision"]),
                    "updated_at": str(item["updated_at"]),
                }
                for item in claims
            },
            "route_views": {
                str(item["artifact_view_id"]): self._route_view_dict(item)
                for item in views
            },
            "canonical_views": {
                str(item["artifact_view_id"]): {
                    "artifact_view_id": str(item["artifact_view_id"]),
                    "artifact_view_revision": int(
                        item["artifact_view_revision"]
                    ),
                    "route_scope": str(item["route_scope"]),
                    "view_scope_ref": str(item["view_scope_ref"]),
                    "canonical_resource_id": str(
                        item["canonical_resource_id"]
                    ),
                    "canonical_view_id": str(item["canonical_view_id"]),
                    "canonical_record_revision": int(
                        item["canonical_record_revision"]
                    ),
                    "canonical_view_revision": int(
                        item["canonical_view_revision"]
                    ),
                    "canonical_content_digest": str(
                        item["canonical_content_digest"]
                    ),
                    "accepted_local_record_revision": int(
                        item["accepted_local_record_revision"]
                    ),
                    "source_binding_id": str(item["source_binding_id"]),
                    "source_binding_revision": int(
                        item["source_binding_revision"]
                    ),
                    "status": str(item["binding_status"]),
                    "updated_at": str(item["updated_at"]),
                }
                for item in canonical_views
            },
            "created_at": str(record["created_at"]),
            "updated_at": str(record["updated_at"]),
        }

    @staticmethod
    def _route_view_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "artifact_view_id": str(row["artifact_view_id"]),
            "local_artifact_id": str(row["local_artifact_id"]),
            "route_scope": str(row["route_scope"]),
            "scope_ref": str(row["scope_ref"]),
            "projection": json.loads(str(row["view_json"])),
            "view_revision": int(row["view_revision"]),
            "source_record_revision": int(row["source_record_revision"]),
            "full_content_digest": str(row["full_content_digest"]),
            "lifecycle_status": str(row["lifecycle_status"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def _record_row(self, db: sqlite3.Connection, local_artifact_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM artifact_records WHERE local_artifact_id=?", (local_artifact_id,)).fetchone()
        if row is None:
            raise ArtifactRecordConflict("artifact_record_not_found")
        return row

    def _command_row(self, db: sqlite3.Connection, command_id: str, payload_hash: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM artifact_commands WHERE command_id=?", (command_id,)).fetchone()
        if row is None:
            raise ArtifactRecordConflict("artifact_command_not_found")
        if str(row["command_payload_hash"]) != payload_hash:
            raise ArtifactRecordConflict("artifact_command_payload_hash_conflict")
        return row

    def _upsert_claim(
        self,
        db: sqlite3.Connection,
        local_artifact_id: str,
        claim: ArtifactRouteClaim,
        claim_revision: int,
        now: str,
    ) -> None:
        db.execute(
            """INSERT INTO artifact_route_claims(
                local_artifact_id, route_scope, claim_type, claim_json, claim_revision, updated_at
            ) VALUES(?,?,?,?,?,?)
            ON CONFLICT(local_artifact_id, route_scope)
            DO UPDATE SET claim_type=excluded.claim_type, claim_json=excluded.claim_json,
                claim_revision=excluded.claim_revision, updated_at=excluded.updated_at""",
            (local_artifact_id, claim.route_scope, claim.claim_type, _canonical_json(claim.metadata), claim_revision, now),
        )

    def reconcile_same_digest_stale_bound_views(
        self,
        principal: ArtifactPrincipal,
    ) -> dict[str, Any]:
        """Advance bound active route views whose record_revision drifted without content change.

        When another route updates its claim or file metadata (e.g. mtime_ns) bumps
        ``artifact_records.record_revision`` while ``full_content_digest`` is unchanged,
        previously bound views on other routes can remain pinned to the older
        ``source_record_revision`` / ``accepted_local_record_revision``. Because their
        owning route sees an unchanged content digest and skips re-extraction, Central
        read-through would otherwise stay stuck in ``artifact_source_version_synchronizing``
        forever. This helper deterministically advances the view revision and enqueues a
        ``publish_manifest`` touch command carrying the identical manifest and digest.
        """

        if not str(principal.user_id or "").strip() or not str(principal.endpoint_id or "").strip():
            raise ArtifactPermissionDenied("artifact_principal_required")
        protected_keys = {
            "operation",
            "local_artifact_id",
            "local_binding_id",
            "local_record_revision",
            "full_content_digest",
            "canonical_resource_id",
            "base_canonical_record_revision",
            "base_canonical_content_digest",
            "principal_user_id",
            "principal_endpoint_id",
        }
        with self._connect() as db:
            stale_rows = db.execute(
                """SELECT r.local_artifact_id,
                          r.record_revision,
                          r.full_content_digest,
                          b.binding_id,
                          v.artifact_view_id,
                          v.route_scope,
                          v.scope_ref,
                          v.view_json,
                          v.view_revision,
                          v.source_record_revision,
                          c.accepted_local_record_revision
                   FROM artifact_route_views v
                   JOIN artifact_records r
                     ON r.local_artifact_id = v.local_artifact_id
                   JOIN artifact_bindings b
                     ON b.local_artifact_id = r.local_artifact_id
                    AND b.binding_status = 'active'
                   JOIN artifact_canonical_views c
                     ON c.artifact_view_id = v.artifact_view_id
                    AND c.local_artifact_id = v.local_artifact_id
                   WHERE r.principal_user_id = ?
                     AND r.principal_endpoint_id = ?
                     AND r.lifecycle_status = 'active'
                     AND v.lifecycle_status = 'active'
                     AND c.binding_status = 'bound'
                     AND v.full_content_digest = r.full_content_digest
                     AND c.canonical_content_digest = r.full_content_digest
                     AND (
                         v.source_record_revision < r.record_revision
                         OR c.accepted_local_record_revision < r.record_revision
                     )
                   ORDER BY r.local_artifact_id, v.artifact_view_id""",
                (principal.user_id, principal.endpoint_id),
            ).fetchall()
            if not stale_rows:
                return {"checked": 0, "reconciled": 0, "skipped": 0}
            candidates: list[dict[str, Any]] = []
            for row in stale_rows:
                local_artifact_id = str(row["local_artifact_id"])
                artifact_view_id = str(row["artifact_view_id"])
                record_revision = int(row["record_revision"])
                digest = str(row["full_content_digest"])
                cmd_rows = db.execute(
                    """SELECT status, payload_json
                       FROM artifact_commands
                       WHERE local_artifact_id = ?
                         AND operation = 'publish_manifest'
                       ORDER BY command_sequence DESC""",
                    (local_artifact_id,),
                ).fetchall()
                already_attempted = False
                source_payload: dict[str, Any] | None = None
                for cmd_row in cmd_rows:
                    try:
                        payload = json.loads(str(cmd_row["payload_json"]))
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(payload, dict):
                        continue
                    if str(payload.get("artifact_view_id", "")) != artifact_view_id:
                        continue
                    cmd_rev = int(payload.get("local_record_revision", 0) or 0)
                    if cmd_rev >= record_revision:
                        already_attempted = True
                        break
                    if (
                        source_payload is None
                        and str(cmd_row["status"]) == "completed"
                        and str(payload.get("full_content_digest", "")) == digest
                    ):
                        source_payload = payload
                if already_attempted or source_payload is None:
                    continue
                candidates.append(
                    {
                        "local_artifact_id": local_artifact_id,
                        "record_revision": record_revision,
                        "full_content_digest": digest,
                        "binding_id": str(row["binding_id"]),
                        "artifact_view_id": artifact_view_id,
                        "route_scope": str(row["route_scope"]),
                        "scope_ref": str(row["scope_ref"]),
                        "view_json": str(row["view_json"]),
                        "view_revision": int(row["view_revision"]),
                        "source_record_revision": int(row["source_record_revision"]),
                        "source_payload": source_payload,
                    }
                )

        reconciled = 0
        skipped = len(stale_rows) - len(candidates)
        for item in candidates:
            try:
                handle = ArtifactHandle(
                    item["local_artifact_id"],
                    item["record_revision"],
                    item["binding_id"],
                    item["full_content_digest"],
                    "unchanged",
                )
                view_revision = item["view_revision"]
                if item["source_record_revision"] < item["record_revision"]:
                    stored_view = self.upsert_route_view(
                        handle,
                        ArtifactRouteView(
                            route_scope=item["route_scope"],
                            scope_ref=item["scope_ref"],
                            projection=json.loads(item["view_json"]),
                        ),
                    )
                    view_revision = int(stored_view["view_revision"])
                fresh_payload = {
                    key: value
                    for key, value in item["source_payload"].items()
                    if key not in protected_keys
                }
                fresh_payload.update(
                    {
                        "artifact_view_id": item["artifact_view_id"],
                        "artifact_view_revision": view_revision,
                        "route_scope": item["route_scope"],
                        "view_scope_ref": item["scope_ref"],
                    }
                )
                self.enqueue_command(
                    handle,
                    "publish_manifest",
                    principal,
                    fresh_payload,
                )
                reconciled += 1
            except (ArtifactRecordConflict, ArtifactPermissionDenied, ValueError, KeyError):
                skipped += 1
        return {
            "checked": len(stale_rows),
            "reconciled": reconciled,
            "skipped": skipped,
        }

    def _deactivate_stale_grants(
        self,
        db: sqlite3.Connection,
        local_artifact_id: str,
        record_revision: int,
        digest: str,
        now: str,
    ) -> None:
        db.execute(
            """
            UPDATE artifact_scope_grants SET state='needs_refresh', updated_at=?
            WHERE local_artifact_id=? AND (record_revision<>? OR full_content_digest<>?)
            """,
            (now, local_artifact_id, int(record_revision), digest),
        )

    def _next_sync_cursor(self, db: sqlite3.Connection) -> int:
        row = db.execute("SELECT value FROM registry_meta WHERE key='sync_cursor'").fetchone()
        value = int(row["value"] if row else 0) + 1
        db.execute(
            "INSERT INTO registry_meta(key,value) VALUES('sync_cursor',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(value),),
        )
        return value

    def _next_command_sequence(self, db: sqlite3.Connection) -> int:
        row = db.execute("SELECT value FROM registry_meta WHERE key='command_sequence'").fetchone()
        value = int(row["value"] if row else 0) + 1
        db.execute(
            "INSERT INTO registry_meta(key,value) VALUES('command_sequence',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(value),),
        )
        return value


def stable_full_file_version(
    path: Path,
    attempts: int = 3,
    cancel_check: Callable[[], None] | None = None,
) -> ArtifactVersion:
    version, _ = stable_full_file_snapshot(
        path,
        excerpt_bytes=0,
        attempts=attempts,
        cancel_check=cancel_check,
    )
    return version


def stable_full_file_snapshot(
    path: Path,
    excerpt_bytes: int,
    attempts: int = 3,
    cancel_check: Callable[[], None] | None = None,
) -> tuple[ArtifactVersion, bytes]:
    check = cancel_check or (lambda: None)
    check()
    source = Path(path).expanduser().resolve()
    excerpt_limit = max(0, int(excerpt_bytes))
    for _ in range(max(1, attempts)):
        check()
        try:
            hasher = hashlib.sha256()
            bytes_hashed = 0
            excerpt = bytearray()
            with source.open("rb") as handle:
                check()
                before = os.fstat(handle.fileno())
                while True:
                    check()
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    bytes_hashed += len(chunk)
                    hasher.update(chunk)
                    if len(excerpt) < excerpt_limit:
                        excerpt.extend(chunk[: excerpt_limit - len(excerpt)])
                check()
                after = os.fstat(handle.fileno())
            check()
            path_after = source.stat()
        except OSError:
            continue
        before_identity = (
            getattr(before, "st_dev", 0),
            getattr(before, "st_ino", 0),
            before.st_size,
            before.st_mtime_ns,
            getattr(before, "st_ctime_ns", 0),
        )
        after_identity = (
            getattr(after, "st_dev", 0),
            getattr(after, "st_ino", 0),
            after.st_size,
            after.st_mtime_ns,
            getattr(after, "st_ctime_ns", 0),
        )
        after_path_identity = (
            getattr(after, "st_dev", 0),
            getattr(after, "st_ino", 0),
            after.st_size,
            after.st_mtime_ns,
        )
        path_identity = (
            getattr(path_after, "st_dev", 0),
            getattr(path_after, "st_ino", 0),
            path_after.st_size,
            path_after.st_mtime_ns,
        )
        if before_identity == after_identity and after_path_identity == path_identity and after.st_size == bytes_hashed:
            digest = "sha256:" + hasher.hexdigest()
            proof = sha256_text(
                f"{digest}:{bytes_hashed}:{after.st_size}:{after.st_mtime_ns}:"
                f"{getattr(after, 'st_ctime_ns', 0)}:{getattr(after, 'st_dev', 0)}:{getattr(after, 'st_ino', 0)}"
            )
            device_id = int(getattr(after, "st_dev", 0) or 0)
            file_id = int(getattr(after, "st_ino", 0) or 0)
            file_identity_key = sha256_text(
                (
                    f"file-identity:{device_id}:{file_id}"
                    if file_id > 0
                    else f"unreliable-file-identity:{source}"
                )
            )
            return ArtifactVersion(
                digest,
                bytes_hashed,
                after.st_size,
                after.st_mtime_ns,
                proof,
                file_identity_key,
            ), bytes(excerpt)
    raise ArtifactStableReadError("artifact_file_changed_during_full_digest")


def _binding_lookup_key(observation: ArtifactObservation) -> str:
    return sha256_text(
        "|".join(
            [
                observation.principal.user_id,
                observation.principal.endpoint_id,
                observation.resolver_kind,
                _observation_namespace(observation),
                _portable_locator_key(observation.locator),
            ]
        )
    )


def _observation_namespace(observation: ArtifactObservation) -> str:
    if observation.resolver_kind == WORKSPACE_FILE_RESOLVER_KIND:
        return workspace_file_namespace(observation.principal)
    return observation.source_namespace_id


def artifact_route_view_id(
    local_artifact_id: str,
    route_scope: str,
    scope_ref: str,
) -> str:
    if not local_artifact_id or not route_scope or not scope_ref:
        raise ArtifactRecordConflict("artifact_route_view_identity_required")
    return "aview_" + sha256_text(
        f"{local_artifact_id}:{route_scope}:{scope_ref}"
    ).removeprefix("sha256:")[:32]


def _validate_route_view(
    view: ArtifactRouteView,
    local_artifact_id: str,
) -> None:
    if not view.route_scope or not view.scope_ref:
        raise ArtifactRecordConflict("artifact_route_view_identity_required")
    if not isinstance(view.projection, dict):
        raise ArtifactRecordConflict("artifact_route_view_projection_required")
    if str(view.projection.get("resource_id", "")) != local_artifact_id:
        raise ArtifactRecordConflict("artifact_route_view_artifact_mismatch")
    source = view.projection.get("source", {})
    metadata = source.get("metadata", {}) if isinstance(source, dict) else {}
    if (
        not isinstance(metadata, dict)
        or metadata.get("identity_kind") != "local_artifact"
        or str(metadata.get("local_artifact_id", "")) != local_artifact_id
    ):
        raise ArtifactRecordConflict("artifact_route_view_identity_invalid")
    local_prefix = view.scope_ref.startswith(
        LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX
    )
    local_authority = metadata.get("artifact_view_authority") == (
        LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY
    )
    local_fields = bool(
        str(metadata.get("local_workspace_id", ""))
        or str(metadata.get("local_workspace_view_ref", ""))
    )
    if local_prefix or local_authority or local_fields:
        if (
            view.route_scope != "project_context_assets"
            or not is_local_workspace_artifact_view(
                view.scope_ref,
                view.projection,
            )
        ):
            raise ArtifactRecordConflict(
                "artifact_local_workspace_view_authority_invalid"
            )
    access = view.projection.get("access", {})
    if not isinstance(access, dict):
        raise ArtifactRecordConflict("artifact_route_view_access_required")
    for field in ("discover", "read"):
        principals = access.get(field, [])
        if (
            not isinstance(principals, list)
            or not principals
            or any(not str(item).strip() for item in principals)
        ):
            raise ArtifactRecordConflict(
                f"artifact_route_view_{field}_principals_required"
            )


def _route_view_projection(
    projection: dict[str, Any],
    *,
    local_artifact_id: str,
    artifact_view_id: str,
    route_scope: str,
    scope_ref: str,
    source_record_revision: int,
    full_content_digest: str,
) -> dict[str, Any]:
    normalized = json.loads(_canonical_json(projection))
    source = dict(normalized.get("source", {}))
    source.pop("locator", None)
    metadata = dict(source.get("metadata", {}))
    metadata.pop("governed_view_scope_ref", None)
    metadata.pop("local_workspace_view_ref", None)
    metadata.update(
        {
            "identity_kind": "local_artifact",
            "local_artifact_id": local_artifact_id,
            "artifact_view_id": artifact_view_id,
            "route_scope": route_scope,
            "artifact_record_revision": int(source_record_revision),
            "full_version_digest": full_content_digest,
        }
    )
    if scope_ref.startswith(LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX):
        metadata["local_workspace_view_ref"] = scope_ref
    else:
        metadata["governed_view_scope_ref"] = scope_ref
    source["metadata"] = metadata
    source["last_known_hash"] = full_content_digest
    normalized["source"] = source
    normalized["resource_id"] = local_artifact_id
    if _contains_locator_field(normalized):
        raise ArtifactRecordConflict("artifact_route_view_locator_forbidden")
    return normalized


def _route_view_semantic_projection(
    projection: dict[str, Any],
) -> dict[str, Any]:
    """Return the revision-bearing part of a Route view.

    Resource dataclasses stamp observation times when reconstructed.  Those
    timestamps are operational freshness signals, not ACL, selector, source
    version, or semantic projection changes.  Keeping them out of revision
    equality makes an unchanged observation an idempotent no-op across clock
    ticks while the Registry row's ``updated_at`` remains the runtime clock.
    """

    semantic = json.loads(_canonical_json(projection))
    semantic.pop("created_at", None)
    semantic.pop("updated_at", None)
    source = semantic.get("source")
    if isinstance(source, dict):
        source.pop("last_seen_at", None)
    quality = semantic.get("quality")
    if isinstance(quality, dict):
        quality.pop("last_verified_at", None)
    return semantic


def _portable_locator_key(locator: str) -> str:
    # Deliberately preserve case. Some Windows-backed repositories are case-sensitive.
    return str(Path(locator).expanduser().resolve()).replace("\\", "/")


def _confirmed_file_identity_move_proof(
    previous_locator: str,
    observed_locator: str,
) -> str:
    previous = Path(previous_locator).expanduser()
    observed = Path(observed_locator).expanduser()
    # ``Path.resolve`` follows the filesystem's current casing on Windows.
    # Using it here would collapse ``Rules.md`` and ``rules.md`` after a
    # case-only rename and hide the binding move.  Compare the two locator
    # spellings lexically; file identity was already matched by the caller.
    previous_key = os.path.abspath(str(previous)).replace("\\", "/")
    observed_key = os.path.abspath(str(observed)).replace("\\", "/")
    if previous_key == observed_key:
        return ""
    if previous_key.casefold() == observed_key.casefold():
        previous_exact = _lexical_locator_exists(previous)
        observed_exact = _lexical_locator_exists(observed)
        try:
            if (
                previous_exact is False
                and observed_exact is True
                and os.path.samefile(previous, observed)
            ):
                return "case_only"
        except OSError:
            pass
    return "file_id" if not previous.exists() else ""


def _lexical_locator_exists(path: Path) -> bool | None:
    """Check exact directory-entry spelling without filesystem case folding."""

    absolute = Path(os.path.abspath(str(path)))
    parts = absolute.parts
    if not parts:
        return False
    current = Path(parts[0])
    try:
        for part in parts[1:]:
            if part not in os.listdir(current):
                return False
            current = current / part
    except OSError:
        return None
    return True


def _random_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _command_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "command_id": str(row["command_id"]),
        "command_sequence": int(row["command_sequence"]),
        "command_payload_hash": str(row["command_payload_hash"]),
        "local_artifact_id": str(row["local_artifact_id"]),
        "operation": str(row["operation"]),
        "status": str(row["status"]),
        "payload": json.loads(str(row["payload_json"])),
        "lease_owner": str(row["lease_owner"]),
        "lease_expires_at": float(row["lease_expires_at"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _validate_observation(observation: ArtifactObservation) -> None:
    if not (
        observation.principal.user_id
        and observation.principal.endpoint_id
        and observation.resolver_kind
        and observation.source_namespace_id
        and observation.locator
        and observation.binding_display
        and observation.source_kind
    ):
        raise ArtifactRecordConflict("artifact_observation_invalid")


def _validate_version(version: ArtifactVersion) -> None:
    digest = version.full_content_digest
    valid_digest = (
        digest.startswith("sha256:")
        and len(digest) == len("sha256:") + 64
        and all(character in "0123456789abcdef" for character in digest.removeprefix("sha256:"))
    )
    if (
        not valid_digest
        or version.bytes_hashed < 0
        or version.file_size < 0
        or version.bytes_hashed != version.file_size
        or version.mtime_ns < 0
        or not version.stable_read_proof.startswith("sha256:")
        or not version.file_identity_key.startswith("sha256:")
    ):
        raise ArtifactRecordConflict("artifact_full_stable_version_invalid")


def _validate_claim(claim: ArtifactRouteClaim) -> None:
    if not claim.route_scope or not claim.claim_type:
        raise ArtifactRecordConflict("artifact_route_claim_invalid")
    try:
        _canonical_json(claim.metadata)
    except (TypeError, ValueError) as exc:
        raise ArtifactRecordConflict("artifact_route_claim_metadata_invalid") from exc


def _validate_terminal_receipt_shape(
    receipt: dict[str, Any],
    operation: str,
) -> None:
    common = {
        "command_id",
        "command_payload_hash",
        "terminal_status",
        "action",
        "change_cursor",
        "completed_at",
    }
    terminal_status = str(receipt.get("terminal_status", ""))
    if terminal_status == "completed":
        operation_fields = {
            "publish_manifest": {
                "canonical_resource_id",
                "canonical_view_id",
                "accepted_canonical_view_revision",
                "artifact_view_id",
                "accepted_artifact_view_revision",
                "route_scope",
                "view_scope_ref",
                "accepted_canonical_record_revision",
                "accepted_full_content_digest",
                "source_binding_id",
                "binding_revision",
                "read_grant_id",
                "read_grant_revision",
                "read_grant_scope_ref",
                "local_artifact_id",
                "local_binding_id",
                "accepted_local_record_revision",
                "binding_action",
            },
            "observe_version": {
                "canonical_resource_id",
                "canonical_view_id",
                "accepted_canonical_view_revision",
                "artifact_view_id",
                "accepted_artifact_view_revision",
                "route_scope",
                "view_scope_ref",
                "accepted_canonical_record_revision",
                "accepted_full_content_digest",
                "source_binding_id",
                "binding_revision",
                "read_grant_id",
                "read_grant_revision",
                "read_grant_scope_ref",
                "local_artifact_id",
                "local_binding_id",
                "accepted_local_record_revision",
                "binding_action",
            },
            "move_binding": {
                "canonical_resource_id",
                "accepted_canonical_record_revision",
                "accepted_full_content_digest",
                "source_binding_id",
                "binding_revision",
                "local_artifact_id",
                "local_binding_id",
                "accepted_local_record_revision",
                "binding_action",
            },
            "unregister_binding": {
                "canonical_resource_id",
                "accepted_canonical_record_revision",
                "accepted_full_content_digest",
                "source_binding_id",
                "binding_revision",
                "local_artifact_id",
                "local_binding_id",
                "accepted_local_record_revision",
                "binding_action",
            },
            "revoke_canonical": {
                "canonical_resource_id",
                "accepted_canonical_record_revision",
                "accepted_full_content_digest",
                "binding_action",
            },
        }
        fields = operation_fields.get(operation)
        if fields is None:
            raise ArtifactRecordConflict(
                "artifact_terminal_receipt_operation_invalid"
            )
        expected = common | fields
    else:
        expected = common | {"reason", "principal_subject"}
        if "decided_by" in receipt:
            expected.add("decided_by")
        if str(receipt.get("action", "")) != "no_commit":
            raise ArtifactRecordConflict(
                "artifact_terminal_receipt_no_commit_action_required"
            )
    unknown = sorted(set(receipt) - expected)
    missing = sorted(expected - set(receipt))
    if unknown:
        raise ArtifactRecordConflict(
            f"artifact_terminal_receipt_unknown_field:{unknown[0]}"
        )
    if missing:
        raise ArtifactRecordConflict(
            f"artifact_terminal_receipt_missing_field:{missing[0]}"
        )
    if (
        not isinstance(receipt["change_cursor"], int)
        or isinstance(receipt["change_cursor"], bool)
        or int(receipt["change_cursor"]) < 0
        or not isinstance(receipt["completed_at"], str)
        or not receipt["completed_at"]
    ):
        raise ArtifactRecordConflict(
            "artifact_terminal_receipt_common_fields_invalid"
        )


def _contains_locator_field(value: Any) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).casefold() in {"locator", "absolute_path", "local_absolute_path"}:
                return True
            if _contains_locator_field(item):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_contains_locator_field(item) for item in value)
    return False
