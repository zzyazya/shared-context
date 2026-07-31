from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Mapping

from shared_context.contracts.sqlite_runtime import (
    assert_exact_runtime_sqlite_schema,
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from shared_context.contracts.utils import now_iso, sha256_text, stable_id

from ..composer.contracts import (
    AUTHORIZED_SOURCE_HANDLE_SCHEMA,
    AUTHORITY_CLASSES,
    AllowedRange,
    AuthorizedSourceHandle,
    ResolveContext,
    canonical_json,
    content_digest,
)
from ..composer.resolvers import SourceResolutionError


SEALED_AUTHORITY_READ_SCHEMA = "assist_composer_authority_read.v1"
COMPOSER_SOURCE_AUTHORITY_SCHEMA = "assist_composer_source_authority.v3"
COMPOSER_SOURCE_AUTHORITY_TABLE_COLUMNS = {
    "schema_meta": ("key", "value"),
    "sealed_sources": (
        "handle_id",
        "handle_kind",
        "principal_fingerprint",
        "workspace_id",
        "project_id",
        "semantic_digest",
        "handle_json",
        "content_json",
        "content_digest",
        "version_fence_json",
        "allowed_ranges_json",
        "attribution_json",
        "created_at",
        "expires_at_epoch",
    ),
    "authority_issue_receipts": (
        "request_id",
        "payload_hash",
        "principal_fingerprint",
        "workspace_id",
        "project_id",
        "handle_id",
        "created_at",
    ),
    "source_collection_receipts": (
        "request_id",
        "payload_hash",
        "principal_fingerprint",
        "workspace_id",
        "project_id",
        "result_json",
        "valid_until_epoch",
        "retention_until_epoch",
        "created_at",
    ),
    "external_handle_seals": (
        "handle_id",
        "handle_kind",
        "principal_fingerprint",
        "workspace_id",
        "project_id",
        "semantic_digest",
        "handle_digest",
        "handle_json",
        "created_at",
        "expires_at_epoch",
    ),
}

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS schema_meta(
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sealed_sources(
        handle_id TEXT PRIMARY KEY,
        handle_kind TEXT NOT NULL,
        principal_fingerprint TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        semantic_digest TEXT NOT NULL UNIQUE,
        handle_json TEXT NOT NULL,
        content_json TEXT NOT NULL,
        content_digest TEXT NOT NULL,
        version_fence_json TEXT NOT NULL,
        allowed_ranges_json TEXT NOT NULL,
        attribution_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at_epoch INTEGER NOT NULL CHECK(expires_at_epoch > 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS authority_issue_receipts(
        request_id TEXT PRIMARY KEY,
        payload_hash TEXT NOT NULL,
        principal_fingerprint TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        handle_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(handle_id) REFERENCES sealed_sources(handle_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sealed_sources_authority
        ON sealed_sources(
            principal_fingerprint, workspace_id, project_id,
            handle_kind, expires_at_epoch
        )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_authority_issue_handle
        ON authority_issue_receipts(handle_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS source_collection_receipts(
        request_id TEXT PRIMARY KEY,
        payload_hash TEXT NOT NULL,
        principal_fingerprint TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        result_json TEXT NOT NULL,
        valid_until_epoch INTEGER NOT NULL CHECK(valid_until_epoch > 0),
        retention_until_epoch INTEGER NOT NULL CHECK(retention_until_epoch >= valid_until_epoch),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_source_collection_retention
        ON source_collection_receipts(retention_until_epoch, request_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS external_handle_seals(
        handle_id TEXT PRIMARY KEY,
        handle_kind TEXT NOT NULL,
        principal_fingerprint TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        semantic_digest TEXT NOT NULL UNIQUE,
        handle_digest TEXT NOT NULL,
        handle_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at_epoch INTEGER NOT NULL CHECK(expires_at_epoch > 0)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_external_handle_authority
        ON external_handle_seals(
            principal_fingerprint, workspace_id, project_id,
            handle_kind, expires_at_epoch
        )
    """,
)

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,191}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_FORBIDDEN_LOCATOR_KEYS = frozenset(
    {
        "locator",
        "path",
        "rawpath",
        "absolutepath",
        "localabsolutepath",
        "workspacepath",
        "filesystempath",
        "filepath",
        "sourcepath",
        "transcriptpath",
    }
)
_CURRENT_TURN_AUTHORIZATION_BASES = frozenset(
    {"host_attested_user_input", "agent_declared_user_input"}
)
DEFAULT_MAX_SEALED_CONTENT_BYTES = 1_048_576
DEFAULT_EXTERNAL_HANDLE_TTL_SECONDS = 15 * 60
DEFAULT_COLLECTION_RECEIPT_RETENTION_SECONDS = 30 * 24 * 60 * 60
MAX_PRUNE_BATCH_SIZE = 10_000
_EXTERNAL_HANDLE_KINDS = frozenset(
    {"central_exact_resource", "public_work_item"}
)


class ComposerSourceAuthorityError(RuntimeError):
    pass


class ComposerSourceAuthorityConflict(ComposerSourceAuthorityError):
    pass


@dataclass(frozen=True)
class SealedSourceAttribution:
    actor_attribution_basis: str
    actor_user_id: str
    authority_class: str
    route_scope: str
    observed_at: str

    @classmethod
    def from_value(
        cls,
        value: "SealedSourceAttribution | Mapping[str, Any]",
    ) -> "SealedSourceAttribution":
        if isinstance(value, cls):
            raw: Mapping[str, Any] = value.to_dict()
        else:
            fields = {
                "actor_attribution_basis",
                "actor_user_id",
                "authority_class",
                "route_scope",
                "observed_at",
            }
            if not isinstance(value, Mapping) or set(value) != fields:
                raise ComposerSourceAuthorityError(
                    "composer_source_attribution_fields_invalid"
                )
            raw = value
        result = cls(
            _bounded_text(
                raw["actor_attribution_basis"],
                "composer_source_actor_attribution_basis",
                96,
            ),
            _bounded_text(
                raw["actor_user_id"],
                "composer_source_actor_user_id",
                192,
                allow_empty=True,
            ),
            _bounded_text(
                raw["authority_class"],
                "composer_source_authority_class",
                96,
            ),
            _bounded_text(
                raw["route_scope"],
                "composer_source_route_scope",
                192,
            ),
            _aware_timestamp(
                raw["observed_at"], "composer_source_observed_at"
            ),
        )
        if result.authority_class not in AUTHORITY_CLASSES:
            raise ComposerSourceAuthorityError(
                "composer_source_authority_class_invalid"
            )
        return result

    def to_dict(self) -> dict[str, str]:
        return {
            "actor_attribution_basis": self.actor_attribution_basis,
            "actor_user_id": self.actor_user_id,
            "authority_class": self.authority_class,
            "route_scope": self.route_scope,
            "observed_at": self.observed_at,
        }


class SQLiteComposerSourceAuthority:
    """Durable authority for explicitly bounded Host and Conversation input.

    The caller must already own the upstream authorization decision.  This
    component does not inspect a transcript, follow a locator, or infer a
    grant.  It seals the supplied bounded JSON content together with its
    authenticated bindings, and later exposes only the closed authority-read
    envelope consumed by ``SealedAuthoritySourceReader``.
    """

    def __init__(
        self,
        database_path: Path,
        *,
        clock: Callable[[], str] = now_iso,
        epoch_clock: Callable[[], int] | None = None,
        max_content_bytes: int = DEFAULT_MAX_SEALED_CONTENT_BYTES,
    ) -> None:
        if not isinstance(database_path, Path):
            raise ComposerSourceAuthorityError(
                "composer_source_authority_database_path_required"
            )
        if (
            isinstance(max_content_bytes, bool)
            or not isinstance(max_content_bytes, int)
            or max_content_bytes < 1
        ):
            raise ComposerSourceAuthorityError(
                "composer_source_authority_content_limit_invalid"
            )
        self.database_path = database_path
        self._clock = clock
        self._epoch_clock = epoch_clock or (lambda: int(time.time()))
        self._max_content_bytes = max_content_bytes
        self._initialize()

    def issue_current_turn_anchor(
        self,
        *,
        request_id: str,
        content: Any,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
        request_ref: str,
        anchor_ref: str,
        host_event_nonce: str,
        turn_generation: int,
        authorization_basis: str,
        attribution: SealedSourceAttribution | Mapping[str, Any],
        expires_at_epoch: int,
    ) -> AuthorizedSourceHandle:
        request_id = _safe_id(request_id, "composer_source_request_id")
        principal = _digest(
            principal_fingerprint, "composer_source_principal_fingerprint"
        )
        workspace = _binding(workspace_id, "composer_source_workspace_id")
        project = _binding(project_id, "composer_source_project_id")
        normalized_refs = tuple(
            _opaque_ref(value, label)
            for value, label in (
                (request_ref, "composer_source_request_ref"),
                (anchor_ref, "composer_source_anchor_ref"),
                (host_event_nonce, "composer_source_host_event_nonce"),
            )
        )
        request_ref, anchor_ref, host_event_nonce = normalized_refs
        generation = _positive_int(
            turn_generation, "composer_source_turn_generation"
        )
        basis = _bounded_text(
            authorization_basis,
            "composer_source_authorization_basis",
            96,
        )
        if basis not in _CURRENT_TURN_AUTHORIZATION_BASES:
            raise ComposerSourceAuthorityError(
                "composer_source_authorization_basis_invalid"
            )
        normalized_content = self._normalize_content(content)
        source_attribution = SealedSourceAttribution.from_value(attribution)
        expiry = _positive_int(
            expires_at_epoch, "composer_source_expires_at_epoch"
        )
        fence = {
            "request_ref": str(request_ref),
            "anchor_ref": str(anchor_ref),
            "host_event_nonce": str(host_event_nonce),
            "turn_generation": generation,
        }
        ranges = (
            AllowedRange(
                # "full" means the whole already-bounded sealed anchor, not
                # the Host transcript or conversation window.
                range_kind="full",
                range_ref="full",
                start=0,
                end=0,
            ),
        )
        payload = {
            "issue_kind": "current_turn_anchor",
            "request_id": request_id,
            "principal_fingerprint": principal,
            "workspace_id": workspace,
            "project_id": project,
            "authorization_basis": basis,
            "content": normalized_content,
            "version_fence": fence,
            "allowed_ranges": [item.to_dict() for item in ranges],
            "attribution": source_attribution.to_dict(),
            "expires_at_epoch": expiry,
        }
        return self._issue(
            request_id=request_id,
            payload=payload,
            handle_kind="current_turn_anchor",
            principal_fingerprint=principal,
            workspace_id=workspace,
            project_id=project,
            authorization_basis=basis,
            content=normalized_content,
            version_fence=fence,
            allowed_ranges=ranges,
            attribution=source_attribution,
            expires_at_epoch=expiry,
        )

    def issue_conversation_slice(
        self,
        *,
        request_id: str,
        content: Any,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
        version_fence: Mapping[str, Any],
        attribution: SealedSourceAttribution | Mapping[str, Any],
        expires_at_epoch: int,
    ) -> AuthorizedSourceHandle:
        request_id = _safe_id(request_id, "composer_source_request_id")
        principal = _digest(
            principal_fingerprint, "composer_source_principal_fingerprint"
        )
        workspace = _binding(workspace_id, "composer_source_workspace_id")
        project = _binding(project_id, "composer_source_project_id")
        fence = _conversation_fence(version_fence)
        normalized_content = self._normalize_content(content)
        _validate_projection_binding(
            normalized_content,
            fence=fence,
            workspace_id=workspace,
            project_id=project,
        )
        source_attribution = SealedSourceAttribution.from_value(attribution)
        expiry = _positive_int(
            expires_at_epoch, "composer_source_expires_at_epoch"
        )
        _validate_projection_authority(
            normalized_content,
            attribution=source_attribution,
            expires_at_epoch=expiry,
        )
        ranges = (
            AllowedRange(
                range_kind="cursor",
                range_ref=str(fence["projection_digest"]),
                start=int(fence["cursor_from"]),
                end=int(fence["cursor_to"]),
            ),
        )
        payload = {
            "issue_kind": "conversation_slice",
            "request_id": request_id,
            "principal_fingerprint": principal,
            "workspace_id": workspace,
            "project_id": project,
            "authorization_basis": "conversation_projection_grant",
            "content": normalized_content,
            "version_fence": fence,
            "allowed_ranges": [item.to_dict() for item in ranges],
            "attribution": source_attribution.to_dict(),
            "expires_at_epoch": expiry,
        }
        return self._issue(
            request_id=request_id,
            payload=payload,
            handle_kind="conversation_slice",
            principal_fingerprint=principal,
            workspace_id=workspace,
            project_id=project,
            authorization_basis="conversation_projection_grant",
            content=normalized_content,
            version_fence=fence,
            allowed_ranges=ranges,
            attribution=source_attribution,
            expires_at_epoch=expiry,
        )

    def resolve_current_turn_anchor(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> dict[str, Any]:
        return self._resolve_kind("current_turn_anchor", handle, context)

    def resolve_conversation_slice(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> dict[str, Any]:
        return self._resolve_kind("conversation_slice", handle, context)

    def resolve(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> dict[str, Any]:
        return self._resolve_kind(handle.handle_kind, handle, context)

    def issue_external_handle(
        self,
        *,
        handle_kind: str,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
        authorization_basis: str,
        actor_attribution_basis: str,
        version_fence: Mapping[str, Any],
        source_digest: str,
        allowed_ranges: tuple[AllowedRange, ...],
        expires_at_epoch: int,
    ) -> AuthorizedSourceHandle:
        """Seal one Central/Progress handle after its live read grant passes."""

        if handle_kind not in _EXTERNAL_HANDLE_KINDS:
            raise ComposerSourceAuthorityError(
                "composer_external_handle_kind_invalid"
            )
        principal = _digest(
            principal_fingerprint, "composer_external_handle_principal"
        )
        workspace = _binding(workspace_id, "composer_external_handle_workspace")
        project = _binding(project_id, "composer_external_handle_project")
        authorization = _bounded_text(
            authorization_basis,
            "composer_external_handle_authorization_basis",
            96,
        )
        actor_attribution = _bounded_text(
            actor_attribution_basis,
            "composer_external_handle_actor_attribution",
            96,
        )
        digest = _digest(source_digest, "composer_external_handle_digest")
        ranges = _validated_ranges(allowed_ranges)
        fence = dict(version_fence)
        expiry = _positive_int(
            expires_at_epoch, "composer_external_handle_expiry"
        )
        attribution = {"actor_attribution_basis": actor_attribution}
        semantic = source_handle_semantic_material(
            handle_kind=handle_kind,
            principal_fingerprint=principal,
            workspace_id=workspace,
            project_id=project,
            authorization_basis=authorization,
            version_fence=fence,
            source_digest=digest,
            allowed_ranges=ranges,
            attribution=attribution,
        )
        semantic_digest = sha256_text(canonical_json(semantic))
        handle_id = semantic_source_handle_id(handle_kind, semantic_digest)
        with runtime_sqlite_transaction(
            self.database_path, foreign_keys=True
        ) as db:
            if expiry <= _current_epoch(self._epoch_clock):
                raise ComposerSourceAuthorityError(
                    "composer_external_handle_expiry_not_future"
                )
            existing = db.execute(
                "SELECT * FROM external_handle_seals WHERE handle_id=?",
                (handle_id,),
            ).fetchone()
            if existing is not None:
                handle = _stored_handle(existing["handle_json"])
                self._validate_external_issue_replay(
                    existing,
                    handle=handle,
                    semantic_digest=semantic_digest,
                    principal_fingerprint=principal,
                    workspace_id=workspace,
                    project_id=project,
                )
                db.execute(
                    """UPDATE external_handle_seals
                          SET expires_at_epoch=MAX(expires_at_epoch, ?)
                        WHERE handle_id=?""",
                    (expiry, handle_id),
                )
                return handle
            created_at = _aware_timestamp(
                self._clock(), "composer_external_handle_created_at"
            )
            handle = _make_handle(
                handle_kind=handle_kind,
                handle_id=handle_id,
                principal_fingerprint=principal,
                project_id=project,
                authorization_basis=authorization,
                actor_attribution_basis=actor_attribution,
                version_fence=fence,
                source_digest=digest,
                allowed_ranges=ranges,
                created_at=created_at,
            )
            db.execute(
                """
                INSERT INTO external_handle_seals(
                    handle_id, handle_kind, principal_fingerprint,
                    workspace_id, project_id, semantic_digest,
                    handle_digest, handle_json, created_at,
                    expires_at_epoch
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    handle.handle_id,
                    handle.handle_kind,
                    principal,
                    workspace,
                    project,
                    semantic_digest,
                    _handle_digest(handle),
                    canonical_json(handle.to_dict()),
                    created_at,
                    expiry,
                ),
            )
        return handle

    def external_expiry_epoch(
        self,
        ttl_seconds: int = DEFAULT_EXTERNAL_HANDLE_TTL_SECONDS,
    ) -> int:
        ttl = _positive_int(
            ttl_seconds, "composer_external_handle_ttl_seconds"
        )
        return _current_epoch(self._epoch_clock) + ttl

    def replay_source_collection(
        self,
        *,
        request_id: str,
        payload_hash: str,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
    ) -> dict[str, Any] | None:
        """Replay one complete Collector result, never a live source query."""

        request = _safe_id(request_id, "composer_collection_request_id")
        digest = _digest(payload_hash, "composer_collection_payload_hash")
        principal = _digest(
            principal_fingerprint, "composer_collection_principal"
        )
        workspace = _binding(
            workspace_id, "composer_collection_workspace_id"
        )
        project = _binding(project_id, "composer_collection_project_id")
        with closing(open_runtime_sqlite(self.database_path)) as db:
            row = db.execute(
                "SELECT * FROM source_collection_receipts WHERE request_id=?",
                (request,),
            ).fetchone()
        return self._source_collection_replay_from_row(
            row,
            payload_hash=digest,
            principal_fingerprint=principal,
            workspace_id=workspace,
            project_id=project,
        )

    def record_source_collection(
        self,
        *,
        request_id: str,
        payload_hash: str,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
        result: Mapping[str, Any],
        valid_until_epoch: int,
        retention_seconds: int = DEFAULT_COLLECTION_RECEIPT_RETENTION_SECONDS,
    ) -> dict[str, Any]:
        """Atomically choose the canonical result for concurrent retries."""

        request = _safe_id(request_id, "composer_collection_request_id")
        digest = _digest(payload_hash, "composer_collection_payload_hash")
        principal = _digest(
            principal_fingerprint, "composer_collection_principal"
        )
        workspace = _binding(
            workspace_id, "composer_collection_workspace_id"
        )
        project = _binding(project_id, "composer_collection_project_id")
        valid_until = _positive_int(
            valid_until_epoch, "composer_collection_valid_until"
        )
        retention = _positive_int(
            retention_seconds, "composer_collection_retention_seconds"
        )
        current = _current_epoch(self._epoch_clock)
        if valid_until <= current:
            raise ComposerSourceAuthorityError(
                "composer_source_collection_expiry_not_future"
            )
        canonical_result = _load_json(
            canonical_json(dict(result)),
            "composer_source_collection_result_invalid",
        )
        if not isinstance(canonical_result, dict):
            raise ComposerSourceAuthorityError(
                "composer_source_collection_result_object_required"
            )
        _assert_no_locator_fields(canonical_result)
        encoded = canonical_json(canonical_result)
        if len(encoded.encode("utf-8")) > self._max_content_bytes:
            raise ComposerSourceAuthorityError(
                "composer_source_collection_result_too_large"
            )
        created_at = _aware_timestamp(
            self._clock(), "composer_source_collection_created_at"
        )
        retention_until = max(valid_until, current + retention)
        with runtime_sqlite_transaction(
            self.database_path, foreign_keys=True
        ) as db:
            row = db.execute(
                "SELECT * FROM source_collection_receipts WHERE request_id=?",
                (request,),
            ).fetchone()
            replay = self._source_collection_replay_from_row(
                row,
                payload_hash=digest,
                principal_fingerprint=principal,
                workspace_id=workspace,
                project_id=project,
            )
            if replay is not None:
                return replay
            db.execute(
                """
                INSERT INTO source_collection_receipts(
                    request_id, payload_hash, principal_fingerprint,
                    workspace_id, project_id, result_json,
                    valid_until_epoch, retention_until_epoch, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    request,
                    digest,
                    principal,
                    workspace,
                    project,
                    encoded,
                    valid_until,
                    retention_until,
                    created_at,
                ),
            )
        return canonical_result

    def _source_collection_replay_from_row(
        self,
        row: sqlite3.Row | None,
        *,
        payload_hash: str,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
    ) -> dict[str, Any] | None:
        if row is None:
            return None
        if str(row["payload_hash"]) != payload_hash:
            raise ComposerSourceAuthorityConflict(
                "composer_source_collection_request_payload_conflict"
            )
        if (
            str(row["principal_fingerprint"]) != principal_fingerprint
            or str(row["workspace_id"]) != workspace_id
            or str(row["project_id"]) != project_id
        ):
            raise ComposerSourceAuthorityConflict(
                "composer_source_collection_request_binding_conflict"
            )
        if int(row["valid_until_epoch"]) <= _current_epoch(
            self._epoch_clock
        ):
            raise ComposerSourceAuthorityError(
                "composer_source_authority_request_replay_stale_new_request_required"
            )
        result = _load_json(
            row["result_json"],
            "composer_source_collection_receipt_corrupt",
        )
        if not isinstance(result, dict):
            raise ComposerSourceAuthorityError(
                "composer_source_collection_receipt_corrupt"
            )
        _assert_no_locator_fields(result)
        return dict(result)

    def verify_current_turn_anchor(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> None:
        self._verify_sealed_kind("current_turn_anchor", handle, context)

    def verify_conversation_slice(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> None:
        self._verify_sealed_kind("conversation_slice", handle, context)

    def verify_central_exact_resource(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> None:
        self._verify_external_kind("central_exact_resource", handle, context)

    def verify_public_work_item(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> None:
        self._verify_external_kind("public_work_item", handle, context)

    def prune_expired(self, *, limit: int = 1_000) -> dict[str, int]:
        """Delete a bounded batch, always removing receipts before content."""

        maximum = _positive_int(limit, "composer_source_prune_limit")
        if maximum > MAX_PRUNE_BATCH_SIZE:
            raise ComposerSourceAuthorityError(
                "composer_source_prune_limit_too_large"
            )
        current = _current_epoch(self._epoch_clock)
        with runtime_sqlite_transaction(
            self.database_path, foreign_keys=True
        ) as db:
            collection_rows = db.execute(
                """SELECT request_id FROM source_collection_receipts
                    WHERE retention_until_epoch<=?
                    ORDER BY retention_until_epoch, request_id LIMIT ?""",
                (current, maximum),
            ).fetchall()
            collection_request_ids = [
                str(row["request_id"]) for row in collection_rows
            ]
            if collection_request_ids:
                db.executemany(
                    "DELETE FROM source_collection_receipts WHERE request_id=?",
                    ((request_id,) for request_id in collection_request_ids),
                )
            source_limit = maximum - len(collection_request_ids)
            source_rows = db.execute(
                """SELECT handle_id FROM sealed_sources
                    WHERE expires_at_epoch<=?
                    ORDER BY expires_at_epoch, handle_id LIMIT ?""",
                (current, source_limit),
            ).fetchall()
            source_ids = [str(row["handle_id"]) for row in source_rows]
            receipt_count = 0
            for handle_id in source_ids:
                receipt_count += db.execute(
                    "DELETE FROM authority_issue_receipts WHERE handle_id=?",
                    (handle_id,),
                ).rowcount
            for handle_id in source_ids:
                db.execute(
                    "DELETE FROM sealed_sources WHERE handle_id=?",
                    (handle_id,),
                )
            remaining = source_limit - len(source_ids)
            external_rows = (
                db.execute(
                    """SELECT handle_id FROM external_handle_seals
                        WHERE expires_at_epoch<=?
                        ORDER BY expires_at_epoch, handle_id LIMIT ?""",
                    (current, remaining),
                ).fetchall()
                if remaining
                else []
            )
            external_ids = [str(row["handle_id"]) for row in external_rows]
            for handle_id in external_ids:
                db.execute(
                    "DELETE FROM external_handle_seals WHERE handle_id=?",
                    (handle_id,),
                )
        return {
            "collection_receipts_deleted": len(collection_request_ids),
            "source_receipts_deleted": receipt_count,
            "sealed_sources_deleted": len(source_ids),
            "external_seals_deleted": len(external_ids),
        }

    def _resolve_kind(
        self,
        expected_kind: str,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> dict[str, Any]:
        if expected_kind not in {"current_turn_anchor", "conversation_slice"}:
            raise SourceResolutionError(
                "composer_source_authority_kind_unsupported",
                category="unsupported_source",
                handle_id=handle.handle_id,
            )
        row = self._verify_sealed_kind(expected_kind, handle, context)
        content = _load_json(
            row["content_json"], "composer_source_authority_content_corrupt"
        )
        attribution = _load_json(
            row["attribution_json"],
            "composer_source_authority_attribution_corrupt",
        )
        ranges = _load_json(
            row["allowed_ranges_json"],
            "composer_source_authority_ranges_corrupt",
        )
        fence = _load_json(
            row["version_fence_json"],
            "composer_source_authority_fence_corrupt",
        )
        _assert_no_locator_fields(content)
        if content_digest(content) != str(row["content_digest"]):
            raise SourceResolutionError(
                "composer_source_authority_content_digest_corrupt",
                category="digest_mismatch",
                handle_id=handle.handle_id,
            )
        envelope = {
            "read_schema": SEALED_AUTHORITY_READ_SCHEMA,
            "handle_id": handle.handle_id,
            "handle_kind": handle.handle_kind,
            "principal_fingerprint": context.principal_fingerprint,
            "workspace_id": context.workspace_id,
            "project_id": context.project_id,
            "content": content,
            "source_content_digest": str(row["content_digest"]),
            "actual_version_fence": fence,
            "actor_attribution_basis": str(
                attribution["actor_attribution_basis"]
            ),
            "actor_user_id": str(attribution["actor_user_id"]),
            "authority_class": str(attribution["authority_class"]),
            "route_scope": str(attribution["route_scope"]),
            "observed_at": str(attribution["observed_at"]),
            "resolved_ranges": ranges,
        }
        _assert_no_locator_fields(envelope)
        return envelope

    def _verify_sealed_kind(
        self,
        expected_kind: str,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> sqlite3.Row:
        if expected_kind not in {"current_turn_anchor", "conversation_slice"}:
            raise SourceResolutionError(
                "composer_source_authority_kind_unsupported",
                category="unsupported_source",
                handle_id=handle.handle_id,
            )
        _require_handle_context(expected_kind, handle, context)
        with closing(open_runtime_sqlite(self.database_path)) as db:
            row = db.execute(
                "SELECT * FROM sealed_sources WHERE handle_id=?",
                (handle.handle_id,),
            ).fetchone()
        if row is None:
            raise SourceResolutionError(
                "composer_source_authority_not_sealed",
                category="invalid_handle",
                handle_id=handle.handle_id,
            )
        self._validate_resolve_bindings(row, handle, context)
        return row

    def _verify_external_kind(
        self,
        expected_kind: str,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> None:
        if expected_kind not in _EXTERNAL_HANDLE_KINDS:
            raise SourceResolutionError(
                "composer_external_handle_kind_unsupported",
                category="unsupported_source",
                handle_id=handle.handle_id,
            )
        _require_handle_context(expected_kind, handle, context)
        with closing(open_runtime_sqlite(self.database_path)) as db:
            row = db.execute(
                "SELECT * FROM external_handle_seals WHERE handle_id=?",
                (handle.handle_id,),
            ).fetchone()
        if row is None:
            raise SourceResolutionError(
                "composer_external_handle_not_sealed",
                category="invalid_handle",
                handle_id=handle.handle_id,
            )
        if str(row["workspace_id"]) != context.workspace_id:
            _resolution_failure(handle, "workspace_mismatch", "permission_denied")
        if str(row["principal_fingerprint"]) != context.principal_fingerprint:
            _resolution_failure(handle, "principal_mismatch", "permission_denied")
        if str(row["project_id"]) != context.project_id:
            _resolution_failure(handle, "project_mismatch", "project_mismatch")
        if str(row["handle_kind"]) != expected_kind:
            _resolution_failure(handle, "kind_mismatch", "invalid_handle")
        if int(row["expires_at_epoch"]) <= _current_epoch(self._epoch_clock):
            _resolution_failure(handle, "expired", "stale")
        if str(row["handle_digest"]) != _handle_digest(handle):
            _resolution_failure(handle, "handle_mismatch", "invalid_handle")
        stored = _stored_handle(row["handle_json"])
        if canonical_json(stored.to_dict()) != canonical_json(handle.to_dict()):
            _resolution_failure(handle, "handle_mismatch", "invalid_handle")
        semantic = source_handle_semantic_material_from_handle(
            handle,
            workspace_id=context.workspace_id,
            attribution={
                "actor_attribution_basis": handle.actor_attribution_basis
            },
        )
        semantic_digest = sha256_text(canonical_json(semantic))
        if (
            str(row["semantic_digest"]) != semantic_digest
            or handle.handle_id
            != semantic_source_handle_id(handle.handle_kind, semantic_digest)
        ):
            _resolution_failure(handle, "semantic_mismatch", "invalid_handle")

    def _issue(
        self,
        *,
        request_id: str,
        payload: Mapping[str, Any],
        handle_kind: str,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
        authorization_basis: str,
        content: Any,
        version_fence: Mapping[str, Any],
        allowed_ranges: tuple[AllowedRange, ...],
        attribution: SealedSourceAttribution,
        expires_at_epoch: int,
    ) -> AuthorizedSourceHandle:
        # ``observed_at`` and ``expires_at_epoch`` are supplied by the local
        # authority clock, not by the Agent/MCP caller.  Excluding only these
        # two generated values keeps the receipt bound to every semantic and
        # authority field while allowing a lost-response retry at a later
        # instant to return the first canonical handle.  Replay never renews
        # that handle's original TTL.
        payload_hash = sha256_text(
            canonical_json(_source_issue_idempotency_material(payload))
        )
        with runtime_sqlite_transaction(
            self.database_path, foreign_keys=True
        ) as db:
            replay = self._replay_locked(
                db,
                request_id=request_id,
                payload_hash=payload_hash,
                principal_fingerprint=principal_fingerprint,
                workspace_id=workspace_id,
                project_id=project_id,
            )
            if replay is not None:
                return replay
            if expires_at_epoch <= _current_epoch(self._epoch_clock):
                raise ComposerSourceAuthorityError(
                    "composer_source_authority_expiry_not_future"
                )
            source_digest = content_digest(content)
            semantic = source_handle_semantic_material(
                handle_kind=handle_kind,
                principal_fingerprint=principal_fingerprint,
                workspace_id=workspace_id,
                project_id=project_id,
                authorization_basis=authorization_basis,
                version_fence=version_fence,
                source_digest=source_digest,
                allowed_ranges=allowed_ranges,
                attribution=attribution.to_dict(),
            )
            semantic_digest = sha256_text(canonical_json(semantic))
            handle_id = semantic_source_handle_id(handle_kind, semantic_digest)
            existing = db.execute(
                "SELECT * FROM sealed_sources WHERE handle_id=?",
                (handle_id,),
            ).fetchone()
            if existing is not None:
                handle = self._validate_source_issue_replay(
                    existing,
                    semantic_digest=semantic_digest,
                    principal_fingerprint=principal_fingerprint,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    content=content,
                    attribution=attribution,
                )
                db.execute(
                    """UPDATE sealed_sources
                          SET expires_at_epoch=MAX(expires_at_epoch, ?)
                        WHERE handle_id=?""",
                    (expires_at_epoch, handle_id),
                )
                self._record_issue_receipt_locked(
                    db,
                    request_id=request_id,
                    payload_hash=payload_hash,
                    principal_fingerprint=principal_fingerprint,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    handle_id=handle.handle_id,
                    created_at=handle.created_at,
                )
                return handle
            created_at = _aware_timestamp(
                self._clock(), "composer_source_authority_created_at"
            )
            handle = _make_handle(
                handle_kind=handle_kind,
                handle_id=handle_id,
                principal_fingerprint=principal_fingerprint,
                project_id=project_id,
                authorization_basis=authorization_basis,
                actor_attribution_basis=attribution.actor_attribution_basis,
                version_fence=version_fence,
                source_digest=source_digest,
                allowed_ranges=allowed_ranges,
                created_at=created_at,
            )
            try:
                db.execute(
                    """
                    INSERT INTO sealed_sources(
                        handle_id, handle_kind, principal_fingerprint,
                        workspace_id, project_id, semantic_digest,
                        handle_json, content_json,
                        content_digest, version_fence_json,
                        allowed_ranges_json, attribution_json, created_at,
                        expires_at_epoch
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        handle.handle_id,
                        handle.handle_kind,
                        principal_fingerprint,
                        workspace_id,
                        project_id,
                        semantic_digest,
                        canonical_json(handle.to_dict()),
                        canonical_json(content),
                        handle.content_digest,
                        canonical_json(version_fence),
                        canonical_json(
                            [item.to_dict() for item in allowed_ranges]
                        ),
                        canonical_json(attribution.to_dict()),
                        created_at,
                        expires_at_epoch,
                    ),
                )
                self._record_issue_receipt_locked(
                    db,
                    request_id=request_id,
                    payload_hash=payload_hash,
                    principal_fingerprint=principal_fingerprint,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    handle_id=handle.handle_id,
                    created_at=created_at,
                )
            except sqlite3.IntegrityError as exc:
                raise ComposerSourceAuthorityConflict(
                    "composer_source_authority_handle_conflict"
                ) from exc
        return handle

    @staticmethod
    def _record_issue_receipt_locked(
        db: sqlite3.Connection,
        *,
        request_id: str,
        payload_hash: str,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
        handle_id: str,
        created_at: str,
    ) -> None:
        db.execute(
            """
            INSERT INTO authority_issue_receipts(
                request_id, payload_hash, principal_fingerprint,
                workspace_id, project_id, handle_id, created_at
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                request_id,
                payload_hash,
                principal_fingerprint,
                workspace_id,
                project_id,
                handle_id,
                created_at,
            ),
        )

    def _validate_source_issue_replay(
        self,
        row: sqlite3.Row,
        *,
        semantic_digest: str,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
        content: Any,
        attribution: SealedSourceAttribution,
    ) -> AuthorizedSourceHandle:
        handle = _stored_handle(row["handle_json"])
        if (
            str(row["semantic_digest"]) != semantic_digest
            or str(row["handle_id"]) != handle.handle_id
            or str(row["principal_fingerprint"]) != principal_fingerprint
            or handle.principal_fingerprint != principal_fingerprint
            or str(row["workspace_id"]) != workspace_id
            or str(row["project_id"]) != project_id
            or handle.project_binding != project_id
            or str(row["content_digest"]) != content_digest(content)
            or canonical_json(_load_json(row["content_json"], "corrupt"))
            != canonical_json(content)
            or canonical_json(
                _load_json(row["attribution_json"], "corrupt")
            )
            != canonical_json(attribution.to_dict())
        ):
            raise ComposerSourceAuthorityConflict(
                "composer_source_authority_semantic_handle_conflict"
            )
        return handle

    @staticmethod
    def _validate_external_issue_replay(
        row: sqlite3.Row,
        *,
        handle: AuthorizedSourceHandle,
        semantic_digest: str,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
    ) -> None:
        if (
            str(row["semantic_digest"]) != semantic_digest
            or str(row["handle_id"]) != handle.handle_id
            or str(row["handle_kind"]) != handle.handle_kind
            or str(row["principal_fingerprint"]) != principal_fingerprint
            or handle.principal_fingerprint != principal_fingerprint
            or str(row["workspace_id"]) != workspace_id
            or str(row["project_id"]) != project_id
            or handle.project_binding != project_id
            or str(row["handle_digest"]) != _handle_digest(handle)
        ):
            raise ComposerSourceAuthorityConflict(
                "composer_external_handle_semantic_conflict"
            )

    def _replay_locked(
        self,
        db: sqlite3.Connection,
        *,
        request_id: str,
        payload_hash: str,
        principal_fingerprint: str,
        workspace_id: str,
        project_id: str,
    ) -> AuthorizedSourceHandle | None:
        row = db.execute(
            """
            SELECT receipt.payload_hash, receipt.principal_fingerprint,
                   receipt.workspace_id, receipt.project_id,
                   receipt.handle_id AS receipt_handle_id,
                   source.handle_id AS source_handle_id,
                   source.handle_kind, source.principal_fingerprint AS source_principal,
                   source.workspace_id AS source_workspace,
                   source.project_id AS source_project, source.handle_json,
                   source.expires_at_epoch AS source_expires_at_epoch
              FROM authority_issue_receipts AS receipt
              LEFT JOIN sealed_sources AS source
                ON source.handle_id=receipt.handle_id
             WHERE receipt.request_id=?
            """,
            (request_id,),
        ).fetchone()
        if row is None:
            return None
        if str(row["payload_hash"]) != payload_hash:
            raise ComposerSourceAuthorityConflict(
                "composer_source_authority_request_payload_conflict"
            )
        if (
            str(row["principal_fingerprint"]) != principal_fingerprint
            or str(row["workspace_id"]) != workspace_id
            or str(row["project_id"]) != project_id
        ):
            raise ComposerSourceAuthorityConflict(
                "composer_source_authority_request_binding_conflict"
            )
        if row["handle_json"] is None:
            raise ComposerSourceAuthorityError(
                "composer_source_authority_storage_corrupt"
            )
        if int(row["source_expires_at_epoch"]) <= _current_epoch(
            self._epoch_clock
        ):
            raise ComposerSourceAuthorityError(
                "composer_source_authority_request_replay_stale_new_request_required"
            )
        handle = _stored_handle(row["handle_json"])
        if (
            str(row["receipt_handle_id"]) != handle.handle_id
            or str(row["source_handle_id"]) != handle.handle_id
            or str(row["handle_kind"]) != handle.handle_kind
            or str(row["source_principal"]) != principal_fingerprint
            or handle.principal_fingerprint != principal_fingerprint
            or str(row["source_workspace"]) != workspace_id
            or str(row["source_project"]) != project_id
            or handle.project_binding != project_id
        ):
            raise ComposerSourceAuthorityError(
                "composer_source_authority_storage_corrupt"
            )
        return handle

    def _validate_resolve_bindings(
        self,
        row: sqlite3.Row,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> None:
        if str(row["handle_kind"]) != handle.handle_kind:
            _resolution_failure(handle, "kind_mismatch", "invalid_handle")
        if str(row["principal_fingerprint"]) != context.principal_fingerprint:
            _resolution_failure(handle, "principal_mismatch", "permission_denied")
        if str(row["workspace_id"]) != context.workspace_id:
            _resolution_failure(handle, "workspace_mismatch", "permission_denied")
        if str(row["project_id"]) != context.project_id:
            _resolution_failure(handle, "project_mismatch", "project_mismatch")
        if int(row["expires_at_epoch"]) <= _current_epoch(self._epoch_clock):
            _resolution_failure(handle, "expired", "stale")
        stored_handle = _stored_handle(row["handle_json"])
        if str(row["content_digest"]) != handle.content_digest:
            _resolution_failure(handle, "digest_mismatch", "digest_mismatch")
        stored_fence = _load_json(
            row["version_fence_json"],
            "composer_source_authority_fence_corrupt",
        )
        if canonical_json(stored_fence) != canonical_json(handle.version_fence):
            _resolution_failure(handle, "fence_mismatch", "stale")
        stored_ranges = _load_json(
            row["allowed_ranges_json"],
            "composer_source_authority_ranges_corrupt",
        )
        if canonical_json(stored_ranges) != canonical_json(
            [item.to_dict() for item in handle.allowed_ranges]
        ):
            _resolution_failure(handle, "range_mismatch", "permission_denied")
        if canonical_json(stored_handle.to_dict()) != canonical_json(
            handle.to_dict()
        ):
            _resolution_failure(handle, "handle_mismatch", "invalid_handle")
        attribution = _load_json(
            row["attribution_json"],
            "composer_source_authority_attribution_corrupt",
        )
        semantic = source_handle_semantic_material_from_handle(
            handle,
            workspace_id=context.workspace_id,
            attribution=attribution,
        )
        semantic_digest = sha256_text(canonical_json(semantic))
        if (
            str(row["semantic_digest"]) != semantic_digest
            or handle.handle_id
            != semantic_source_handle_id(handle.handle_kind, semantic_digest)
        ):
            _resolution_failure(handle, "semantic_mismatch", "invalid_handle")

    def _normalize_content(self, content: Any) -> Any:
        _assert_no_locator_fields(content)
        try:
            serialized = canonical_json(content)
            encoded = serialized.encode("utf-8")
            normalized = json.loads(serialized)
        except (TypeError, ValueError, UnicodeError) as exc:
            raise ComposerSourceAuthorityError(
                "composer_source_authority_content_json_required"
            ) from exc
        if len(encoded) > self._max_content_bytes:
            raise ComposerSourceAuthorityError(
                "composer_source_authority_content_too_large"
            )
        _assert_no_locator_fields(normalized)
        return normalized

    def _initialize(self) -> None:
        assert_exact_runtime_sqlite_schema(
            self.database_path,
            table_columns=COMPOSER_SOURCE_AUTHORITY_TABLE_COLUMNS,
            meta_table="schema_meta",
            schema_version=COMPOSER_SOURCE_AUTHORITY_SCHEMA,
            reset_required_error=(
                "composer_source_authority_schema_reset_required"
            ),
        )
        initialize_runtime_sqlite(
            self.database_path,
            schema_statements=_SCHEMA_STATEMENTS,
            meta_table="schema_meta",
            schema_version=COMPOSER_SOURCE_AUTHORITY_SCHEMA,
            reset_required_error=(
                "composer_source_authority_schema_reset_required"
            ),
            foreign_keys=True,
        )


def composer_source_authority_database_path(sidecar: Any) -> Path:
    paths = getattr(sidecar, "paths", None)
    runtime = getattr(paths, "runtime", None)
    if runtime is None:
        raise ComposerSourceAuthorityError(
            "composer_source_authority_runtime_path_required"
        )
    return Path(runtime) / "assist-runtime" / "catalog-source-authority.sqlite3"


def _source_issue_idempotency_material(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    try:
        material = json.loads(canonical_json(payload))
    except (TypeError, ValueError) as exc:
        raise ComposerSourceAuthorityError(
            "composer_source_authority_issue_payload_invalid"
        ) from exc
    if not isinstance(material, dict):
        raise ComposerSourceAuthorityError(
            "composer_source_authority_issue_payload_invalid"
        )
    material.pop("expires_at_epoch", None)
    attribution = material.get("attribution")
    if not isinstance(attribution, dict):
        raise ComposerSourceAuthorityError(
            "composer_source_authority_issue_attribution_invalid"
        )
    attribution.pop("observed_at", None)
    return material


def source_handle_semantic_material(
    *,
    handle_kind: str,
    principal_fingerprint: str,
    workspace_id: str,
    project_id: str,
    authorization_basis: str,
    version_fence: Mapping[str, Any],
    source_digest: str,
    allowed_ranges: tuple[AllowedRange, ...],
    attribution: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "handle_schema": AUTHORIZED_SOURCE_HANDLE_SCHEMA,
        "handle_kind": handle_kind,
        "principal_fingerprint": principal_fingerprint,
        "workspace_id": workspace_id,
        "project_id": project_id,
        "authorization_basis": authorization_basis,
        "version_fence": dict(version_fence),
        "content_digest": source_digest,
        "allowed_ranges": [item.to_dict() for item in allowed_ranges],
        "attribution": dict(attribution),
    }


def source_handle_semantic_material_from_handle(
    handle: AuthorizedSourceHandle,
    *,
    workspace_id: str,
    attribution: Mapping[str, Any],
) -> dict[str, Any]:
    return source_handle_semantic_material(
        handle_kind=handle.handle_kind,
        principal_fingerprint=handle.principal_fingerprint,
        workspace_id=workspace_id,
        project_id=handle.project_binding,
        authorization_basis=handle.authorization_basis,
        version_fence=handle.version_fence,
        source_digest=handle.content_digest,
        allowed_ranges=handle.allowed_ranges,
        attribution=attribution,
    )


def semantic_source_handle_id(handle_kind: str, semantic_digest: str) -> str:
    if handle_kind not in {
        "current_turn_anchor",
        "conversation_slice",
        "artifact_view",
        "central_exact_resource",
        "public_work_item",
    }:
        raise ComposerSourceAuthorityError(
            "composer_semantic_handle_kind_invalid"
        )
    digest = _digest(semantic_digest, "composer_semantic_handle_digest")
    return stable_id("source_handle_" + handle_kind, digest)


def _make_handle(
    *,
    handle_kind: str,
    handle_id: str,
    principal_fingerprint: str,
    project_id: str,
    authorization_basis: str,
    actor_attribution_basis: str,
    version_fence: Mapping[str, Any],
    source_digest: str,
    allowed_ranges: tuple[AllowedRange, ...],
    created_at: str,
) -> AuthorizedSourceHandle:
    return AuthorizedSourceHandle.from_dict(
        {
            "handle_schema": AUTHORIZED_SOURCE_HANDLE_SCHEMA,
            "handle_kind": handle_kind,
            "handle_id": handle_id,
            "principal_fingerprint": principal_fingerprint,
            "project_binding": project_id,
            "authorization_basis": authorization_basis,
            "actor_attribution_basis": actor_attribution_basis,
            "version_fence": dict(version_fence),
            "content_digest": source_digest,
            "allowed_ranges": [item.to_dict() for item in allowed_ranges],
            "created_at": created_at,
        }
    )


def _handle_digest(handle: AuthorizedSourceHandle) -> str:
    return sha256_text(canonical_json(handle.to_dict()))


def _validated_ranges(
    value: tuple[AllowedRange, ...],
) -> tuple[AllowedRange, ...]:
    if not isinstance(value, tuple) or not value or len(value) > 64:
        raise ComposerSourceAuthorityError(
            "composer_external_handle_ranges_invalid"
        )
    return tuple(AllowedRange.from_dict(item.to_dict()) for item in value)


def _require_handle_context(
    expected_kind: str,
    handle: AuthorizedSourceHandle,
    context: ResolveContext,
) -> None:
    if handle.handle_kind != expected_kind:
        raise SourceResolutionError(
            "composer_source_authority_kind_mismatch",
            category="invalid_handle",
            handle_id=handle.handle_id,
        )
    if handle.principal_fingerprint != context.principal_fingerprint:
        raise SourceResolutionError(
            "composer_source_authority_principal_mismatch",
            category="permission_denied",
            handle_id=handle.handle_id,
        )
    if handle.project_binding != context.project_id:
        raise SourceResolutionError(
            "composer_source_authority_project_mismatch",
            category="project_mismatch",
            handle_id=handle.handle_id,
        )


def _conversation_fence(value: Mapping[str, Any]) -> dict[str, Any]:
    fields = {
        "source_ref_id",
        "source_generation",
        "cursor_from",
        "cursor_to",
        "origin_window_id_hash",
        "projection_digest",
    }
    if not isinstance(value, Mapping) or set(value) != fields:
        raise ComposerSourceAuthorityError(
            "composer_conversation_fence_fields_invalid"
        )
    source_ref_id = _opaque_ref(
        value["source_ref_id"], "composer_conversation_source_ref_id"
    )
    source_generation = _positive_int(
        value["source_generation"], "composer_conversation_source_generation"
    )
    cursor_from = _nonnegative_int(
        value["cursor_from"], "composer_conversation_cursor_from"
    )
    cursor_to = _positive_int(
        value["cursor_to"], "composer_conversation_cursor_to"
    )
    if cursor_to <= cursor_from:
        raise ComposerSourceAuthorityError(
            "composer_conversation_cursor_range_invalid"
        )
    return {
        "source_ref_id": source_ref_id,
        "source_generation": source_generation,
        "cursor_from": cursor_from,
        "cursor_to": cursor_to,
        "origin_window_id_hash": _digest(
            value["origin_window_id_hash"],
            "composer_conversation_origin_window_id_hash",
        ),
        "projection_digest": _digest(
            value["projection_digest"],
            "composer_conversation_projection_digest",
        ),
    }


def _validate_projection_binding(
    content: Any,
    *,
    fence: Mapping[str, Any],
    workspace_id: str,
    project_id: str,
) -> None:
    if not isinstance(content, Mapping):
        return
    for field in ("source_ref_id", "source_generation", "projection_digest"):
        if field in content and str(content[field]) != str(fence[field]):
            raise ComposerSourceAuthorityError(
                "composer_conversation_projection_fence_mismatch:" + field
            )
    coverage = content.get("coverage")
    if isinstance(coverage, Mapping) and "workspace_id" in coverage:
        if str(coverage["workspace_id"]) != workspace_id:
            raise ComposerSourceAuthorityError(
                "composer_conversation_projection_workspace_mismatch"
            )
    if isinstance(coverage, Mapping) and "project_id" in coverage:
        if str(coverage["project_id"]) != project_id:
            raise ComposerSourceAuthorityError(
                "composer_conversation_projection_project_mismatch"
            )


def _validate_projection_authority(
    content: Any,
    *,
    attribution: SealedSourceAttribution,
    expires_at_epoch: int,
) -> None:
    if not isinstance(content, Mapping):
        return
    if "actor_user_id" in content and str(content["actor_user_id"]) != (
        attribution.actor_user_id
    ):
        raise ComposerSourceAuthorityError(
            "composer_conversation_projection_actor_mismatch"
        )
    if "retention_expires_at_epoch" in content:
        source_expiry = _positive_int(
            content["retention_expires_at_epoch"],
            "composer_conversation_projection_retention_expiry",
        )
        if expires_at_epoch > source_expiry:
            raise ComposerSourceAuthorityError(
                "composer_conversation_projection_expiry_expansion_forbidden"
            )


def _stored_handle(value: Any) -> AuthorizedSourceHandle:
    raw = _load_json(value, "composer_source_authority_handle_corrupt")
    if not isinstance(raw, Mapping):
        raise ComposerSourceAuthorityError(
            "composer_source_authority_handle_corrupt"
        )
    try:
        return AuthorizedSourceHandle.from_dict(raw)
    except (TypeError, ValueError) as exc:
        raise ComposerSourceAuthorityError(
            "composer_source_authority_handle_corrupt"
        ) from exc


def _load_json(value: Any, reason: str) -> Any:
    try:
        return json.loads(str(value))
    except (TypeError, ValueError) as exc:
        raise ComposerSourceAuthorityError(reason) from exc


def _resolution_failure(
    handle: AuthorizedSourceHandle,
    suffix: str,
    category: str,
) -> None:
    raise SourceResolutionError(
        "composer_source_authority_" + suffix,
        category=category,
        handle_id=handle.handle_id,
    )


def _assert_no_locator_fields(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized_key = re.sub(r"[^a-z0-9]", "", str(key).casefold())
            if normalized_key in _FORBIDDEN_LOCATOR_KEYS:
                raise ComposerSourceAuthorityError(
                    "composer_source_authority_locator_forbidden"
                )
            _assert_no_locator_fields(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_no_locator_fields(item)


def _opaque_ref(value: Any, label: str) -> str:
    result = _bounded_text(value, label, 512)
    lowered = result.casefold()
    if (
        result in {".", ".."}
        or "/" in result
        or "\\" in result
        or re.match(r"^[a-z]:", lowered)
        or lowered.startswith("file:")
    ):
        raise ComposerSourceAuthorityError(label + "_opaque_required")
    return result


def _safe_id(value: Any, label: str) -> str:
    result = _bounded_text(value, label, 192)
    if _SAFE_ID.fullmatch(result) is None:
        raise ComposerSourceAuthorityError(label + "_invalid")
    return result


def _digest(value: Any, label: str) -> str:
    result = _bounded_text(value, label, 71)
    if _DIGEST.fullmatch(result) is None:
        raise ComposerSourceAuthorityError(label + "_invalid")
    return result


def _binding(value: Any, label: str) -> str:
    result = _bounded_text(value, label, 192)
    _opaque_ref(result, label)
    return result


def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ComposerSourceAuthorityError(label + "_positive_integer_required")
    return value


def _nonnegative_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ComposerSourceAuthorityError(
            label + "_nonnegative_integer_required"
        )
    return value


def _bounded_text(
    value: Any,
    label: str,
    maximum: int,
    *,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ComposerSourceAuthorityError(label + "_text_required")
    result = value.strip()
    if (not result and not allow_empty) or len(result) > maximum:
        raise ComposerSourceAuthorityError(label + "_invalid")
    return result


def _aware_timestamp(value: Any, label: str) -> str:
    result = _bounded_text(value, label, 128)
    try:
        parsed = datetime.fromisoformat(result.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ComposerSourceAuthorityError(label + "_invalid") from exc
    if parsed.tzinfo is None:
        raise ComposerSourceAuthorityError(label + "_timezone_required")
    return result


def _current_epoch(clock: Callable[[], int]) -> int:
    value = clock()
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ComposerSourceAuthorityError(
            "composer_source_authority_epoch_clock_invalid"
        )
    return value


__all__ = [
    "COMPOSER_SOURCE_AUTHORITY_SCHEMA",
    "COMPOSER_SOURCE_AUTHORITY_TABLE_COLUMNS",
    "DEFAULT_EXTERNAL_HANDLE_TTL_SECONDS",
    "DEFAULT_MAX_SEALED_CONTENT_BYTES",
    "MAX_PRUNE_BATCH_SIZE",
    "SEALED_AUTHORITY_READ_SCHEMA",
    "ComposerSourceAuthorityConflict",
    "ComposerSourceAuthorityError",
    "SQLiteComposerSourceAuthority",
    "SealedSourceAttribution",
    "composer_source_authority_database_path",
    "semantic_source_handle_id",
    "source_handle_semantic_material",
    "source_handle_semantic_material_from_handle",
]
