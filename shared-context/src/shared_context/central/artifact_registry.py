from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from uuid import uuid4

from ..contracts.artifact_access import (
    artifact_read_grant_directive_digest,
    artifact_read_grant_id,
    artifact_read_grant_withdrawal_digest,
    artifact_read_installation_proof_digest,
)
from ..contracts.design_member import safe_design_member_binding_display
from ..contracts.sqlite_runtime import (
    ensure_runtime_sqlite_wal,
    open_runtime_sqlite,
    sqlite_schema_statements,
)
from ..contracts.risk import (
    blocks_full_read_for_risks,
    risk_score_penalty,
)
from ..contracts.hybrid_search import (
    expand_query_terms,
    hybrid_text_score,
)
from ..contracts.query import (
    SEARCH_DOCUMENT_MAX_TERMS,
    SEARCH_QUERY_MAX_TERMS,
    bounded_search_query_terms,
    sparse_search_document_terms,
)
from ..contracts.llm_transport import is_truthy_env
from ..contracts.utils import now_iso, sha256_text
from .registry import (
    batch_decisions_by_resource_id,
    filter_duplicate_hint,
    validate_steward_decision,
)
from .steward_llm import CentralStewardLLMInvalidResponse, central_steward_json

_DEFAULT_ARTIFACT_STEWARD_LLM = central_steward_json


def artifact_steward_batching_enabled() -> bool:
    """Batch Artifact Steward calls in production; respect legacy single-job mocks."""

    return is_truthy_env(
        "SHARED_CONTEXT_CENTRAL_ARTIFACT_STEWARD_BATCHING",
        default=(central_steward_json is _DEFAULT_ARTIFACT_STEWARD_LLM),
    )


SCHEMA_VERSION = "central_artifact_registry.v13"
COMMAND_OPERATIONS = frozenset(
    {
        "publish_manifest",
        "observe_version",
        "move_binding",
        "unregister_binding",
        "revoke_canonical",
        "grant_read_access",
        "withdraw_read_access",
    }
)
ARTIFACT_COMMAND_SCOPE_OPERATIONS: dict[str, tuple[str, ...]] = {
    "publish_manifest": ("propose", "share"),
    "observe_version": ("propose", "share"),
    "move_binding": ("propose",),
    "unregister_binding": ("delete",),
    "revoke_canonical": ("revoke",),
    "grant_read_access": ("share",),
    "withdraw_read_access": ("unshare",),
}
NON_TERMINAL = frozenset({"queued", "leased", "retryable", "review_required"})
TERMINAL = frozenset({"completed", "rejected", "conflict", "cancelled"})
READ_OPERATIONS = frozenset({"summary", "search", "line_range", "full_text"})
ARTIFACT_ROUTE_SCOPES = frozenset(
    {"project_context_assets", "design_thinking", "user_distillation"}
)
ARTIFACT_COMMAND_MAX_BYTES = 256_000
ARTIFACT_COMMAND_MAX_DEPTH = 8
ARTIFACT_COMMAND_MAX_ARRAY_ITEMS = 100
ARTIFACT_COMMAND_MAX_STRING_BYTES = 24_000
ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET = 256
ARTIFACT_SEARCH_INDEX_KIND = "sqlite_sparse_token_postings.v1"
ARTIFACT_SEARCH_MAX_QUERY_TERMS = SEARCH_QUERY_MAX_TERMS
ARTIFACT_SEARCH_MAX_RECALL_TERMS = SEARCH_QUERY_MAX_TERMS
ARTIFACT_SEARCH_MAX_DOCUMENT_TERMS = SEARCH_DOCUMENT_MAX_TERMS
ARTIFACT_SEARCH_MAX_TEXT_CHARS = 16_384
ARTIFACT_STEWARD_MAX_CANDIDATES = 12
DESIGN_ARTIFACT_MEMBER_RESULT_LIMIT = 20
ARTIFACT_STEWARD_MIN_APPLY_CONFIDENCE = 0.45
ARTIFACT_COMMAND_RETRY_BASE_SECONDS = 30
ARTIFACT_COMMAND_RETRY_MAX_SECONDS = 3600
ARTIFACT_REVIEW_DEADLINE_SECONDS = 7 * 24 * 60 * 60
ARTIFACT_REVIEW_SCAN_BUDGET = 512
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")


def artifact_command_scope_operations(operation: str) -> tuple[str, ...]:
    try:
        return ARTIFACT_COMMAND_SCOPE_OPERATIONS[str(operation)]
    except KeyError as exc:
        raise CentralArtifactConflict(
            "artifact_command_operation_invalid"
        ) from exc

_ARTIFACT_COMMON_FIELDS = frozenset(
    {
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
)
_ARTIFACT_PUBLISH_FIELDS = _ARTIFACT_COMMON_FIELDS | frozenset(
    {
        "bytes_hashed",
        "file_size",
        "visibility",
        "scope_ref",
        "canonical_key",
        "artifact_view_id",
        "artifact_view_revision",
        "route_scope",
        "view_scope_ref",
        "manifest",
        "read_operations",
        "read_principals",
        "read_scopes",
        "acl_version",
        "scope_lifecycle_epoch",
        "reason",
        "does_not_include_raw_text",
    }
)
_ARTIFACT_OPERATION_FIELDS = {
    "publish_manifest": _ARTIFACT_PUBLISH_FIELDS,
    "observe_version": _ARTIFACT_PUBLISH_FIELDS,
    "move_binding": _ARTIFACT_COMMON_FIELDS | frozenset({"source_binding_id", "binding_display"}),
    "unregister_binding": _ARTIFACT_COMMON_FIELDS
    | frozenset({"binding_display", "reason", "does_not_include_raw_text"}),
    "revoke_canonical": _ARTIFACT_COMMON_FIELDS | frozenset({"scope_ref", "reason"}),
    "grant_read_access": frozenset(
        {
            "operation",
            "canonical_resource_id",
            "canonical_view_id",
            "expected_canonical_view_revision",
            "route_scope",
            "expected_canonical_record_revision",
            "expected_full_content_digest",
            "scope_ref",
            "expected_acl_version",
            "expected_scope_lifecycle_epoch",
            "read_operations",
            "expected_grant_id",
            "expected_grant_revision",
            "initiating_source_binding_id",
            "initiating_endpoint_installation",
            "basis_playbook_resource_id",
            "basis_playbook_revision",
            "basis_playbook_grant_id",
        }
    ),
    "withdraw_read_access": frozenset(
        {
            "operation",
            "canonical_resource_id",
            "canonical_view_id",
            "expected_canonical_view_revision",
            "route_scope",
            "scope_ref",
            "expected_grant_id",
            "expected_grant_revision",
        }
    ),
}
_PROJECT_CONTEXT_MANIFEST_FIELDS = frozenset(
    {
        "schema_version",
        "resource_type",
        "title",
        "description",
        "workspace_id",
        "visibility",
        "binding_display",
        "repo_fingerprint",
        "content_index",
        "project_context_role",
        "route_scope",
        "does_not_include_raw_text",
    }
)
_DESIGN_ARTIFACT_MANIFEST_FIELDS = frozenset(
    {
        "schema_version",
        "resource_type",
        "route_scope",
        "title",
        "description",
        "artifact_role",
        "binding_display",
        "repo_fingerprint",
        "governed_scope_type",
        "governed_scope_id",
        "governed_scope_ref",
        "scope_acl_version",
        "scope_lifecycle_epoch",
        "design_domain",
        "object_kind",
        "object_level",
        "standalone_value",
        "design_object_key",
        "parent_object_key",
        "canonical_name",
        "object_aliases",
        "covered_object_keys",
        "summary",
        "module_terms",
        "document_role",
        "lifecycle_state",
        "full_version_digest",
        "source_observed_at",
        "does_not_include_raw_text",
    }
)
_USER_ARTIFACT_MANIFEST_FIELDS = frozenset(
    {
        "schema_version",
        "resource_type",
        "title",
        "description",
        "content_strategy",
        "route_scope",
        "route_claims",
        "repo_fingerprint",
        "binding_display",
        "does_not_include_raw_text",
    }
)
_ARTIFACT_MANIFEST_FIELDS = {
    "project_context_assets": _PROJECT_CONTEXT_MANIFEST_FIELDS,
    "design_thinking": _DESIGN_ARTIFACT_MANIFEST_FIELDS,
    "user_distillation": _USER_ARTIFACT_MANIFEST_FIELDS,
}
_INSTALLATION_PROOF_FIELDS = frozenset(
    {
        "grant_id",
        "grant_revision",
        "canonical_resource_id",
        "canonical_view_id",
        "canonical_view_revision",
        "artifact_view_id",
        "artifact_view_revision",
        "route_scope",
        "governed_scope_ref",
        "source_binding_id",
        "source_binding_revision",
        "local_artifact_id",
        "local_binding_id",
        "local_record_revision",
        "full_content_digest",
        "scope_ref",
        "acl_version",
        "scope_lifecycle_epoch",
        "operations",
        "directive_digest",
        "installation_state",
        "installation_proof_digest",
    }
)
_FORBIDDEN_ARTIFACT_KEYS = frozenset(
    {
        "raw_chat",
        "prompt",
        "response",
        "reasoning",
        "transcript",
        "transcript_ref",
        "locator",
        "absolute_path",
        "local_absolute_path",
        "patch",
    }
)


class CentralArtifactRegistryError(RuntimeError):
    pass


class CentralArtifactConflict(CentralArtifactRegistryError, ValueError):
    pass


class CentralArtifactPermissionDenied(CentralArtifactRegistryError, PermissionError):
    pass


@dataclass(frozen=True)
class AuthenticatedArtifactPrincipal:
    user_id: str
    endpoint_id: str
    scope_grants: frozenset[str] = field(default_factory=frozenset)
    maintainer_scopes: frozenset[str] = field(default_factory=frozenset)
    is_admin: bool = False
    scope_acl_versions: dict[str, int] = field(default_factory=dict)
    scope_lifecycle_epochs: dict[str, int] = field(default_factory=dict)

    @property
    def subject(self) -> str:
        return f"user:{self.user_id}:endpoint:{self.endpoint_id}"


@dataclass(frozen=True)
class CentralReadDecision:
    allowed: bool
    reason: str
    source_binding_id: str = ""
    owner_user_id: str = ""
    owner_endpoint_id: str = ""
    full_content_digest: str = ""
    local_artifact_id: str = ""
    local_binding_id: str = ""
    local_record_revision: int = 0
    source_binding_revision: int = 0
    governed_scope_ref: str = ""
    grant_scope_ref: str = ""
    acl_version: str = ""
    canonical_record_revision: int = 0
    scope_lifecycle_epoch: int = 0
    grant_id: str = ""
    grant_revision: int = 0
    canonical_view_id: str = ""
    canonical_view_revision: int = 0
    artifact_view_id: str = ""
    artifact_view_revision: int = 0
    route_scope: str = ""
    canonical_resource_id: str = ""


class CentralArtifactRegistry:
    """Standalone canonical Artifact command processor.

    It deliberately has no dependency on the existing central Registry/Broker/HTTP stack.
    Canonical record, binding, catalog cursor, change feed, commit journal, and terminal
    receipt are committed in one SQLite WAL transaction.
    """

    def __init__(self, root: Path):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "artifact-registry.db"
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return open_runtime_sqlite(self.db_path, foreign_keys=True)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _initialize(self) -> None:
        ensure_runtime_sqlite_wal(self.db_path)
        with self._transaction() as db:
            for statement in sqlite_schema_statements(
                """
                CREATE TABLE IF NOT EXISTS registry_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS canonical_artifacts(
                    canonical_resource_id TEXT PRIMARY KEY,
                    canonical_key TEXT NOT NULL UNIQUE,
                    visibility TEXT NOT NULL,
                    scope_ref TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    lifecycle_status TEXT NOT NULL,
                    canonical_record_revision INTEGER NOT NULL,
                    full_content_digest TEXT NOT NULL,
                    manifest_json TEXT NOT NULL,
                    last_change_cursor INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS canonical_artifact_bindings(
                    source_binding_id TEXT PRIMARY KEY,
                    canonical_resource_id TEXT NOT NULL REFERENCES canonical_artifacts(canonical_resource_id) ON DELETE CASCADE,
                    owner_user_id TEXT NOT NULL,
                    owner_endpoint_id TEXT NOT NULL,
                    local_artifact_id TEXT NOT NULL,
                    local_binding_id TEXT NOT NULL,
                    local_record_revision INTEGER NOT NULL,
                    binding_key TEXT NOT NULL UNIQUE,
                    full_content_digest TEXT NOT NULL,
                    binding_revision INTEGER NOT NULL,
                    binding_status TEXT NOT NULL,
                    endpoint_status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS canonical_artifact_views(
                    canonical_view_id TEXT PRIMARY KEY,
                    canonical_resource_id TEXT NOT NULL REFERENCES canonical_artifacts(canonical_resource_id) ON DELETE CASCADE,
                    route_scope TEXT NOT NULL,
                    governed_scope_ref TEXT NOT NULL,
                    visibility TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    lifecycle_status TEXT NOT NULL,
                    view_revision INTEGER NOT NULL,
                    manifest_json TEXT NOT NULL,
                    last_change_cursor INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(canonical_resource_id, route_scope, governed_scope_ref)
                );
                CREATE TABLE IF NOT EXISTS artifact_read_grants(
                    grant_id TEXT PRIMARY KEY,
                    canonical_resource_id TEXT NOT NULL REFERENCES canonical_artifacts(canonical_resource_id) ON DELETE CASCADE,
                    canonical_view_id TEXT NOT NULL REFERENCES canonical_artifact_views(canonical_view_id) ON DELETE CASCADE,
                    canonical_view_revision INTEGER NOT NULL,
                    route_scope TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    scope_ref TEXT NOT NULL,
                    acl_version INTEGER NOT NULL,
                    scope_lifecycle_epoch INTEGER NOT NULL,
                    operations_json TEXT NOT NULL,
                    principals_json TEXT NOT NULL,
                    canonical_record_revision INTEGER NOT NULL,
                    full_content_digest TEXT NOT NULL,
                    grant_revision INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    basis_playbook_resource_id TEXT NOT NULL DEFAULT '',
                    basis_playbook_revision INTEGER NOT NULL DEFAULT 0,
                    basis_playbook_grant_id TEXT NOT NULL DEFAULT '',
                    command_id TEXT NOT NULL,
                    command_payload_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(owner_user_id, canonical_resource_id, canonical_view_id, scope_ref)
                );
                CREATE TABLE IF NOT EXISTS artifact_read_grant_bindings(
                    grant_id TEXT NOT NULL REFERENCES artifact_read_grants(grant_id) ON DELETE CASCADE,
                    source_binding_id TEXT NOT NULL REFERENCES canonical_artifact_bindings(source_binding_id) ON DELETE CASCADE,
                    artifact_view_id TEXT NOT NULL,
                    expected_artifact_view_revision INTEGER NOT NULL,
                    owner_endpoint_id TEXT NOT NULL,
                    expected_source_binding_revision INTEGER NOT NULL,
                    expected_local_record_revision INTEGER NOT NULL,
                    expected_full_content_digest TEXT NOT NULL,
                    installation_state TEXT NOT NULL,
                    directive_digest TEXT NOT NULL,
                    acknowledgement_json TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(grant_id, source_binding_id)
                );
                CREATE TABLE IF NOT EXISTS artifact_commands(
                    command_id TEXT PRIMARY KEY,
                    submit_sequence INTEGER NOT NULL UNIQUE,
                    command_payload_hash TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    principal_user_id TEXT NOT NULL,
                    principal_endpoint_id TEXT NOT NULL,
                    auth_scope_grants_json TEXT NOT NULL,
                    auth_scope_acl_versions_json TEXT NOT NULL,
                    auth_scope_lifecycle_epochs_json TEXT NOT NULL,
                    auth_maintainer_scopes_json TEXT NOT NULL,
                    auth_is_admin INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    status_cursor INTEGER NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    status_reason TEXT NOT NULL DEFAULT '',
                    lease_owner TEXT NOT NULL DEFAULT '',
                    lease_expires_at REAL NOT NULL DEFAULT 0,
                    review_id TEXT NOT NULL DEFAULT '',
                    review_reason TEXT NOT NULL DEFAULT '',
                    review_deadline_at REAL NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artifact_command_receipts(
                    command_id TEXT PRIMARY KEY REFERENCES artifact_commands(command_id) ON DELETE CASCADE,
                    command_payload_hash TEXT NOT NULL,
                    terminal_status TEXT NOT NULL,
                    receipt_json TEXT NOT NULL,
                    change_cursor INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artifact_change_feed(
                    change_cursor INTEGER PRIMARY KEY AUTOINCREMENT,
                    canonical_resource_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    scope_ref TEXT NOT NULL,
                    change_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artifact_commit_journal(
                    commit_id TEXT PRIMARY KEY,
                    command_id TEXT NOT NULL,
                    command_payload_hash TEXT NOT NULL,
                    commit_state TEXT NOT NULL,
                    decision_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artifact_catalog_snapshots(
                    snapshot_id TEXT PRIMARY KEY,
                    principal_partition TEXT NOT NULL,
                    reconciliation_high_watermark INTEGER NOT NULL,
                    items_json TEXT NOT NULL,
                    created_at_epoch REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artifact_search_documents(
                    canonical_view_id TEXT PRIMARY KEY REFERENCES canonical_artifact_views(canonical_view_id) ON DELETE CASCADE,
                    canonical_resource_id TEXT NOT NULL REFERENCES canonical_artifacts(canonical_resource_id) ON DELETE CASCADE,
                    view_revision INTEGER NOT NULL,
                    searchable_text TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artifact_search_partitions(
                    canonical_view_id TEXT NOT NULL REFERENCES artifact_search_documents(canonical_view_id) ON DELETE CASCADE,
                    partition_key TEXT NOT NULL,
                    PRIMARY KEY(partition_key, canonical_view_id)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS artifact_search_postings(
                    token TEXT NOT NULL,
                    canonical_view_id TEXT NOT NULL REFERENCES artifact_search_documents(canonical_view_id) ON DELETE CASCADE,
                    PRIMARY KEY(token, canonical_view_id)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS artifact_design_memberships(
                    parent_canonical_view_id TEXT NOT NULL REFERENCES canonical_artifact_views(canonical_view_id) ON DELETE CASCADE,
                    member_canonical_view_id TEXT PRIMARY KEY REFERENCES canonical_artifact_views(canonical_view_id) ON DELETE CASCADE,
                    governed_scope_ref TEXT NOT NULL,
                    parent_object_key TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artifact_steward_jobs(
                    job_id TEXT PRIMARY KEY,
                    canonical_view_id TEXT NOT NULL REFERENCES canonical_artifact_views(canonical_view_id) ON DELETE CASCADE,
                    canonical_resource_id TEXT NOT NULL REFERENCES canonical_artifacts(canonical_resource_id) ON DELETE CASCADE,
                    source_view_revision INTEGER NOT NULL,
                    input_manifest_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    lease_owner TEXT NOT NULL DEFAULT '',
                    lease_expires_at REAL NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    retry_after_epoch REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    result_reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(canonical_view_id, source_view_revision)
                );
                CREATE TABLE IF NOT EXISTS artifact_steward_projections(
                    canonical_view_id TEXT NOT NULL REFERENCES canonical_artifact_views(canonical_view_id) ON DELETE CASCADE,
                    canonical_resource_id TEXT NOT NULL REFERENCES canonical_artifacts(canonical_resource_id) ON DELETE CASCADE,
                    source_view_revision INTEGER NOT NULL,
                    projection_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(canonical_view_id, source_view_revision)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS artifact_steward_actions(
                    action_id TEXT PRIMARY KEY,
                    canonical_view_id TEXT NOT NULL REFERENCES canonical_artifact_views(canonical_view_id) ON DELETE CASCADE,
                    canonical_resource_id TEXT NOT NULL REFERENCES canonical_artifacts(canonical_resource_id) ON DELETE CASCADE,
                    source_view_revision INTEGER NOT NULL,
                    action_type TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS central_commands_by_status
                    ON artifact_commands(status, lease_expires_at, submit_sequence);
                CREATE INDEX IF NOT EXISTS central_bindings_by_resource
                    ON canonical_artifact_bindings(canonical_resource_id, binding_status, endpoint_status);
                CREATE INDEX IF NOT EXISTS central_views_by_resource
                    ON canonical_artifact_views(canonical_resource_id, lifecycle_status, route_scope, governed_scope_ref);
                CREATE INDEX IF NOT EXISTS central_artifact_read_grants_by_resource
                    ON artifact_read_grants(canonical_resource_id, canonical_view_id, state, scope_ref);
                CREATE INDEX IF NOT EXISTS central_artifact_read_grants_by_view_state
                    ON artifact_read_grants(canonical_view_id, state);
                CREATE INDEX IF NOT EXISTS central_artifact_grant_bindings_by_endpoint
                    ON artifact_read_grant_bindings(owner_endpoint_id, installation_state);
                CREATE INDEX IF NOT EXISTS central_changes_by_owner
                    ON artifact_change_feed(owner_user_id, change_cursor);
                CREATE INDEX IF NOT EXISTS central_changes_by_scope
                    ON artifact_change_feed(scope_ref, change_cursor);
                CREATE INDEX IF NOT EXISTS central_artifact_search_documents_by_recency
                    ON artifact_search_documents(updated_at DESC, canonical_view_id);
                CREATE INDEX IF NOT EXISTS central_artifact_search_partitions_by_view
                    ON artifact_search_partitions(canonical_view_id, partition_key);
                CREATE INDEX IF NOT EXISTS central_artifact_search_postings_by_view
                    ON artifact_search_postings(canonical_view_id);
                CREATE INDEX IF NOT EXISTS central_artifact_design_memberships_by_parent
                    ON artifact_design_memberships(parent_canonical_view_id, member_canonical_view_id);
                CREATE INDEX IF NOT EXISTS central_artifact_design_memberships_by_scope_object
                    ON artifact_design_memberships(governed_scope_ref, parent_object_key);
                CREATE INDEX IF NOT EXISTS central_artifact_steward_jobs_by_state
                    ON artifact_steward_jobs(state, retry_after_epoch, lease_expires_at, created_at);
                CREATE INDEX IF NOT EXISTS central_artifact_steward_actions_by_view
                    ON artifact_steward_actions(canonical_view_id, source_view_revision, created_at);
                """
            ):
                db.execute(statement)
            current = db.execute("SELECT value FROM registry_meta WHERE key='schema_version'").fetchone()
            if current is None:
                db.execute("INSERT INTO registry_meta(key,value) VALUES('schema_version',?)", (SCHEMA_VERSION,))
                db.execute("INSERT INTO registry_meta(key,value) VALUES('submit_sequence','0')")
            elif str(current["value"]) != SCHEMA_VERSION:
                raise CentralArtifactConflict("central_artifact_registry_schema_mismatch")
            self._validate_schema(db)

    def _validate_schema(self, db: sqlite3.Connection) -> None:
        required = {
            "canonical_artifacts": {
                "canonical_resource_id", "canonical_key", "visibility", "scope_ref", "owner_user_id",
                "lifecycle_status", "canonical_record_revision", "full_content_digest", "manifest_json",
                "last_change_cursor", "created_at", "updated_at",
            },
            "canonical_artifact_bindings": {
                "source_binding_id", "canonical_resource_id", "owner_user_id", "owner_endpoint_id",
                "local_artifact_id", "local_binding_id", "local_record_revision", "binding_key",
                "full_content_digest", "binding_revision",
                "binding_status", "endpoint_status", "created_at", "updated_at",
            },
            "canonical_artifact_views": {
                "canonical_view_id", "canonical_resource_id", "route_scope",
                "governed_scope_ref", "visibility", "owner_user_id",
                "lifecycle_status", "view_revision", "manifest_json",
                "last_change_cursor", "created_at", "updated_at",
            },
            "artifact_read_grants": {
                "grant_id", "canonical_resource_id", "canonical_view_id",
                "canonical_view_revision", "route_scope", "owner_user_id",
                "scope_ref", "acl_version",
                "scope_lifecycle_epoch", "operations_json", "principals_json",
                "canonical_record_revision", "full_content_digest", "grant_revision", "state",
                "basis_playbook_resource_id", "basis_playbook_revision", "basis_playbook_grant_id",
                "command_id", "command_payload_hash", "created_at", "updated_at",
            },
            "artifact_read_grant_bindings": {
                "grant_id", "source_binding_id", "artifact_view_id",
                "expected_artifact_view_revision", "owner_endpoint_id",
                "expected_source_binding_revision", "expected_local_record_revision",
                "expected_full_content_digest", "installation_state", "directive_digest",
                "acknowledgement_json", "updated_at",
            },
            "artifact_commands": {
                "command_id", "submit_sequence", "command_payload_hash", "operation", "principal_user_id", "principal_endpoint_id",
                "auth_scope_grants_json", "auth_scope_acl_versions_json",
                "auth_scope_lifecycle_epochs_json", "auth_maintainer_scopes_json", "auth_is_admin", "status",
                "status_cursor", "attempt_count", "retry_at", "payload_json",
                "status_reason", "lease_owner", "lease_expires_at",
                "review_id", "review_reason", "review_deadline_at",
                "created_at", "updated_at",
            },
            "artifact_command_receipts": {
                "command_id", "command_payload_hash", "terminal_status", "receipt_json", "change_cursor", "created_at",
            },
            "artifact_change_feed": {
                "change_cursor", "canonical_resource_id", "owner_user_id", "scope_ref",
                "change_type", "payload_json", "created_at",
            },
            "artifact_commit_journal": {
                "commit_id", "command_id", "command_payload_hash", "commit_state",
                "decision_json", "created_at", "updated_at",
            },
            "artifact_catalog_snapshots": {
                "snapshot_id", "principal_partition", "reconciliation_high_watermark",
                "items_json", "created_at_epoch",
            },
            "artifact_search_documents": {
                "canonical_view_id", "canonical_resource_id", "view_revision",
                "searchable_text", "updated_at",
            },
            "artifact_search_partitions": {
                "canonical_view_id", "partition_key",
            },
            "artifact_search_postings": {
                "token", "canonical_view_id",
            },
            "artifact_design_memberships": {
                "parent_canonical_view_id", "member_canonical_view_id",
                "governed_scope_ref", "parent_object_key", "updated_at",
            },
            "artifact_steward_jobs": {
                "job_id", "canonical_view_id", "canonical_resource_id",
                "source_view_revision", "input_manifest_json", "state",
                "lease_owner", "lease_expires_at", "attempts",
                "retry_after_epoch", "last_error", "result_reason",
                "created_at", "updated_at", "completed_at",
            },
            "artifact_steward_projections": {
                "canonical_view_id", "canonical_resource_id",
                "source_view_revision", "projection_json", "created_at",
                "updated_at",
            },
            "artifact_steward_actions": {
                "action_id", "canonical_view_id", "canonical_resource_id",
                "source_view_revision", "action_type", "reason", "priority",
                "payload_json", "created_at",
            },
        }
        for table, expected_columns in required.items():
            actual_columns = {str(row["name"]) for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
            if actual_columns != expected_columns:
                raise CentralArtifactConflict(f"central_artifact_registry_schema_invalid:{table}")

    def submit_command(
        self,
        command_id: str,
        command_payload_hash: str,
        operation: str,
        payload: dict[str, Any],
        principal: AuthenticatedArtifactPrincipal,
    ) -> dict[str, Any]:
        if not command_id or operation not in COMMAND_OPERATIONS or not principal.user_id or not principal.endpoint_id:
            raise CentralArtifactConflict("artifact_command_invalid")
        if not isinstance(payload, Mapping):
            raise CentralArtifactConflict(
                "artifact_command_payload_object_required"
            )
        if str(payload.get("operation", "")) != operation:
            raise CentralArtifactConflict("artifact_command_operation_mismatch")
        _validate_artifact_command_ingress(payload, operation)
        expected_hash = sha256_text(_canonical_json(payload))
        if command_payload_hash != expected_hash:
            raise CentralArtifactConflict("artifact_command_payload_hash_invalid")
        for key, actual in (
            ("principal_user_id", principal.user_id),
            ("principal_endpoint_id", principal.endpoint_id),
        ):
            claimed = str(payload.get(key, ""))
            if claimed and claimed != actual:
                raise CentralArtifactPermissionDenied("artifact_command_principal_spoofed")
        now = now_iso()
        with self._transaction() as db:
            existing = db.execute("SELECT * FROM artifact_commands WHERE command_id=?", (command_id,)).fetchone()
            if existing:
                if (
                    str(existing["command_payload_hash"]) != command_payload_hash
                    or str(existing["operation"]) != operation
                    or str(existing["principal_user_id"]) != principal.user_id
                    or str(existing["principal_endpoint_id"]) != principal.endpoint_id
                ):
                    raise CentralArtifactConflict("artifact_command_id_payload_conflict")
                return self._status_dict(db, existing)
            submit_sequence = self._next_submit_sequence(db)
            db.execute(
                """INSERT INTO artifact_commands(
                    command_id, submit_sequence, command_payload_hash, operation, principal_user_id,
                    principal_endpoint_id, auth_scope_grants_json, auth_scope_acl_versions_json,
                    auth_scope_lifecycle_epochs_json, auth_maintainer_scopes_json, auth_is_admin,
                    status, status_cursor, attempt_count, retry_at,
                    payload_json, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?, 'queued',1,0,0,?,?,?)""",
                (
                    command_id,
                    submit_sequence,
                    command_payload_hash,
                    operation,
                    principal.user_id,
                    principal.endpoint_id,
                    _canonical_json(sorted(principal.scope_grants)),
                    _canonical_json(
                        {
                            key: int(value)
                            for key, value in sorted(principal.scope_acl_versions.items())
                        }
                    ),
                    _canonical_json(
                        {
                            key: int(value)
                            for key, value in sorted(principal.scope_lifecycle_epochs.items())
                        }
                    ),
                    _canonical_json(sorted(principal.maintainer_scopes)),
                    int(principal.is_admin),
                    _canonical_json(payload),
                    now,
                    now,
                ),
            )
            row = db.execute("SELECT * FROM artifact_commands WHERE command_id=?", (command_id,)).fetchone()
            return self._status_dict(db, row)

    def get_status(self, command_id: str, principal: AuthenticatedArtifactPrincipal) -> dict[str, Any]:
        with self._transaction() as db:
            self._expire_due_reviews(db, time.time())
            row = self._command_row(db, command_id)
            self._require_command_visibility(row, principal)
            return self._status_dict(db, row)

    def get_terminal_receipt(self, command_id: str, principal: AuthenticatedArtifactPrincipal) -> dict[str, Any] | None:
        with self._transaction() as db:
            self._expire_due_reviews(db, time.time())
            command = self._command_row(db, command_id)
            self._require_command_visibility(command, principal)
            row = db.execute("SELECT receipt_json FROM artifact_command_receipts WHERE command_id=?", (command_id,)).fetchone()
            return json.loads(str(row["receipt_json"])) if row else None

    def command_execution_descriptor(self, command_id: str) -> dict[str, str]:
        """Return only the authority facts needed to re-resolve a command.

        This is an in-process control-plane API.  It deliberately excludes the
        retained command payload and every submit-time authorization snapshot.
        """

        with closing(self._connect()) as db:
            command = self._command_row(db, command_id)
            return {
                "command_id": str(command["command_id"]),
                "operation": str(command["operation"]),
                "principal_user_id": str(command["principal_user_id"]),
                "principal_endpoint_id": str(command["principal_endpoint_id"]),
            }

    def list_pending_commands(
        self,
        principal: AuthenticatedArtifactPrincipal,
        *,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        if int(after_sequence) < 0:
            raise CentralArtifactConflict("artifact_command_cursor_invalid")
        page_limit = max(1, min(200, int(limit)))
        with self._transaction() as db:
            self._expire_due_reviews(db, time.time())
            clauses = [
                "submit_sequence>?",
                "status IN ('queued','leased','retryable','review_required')",
            ]
            parameters: list[Any] = [int(after_sequence)]
            if not principal.is_admin:
                clauses.append("principal_user_id=?")
                parameters.append(principal.user_id)
            rows = db.execute(
                "SELECT * FROM artifact_commands WHERE "
                + " AND ".join(clauses)
                + " ORDER BY submit_sequence LIMIT ?",
                (*parameters, page_limit + 1),
            ).fetchall()
            has_more = len(rows) > page_limit
            page = rows[:page_limit]
            items = [self._status_dict(db, row) for row in page]
            return {
                "items": items,
                "cursor": (
                    int(page[-1]["submit_sequence"])
                    if page
                    else int(after_sequence)
                ),
                "has_more": has_more,
            }

    def list_reviews(
        self,
        principals_by_operation: Mapping[str, AuthenticatedArtifactPrincipal],
        *,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        """List currently actionable reviews without disclosing command bodies.

        Each operation receives its independently projected current principal;
        a union of scopes from different operations would turn read authority
        into publish/revoke authority and is therefore intentionally rejected.
        """

        if int(after_sequence) < 0:
            raise CentralArtifactConflict("artifact_review_cursor_invalid")
        projected = {
            str(operation): value
            for operation, value in principals_by_operation.items()
            if str(operation) in COMMAND_OPERATIONS
            and isinstance(value, AuthenticatedArtifactPrincipal)
        }
        identities = {
            (item.user_id, item.endpoint_id)
            for item in projected.values()
        }
        if len(identities) > 1:
            raise CentralArtifactPermissionDenied(
                "artifact_review_principal_projection_mismatch"
            )
        page_limit = max(1, min(200, int(limit)))
        visible: list[sqlite3.Row] = []
        with self._transaction() as db:
            self._expire_due_reviews(db, time.time())
            candidates = db.execute(
                """SELECT * FROM artifact_commands
                   WHERE status='review_required' AND submit_sequence>?
                   ORDER BY submit_sequence LIMIT ?""",
                (int(after_sequence), ARTIFACT_REVIEW_SCAN_BUDGET + 1),
            ).fetchall()
            scanned = candidates[:ARTIFACT_REVIEW_SCAN_BUDGET]
            scan_cursor = int(after_sequence)
            for command in scanned:
                scan_cursor = int(command["submit_sequence"])
                projected_principal = projected.get(str(command["operation"]))
                if (
                    projected_principal is not None
                    and self._review_authorized(command, projected_principal)
                ):
                    visible.append(command)
                    if len(visible) >= page_limit:
                        break
            has_more = db.execute(
                """SELECT 1 FROM artifact_commands
                   WHERE status='review_required' AND submit_sequence>?
                   LIMIT 1""",
                (scan_cursor,),
            ).fetchone() is not None
            return {
                "items": [
                    self._status_dict(db, command)
                    for command in visible
                ],
                "cursor": scan_cursor,
                "has_more": has_more,
            }

    def claim_commands(self, worker_id: str, limit: int = 20, lease_seconds: int = 60) -> list[dict[str, Any]]:
        if not worker_id:
            raise CentralArtifactConflict("artifact_worker_id_required")
        now_epoch = time.time()
        page_limit = max(1, min(200, int(limit)))
        with self._transaction() as db:
            self._expire_due_reviews(db, now_epoch)
            expired = db.execute(
                """SELECT * FROM artifact_commands
                   WHERE status='leased' AND lease_expires_at>0
                     AND lease_expires_at<=?""",
                (now_epoch,),
            ).fetchall()
            for command in expired:
                self._mark_command_retryable(
                    db,
                    command,
                    "artifact_command_lease_expired",
                    now_epoch=now_epoch,
                )
            rows = db.execute(
                """SELECT * FROM artifact_commands
                   WHERE status='queued'
                      OR (status='retryable' AND retry_at<=?)
                   ORDER BY submit_sequence LIMIT ?""",
                (now_epoch, page_limit),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                leased = self._lease_command(
                    db,
                    row,
                    worker_id,
                    lease_seconds=max(1, int(lease_seconds)),
                    now_epoch=now_epoch,
                )
                result.append(_command_dict(leased))
            return result

    def process_command(
        self,
        command_id: str,
        worker_id: str,
        principal: AuthenticatedArtifactPrincipal,
    ) -> dict[str, Any]:
        """Process a leased command with freshly resolved central authority.

        The authorization snapshot persisted at submit time is audit evidence,
        not a durable capability.  A worker must resolve the endpoint and its
        current GovernedScope projection immediately before this call.
        """

        with self._transaction() as db:
            command = self._command_row(db, command_id)
            if str(command["status"]) in TERMINAL:
                receipt = db.execute("SELECT receipt_json FROM artifact_command_receipts WHERE command_id=?", (command_id,)).fetchone()
                return json.loads(str(receipt["receipt_json"])) if receipt else self._status_dict(db, command)
            if str(command["status"]) != "leased" or str(command["lease_owner"]) != worker_id:
                raise CentralArtifactConflict("artifact_command_lease_required")
            self._require_current_command_principal(command, principal)
            return self._apply_command(db, command, principal, bypass_base=False)

    def reject_claimed_command(
        self,
        command_id: str,
        worker_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """Terminally reject work whose endpoint can no longer authenticate."""

        with self._transaction() as db:
            command = self._command_row(db, command_id)
            if str(command["status"]) in TERMINAL:
                receipt = db.execute(
                    "SELECT receipt_json FROM artifact_command_receipts WHERE command_id=?",
                    (command_id,),
                ).fetchone()
                return (
                    json.loads(str(receipt["receipt_json"]))
                    if receipt
                    else self._status_dict(db, command)
                )
            if (
                str(command["status"]) != "leased"
                or str(command["lease_owner"]) != worker_id
            ):
                raise CentralArtifactConflict("artifact_command_lease_required")
            return self._terminal_no_commit(
                db,
                command,
                "rejected",
                str(reason)[:500] or "artifact_current_authority_required",
                self._command_principal(command),
            )

    def process_submitted_command(
        self,
        command_id: str,
        principal: AuthenticatedArtifactPrincipal,
        worker_id: str = "inline-artifact-worker",
    ) -> dict[str, Any]:
        with self._transaction() as db:
            command = self._command_row(db, command_id)
            self._require_command_visibility(command, principal)
            if not principal.is_admin and str(command["principal_endpoint_id"]) != principal.endpoint_id:
                raise CentralArtifactPermissionDenied("artifact_command_submitter_endpoint_required")
            if str(command["status"]) in TERMINAL:
                receipt = db.execute("SELECT receipt_json FROM artifact_command_receipts WHERE command_id=?", (command_id,)).fetchone()
                return json.loads(str(receipt["receipt_json"])) if receipt else self._status_dict(db, command)
            if str(command["status"]) == "review_required":
                raise CentralArtifactConflict("artifact_command_review_resolution_required")
            if str(command["status"]) == "leased":
                raise CentralArtifactConflict("artifact_command_already_leased")
            if (
                str(command["status"]) == "retryable"
                and float(command["retry_at"]) > time.time()
            ):
                raise CentralArtifactConflict("artifact_command_retry_not_due")
            command = self._lease_command(
                db,
                command,
                worker_id,
                lease_seconds=60,
            )
            self._require_current_command_principal(command, principal)
            return self._apply_command(
                db,
                command,
                principal,
                bypass_base=False,
            )

    def resolve_review(
        self,
        command_id: str,
        decision: str,
        expected_status_cursor: int,
        principal: AuthenticatedArtifactPrincipal,
        current_command_principal: AuthenticatedArtifactPrincipal | None = None,
    ) -> dict[str, Any]:
        if decision not in {"accept", "reject"}:
            raise CentralArtifactConflict("artifact_review_decision_invalid")
        with self._transaction() as db:
            command = self._command_row(db, command_id)
            if str(command["status"]) != "review_required":
                self._require_expected_status_cursor(
                    command,
                    expected_status_cursor,
                )
                raise CentralArtifactConflict("artifact_command_not_in_review")
            if not self._review_authorized(command, principal):
                raise CentralArtifactPermissionDenied("artifact_review_maintainer_required")
            if (
                float(command["review_deadline_at"]) > 0
                and float(command["review_deadline_at"]) <= time.time()
            ):
                return self._terminal_no_commit(
                    db,
                    command,
                    "rejected",
                    "artifact_review_deadline_expired",
                    self._command_principal(command),
                    decided_by="system:artifact-review-deadline",
                )
            self._require_expected_status_cursor(
                command,
                expected_status_cursor,
            )
            if decision == "reject":
                return self._terminal_no_commit(
                    db,
                    command,
                    "rejected",
                    "review_rejected",
                    self._command_principal(command),
                    decided_by=principal.subject,
                )
            if current_command_principal is None:
                raise CentralArtifactPermissionDenied(
                    "artifact_command_current_authority_required"
                )
            command = self._lease_command(
                db,
                command,
                principal.subject,
                lease_seconds=60,
                expected_status_cursor=expected_status_cursor,
            )
            self._require_current_command_principal(
                command,
                current_command_principal,
            )
            return self._apply_command(
                db,
                command,
                current_command_principal,
                bypass_base=True,
                approval_principal=principal,
            )

    def withdraw_command(
        self,
        command_id: str,
        expected_status_cursor: int,
        principal: AuthenticatedArtifactPrincipal,
    ) -> dict[str, Any]:
        with self._transaction() as db:
            command = self._command_row(db, command_id)
            self._require_command_visibility(command, principal)
            self._require_current_command_principal(command, principal)
            self._require_expected_status_cursor(
                command,
                expected_status_cursor,
            )
            if str(command["status"]) in TERMINAL:
                receipt = db.execute("SELECT receipt_json FROM artifact_command_receipts WHERE command_id=?", (command_id,)).fetchone()
                return json.loads(str(receipt["receipt_json"])) if receipt else self._status_dict(db, command)
            return self._terminal_no_commit(db, command, "cancelled", "withdrawn_by_submitter", principal)

    def cancel_command(
        self,
        command_id: str,
        expected_status_cursor: int,
        principal: AuthenticatedArtifactPrincipal,
    ) -> dict[str, Any]:
        with self._transaction() as db:
            command = self._command_row(db, command_id)
            self._require_expected_status_cursor(
                command,
                expected_status_cursor,
            )
            if not self._review_authorized(command, principal):
                raise CentralArtifactPermissionDenied("artifact_cancel_maintainer_required")
            if str(command["status"]) in TERMINAL:
                receipt = db.execute("SELECT receipt_json FROM artifact_command_receipts WHERE command_id=?", (command_id,)).fetchone()
                return json.loads(str(receipt["receipt_json"])) if receipt else self._status_dict(db, command)
            return self._terminal_no_commit(db, command, "cancelled", "cancelled_by_maintainer", principal)

    def retry_claimed_command(
        self,
        command_id: str,
        worker_id: str,
        reason: str,
        *,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Durably schedule an ordinary worker failure for a bounded retry."""

        with self._transaction() as db:
            command = self._command_row(db, command_id)
            if (
                str(command["status"]) != "leased"
                or str(command["lease_owner"]) != worker_id
            ):
                raise CentralArtifactConflict("artifact_command_lease_required")
            updated = self._mark_command_retryable(
                db,
                command,
                str(reason)[:500] or "artifact_command_worker_error",
                now_epoch=(time.time() if now_epoch is None else now_epoch),
            )
            return self._status_dict(db, updated)

    def recover(self, now_epoch: float | None = None) -> dict[str, Any]:
        now_value = time.time() if now_epoch is None else now_epoch
        now = now_iso()
        with self._transaction() as db:
            leased = db.execute(
                "SELECT * FROM artifact_commands WHERE status='leased' AND lease_expires_at>0 AND lease_expires_at<=?",
                (now_value,),
            ).fetchall()
            for command in leased:
                self._mark_command_retryable(
                    db,
                    command,
                    "artifact_command_lease_expired",
                    now_epoch=now_value,
                )
            expired_reviews = self._expire_due_reviews(db, now_value)
            steward_leased = db.execute(
                """SELECT job_id FROM artifact_steward_jobs
                   WHERE state='leased' AND lease_expires_at>0
                     AND lease_expires_at<=?""",
                (now_value,),
            ).fetchall()
            db.execute(
                """UPDATE artifact_steward_jobs
                   SET state='retryable', lease_owner='', lease_expires_at=0,
                       retry_after_epoch=?, updated_at=?
                   WHERE state='leased' AND lease_expires_at>0
                     AND lease_expires_at<=?""",
                (now_value, now, now_value),
            )
            prepared = db.execute(
                "SELECT commit_id, command_id FROM artifact_commit_journal WHERE commit_state='prepared'",
            ).fetchall()
            aborted: list[str] = []
            for item in prepared:
                receipt = db.execute(
                    "SELECT command_id FROM artifact_command_receipts WHERE command_id=?",
                    (str(item["command_id"]),),
                ).fetchone()
                if receipt:
                    db.execute(
                        "UPDATE artifact_commit_journal SET commit_state='committed', updated_at=? WHERE commit_id=?",
                        (now, str(item["commit_id"])),
                    )
                else:
                    db.execute(
                        "UPDATE artifact_commit_journal SET commit_state='aborted', updated_at=? WHERE commit_id=?",
                        (now, str(item["commit_id"])),
                    )
                    command = self._command_row(db, str(item["command_id"]))
                    if str(command["status"]) == "leased":
                        self._mark_command_retryable(
                            db,
                            command,
                            "artifact_commit_recovery_aborted",
                            now_epoch=now_value,
                        )
                    aborted.append(str(item["commit_id"]))
            return {
                "reclaimed_command_ids": [
                    str(item["command_id"]) for item in leased
                ],
                "expired_review_command_ids": [
                    str(item["command_id"]) for item in expired_reviews
                ],
                "expired_review_ids": [
                    str(item["review_id"]) for item in expired_reviews
                ],
                "reclaimed_steward_job_ids": [
                    str(item["job_id"]) for item in steward_leased
                ],
                "aborted_commit_ids": aborted,
            }

    def claim_steward_jobs(
        self,
        worker_id: str,
        *,
        limit: int = 20,
        lease_seconds: int = 120,
        fill_remote_batch: bool = False,
    ) -> list[dict[str, Any]]:
        if not worker_id:
            raise CentralArtifactConflict("artifact_steward_worker_required")
        page_limit = max(1, min(100, int(limit)))
        preclassify = fill_remote_batch and is_truthy_env("SHARED_CONTEXT_CENTRAL_ARTIFACT_FAST_PATH")
        scan_limit = min(100, page_limit * 3) if preclassify else page_limit
        lease_duration = max(10, min(600, int(lease_seconds)))
        now_epoch = time.time()
        now = now_iso()
        with self._transaction() as db:
            db.execute(
                """UPDATE artifact_steward_jobs
                   SET state='retryable', lease_owner='', lease_expires_at=0,
                       retry_after_epoch=?, updated_at=?
                   WHERE state='leased' AND lease_expires_at>0
                     AND lease_expires_at<=?""",
                (now_epoch, now, now_epoch),
            )
            rows = db.execute(
                """SELECT * FROM artifact_steward_jobs
                   WHERE state IN ('pending','retryable')
                     AND retry_after_epoch<=?
                   ORDER BY created_at, job_id
                   LIMIT ?""",
                (now_epoch, scan_limit),
            ).fetchall()
            claimed: list[dict[str, Any]] = []
            remote_count = 0
            selected_partition = None
            for row in rows:
                manifest = json.loads(str(row["input_manifest_json"]))
                needs_remote = True
                if fill_remote_batch:
                    view = db.execute(
                        "SELECT * FROM canonical_artifact_views WHERE canonical_view_id=?",
                        (row["canonical_view_id"],),
                    ).fetchone()
                    if view is not None:
                        partition = (
                            view["visibility"], view["governed_scope_ref"], view["route_scope"],
                            view["owner_user_id"] if view["visibility"] == "private" else "",
                        )
                        if selected_partition is not None and partition != selected_partition:
                            continue
                        selected_partition = partition
                        if preclassify and self._deterministic_steward_fast_path(manifest, ()):
                            needs_remote = bool(self._artifact_steward_candidates(db, view))
                remote_count += int(needs_remote)
                db.execute(
                    """UPDATE artifact_steward_jobs
                       SET state='leased', lease_owner=?, lease_expires_at=?,
                           attempts=attempts+1, updated_at=?
                       WHERE job_id=?""",
                    (
                        worker_id,
                        now_epoch + lease_duration,
                        now,
                        str(row["job_id"]),
                    ),
                )
                claimed.append(
                    {
                        **dict(row),
                        "state": "leased",
                        "lease_owner": worker_id,
                        "lease_expires_at": now_epoch + lease_duration,
                        "attempts": int(row["attempts"]) + 1,
                        "input_manifest": manifest,
                    }
                )
                if remote_count >= page_limit:
                    break
            return claimed

    def _deterministic_steward_fast_path(
        self,
        manifest: Mapping[str, Any],
        candidates: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any] | None:
        """Skip Central Steward LLM when local classification is complete and unique."""

        if not is_truthy_env(
            "SHARED_CONTEXT_CENTRAL_ARTIFACT_FAST_PATH",
            default=False,
        ):
            return None
        if (
            candidates or manifest.get("route_scope") != "project_context_assets"
            or int(manifest.get("canonical_view_revision", 1)) != 1
            or manifest.get("visibility", "project") != "project"
        ):
            return None
        risk_flags = [
            str(item).strip()
            for item in manifest.get("risk_flags", [])
            if str(item).strip()
        ]
        if risk_flags:
            return None
        projection = _artifact_search_projection(manifest)
        content_index = dict(projection["content_index"])
        summary = str(content_index.get("summary", "")).strip()
        if not summary or not content_index.get("intents") or not manifest.get("title"):
            return None
        if len(summary) >= 300 or re.search(
            r"(?i)secret|password|api[_ -]?key|token|credential|密钥|凭据|密码|机密|权限|废弃|过期|弃用",
            " ".join(str(manifest.get(field, "")) for field in ("binding_display", "title", "description", "content_index")),
        ):
            return None
        resource_type = str(manifest.get("resource_type", "")).strip()
        project_role = str(manifest.get("project_context_role", "")).strip()
        if (
            resource_type
            in {
                "project_rule",
                "cursor_rule",
                "project_workflow",
                "workflow",
                "project_skill",
                "codex_skill",
                "cursor_skill",
                "project_agent_asset",
                "project_tooling",
            }
            or project_role
            in {
                "project_rule",
                "project_skill",
                "project_workflow",
                "project_agent_asset",
                "project_tooling",
            }
        ) and bool(content_index.get("tags")):
            view_route = (
                "capabilities"
                if (
                    resource_type
                    in {
                        "project_skill",
                        "codex_skill",
                        "cursor_skill",
                        "workflow",
                        "project_workflow",
                    }
                    or project_role in {"project_skill", "project_workflow"}
                )
                else "projects"
            )
        else:
            return None
        return {
            "schema_version": "central_steward.v2",
            "summary": summary[:600],
            "tags": [str(item) for item in content_index.get("tags", [])][:12],
            "intents": [str(item) for item in content_index.get("intents", [])][:8],
            "examples": [str(item) for item in content_index.get("examples", [])][:3],
            "view_route": view_route,
            "reason": "deterministic_fast_path_from_structured_local_manifest",
            "recommend_reason": summary[:240],
            "applicability": [],
            "anti_applicability": [],
            "risk_flags": [],
            "confidence": 0.85,
            "duplicate_hint": {},
            "maintenance_actions": [],
        }

    def _commit_steward_decision(
        self,
        job_id: str,
        worker_id: str,
        raw_decision: Mapping[str, Any],
        candidates: Sequence[Mapping[str, Any]],
        *,
        projection_source: str = "central_steward_llm",
    ) -> dict[str, Any]:
        decision, errors = validate_steward_decision(dict(raw_decision))
        if errors:
            return self._retry_steward_job(
                job_id,
                worker_id,
                "invalid_response:" + ";".join(errors)[:900],
            )
        if (
            float(decision["confidence"])
            < ARTIFACT_STEWARD_MIN_APPLY_CONFIDENCE
        ):
            return self._retry_steward_job(
                job_id,
                worker_id,
                "confidence_below_apply_threshold:"
                f"{decision['confidence']}",
            )
        candidate_ids = {
            str(item["resource_id"]) for item in candidates
        }
        decision["duplicate_hint"] = filter_duplicate_hint(
            decision["duplicate_hint"],
            candidate_ids,
        )
        projection = {
            "schema_version": str(decision["schema_version"]),
            "source": projection_source,
            "directory_class": str(decision["view_route"]),
            "summary": str(decision["summary"]),
            "tags": list(decision["tags"]),
            "intents": list(decision["intents"]),
            "examples": list(decision["examples"]),
            "reason": str(decision["reason"]),
            "recommend_reason": str(decision["recommend_reason"]),
            "applicability": list(decision["applicability"]),
            "anti_applicability": list(decision["anti_applicability"]),
            "risk_flags": list(decision["risk_flags"]),
            "confidence": float(decision["confidence"]),
            "duplicate_hint": dict(decision["duplicate_hint"]),
            "maintenance_actions": list(decision["maintenance_actions"]),
        }
        now = now_iso()
        with self._transaction() as db:
            durable = db.execute(
                "SELECT * FROM artifact_steward_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if durable is None:
                raise KeyError(job_id)
            if (
                str(durable["state"]) != "leased"
                or str(durable["lease_owner"]) != worker_id
            ):
                raise CentralArtifactConflict(
                    "artifact_steward_job_lease_lost"
                )
            view = db.execute(
                """SELECT * FROM canonical_artifact_views
                   WHERE canonical_view_id=?""",
                (str(durable["canonical_view_id"]),),
            ).fetchone()
            if (
                view is None
                or str(view["lifecycle_status"]) != "active"
                or int(view["view_revision"])
                != int(durable["source_view_revision"])
            ):
                db.execute(
                    """UPDATE artifact_steward_jobs
                       SET state='completed', lease_owner='',
                           lease_expires_at=0, result_reason='superseded',
                           completed_at=?, updated_at=? WHERE job_id=?""",
                    (now, now, job_id),
                )
                return self._steward_job_dict(
                    db.execute(
                        "SELECT * FROM artifact_steward_jobs WHERE job_id=?",
                        (job_id,),
                    ).fetchone()
                )
            db.execute(
                """INSERT INTO artifact_steward_projections(
                       canonical_view_id, canonical_resource_id,
                       source_view_revision, projection_json,
                       created_at, updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(canonical_view_id, source_view_revision)
                   DO UPDATE SET projection_json=excluded.projection_json,
                       updated_at=excluded.updated_at""",
                (
                    str(durable["canonical_view_id"]),
                    str(durable["canonical_resource_id"]),
                    int(durable["source_view_revision"]),
                    _canonical_json(projection),
                    now,
                    now,
                ),
            )
            self._write_artifact_steward_actions(
                db,
                durable,
                projection,
                now,
            )
            self._upsert_artifact_search_document(
                db,
                canonical_view_id=str(view["canonical_view_id"]),
                canonical_resource_id=str(view["canonical_resource_id"]),
                partition_keys=self._artifact_view_partition_keys(db, view),
                view_revision=int(view["view_revision"]),
                manifest=json.loads(str(view["manifest_json"])),
                steward_projection=projection,
                updated_at=now,
            )
            self._refresh_artifact_search_partitions(
                db,
                str(view["canonical_view_id"]),
            )
            db.execute(
                """UPDATE artifact_steward_jobs
                   SET state='completed', lease_owner='', lease_expires_at=0,
                       retry_after_epoch=0, last_error='',
                       result_reason='classified', completed_at=?, updated_at=?
                   WHERE job_id=?""",
                (now, now, job_id),
            )
            completed = db.execute(
                "SELECT * FROM artifact_steward_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            result = self._steward_job_dict(completed)
            result["projection"] = projection
            return result

    def process_steward_job(
        self,
        job_id: str,
        worker_id: str,
    ) -> dict[str, Any]:
        with closing(self._connect()) as db:
            job = db.execute(
                "SELECT * FROM artifact_steward_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise KeyError(job_id)
            if str(job["state"]) == "completed":
                return self._steward_job_dict(job)
            if (
                str(job["state"]) != "leased"
                or str(job["lease_owner"]) != worker_id
            ):
                raise CentralArtifactConflict(
                    "artifact_steward_job_lease_required"
                )
            view = db.execute(
                """SELECT * FROM canonical_artifact_views
                   WHERE canonical_view_id=?""",
                (str(job["canonical_view_id"]),),
            ).fetchone()
            if (
                view is None
                or str(view["lifecycle_status"]) != "active"
                or int(view["view_revision"])
                != int(job["source_view_revision"])
            ):
                return self._complete_superseded_steward_job(
                    job_id,
                    worker_id,
                )
            manifest = json.loads(str(job["input_manifest_json"]))
            candidates = self._artifact_steward_candidates(db, view)

        fast_decision = self._deterministic_steward_fast_path(manifest, candidates)
        if fast_decision is not None:
            return self._commit_steward_decision(
                job_id,
                worker_id,
                fast_decision,
                candidates,
                projection_source="deterministic_fast_path",
            )
        payload = self._artifact_steward_payload(
            str(job["canonical_view_id"]),
            str(job["canonical_resource_id"]),
            int(job["source_view_revision"]),
            manifest,
            candidates,
        )
        try:
            raw_decision = central_steward_json(
                "classify_resource",
                payload,
            )
        except Exception as exc:
            return self._retry_steward_job(
                job_id,
                worker_id,
                f"{type(exc).__name__}:{exc}",
            )
        return self._commit_steward_decision(
            job_id,
            worker_id,
            raw_decision,
            candidates,
            projection_source="central_steward_llm",
        )

    def process_steward_job_batch(
        self,
        job_ids: Sequence[str],
        worker_id: str,
        *,
        allow_split: bool = True,
        batch_limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Process multiple leased Artifact Steward jobs in one batched LLM call."""

        ids = [str(job_id) for job_id in job_ids if str(job_id)]
        if not ids:
            return []
        if len(ids) == 1:
            return [self.process_steward_job(ids[0], worker_id)]

        results_by_id: dict[str, dict[str, Any]] = {}
        pending_llm: list[dict[str, Any]] = []
        with closing(self._connect()) as db:
            for job_id in ids:
                job = db.execute(
                    "SELECT * FROM artifact_steward_jobs WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                if job is None:
                    continue
                if str(job["state"]) == "completed":
                    results_by_id[job_id] = self._steward_job_dict(job)
                    continue
                if (
                    str(job["state"]) != "leased"
                    or str(job["lease_owner"]) != worker_id
                ):
                    continue
                view = db.execute(
                    """SELECT * FROM canonical_artifact_views
                       WHERE canonical_view_id=?""",
                    (str(job["canonical_view_id"]),),
                ).fetchone()
                if (
                    view is None
                    or str(view["lifecycle_status"]) != "active"
                    or int(view["view_revision"])
                    != int(job["source_view_revision"])
                ):
                    results_by_id[job_id] = (
                        self._complete_superseded_steward_job(job_id, worker_id)
                    )
                    continue
                manifest = json.loads(str(job["input_manifest_json"]))
                candidates = self._artifact_steward_candidates(db, view)
                fast_decision = self._deterministic_steward_fast_path(
                    manifest,
                    candidates,
                )
                if fast_decision is not None:
                    results_by_id[job_id] = self._commit_steward_decision(
                        job_id,
                        worker_id,
                        fast_decision,
                        candidates,
                        projection_source="deterministic_fast_path",
                    )
                    continue
                pending_llm.append(
                    {
                        "job_id": job_id,
                        "canonical_view_id": str(job["canonical_view_id"]),
                        "canonical_resource_id": str(
                            job["canonical_resource_id"]
                        ),
                        "source_view_revision": int(
                            job["source_view_revision"]
                        ),
                        "manifest": manifest,
                        "candidates": candidates,
                    }
                )

        limit = max(1, min(20, int(batch_limit)))
        if len(pending_llm) > limit:
            for start in range(0, len(pending_llm), limit):
                subset = pending_llm[start:start + limit]
                for row in self.process_steward_job_batch(
                    [item["job_id"] for item in subset], worker_id,
                    allow_split=allow_split, batch_limit=limit,
                ):
                    results_by_id[row["job_id"]] = row
        elif len(pending_llm) == 1:
            only = pending_llm[0]
            results_by_id[only["job_id"]] = self.process_steward_job(
                only["job_id"],
                worker_id,
            )
        elif len(pending_llm) >= 2:
            batch_resources: list[dict[str, Any]] = []
            related_by_id: dict[str, dict[str, Any]] = {}
            for item in pending_llm:
                single = self._artifact_steward_payload(
                    item["canonical_view_id"],
                    item["canonical_resource_id"],
                    item["source_view_revision"],
                    item["manifest"],
                    item["candidates"],
                )
                batch_resources.append(single["resource"])
                for cand in item["candidates"]:
                    cid = str(cand.get("resource_id", ""))
                    if cid and cid not in related_by_id:
                        related_by_id[cid] = dict(cand)
            batch_payload = {
                "resources": batch_resources,
                "related_resources": [related_by_id[key] for key in sorted(related_by_id)[:24]],
                "engineering_boundaries": {
                    "raw_source_text_is_not_available": True,
                    "identity_and_acl_are_immutable": True,
                    "directory_class_is_projection_only": True,
                    "allowed_view_routes": ["projects", "users", "capabilities"],
                    "duplicate_hints_must_reference_existing_resources": True,
                },
            }
            try:
                raw_batch = central_steward_json(
                    "classify_resources_batch",
                    batch_payload,
                )
                expected_ids = {
                    item["canonical_view_id"] for item in pending_llm
                }
                decisions_by_id, _errors = batch_decisions_by_resource_id(
                    raw_batch,
                    expected_ids,
                )
                for item in pending_llm:
                    decision = decisions_by_id.get(item["canonical_view_id"])
                    if decision is None:
                        results_by_id[item["job_id"]] = self._retry_steward_job(
                            item["job_id"],
                            worker_id,
                            "batch_decision_missing",
                        )
                    else:
                        results_by_id[item["job_id"]] = (
                            self._commit_steward_decision(
                                item["job_id"],
                                worker_id,
                                decision,
                                item["candidates"],
                                projection_source="central_steward_llm",
                            )
                        )
            except Exception as exc:
                if allow_split and len(pending_llm) > 2 and isinstance(exc, CentralStewardLLMInvalidResponse):
                    mid = len(pending_llm) // 2
                    left = self.process_steward_job_batch(
                        [item["job_id"] for item in pending_llm[:mid]],
                        worker_id,
                        allow_split=False,
                    )
                    right = self.process_steward_job_batch(
                        [item["job_id"] for item in pending_llm[mid:]],
                        worker_id,
                        allow_split=False,
                    )
                    for row in [*left, *right]:
                        results_by_id[str(row["job_id"])] = row
                else:
                    for item in pending_llm:
                        results_by_id[item["job_id"]] = self._retry_steward_job(
                            item["job_id"],
                            worker_id,
                            f"{type(exc).__name__}:{exc}",
                        )

        return [
            results_by_id[job_id]
            for job_id in ids
            if job_id in results_by_id
        ]

    def get_steward_projection(
        self,
        canonical_view_id: str,
        *,
        source_view_revision: int | None = None,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            if source_view_revision is None:
                row = db.execute(
                    """SELECT projection.*
                       FROM artifact_steward_projections AS projection
                       JOIN canonical_artifact_views AS view
                         ON view.canonical_view_id=projection.canonical_view_id
                        AND view.view_revision=projection.source_view_revision
                       WHERE projection.canonical_view_id=?""",
                    (canonical_view_id,),
                ).fetchone()
            else:
                row = db.execute(
                    """SELECT * FROM artifact_steward_projections
                       WHERE canonical_view_id=? AND source_view_revision=?""",
                    (canonical_view_id, int(source_view_revision)),
                ).fetchone()
            return (
                json.loads(str(row["projection_json"]))
                if row is not None
                else None
            )

    def storage_status(self) -> dict[str, Any]:
        """Return aggregate plane state without exposing manifests or ACLs."""

        with closing(self._connect()) as db:
            counts = {
                "canonical_artifacts": int(
                    db.execute(
                        "SELECT COUNT(*) FROM canonical_artifacts"
                    ).fetchone()[0]
                ),
                "canonical_views": int(
                    db.execute(
                        "SELECT COUNT(*) FROM canonical_artifact_views"
                    ).fetchone()[0]
                ),
                "active_grants": int(
                    db.execute(
                        """SELECT COUNT(*) FROM artifact_read_grants
                           WHERE state='active'"""
                    ).fetchone()[0]
                ),
                "terminal_receipts": int(
                    db.execute(
                        "SELECT COUNT(*) FROM artifact_command_receipts"
                    ).fetchone()[0]
                ),
                "search_documents": int(
                    db.execute(
                        "SELECT COUNT(*) FROM artifact_search_documents"
                    ).fetchone()[0]
                ),
                "search_postings": int(
                    db.execute(
                        "SELECT COUNT(*) FROM artifact_search_postings"
                    ).fetchone()[0]
                ),
                "steward_projections": int(
                    db.execute(
                        "SELECT COUNT(*) FROM artifact_steward_projections"
                    ).fetchone()[0]
                ),
                "steward_actions": int(
                    db.execute(
                        "SELECT COUNT(*) FROM artifact_steward_actions"
                    ).fetchone()[0]
                ),
            }
            steward_jobs = {
                str(row["state"]): int(row["count"])
                for row in db.execute(
                    """SELECT state, COUNT(*) AS count
                       FROM artifact_steward_jobs GROUP BY state"""
                ).fetchall()
            }
        return {
            "plane": "artifact",
            "schema_version": SCHEMA_VERSION,
            "authority": "sqlite_wal",
            "db_path": str(self.db_path),
            "counts": counts,
            "steward_jobs": steward_jobs,
        }

    def _complete_superseded_steward_job(
        self,
        job_id: str,
        worker_id: str,
    ) -> dict[str, Any]:
        now = now_iso()
        with self._transaction() as db:
            changed = db.execute(
                """UPDATE artifact_steward_jobs
                   SET state='completed', lease_owner='', lease_expires_at=0,
                       result_reason='superseded', completed_at=?, updated_at=?
                   WHERE job_id=? AND state='leased' AND lease_owner=?""",
                (now, now, job_id, worker_id),
            ).rowcount
            if changed != 1:
                raise CentralArtifactConflict(
                    "artifact_steward_job_lease_lost"
                )
            return self._steward_job_dict(
                db.execute(
                    "SELECT * FROM artifact_steward_jobs WHERE job_id=?",
                    (job_id,),
                ).fetchone()
            )

    def _retry_steward_job(
        self,
        job_id: str,
        worker_id: str,
        error: str,
    ) -> dict[str, Any]:
        now_epoch = time.time()
        now = now_iso()
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM artifact_steward_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise KeyError(job_id)
            if (
                str(row["state"]) != "leased"
                or str(row["lease_owner"]) != worker_id
            ):
                raise CentralArtifactConflict(
                    "artifact_steward_job_lease_lost"
                )
            delay = min(3600, 30 * (2 ** min(7, int(row["attempts"]))))
            db.execute(
                """UPDATE artifact_steward_jobs
                   SET state='retryable', lease_owner='', lease_expires_at=0,
                       retry_after_epoch=?, last_error=?, updated_at=?
                   WHERE job_id=?""",
                (
                    now_epoch + delay,
                    str(error)[:1000],
                    now,
                    job_id,
                ),
            )
            return self._steward_job_dict(
                db.execute(
                    "SELECT * FROM artifact_steward_jobs WHERE job_id=?",
                    (job_id,),
                ).fetchone()
            )

    def list_change_feed(
        self,
        principal: AuthenticatedArtifactPrincipal,
        after_cursor: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        page_limit = max(1, min(500, int(limit)))
        scan_cursor = max(0, int(after_cursor))
        items: list[dict[str, Any]] = []
        with closing(self._connect()) as db:
            high = int(
                db.execute(
                    "SELECT COALESCE(MAX(change_cursor),0) FROM artifact_change_feed"
                ).fetchone()[0]
            )
            while scan_cursor < high and len(items) < page_limit:
                rows = db.execute(
                    """SELECT * FROM artifact_change_feed WHERE change_cursor>?
                        ORDER BY change_cursor LIMIT ?""",
                    (scan_cursor, max(100, page_limit * 4)),
                ).fetchall()
                if not rows:
                    break
                for row in rows:
                    scan_cursor = int(row["change_cursor"])
                    owner_visible = str(row["owner_user_id"]) == principal.user_id
                    scope_visible = (
                        bool(str(row["scope_ref"]))
                        and str(row["scope_ref"]) in principal.scope_grants
                    )
                    if not (principal.is_admin or owner_visible or scope_visible):
                        continue
                    payload = json.loads(str(row["payload_json"]))
                    payload.update(
                        {
                            "change_cursor": scan_cursor,
                            "change_type": str(row["change_type"]),
                        }
                    )
                    items.append(payload)
                    if len(items) >= page_limit:
                        break
            return {
                "items": items,
                "next_cursor": scan_cursor,
                "high_watermark": high,
                "has_more": scan_cursor < high,
            }

    def catalog_reconcile(
        self,
        principal: AuthenticatedArtifactPrincipal,
        cursor: str = "",
        limit: int = 100,
        reconciliation_high_watermark: int | None = None,
        catalog_snapshot_id: str = "",
    ) -> dict[str, Any]:
        page_limit = max(1, min(500, int(limit)))
        partition = _principal_partition(principal)
        with self._transaction() as db:
            db.execute(
                "DELETE FROM artifact_catalog_snapshots WHERE created_at_epoch<?",
                (time.time() - 900,),
            )
            if not catalog_snapshot_id:
                if cursor:
                    raise CentralArtifactConflict("artifact_catalog_snapshot_required")
                max_row = db.execute(
                    "SELECT COALESCE(MAX(change_cursor),0) AS high FROM artifact_change_feed"
                ).fetchone()
                high = int(max_row["high"])
                if (
                    reconciliation_high_watermark is not None
                    and int(reconciliation_high_watermark) != high
                ):
                    raise CentralArtifactConflict(
                        "artifact_reconciliation_high_watermark_changed"
                    )
                rows = db.execute(
                    """SELECT * FROM canonical_artifacts
                       WHERE last_change_cursor<=?
                       ORDER BY canonical_resource_id""",
                    (high,),
                ).fetchall()
                items = [
                    self._canonical_record(db, row, principal)
                    for row in rows
                    if self._visible_views(
                        db,
                        str(row["canonical_resource_id"]),
                        principal,
                        include_inactive=True,
                    )
                ]
                catalog_snapshot_id = _random_id("artifact-catalog")
                db.execute(
                    """INSERT INTO artifact_catalog_snapshots(
                        snapshot_id, principal_partition, reconciliation_high_watermark,
                        items_json, created_at_epoch
                    ) VALUES(?,?,?,?,?)""",
                    (
                        catalog_snapshot_id,
                        partition,
                        high,
                        _canonical_json(items),
                        time.time(),
                    ),
                )
            else:
                snapshot = db.execute(
                    "SELECT * FROM artifact_catalog_snapshots WHERE snapshot_id=?",
                    (catalog_snapshot_id,),
                ).fetchone()
                if snapshot is None:
                    raise CentralArtifactConflict("artifact_catalog_snapshot_expired")
                if str(snapshot["principal_partition"]) != partition:
                    raise CentralArtifactPermissionDenied(
                        "artifact_catalog_snapshot_partition_mismatch"
                    )
                high = int(snapshot["reconciliation_high_watermark"])
                if (
                    reconciliation_high_watermark is not None
                    and int(reconciliation_high_watermark) != high
                ):
                    raise CentralArtifactConflict(
                        "artifact_reconciliation_high_watermark_changed"
                    )
                items = json.loads(str(snapshot["items_json"]))

        remaining = [
            item
            for item in items
            if str(item.get("canonical_resource_id", "")) > cursor
        ]
        page: list[dict[str, Any]] = []
        scanned_cursor = cursor
        with closing(self._connect()) as db:
            for item in remaining:
                scanned_cursor = str(item.get("canonical_resource_id", ""))
                current = self._reauthorize_catalog_snapshot_item(
                    db,
                    item,
                    principal,
                )
                if current is not None:
                    page.append(current)
                if len(page) >= page_limit:
                    break
        has_more = any(
            str(item.get("canonical_resource_id", "")) > scanned_cursor
            for item in items
        )
        return {
            "items": page,
            "next_cursor": scanned_cursor,
            "has_more": has_more,
            "catalog_snapshot_id": catalog_snapshot_id,
            "reconciliation_high_watermark": high,
        }

    def _reauthorize_catalog_snapshot_item(
        self,
        db: sqlite3.Connection,
        snapshot_item: Mapping[str, Any],
        principal: AuthenticatedArtifactPrincipal,
    ) -> dict[str, Any] | None:
        """Re-project one stable catalog item under current authority.

        A snapshot fixes ordering and the exact revision baseline only.  It is
        never a continuing discovery grant.
        """

        canonical_id = str(snapshot_item.get("canonical_resource_id", ""))
        row = db.execute(
            "SELECT * FROM canonical_artifacts WHERE canonical_resource_id=?",
            (canonical_id,),
        ).fetchone()
        if row is None:
            return None
        current = self._canonical_record(db, row, principal)
        exact_record_fields = (
            "canonical_record_revision",
            "full_content_digest",
            "lifecycle_status",
            "last_change_cursor",
            "updated_at",
        )
        if any(
            current.get(field) != snapshot_item.get(field)
            for field in exact_record_fields
        ):
            return None
        snapshot_views = {
            str(item.get("canonical_view_id", "")): item
            for item in snapshot_item.get("views", [])
            if isinstance(item, Mapping)
            and str(item.get("canonical_view_id", ""))
        }
        current_views = [
            item
            for item in current.get("views", [])
            if (
                str(item.get("canonical_view_id", "")) in snapshot_views
                and int(item.get("view_revision", 0) or 0)
                == int(
                    snapshot_views[str(item.get("canonical_view_id", ""))].get(
                        "view_revision", 0
                    )
                    or 0
                )
                and str(item.get("lifecycle_status", ""))
                == str(
                    snapshot_views[str(item.get("canonical_view_id", ""))].get(
                        "lifecycle_status", ""
                    )
                )
            )
        ]
        if not current_views:
            return None
        current["views"] = current_views
        snapshot_bindings = {
            str(item.get("source_binding_id", "")): dict(item)
            for item in snapshot_item.get("source_bindings", [])
            if isinstance(item, Mapping)
            and str(item.get("source_binding_id", ""))
        }
        current["source_bindings"] = [
            item
            for item in current.get("source_bindings", [])
            if snapshot_bindings.get(str(item.get("source_binding_id", "")))
            == item
        ]
        current["visible_source_binding_count"] = len(
            current["source_bindings"]
        )
        return current

    def search_resources(
        self,
        principal: AuthenticatedArtifactPrincipal,
        *,
        query: str = "",
        scope: str = "all",
        limit: int = 10,
        required_governed_scope_refs: Sequence[str] | None = None,
        separate_designs: bool = False,
        section_filter: str = "",
        scan_budget: int = 0,
    ) -> dict[str, Any]:
        effective_budget = (
            max(ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET, min(1024, int(scan_budget)))
            if int(scan_budget or 0) > 0
            else ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET
        )
        max_limit = effective_budget if int(scan_budget or 0) > 0 else 100
        page_limit = max(1, min(max_limit, int(limit)))
        clean_section_filter = str(section_filter or "").strip().casefold()
        if clean_section_filter not in {"", "documents", "designs"}:
            clean_section_filter = ""
        required_scope_refs = (
            None
            if required_governed_scope_refs is None
            else tuple(
                sorted(
                    {
                        str(item).strip()
                        for item in required_governed_scope_refs
                        if str(item).strip()
                    }
                )
            )
        )
        normalized_tokens = _artifact_search_query_terms(query)
        expanded_terms = (
            list(expand_query_terms(query, max_extra_terms=8))
            if normalized_tokens
            else []
        )
        recall_tokens = list(
            dict.fromkeys([*normalized_tokens, *expanded_terms])
        )[:ARTIFACT_SEARCH_MAX_RECALL_TERMS]
        partition_keys = _artifact_search_principal_partitions(principal)
        with closing(self._connect()) as db:
            high = int(
                db.execute(
                    "SELECT COALESCE(MAX(change_cursor),0) FROM artifact_change_feed"
                ).fetchone()[0]
            )
            if clean_section_filter:
                sections: tuple[str, ...] = (clean_section_filter,)
            elif separate_designs:
                sections = ("documents", "designs")
            else:
                sections = ("all",)
            section_budget = effective_budget // len(sections)
            section_limits = {}
            indexed_candidates = []
            for section in sections:
                recalled = self._recall_artifact_search_candidates(
                    db, recall_tokens, partition_keys,
                    empty_query=not normalized_tokens,
                    required_governed_scope_refs=required_scope_refs,
                    section=section,
                    fetch_budget=section_budget,
                )
                section_limits[section] = len(recalled) > section_budget
                indexed_candidates.extend(recalled[:section_budget])
            candidates: list[tuple[float, dict[str, Any]]] = []
            ordered_vids: list[str] = [str(indexed["canonical_view_id"]) for indexed in indexed_candidates]
            views_by_id: dict[str, sqlite3.Row] = {}
            if ordered_vids and (required_scope_refs is None or len(required_scope_refs) > 0):
                scope_clause_batch = ""
                scope_params_batch: tuple[Any, ...] = ()
                if required_scope_refs is not None:
                    scope_marks = ",".join("?" for _ in required_scope_refs)
                    scope_clause_batch = f" AND governed_scope_ref IN ({scope_marks})"
                    scope_params_batch = tuple(required_scope_refs)
                for chunk_start in range(0, len(ordered_vids), 400):
                    chunk = ordered_vids[chunk_start : chunk_start + 400]
                    v_marks = ",".join("?" for _ in chunk)
                    for v_row in db.execute(
                        f"SELECT * FROM canonical_artifact_views "
                        f"WHERE canonical_view_id IN ({v_marks}) AND lifecycle_status='active'"
                        + scope_clause_batch,
                        (*chunk, *scope_params_batch),
                    ).fetchall():
                        views_by_id[str(v_row["canonical_view_id"])] = v_row
            matched_views: list[sqlite3.Row] = [
                views_by_id[vid] for vid in ordered_vids if vid in views_by_id
            ]
            visible_view_ids = self._batch_visible_view_ids(db, matched_views, principal)
            filtered_views: list[sqlite3.Row] = []
            for view in matched_views:
                vid = str(view["canonical_view_id"])
                if vid not in visible_view_ids:
                    continue
                if scope in {"project", "workspace", "team"} and str(view["visibility"]) != "project":
                    continue
                if scope in {"personal", "private"} and (
                    str(view["visibility"]) != "private"
                    or str(view["owner_user_id"]) != principal.user_id
                ):
                    continue
                filtered_views.append(view)

            artifacts_by_id: dict[str, sqlite3.Row] = {}
            res_ids = list(dict.fromkeys(str(v["canonical_resource_id"]) for v in filtered_views))
            for chunk_start in range(0, len(res_ids), 400):
                chunk = res_ids[chunk_start : chunk_start + 400]
                r_marks = ",".join("?" for _ in chunk)
                for a_row in db.execute(
                    f"SELECT * FROM canonical_artifacts "
                    f"WHERE canonical_resource_id IN ({r_marks}) AND lifecycle_status='active'",
                    chunk,
                ).fetchall():
                    artifacts_by_id[str(a_row["canonical_resource_id"])] = a_row

            for view in filtered_views:
                row = artifacts_by_id.get(str(view["canonical_resource_id"]))
                if row is None:
                    continue
                view_manifest = json.loads(str(view["manifest_json"]))
                if (
                    view_manifest.get("artifact_role")
                    == "design_artifact_member"
                ):
                    # The cview remains addressable through the parent Note's
                    # stable member selector, but is not a standalone search
                    # result.
                    continue
                projection = self._resource_projection(
                    db,
                    row,
                    principal,
                    view,
                )
                projection["exact_selector"] = {
                    "selector_version": "exact_resource_selector.v1",
                    "plane": "artifact",
                    "resource_id": str(view["canonical_view_id"]),
                    "canonical_resource_id": str(
                        row["canonical_resource_id"]
                    ),
                    "canonical_view_id": str(view["canonical_view_id"]),
                    "canonical_record_revision": int(
                        row["canonical_record_revision"]
                    ),
                    "canonical_view_revision": int(view["view_revision"]),
                    "content_digest": str(row["full_content_digest"]),
                    "scope_ref": str(view["governed_scope_ref"]),
                }
                searchable = _artifact_searchable_text(
                    projection,
                    view_manifest,
                )
                lexical_score = sum(
                    1 for token in normalized_tokens if token in searchable
                )
                sem_score = (
                    hybrid_text_score(query, searchable)
                    if normalized_tokens
                    else 0.0
                )
                if normalized_tokens and lexical_score == 0 and sem_score < 0.30:
                    continue
                risk_flags = list(
                    dict(projection["source"])["metadata"].get(
                        "central_risk_flags",
                        [],
                    )
                )
                base_score = (
                    float(lexical_score) + (1.2 * sem_score)
                    if lexical_score > 0
                    else (2.5 * sem_score if normalized_tokens else 1.0)
                )
                score = max(
                    0.01,
                    round(base_score - risk_score_penalty(risk_flags), 4),
                )
                projection["score"] = score
                if sem_score > 0.0:
                    projection["semantic_score"] = round(sem_score, 4)
                projection["recommend_reason"] = str(
                    dict(projection["source"])["metadata"].get(
                        "central_recommend_reason",
                        "",
                    )
                    or "canonical_artifact_manifest_match"
                )
                candidates.append((score, projection))
            candidates.sort(
                key=lambda item: (
                    -item[0],
                    str(item[1].get("title", "")),
                    str(item[1].get("resource_id", "")),
                )
            )
            if separate_designs and not clean_section_filter:
                grouped = {"documents": [], "designs": []}
                for _, resource in candidates:
                    design = resource["source"]["metadata"].get("route_scope") == "design_thinking"
                    grouped["designs" if design else "documents"].append(resource)
                resources = []
                for section, rows in grouped.items():
                    section_limits[section] |= len(rows) > page_limit
                    resources.extend(rows[:page_limit])
            else:
                if clean_section_filter:
                    section_limits[clean_section_filter] |= len(candidates) > page_limit
                resources = [item[1] for item in candidates[:page_limit]]
        return {
            "status": "ok",
            "resources": resources,
            "candidate_pool_size": len(candidates),
            "candidate_scan_budget": effective_budget,
            "candidate_scanned": len(indexed_candidates),
            "truncated": any(section_limits.values()),
            **({"section_limits": section_limits} if (separate_designs or clean_section_filter) else {}),
            "index_kind": ARTIFACT_SEARCH_INDEX_KIND,
            "search_engine": "canonical_artifact_registry",
            "catalog_version": f"artifact:{high}",
            "permission_version": _principal_partition(principal),
            "rerank": {"used": False, "reason": "deterministic_artifact_manifest_search"},
        }

    def inspect_user_contributions(
        self,
        principal: AuthenticatedArtifactPrincipal,
        target_user_id: str,
        *,
        limit: int = 20,
        required_governed_scope_refs: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Return only ACL-visible compact views backed by a user's binding.

        Contribution ownership is derived from active source bindings rather
        than the canonical record's first owner.  This preserves attribution
        when multiple endpoints or users converge on one canonical Artifact.
        Candidate selection is permission-partitioned before owner filtering;
        hidden view titles and hidden-resource counts are never returned.
        """

        normalized_target = str(target_user_id).strip().casefold()
        if not normalized_target:
            raise CentralArtifactConflict("artifact_contributor_user_id_required")
        page_limit = max(1, min(50, int(limit)))
        required_scope_refs = (
            None
            if required_governed_scope_refs is None
            else tuple(
                sorted(
                    {
                        str(item).strip()
                        for item in required_governed_scope_refs
                        if str(item).strip()
                    }
                )
            )
        )
        partition_keys = _artifact_search_principal_partitions(principal)
        visible: list[dict[str, Any]] = []
        candidate_scanned = 0
        with closing(self._connect()) as db:
            high = int(
                db.execute(
                    "SELECT COALESCE(MAX(change_cursor),0) FROM artifact_change_feed"
                ).fetchone()[0]
            )
            where = [
                "binding.owner_user_id=?",
                "binding.binding_status='active'",
                "view.lifecycle_status='active'",
                "artifact.lifecycle_status='active'",
            ]
            parameters: list[Any] = [normalized_target]
            joins = [
                "JOIN canonical_artifact_bindings AS binding "
                "ON binding.canonical_resource_id=view.canonical_resource_id",
                "JOIN canonical_artifacts AS artifact "
                "ON artifact.canonical_resource_id=view.canonical_resource_id",
            ]
            if not principal.is_admin:
                if not partition_keys:
                    rows: list[sqlite3.Row] = []
                else:
                    partition_marks = ",".join("?" for _ in partition_keys)
                    joins.append(
                        "JOIN artifact_search_partitions AS partition "
                        "ON partition.canonical_view_id=view.canonical_view_id"
                    )
                    where.append(
                        f"partition.partition_key IN ({partition_marks})"
                    )
                    parameters.extend(partition_keys)
                    rows = []
            else:
                rows = []
            if required_scope_refs is not None:
                if not required_scope_refs:
                    rows = []
                    query_allowed = False
                else:
                    scope_marks = ",".join("?" for _ in required_scope_refs)
                    where.append(
                        f"view.governed_scope_ref IN ({scope_marks})"
                    )
                    parameters.extend(required_scope_refs)
                    query_allowed = True
            else:
                query_allowed = True
            if query_allowed and (principal.is_admin or partition_keys):
                rows = db.execute(
                    "SELECT DISTINCT view.* FROM canonical_artifact_views AS view "
                    + " ".join(joins)
                    + " WHERE "
                    + " AND ".join(where)
                    + " ORDER BY view.updated_at DESC, view.canonical_view_id "
                    + "LIMIT ?",
                    (*parameters, ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET + 1),
                ).fetchall()
            for view in rows[:ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET]:
                candidate_scanned += 1
                if not self._view_visible(db, view, principal):
                    continue
                record = db.execute(
                    """SELECT * FROM canonical_artifacts
                       WHERE canonical_resource_id=?
                         AND lifecycle_status='active'""",
                    (str(view["canonical_resource_id"]),),
                ).fetchone()
                if record is None:
                    continue
                projection = self._resource_projection(
                    db,
                    record,
                    principal,
                    view,
                )
                projection["contributor_user_id"] = normalized_target
                projection["contribution_relation"] = (
                    "active_source_binding_owner"
                )
                projection["exact_selector"] = {
                    "selector_version": "exact_resource_selector.v1",
                    "plane": "artifact",
                    "resource_id": str(view["canonical_view_id"]),
                    "canonical_resource_id": str(
                        record["canonical_resource_id"]
                    ),
                    "canonical_view_id": str(view["canonical_view_id"]),
                    "canonical_record_revision": int(
                        record["canonical_record_revision"]
                    ),
                    "canonical_view_revision": int(view["view_revision"]),
                    "content_digest": str(record["full_content_digest"]),
                    "scope_ref": str(view["governed_scope_ref"]),
                }
                visible.append(projection)
                if len(visible) > page_limit:
                    break
        has_more = len(visible) > page_limit
        resources = visible[:page_limit]
        return {
            "status": "ok" if resources else "not_found",
            "target_user_id": normalized_target,
            "resources": resources,
            "visible_resource_count": len(resources),
            "has_more": has_more,
            "candidate_scan_budget": ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET,
            "candidate_scanned": candidate_scanned,
            "truncated": bool(
                len(rows) > ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET
                or has_more
            ),
            "index_kind": ARTIFACT_SEARCH_INDEX_KIND,
            "source_plane": "artifact",
            "catalog_version": f"artifact:{high}",
            "permission_version": _principal_partition(principal),
            "does_not_return_raw_text": True,
        }

    def _recall_artifact_search_candidates(
        self,
        db: sqlite3.Connection,
        recall_tokens: Sequence[str],
        partition_keys: Sequence[str],
        *,
        empty_query: bool,
        required_governed_scope_refs: Sequence[str] | None = None,
        section: str = "all",
        fetch_budget: int = 0,
    ) -> list[sqlite3.Row]:
        if int(fetch_budget or 0) > 0:
            fetch_limit = int(fetch_budget) + 1
        else:
            fetch_limit = ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET // (1 if section == "all" else 2) + 1
        if not partition_keys:
            return []
        required_scope_refs = (
            None
            if required_governed_scope_refs is None
            else tuple(required_governed_scope_refs)
        )
        if required_scope_refs is not None and not required_scope_refs:
            return []
        if section != "all" and required_scope_refs is None:
            raise ValueError("web_project_scope_required")
        partition_marks = ",".join("?" for _ in partition_keys)
        scope_join = ""
        scope_clause = ""
        scope_parameters: tuple[Any, ...] = ()
        if required_scope_refs is not None:
            scope_marks = ",".join("?" for _ in required_scope_refs)
            scope_join = (
                " JOIN canonical_artifact_views AS view"
                " ON view.canonical_view_id=document.canonical_view_id"
            )
            scope_clause = (
                " AND view.lifecycle_status='active'"
                f" AND view.governed_scope_ref IN ({scope_marks})"
            )
            scope_parameters = tuple(required_scope_refs)
            if section == "designs":
                scope_clause += " AND view.route_scope='design_thinking'"
            elif section == "documents":
                scope_clause += " AND view.route_scope!='design_thinking'"
        if empty_query:
            return db.execute(
                """SELECT document.canonical_view_id, document.updated_at
                   FROM artifact_search_documents AS document
                   JOIN artifact_search_partitions AS partition
                     ON partition.canonical_view_id=document.canonical_view_id"""
                + scope_join
                + """
                   WHERE partition.partition_key IN ("""
                + partition_marks
                + ") "
                + scope_clause
                + """ GROUP BY document.canonical_view_id, document.updated_at
                   ORDER BY document.updated_at DESC,
                            document.canonical_view_id
                   LIMIT ?""",
                (*partition_keys, *scope_parameters, fetch_limit),
            ).fetchall()
        if not recall_tokens:
            return []
        # Each posting lookup is independently limited and joins the small
        # token/view vocabulary to the caller's current ACL partitions.
        # Round-robin union keeps one
        # common query term from consuming the whole recall budget while
        # ensuring the index itself never walks an unbounded match set.
        by_token = [
            db.execute(
                """SELECT posting.canonical_view_id
                   FROM artifact_search_postings AS posting
                   JOIN artifact_search_partitions AS partition
                     ON partition.canonical_view_id=posting.canonical_view_id"""
                + (
                    " JOIN canonical_artifact_views AS view"
                    " ON view.canonical_view_id=posting.canonical_view_id"
                    if required_scope_refs is not None
                    else ""
                )
                + """ WHERE posting.token=?
                   AND partition.partition_key IN ("""
                + partition_marks
                + ") "
                + scope_clause
                + """ 
                   ORDER BY posting.canonical_view_id
                   LIMIT ?""",
                (
                    token,
                    *partition_keys,
                    *(required_scope_refs or ()),
                    fetch_limit,
                ),
            ).fetchall()
            for token in recall_tokens
        ]
        recalled: list[sqlite3.Row] = []
        seen: set[str] = set()
        for offset in range(fetch_limit):
            for rows in by_token:
                if offset >= len(rows):
                    continue
                candidate = rows[offset]
                canonical_view_id = str(candidate["canonical_view_id"])
                if canonical_view_id in seen:
                    continue
                seen.add(canonical_view_id)
                recalled.append(candidate)
                if len(recalled) >= fetch_limit:
                    return recalled
        return recalled

    def _upsert_artifact_search_document(
        self,
        db: sqlite3.Connection,
        *,
        canonical_view_id: str,
        canonical_resource_id: str,
        partition_keys: Sequence[str],
        view_revision: int,
        manifest: Mapping[str, Any],
        steward_projection: Mapping[str, Any] | None = None,
        updated_at: str,
    ) -> None:
        projection = _artifact_search_projection(
            manifest,
            steward_projection,
        )
        if (
            manifest.get("route_scope") == "design_thinking"
            and manifest.get("artifact_role") == "design_artifact"
        ):
            projection["design_artifact_members"] = (
                self._design_artifact_members(
                    db,
                    canonical_view_id,
                )
            )
        searchable_text = _artifact_searchable_text(projection, manifest)
        recall_terms = sparse_search_document_terms(
            _artifact_search_recall_fields(projection, manifest),
            max_terms=ARTIFACT_SEARCH_MAX_DOCUMENT_TERMS,
        )
        db.execute(
            """INSERT INTO artifact_search_documents(
                   canonical_view_id, canonical_resource_id, view_revision,
                   searchable_text, updated_at
               ) VALUES(?,?,?,?,?)
               ON CONFLICT(canonical_view_id) DO UPDATE SET
                   canonical_resource_id=excluded.canonical_resource_id,
                   view_revision=excluded.view_revision,
                   searchable_text=excluded.searchable_text,
                   updated_at=excluded.updated_at""",
            (
                canonical_view_id,
                canonical_resource_id,
                int(view_revision),
                searchable_text,
                updated_at,
            ),
        )
        self._replace_artifact_search_terms(
            db,
            canonical_view_id=canonical_view_id,
            tokens=recall_terms,
        )
        self._replace_artifact_search_partitions(
            db,
            canonical_view_id=canonical_view_id,
            partition_keys=partition_keys,
        )

    @staticmethod
    def _delete_artifact_search_document(
        db: sqlite3.Connection,
        canonical_view_id: str,
    ) -> None:
        db.execute(
            "DELETE FROM artifact_search_documents "
            "WHERE canonical_view_id=?",
            (canonical_view_id,),
        )

    def _reconcile_design_memberships(
        self,
        db: sqlite3.Connection,
        governed_scope_ref: str,
        *,
        updated_at: str,
    ) -> set[str]:
        """Rebuild the current Design Artifact object graph for one scope.

        Child manifests own only their parent object key.  Central resolves
        that key to exactly one active top-level Design Artifact in the same
        governed scope and permission partition.  Ambiguous parents stay
        unlinked instead of being guessed.
        """

        if not governed_scope_ref:
            return set()
        previous = {
            str(row["parent_canonical_view_id"])
            for row in db.execute(
                "SELECT parent_canonical_view_id "
                "FROM artifact_design_memberships WHERE governed_scope_ref=?",
                (governed_scope_ref,),
            ).fetchall()
        }
        views = db.execute(
            """SELECT * FROM canonical_artifact_views
               WHERE route_scope='design_thinking'
                 AND governed_scope_ref=? AND lifecycle_status='active'""",
            (governed_scope_ref,),
        ).fetchall()
        parents: dict[str, list[tuple[sqlite3.Row, dict[str, Any]]]] = {}
        members: list[tuple[sqlite3.Row, dict[str, Any]]] = []
        for view in views:
            manifest = json.loads(str(view["manifest_json"]))
            role = str(manifest.get("artifact_role", ""))
            if role == "design_artifact":
                object_key = str(manifest.get("design_object_key", ""))
                if object_key:
                    parents.setdefault(object_key, []).append((view, manifest))
            elif role == "design_artifact_member":
                members.append((view, manifest))

        db.execute(
            "DELETE FROM artifact_design_memberships WHERE governed_scope_ref=?",
            (governed_scope_ref,),
        )
        current: set[str] = set()
        for member_view, member_manifest in members:
            parent_key = str(member_manifest.get("parent_object_key", ""))
            candidates = []
            for parent_view, parent_manifest in parents.get(parent_key, []):
                if (
                    str(parent_view["visibility"])
                    != str(member_view["visibility"])
                    or int(parent_manifest.get("scope_acl_version", 0) or 0)
                    != int(member_manifest.get("scope_acl_version", 0) or 0)
                    or int(
                        parent_manifest.get("scope_lifecycle_epoch", 0) or 0
                    )
                    != int(
                        member_manifest.get("scope_lifecycle_epoch", 0) or 0
                    )
                    or (
                        str(parent_view["visibility"]) == "private"
                        and str(parent_view["owner_user_id"])
                        != str(member_view["owner_user_id"])
                    )
                ):
                    continue
                candidates.append(parent_view)
            if len(candidates) != 1:
                continue
            parent_view = candidates[0]
            parent_view_id = str(parent_view["canonical_view_id"])
            db.execute(
                """INSERT INTO artifact_design_memberships(
                       parent_canonical_view_id, member_canonical_view_id,
                       governed_scope_ref, parent_object_key, updated_at)
                   VALUES(?,?,?,?,?)""",
                (
                    parent_view_id,
                    str(member_view["canonical_view_id"]),
                    governed_scope_ref,
                    parent_key,
                    updated_at,
                ),
            )
            current.add(parent_view_id)
        return previous | current

    def _design_artifact_members(
        self,
        db: sqlite3.Connection,
        parent_canonical_view_id: str,
        *,
        principal: AuthenticatedArtifactPrincipal | None = None,
    ) -> list[dict[str, Any]]:
        rows = db.execute(
            """SELECT member.*, relation.updated_at
                         AS membership_indexed_at,
                      artifact.canonical_record_revision
                         AS member_record_revision,
                      artifact.full_content_digest AS member_content_digest,
                      artifact.lifecycle_status AS member_artifact_lifecycle
               FROM artifact_design_memberships AS relation
               JOIN canonical_artifact_views AS member
                 ON member.canonical_view_id=relation.member_canonical_view_id
               JOIN canonical_artifacts AS artifact
                 ON artifact.canonical_resource_id=member.canonical_resource_id
               WHERE relation.parent_canonical_view_id=?
                 AND member.lifecycle_status='active'
                 AND artifact.lifecycle_status='active'
               ORDER BY member.canonical_view_id
               LIMIT ?""",
            (
                parent_canonical_view_id,
                DESIGN_ARTIFACT_MEMBER_RESULT_LIMIT + 1,
            ),
        ).fetchall()
        members: list[dict[str, Any]] = []
        for row in rows:
            if principal is not None and not self._view_visible(
                db, row, principal
            ):
                continue
            allowed_operations = self._design_member_grant_operations(
                db,
                row,
                principal=principal,
            )
            if not allowed_operations:
                continue
            manifest = json.loads(str(row["manifest_json"]))
            digest = str(row["member_content_digest"])
            compact = {
                "canonical_resource_id": str(row["canonical_resource_id"]),
                "canonical_view_id": str(row["canonical_view_id"]),
                "full_version_digest": digest,
                "governed_scope_ref": str(row["governed_scope_ref"]),
                "title": str(manifest.get("title", "")),
                "summary": str(
                    manifest.get("summary")
                    or manifest.get("description")
                    or ""
                ),
                "document_role": str(
                    manifest.get("document_role", "unknown")
                ),
                "lifecycle_state": str(
                    manifest.get("lifecycle_state", "unknown")
                ),
                "binding_display": safe_design_member_binding_display(
                    manifest.get("binding_display", "")
                ),
                "module_terms": [
                    str(item) for item in manifest.get("module_terms", [])
                ][:30],
                "source_observed_at": str(
                    manifest.get("source_observed_at", "")
                ),
                "central_indexed_at": str(
                    row["membership_indexed_at"]
                ),
                "allowed_read_operations": allowed_operations,
                "exact_selector": {
                    "selector_version": "exact_resource_selector.v1",
                    "plane": "artifact",
                    "resource_id": str(row["canonical_view_id"]),
                    "canonical_resource_id": str(
                        row["canonical_resource_id"]
                    ),
                    "canonical_view_id": str(row["canonical_view_id"]),
                    "canonical_record_revision": int(
                        row["member_record_revision"]
                    ),
                    "canonical_view_revision": int(row["view_revision"]),
                    "content_digest": digest,
                    "scope_ref": str(row["governed_scope_ref"]),
                },
            }
            members.append(compact)
            if len(members) >= DESIGN_ARTIFACT_MEMBER_RESULT_LIMIT:
                break
        return members

    def list_design_members_for_parent(
        self,
        principal: AuthenticatedArtifactPrincipal,
        *,
        governed_scope_ref: str,
        parent_object_key: str = "",
        parent_canonical_view_ids: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        """Return authorized child design_artifact_member views for a design card.

        Combines both explicit ``artifact_design_memberships`` edges (from any
        parent artifact view already linked to the card) and direct active
        ``design_artifact_member`` views whose ``parent_object_key`` matches the
        card's ``design_object_key`` within the same ``governed_scope_ref``.
        Every returned member is strictly checked against caller visibility and
        active exact read grants.
        """

        scope_ref = str(governed_scope_ref or "").strip()
        obj_key = str(parent_object_key or "").strip()
        parent_ids = sorted(
            {
                str(vid).strip()
                for vid in parent_canonical_view_ids
                if str(vid).strip()
            }
        )
        if not scope_ref or (not obj_key and not parent_ids):
            return []

        with closing(self._connect()) as db:
            candidate_rows: dict[str, sqlite3.Row] = {}
            if parent_ids:
                placeholders = ",".join("?" for _ in parent_ids)
                for row in db.execute(
                    f"""SELECT member.*,
                               relation.updated_at AS membership_indexed_at,
                               artifact.canonical_record_revision
                                   AS member_record_revision,
                               artifact.full_content_digest
                                   AS member_content_digest,
                               artifact.lifecycle_status
                                   AS member_artifact_lifecycle
                        FROM artifact_design_memberships AS relation
                        JOIN canonical_artifact_views AS member
                          ON member.canonical_view_id=
                             relation.member_canonical_view_id
                        JOIN canonical_artifacts AS artifact
                          ON artifact.canonical_resource_id=
                             member.canonical_resource_id
                        WHERE relation.governed_scope_ref=?
                          AND relation.parent_canonical_view_id IN ({placeholders})
                          AND member.lifecycle_status='active'
                          AND artifact.lifecycle_status='active'""",
                    (scope_ref, *parent_ids),
                ).fetchall():
                    candidate_rows[str(row["canonical_view_id"])] = row

            if obj_key:
                for row in db.execute(
                    """SELECT member.*,
                              member.updated_at AS membership_indexed_at,
                              artifact.canonical_record_revision
                                  AS member_record_revision,
                              artifact.full_content_digest
                                  AS member_content_digest,
                              artifact.lifecycle_status
                                  AS member_artifact_lifecycle
                       FROM canonical_artifact_views AS member
                       JOIN canonical_artifacts AS artifact
                         ON artifact.canonical_resource_id=
                            member.canonical_resource_id
                       WHERE member.route_scope='design_thinking'
                         AND member.governed_scope_ref=?
                         AND member.lifecycle_status='active'
                         AND artifact.lifecycle_status='active'""",
                    (scope_ref,),
                ).fetchall():
                    vid = str(row["canonical_view_id"])
                    if vid in candidate_rows:
                        continue
                    try:
                        manifest = json.loads(str(row["manifest_json"]))
                    except (TypeError, ValueError):
                        continue
                    role = str(manifest.get("artifact_role", ""))
                    if (
                        role == "design_artifact_member"
                        and str(manifest.get("parent_object_key", "")).strip()
                        == obj_key
                    ):
                        candidate_rows[vid] = row

            members: list[dict[str, Any]] = []
            for row in candidate_rows.values():
                if not self._view_visible(db, row, principal):
                    continue
                allowed_operations = self._design_member_grant_operations(
                    db,
                    row,
                    principal=principal,
                )
                if not allowed_operations:
                    continue
                manifest = json.loads(str(row["manifest_json"]))
                digest = str(row["member_content_digest"])
                members.append(
                    {
                        "canonical_resource_id": str(
                            row["canonical_resource_id"]
                        ),
                        "canonical_view_id": str(row["canonical_view_id"]),
                        "full_version_digest": digest,
                        "governed_scope_ref": str(row["governed_scope_ref"]),
                        "title": str(manifest.get("title", "")),
                        "summary": str(
                            manifest.get("summary")
                            or manifest.get("description")
                            or ""
                        ),
                        "document_role": str(
                            manifest.get("document_role", "unknown")
                        ),
                        "lifecycle_state": str(
                            manifest.get("lifecycle_state", "unknown")
                        ),
                        "binding_display": safe_design_member_binding_display(
                            manifest.get("binding_display", "")
                        ),
                        "module_terms": [
                            str(item)
                            for item in manifest.get("module_terms", [])
                        ][:30],
                        "source_observed_at": str(
                            manifest.get("source_observed_at", "")
                        ),
                        "central_indexed_at": str(
                            row["membership_indexed_at"]
                        ),
                        "allowed_read_operations": allowed_operations,
                        "exact_selector": {
                            "selector_version": "exact_resource_selector.v1",
                            "plane": "artifact",
                            "resource_id": str(row["canonical_view_id"]),
                            "canonical_resource_id": str(
                                row["canonical_resource_id"]
                            ),
                            "canonical_view_id": str(
                                row["canonical_view_id"]
                            ),
                            "canonical_record_revision": int(
                                row["member_record_revision"]
                            ),
                            "canonical_view_revision": int(
                                row["view_revision"]
                            ),
                            "content_digest": digest,
                            "scope_ref": str(row["governed_scope_ref"]),
                        },
                    }
                )
            members.sort(
                key=lambda item: (
                    str(item.get("binding_display", "")).casefold(),
                    str(item.get("title", "")).casefold(),
                    str(item.get("canonical_view_id", "")),
                )
            )
            return members[:DESIGN_ARTIFACT_MEMBER_RESULT_LIMIT]

    def _design_member_grant_operations(
        self,
        db: sqlite3.Connection,
        view: sqlite3.Row,
        *,
        principal: AuthenticatedArtifactPrincipal | None,
    ) -> list[str]:
        """Return operations backed by an installed current exact grant.

        Private owners may discover their own top-level Artifact metadata
        before an owner endpoint has acknowledged its read grant.  A member
        selector is different: disclosing it as a consumable subplan must
        guarantee that at least one current exact binding is installed.
        """

        grants = db.execute(
            """SELECT DISTINCT grant.*,
                      artifact.canonical_record_revision
                          AS current_record_revision,
                      artifact.full_content_digest AS current_content_digest
               FROM artifact_read_grants AS grant
               JOIN canonical_artifacts AS artifact
                 ON artifact.canonical_resource_id=grant.canonical_resource_id
               JOIN artifact_read_grant_bindings AS installed
                 ON installed.grant_id=grant.grant_id
               JOIN canonical_artifact_bindings AS binding
                 ON binding.source_binding_id=installed.source_binding_id
               WHERE grant.canonical_view_id=? AND grant.state='active'
                 AND artifact.lifecycle_status='active'
                 AND installed.installation_state='acknowledged'
                 AND installed.expected_source_binding_revision=
                     binding.binding_revision
                 AND installed.expected_local_record_revision=
                     binding.local_record_revision
                 AND installed.expected_full_content_digest=
                     binding.full_content_digest
                 AND installed.expected_artifact_view_revision>=1
                 AND installed.acknowledgement_json<>''
                 AND installed.owner_endpoint_id=binding.owner_endpoint_id
                 AND binding.canonical_resource_id=
                     grant.canonical_resource_id
                 AND binding.binding_status='active'
                 AND binding.full_content_digest=grant.full_content_digest""",
            (str(view["canonical_view_id"]),),
        ).fetchall()
        operations: set[str] = set()
        for grant in grants:
            if (
                int(grant["canonical_view_revision"])
                != int(view["view_revision"])
                or int(grant["canonical_record_revision"])
                != int(grant["current_record_revision"])
                or str(grant["full_content_digest"])
                != str(grant["current_content_digest"])
            ):
                continue
            if principal is not None and not principal.is_admin:
                scope_ref = str(grant["scope_ref"])
                principals = {
                    str(item)
                    for item in json.loads(str(grant["principals_json"]))
                }
                if (
                    principal.user_id not in principals
                    and scope_ref not in principal.scope_grants
                ):
                    continue
                if (
                    int(
                        principal.scope_acl_versions.get(scope_ref, 0)
                        or 0
                    )
                    != int(grant["acl_version"])
                    or int(
                        principal.scope_lifecycle_epochs.get(
                            scope_ref, 0
                        )
                        or 0
                    )
                    != int(grant["scope_lifecycle_epoch"])
                ):
                    continue
            operations.update(
                str(item)
                for item in json.loads(str(grant["operations_json"]))
                if str(item) in READ_OPERATIONS
            )
        return sorted(operations)

    def _visible_design_artifact_member_count(
        self,
        db: sqlite3.Connection,
        parent_canonical_view_id: str,
        principal: AuthenticatedArtifactPrincipal,
    ) -> int:
        rows = db.execute(
            """SELECT member.*
               FROM artifact_design_memberships AS relation
               JOIN canonical_artifact_views AS member
                 ON member.canonical_view_id=relation.member_canonical_view_id
               JOIN canonical_artifacts AS artifact
                 ON artifact.canonical_resource_id=member.canonical_resource_id
               WHERE relation.parent_canonical_view_id=?
                 AND member.lifecycle_status='active'
                 AND artifact.lifecycle_status='active'""",
            (parent_canonical_view_id,),
        ).fetchall()
        return sum(
            1
            for row in rows
            if self._view_visible(db, row, principal)
            and self._design_member_grant_operations(
                db, row, principal=principal
            )
        )

    def _refresh_design_parent_search_documents(
        self,
        db: sqlite3.Connection,
        parent_canonical_view_ids: Sequence[str],
        *,
        updated_at: str,
    ) -> None:
        for parent_view_id in sorted(set(parent_canonical_view_ids)):
            view = db.execute(
                """SELECT * FROM canonical_artifact_views
                   WHERE canonical_view_id=? AND lifecycle_status='active'""",
                (parent_view_id,),
            ).fetchone()
            if view is None:
                continue
            manifest = json.loads(str(view["manifest_json"]))
            if (
                manifest.get("route_scope") != "design_thinking"
                or manifest.get("artifact_role") != "design_artifact"
            ):
                continue
            steward_row = db.execute(
                """SELECT projection_json FROM artifact_steward_projections
                   WHERE canonical_view_id=? AND source_view_revision=?""",
                (parent_view_id, int(view["view_revision"])),
            ).fetchone()
            steward = (
                json.loads(str(steward_row["projection_json"]))
                if steward_row is not None
                else None
            )
            self._upsert_artifact_search_document(
                db,
                canonical_view_id=parent_view_id,
                canonical_resource_id=str(view["canonical_resource_id"]),
                partition_keys=self._artifact_view_partition_keys(db, view),
                view_revision=int(view["view_revision"]),
                manifest=manifest,
                steward_projection=steward,
                updated_at=updated_at,
            )

    @staticmethod
    def _design_parent_search_targets(
        db: sqlite3.Connection,
        canonical_view_id: str,
    ) -> set[str]:
        targets = {
            str(row["parent_canonical_view_id"])
            for row in db.execute(
                """SELECT parent_canonical_view_id
                   FROM artifact_design_memberships
                   WHERE member_canonical_view_id=?""",
                (canonical_view_id,),
            ).fetchall()
        }
        view = db.execute(
            "SELECT manifest_json FROM canonical_artifact_views "
            "WHERE canonical_view_id=?",
            (canonical_view_id,),
        ).fetchone()
        if view is not None:
            manifest = json.loads(str(view["manifest_json"]))
            if (
                manifest.get("route_scope") == "design_thinking"
                and manifest.get("artifact_role") == "design_artifact"
            ):
                targets.add(canonical_view_id)
        return targets

    def _enqueue_artifact_steward_job(
        self,
        db: sqlite3.Connection,
        *,
        canonical_view_id: str,
        canonical_resource_id: str,
        source_view_revision: int,
        manifest: Mapping[str, Any],
        updated_at: str,
    ) -> str:
        job_id = "artifact_steward_" + sha256_text(
            f"{canonical_view_id}:{int(source_view_revision)}"
        ).removeprefix("sha256:")[:32]
        db.execute(
            """INSERT INTO artifact_steward_jobs(
                   job_id, canonical_view_id, canonical_resource_id,
                   source_view_revision, input_manifest_json, state,
                   created_at, updated_at)
               VALUES(?,?,?,?,?,'pending',?,?)
               ON CONFLICT(canonical_view_id, source_view_revision)
               DO NOTHING""",
            (
                job_id,
                canonical_view_id,
                canonical_resource_id,
                int(source_view_revision),
                _canonical_json(dict(manifest)),
                updated_at,
                updated_at,
            ),
        )
        return job_id

    def _artifact_view_partition_keys(
        self,
        db: sqlite3.Connection,
        view: sqlite3.Row,
    ) -> list[str]:
        partitions: set[str] = set()
        if (
            str(view["visibility"]) == "private"
            and str(view["owner_user_id"])
        ):
            partitions.add(f"owner:{view['owner_user_id']}")
        artifact = db.execute(
            """SELECT canonical_record_revision, full_content_digest
               FROM canonical_artifacts WHERE canonical_resource_id=?""",
            (str(view["canonical_resource_id"]),),
        ).fetchone()
        if artifact is None:
            return []
        grants = db.execute(
            """SELECT DISTINCT grant.scope_ref, grant.acl_version,
                              grant.scope_lifecycle_epoch
               FROM artifact_read_grants AS grant
               JOIN artifact_read_grant_bindings AS installed
                 ON installed.grant_id=grant.grant_id
               JOIN canonical_artifact_bindings AS binding
                 ON binding.source_binding_id=installed.source_binding_id
               WHERE grant.canonical_view_id=? AND grant.state='active'
                 AND grant.canonical_view_revision=?
                 AND grant.canonical_record_revision=?
                 AND grant.full_content_digest=? AND grant.scope_ref<>''
                 AND installed.installation_state='acknowledged'
                 AND installed.expected_source_binding_revision=
                     binding.binding_revision
                 AND installed.expected_local_record_revision=
                     binding.local_record_revision
                 AND installed.expected_full_content_digest=
                     binding.full_content_digest
                 AND installed.expected_artifact_view_revision>=1
                 AND installed.acknowledgement_json<>''
                 AND installed.owner_endpoint_id=binding.owner_endpoint_id
                 AND binding.canonical_resource_id=?
                 AND binding.binding_status='active'
                 AND binding.full_content_digest=?""",
            (
                str(view["canonical_view_id"]),
                int(view["view_revision"]),
                int(artifact["canonical_record_revision"]),
                str(artifact["full_content_digest"]),
                str(view["canonical_resource_id"]),
                str(artifact["full_content_digest"]),
            ),
        ).fetchall()
        partitions.update(
            _artifact_scope_partition(
                str(row["scope_ref"]),
                int(row["acl_version"]),
                int(row["scope_lifecycle_epoch"]),
            )
            for row in grants
            if str(row["scope_ref"])
            and int(row["acl_version"]) > 0
            and int(row["scope_lifecycle_epoch"]) > 0
        )
        return sorted(partitions)

    def _artifact_steward_candidates(
        self,
        db: sqlite3.Connection,
        view: sqlite3.Row,
    ) -> list[dict[str, Any]]:
        if str(view["visibility"]) == "private":
            where = "candidate.visibility='private' AND candidate.owner_user_id=?"
            parameters: tuple[Any, ...] = (str(view["owner_user_id"]),)
        else:
            where = "candidate.visibility='project' AND candidate.governed_scope_ref=?"
            parameters = (str(view["governed_scope_ref"]),)
        source = json.loads(str(view["manifest_json"]))
        title = str(source.get("title") or "").strip()
        digest = str(source.get("full_content_digest") or "")
        rows = db.execute(
            """SELECT candidate.*
               FROM canonical_artifact_views AS candidate
               WHERE candidate.lifecycle_status='active'
                 AND candidate.canonical_view_id<>? AND """
            + where
            + """ AND candidate.route_scope=?
                  AND ((?<>'' AND json_extract(candidate.manifest_json,'$.full_content_digest')=?)
                    OR (?<>'' AND trim(json_extract(candidate.manifest_json,'$.title'))=? COLLATE NOCASE))
                  ORDER BY candidate.canonical_view_id LIMIT ?""",
            (
                str(view["canonical_view_id"]),
                *parameters,
                str(view["route_scope"]), digest, digest, title, title,
                ARTIFACT_STEWARD_MAX_CANDIDATES,
            ),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for candidate in rows:
            manifest = json.loads(str(candidate["manifest_json"]))
            current_projection = db.execute(
                """SELECT projection_json
                   FROM artifact_steward_projections
                   WHERE canonical_view_id=? AND source_view_revision=?""",
                (
                    str(candidate["canonical_view_id"]),
                    int(candidate["view_revision"]),
                ),
            ).fetchone()
            governed = (
                json.loads(str(current_projection["projection_json"]))
                if current_projection is not None
                else {}
            )
            result.append(
                {
                    "resource_id": str(candidate["canonical_view_id"]),
                    "canonical_resource_id": str(
                        candidate["canonical_resource_id"]
                    ),
                    "route_scope": str(candidate["route_scope"]),
                    "resource_type": str(
                        manifest.get("resource_type", "artifact")
                    ),
                    "title": str(manifest.get("title", "")),
                    "summary": str(governed.get("summary") or manifest.get("description")
                                   or manifest.get("summary") or "")[:240],
                    "tags": list(governed.get("tags", []))[:6],
                }
            )
        return result

    @staticmethod
    def _artifact_steward_payload(
        canonical_view_id: str,
        canonical_resource_id: str,
        source_view_revision: int,
        manifest: Mapping[str, Any],
        candidates: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        projection = _artifact_search_projection(manifest)
        resource = {
            "resource_id": canonical_view_id,
            "canonical_resource_id": canonical_resource_id,
            "source_view_revision": int(source_view_revision),
            "route_scope": str(manifest.get("route_scope", "")),
            "resource_type": str(manifest.get("resource_type", "artifact")),
            "title": str(projection["title"]),
            "description": str(projection["description"]),
            "content_index": dict(projection["content_index"]),
        }
        resource["manifest"] = {
            key: value for key, value in manifest.items()
            if key not in resource or resource[key] != value
        }
        if resource["description"] == resource["content_index"].get("summary"):
            resource.pop("description")
        return {
            "resource": resource,
            "existing_resources": [dict(item) for item in candidates],
            "engineering_boundaries": {
                "raw_source_text_is_not_available": True,
                "identity_and_acl_are_immutable": True,
                "directory_class_is_projection_only": True,
                "allowed_view_routes": [
                    "projects",
                    "users",
                    "capabilities",
                ],
                "duplicate_hints_must_reference_existing_resources": True,
            },
        }

    def _write_artifact_steward_actions(
        self,
        db: sqlite3.Connection,
        job: sqlite3.Row,
        projection: Mapping[str, Any],
        created_at: str,
    ) -> None:
        actions: list[tuple[str, str, str, dict[str, Any]]] = [
            (
                "classification",
                str(projection.get("reason", "")),
                "normal",
                dict(projection),
            )
        ]
        if projection.get("risk_flags"):
            actions.append(
                (
                    "risk_hint",
                    "Central Steward LLM 输出风险提示。",
                    "high",
                    {"risk_flags": list(projection["risk_flags"])},
                )
            )
        duplicate_hint = projection.get("duplicate_hint")
        if isinstance(duplicate_hint, Mapping) and duplicate_hint:
            actions.append(
                (
                    "duplicate_hint",
                    str(duplicate_hint.get("reason", "")),
                    "normal",
                    dict(duplicate_hint),
                )
            )
        for action in projection.get("maintenance_actions", []):
            if not isinstance(action, Mapping):
                continue
            actions.append(
                (
                    "maintenance:" + str(action.get("action_type", "review")),
                    str(action.get("reason", "")),
                    str(action.get("priority", "normal")),
                    dict(action),
                )
            )
        for index, (action_type, reason, priority, payload) in enumerate(actions):
            material = (
                f"{job['job_id']}:{index}:{action_type}:"
                + _canonical_json(payload)
            )
            action_id = "sact_" + sha256_text(material).removeprefix(
                "sha256:"
            )[:32]
            db.execute(
                """INSERT OR IGNORE INTO artifact_steward_actions(
                       action_id, canonical_view_id, canonical_resource_id,
                       source_view_revision, action_type, reason, priority,
                       payload_json, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    action_id,
                    str(job["canonical_view_id"]),
                    str(job["canonical_resource_id"]),
                    int(job["source_view_revision"]),
                    action_type,
                    reason[:1000],
                    priority if priority in {"low", "normal", "high"} else "normal",
                    _canonical_json(payload),
                    created_at,
                ),
            )

    @staticmethod
    def _steward_job_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "job_id": str(row["job_id"]),
            "canonical_view_id": str(row["canonical_view_id"]),
            "canonical_resource_id": str(row["canonical_resource_id"]),
            "source_view_revision": int(row["source_view_revision"]),
            "state": str(row["state"]),
            "attempts": int(row["attempts"]),
            "retry_after_epoch": float(row["retry_after_epoch"]),
            "last_error": str(row["last_error"]),
            "result_reason": str(row["result_reason"]),
            "updated_at": str(row["updated_at"]),
            "completed_at": str(row["completed_at"]),
        }

    def _replace_artifact_search_partitions(
        self,
        db: sqlite3.Connection,
        *,
        canonical_view_id: str,
        partition_keys: Sequence[str],
    ) -> None:
        normalized_partitions = sorted(
            {
                str(partition_key).strip()
                for partition_key in partition_keys
                if str(partition_key).strip()
            }
        )
        db.execute(
            "DELETE FROM artifact_search_partitions WHERE canonical_view_id=?",
            (canonical_view_id,),
        )
        if not normalized_partitions:
            return
        db.executemany(
            """INSERT INTO artifact_search_partitions(
                   canonical_view_id, partition_key)
               VALUES(?,?)""",
            (
                (canonical_view_id, partition_key)
                for partition_key in normalized_partitions
            ),
        )

    @staticmethod
    def _replace_artifact_search_terms(
        db: sqlite3.Connection,
        *,
        canonical_view_id: str,
        tokens: Sequence[str],
    ) -> None:
        db.execute(
            "DELETE FROM artifact_search_postings WHERE canonical_view_id=?",
            (canonical_view_id,),
        )
        db.executemany(
            """INSERT INTO artifact_search_postings(
                   token, canonical_view_id)
               VALUES(?,?)""",
            (
                (str(token), canonical_view_id)
                for token in dict.fromkeys(tokens)
                if str(token)
            ),
        )

    def _refresh_artifact_search_partitions(
        self,
        db: sqlite3.Connection,
        canonical_view_id: str,
    ) -> None:
        row = db.execute(
            """SELECT view.canonical_view_id,
                      view.canonical_resource_id, view.route_scope,
                      view.visibility, view.owner_user_id,
                      view.governed_scope_ref, view.view_revision,
                      artifact.canonical_record_revision,
                      artifact.full_content_digest
               FROM canonical_artifact_views AS view
               JOIN canonical_artifacts AS artifact
                 ON artifact.canonical_resource_id=view.canonical_resource_id
               JOIN artifact_search_documents AS document
                 ON document.canonical_view_id=view.canonical_view_id
               WHERE view.canonical_view_id=?
                 AND view.lifecycle_status='active'
                 AND artifact.lifecycle_status='active'""",
            (canonical_view_id,),
        ).fetchone()
        if row is None:
            return
        partitions = self._artifact_view_partition_keys(db, row)
        if not partitions:
            db.execute(
                "DELETE FROM artifact_search_partitions "
                "WHERE canonical_view_id=?",
                (canonical_view_id,),
            )
            return
        self._replace_artifact_search_partitions(
            db,
            canonical_view_id=canonical_view_id,
            partition_keys=partitions,
        )

    def get_visible_resource(
        self,
        canonical_resource_id: str,
        principal: AuthenticatedArtifactPrincipal,
        canonical_view_id: str = "",
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            selector_view = None
            base_id = canonical_resource_id
            if str(canonical_resource_id).startswith("cview_"):
                selector_view = db.execute(
                    """SELECT * FROM canonical_artifact_views
                       WHERE canonical_view_id=?""",
                    (canonical_resource_id,),
                ).fetchone()
                if selector_view is None:
                    return None
                base_id = str(selector_view["canonical_resource_id"])
            row = db.execute(
                "SELECT * FROM canonical_artifacts WHERE canonical_resource_id=?",
                (base_id,),
            ).fetchone()
            if row is None or str(row["lifecycle_status"]) != "active":
                return None
            views = self._visible_views(
                db,
                base_id,
                principal,
            )
            if selector_view is not None:
                canonical_view_id = str(
                    selector_view["canonical_view_id"]
                )
            if canonical_view_id:
                views = [
                    item
                    for item in views
                    if str(item["canonical_view_id"])
                    == canonical_view_id
                ]
            if len(views) != 1:
                return None
            return self._resource_projection(db, row, principal, views[0])

    def resolve_generated_design_member(
        self,
        principal: AuthenticatedArtifactPrincipal,
        *,
        origin_endpoint_id: str,
        local_artifact_id: str,
        artifact_view_id: str,
        full_version_digest: str,
        governed_scope_ref: str,
    ) -> dict[str, Any]:
        """Resolve one local Design member ref to its exact canonical cview.

        A Generated Proposal may race its own Artifact command.  Absence of
        the exact binding is therefore reported as a distinct deferred state;
        callers keep the immutable Proposal retryable instead of accepting an
        unverified path/digest hint or depending on Route 1 publication.
        """

        if not (
            origin_endpoint_id
            and local_artifact_id.startswith("lart_")
            and artifact_view_id.startswith("aview_")
            and re.fullmatch(r"sha256:[0-9a-f]{64}", full_version_digest)
            and governed_scope_ref
        ):
            raise CentralArtifactConflict(
                "design_artifact_member_exact_ref_required"
            )
        expected_view_id = "aview_" + sha256_text(
            f"{local_artifact_id}:design_thinking:{governed_scope_ref}"
        ).removeprefix("sha256:")[:32]
        if artifact_view_id != expected_view_id:
            raise CentralArtifactConflict(
                "design_artifact_member_governed_view_mismatch"
            )
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT binding.canonical_resource_id,
                          binding.full_content_digest,
                          installed.artifact_view_id,
                          grant.canonical_view_id,
                          grant.route_scope AS grant_route_scope,
                          grant.scope_ref AS grant_scope_ref,
                          view.governed_scope_ref,
                          view.route_scope,
                          view.lifecycle_status AS view_lifecycle_status,
                          view.manifest_json,
                          artifact.lifecycle_status AS artifact_lifecycle_status
                   FROM canonical_artifact_bindings AS binding
                   JOIN artifact_read_grant_bindings AS installed
                     ON installed.source_binding_id=binding.source_binding_id
                   JOIN artifact_read_grants AS grant
                     ON grant.grant_id=installed.grant_id
                   JOIN canonical_artifact_views AS view
                     ON view.canonical_view_id=grant.canonical_view_id
                   JOIN canonical_artifacts AS artifact
                     ON artifact.canonical_resource_id=binding.canonical_resource_id
                   WHERE binding.owner_user_id=?
                     AND binding.owner_endpoint_id=?
                     AND binding.local_artifact_id=?
                     AND installed.artifact_view_id=?
                     AND binding.binding_status='active'
                     AND grant.state='active'
                     AND grant.route_scope='design_thinking'
                     AND grant.scope_ref=?
                     AND view.route_scope='design_thinking'
                     AND view.governed_scope_ref=?
                   ORDER BY view.view_revision DESC""",
                (
                    principal.user_id,
                    origin_endpoint_id,
                    local_artifact_id,
                    artifact_view_id,
                    governed_scope_ref,
                    governed_scope_ref,
                ),
            ).fetchall()
            exact = [
                row
                for row in rows
                if str(row["full_content_digest"])
                == full_version_digest
                and str(row["view_lifecycle_status"]) == "active"
                and str(row["artifact_lifecycle_status"]) == "active"
            ]
            if len(exact) != 1:
                raise CentralArtifactConflict(
                    "design_artifact_member_binding_deferred"
                )
            row = exact[0]
            view = db.execute(
                "SELECT * FROM canonical_artifact_views "
                "WHERE canonical_view_id=?",
                (str(row["canonical_view_id"]),),
            ).fetchone()
            if view is None or not self._view_visible(db, view, principal):
                raise CentralArtifactPermissionDenied(
                    "design_artifact_member_scope_not_authorized"
                )
            manifest = json.loads(str(row["manifest_json"]))
            return {
                "artifact_ref": {
                    "identity_kind": "canonical_artifact",
                    "artifact_id": str(row["canonical_resource_id"]),
                    "artifact_view_id": str(row["canonical_view_id"]),
                },
                "full_version_digest": full_version_digest,
                "governed_scope_ref": governed_scope_ref,
                "binding_display": safe_design_member_binding_display(
                    manifest.get("binding_display", "")
                ),
                "title": str(manifest.get("title", "")),
                "document_role": str(
                    manifest.get("document_role", "unknown")
                ),
                "module_terms": [
                    str(item) for item in manifest.get("module_terms", [])
                ],
            }

    def get_exact_record(
        self,
        canonical_resource_id: str,
        principal: AuthenticatedArtifactPrincipal,
    ) -> dict[str, Any] | None:
        """Return one exact canonical Artifact record without locator or content."""

        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM canonical_artifacts WHERE canonical_resource_id=?",
                (canonical_resource_id,),
            ).fetchone()
            if row is None or str(row["lifecycle_status"]) != "active":
                return None
            if not self._visible_views(
                db,
                canonical_resource_id,
                principal,
            ):
                return None
            return self._canonical_record(db, row, principal)

    def search_meta(self, principal: AuthenticatedArtifactPrincipal) -> dict[str, Any]:
        with closing(self._connect()) as db:
            high = int(
                db.execute(
                    "SELECT COALESCE(MAX(change_cursor),0) FROM artifact_change_feed"
                ).fetchone()[0]
            )
        return {
            "status": "ok",
            "reason": "",
            "retryable": False,
            "catalog_version": f"artifact:{high}",
            "permission_version": _principal_partition(principal),
            "index_kind": ARTIFACT_SEARCH_INDEX_KIND,
        }

    def select_read_binding(
        self,
        canonical_view_id: str,
        principal: AuthenticatedArtifactPrincipal,
        operation: str,
        expected_full_content_digest: str,
        acl_version: str = "",
        *,
        expected_canonical_view_revision: int,
    ) -> CentralReadDecision:
        if not acl_version:
            return CentralReadDecision(False, "artifact_read_acl_version_required")
        if not expected_full_content_digest:
            return CentralReadDecision(False, "artifact_expected_digest_required")
        return self._select_read_binding(
            canonical_view_id,
            principal,
            operation,
            expected_full_content_digest=expected_full_content_digest,
            expected_record_revision=0,
            expected_canonical_view_revision=expected_canonical_view_revision,
            required_acl_version=acl_version,
        )

    def select_current_read_binding(
        self,
        canonical_view_id: str,
        principal: AuthenticatedArtifactPrincipal,
        operation: str,
        *,
        expected_full_content_digest: str = "",
        expected_record_revision: int = 0,
        expected_canonical_view_revision: int,
    ) -> CentralReadDecision:
        return self._select_read_binding(
            canonical_view_id,
            principal,
            operation,
            expected_full_content_digest=expected_full_content_digest,
            expected_record_revision=expected_record_revision,
            expected_canonical_view_revision=expected_canonical_view_revision,
            required_acl_version="",
        )

    def _select_read_binding(
        self,
        canonical_view_id: str,
        principal: AuthenticatedArtifactPrincipal,
        operation: str,
        *,
        expected_full_content_digest: str,
        expected_record_revision: int,
        expected_canonical_view_revision: int,
        required_acl_version: str,
    ) -> CentralReadDecision:
        if operation not in READ_OPERATIONS:
            return CentralReadDecision(False, "artifact_read_operation_invalid")
        with closing(self._connect()) as db:
            if not str(canonical_view_id).startswith("cview_"):
                return CentralReadDecision(
                    False,
                    "artifact_exact_canonical_view_required",
                )
            selected_view = db.execute(
                """SELECT * FROM canonical_artifact_views
                   WHERE canonical_view_id=? AND lifecycle_status='active'""",
                (canonical_view_id,),
            ).fetchone()
            if selected_view is None:
                return CentralReadDecision(False, "artifact_view_not_active")
            if not self._view_visible(db, selected_view, principal):
                return CentralReadDecision(
                    False,
                    "artifact_view_discovery_not_granted",
                )
            steward_row = db.execute(
                """SELECT projection_json
                   FROM artifact_steward_projections
                   WHERE canonical_view_id=? AND source_view_revision=?""",
                (
                    canonical_view_id,
                    int(selected_view["view_revision"]),
                ),
            ).fetchone()
            steward_projection = (
                json.loads(str(steward_row["projection_json"]))
                if steward_row is not None
                else {}
            )
            risk_flags = [
                str(item)
                for item in steward_projection.get("risk_flags", [])
            ]
            if (
                operation in {"full_text", "line_range"}
                and blocks_full_read_for_risks(risk_flags)
            ):
                return CentralReadDecision(
                    False,
                    "artifact_read_blocked_by_central_risk:"
                    + ",".join(risk_flags),
                )
            base_id = str(selected_view["canonical_resource_id"])
            selected_view_revision = int(selected_view["view_revision"])
            if (
                int(expected_canonical_view_revision) < 1
                or int(expected_canonical_view_revision)
                != selected_view_revision
            ):
                return CentralReadDecision(
                    False,
                    "artifact_expected_view_revision_stale",
                )
            record = db.execute(
                "SELECT * FROM canonical_artifacts WHERE canonical_resource_id=?",
                (base_id,),
            ).fetchone()
            if record is None or str(record["lifecycle_status"]) != "active":
                return CentralReadDecision(False, "artifact_not_active")
            current_digest = str(record["full_content_digest"])
            current_revision = int(record["canonical_record_revision"])
            if expected_full_content_digest and expected_full_content_digest != current_digest:
                return CentralReadDecision(False, "artifact_expected_digest_stale")
            if expected_record_revision and expected_record_revision != current_revision:
                return CentralReadDecision(False, "artifact_expected_revision_stale")
            digest = current_digest
            rows = db.execute(
                """SELECT binding.*, grant.grant_id, grant.scope_ref AS grant_scope_ref,
                       grant.acl_version AS grant_acl_version,
                       grant.scope_lifecycle_epoch AS grant_scope_lifecycle_epoch,
                       grant.operations_json, grant.principals_json,
                       grant.grant_revision, grant.canonical_record_revision AS grant_canonical_revision,
                       grant.canonical_view_revision AS grant_canonical_view_revision,
                       grant.route_scope AS grant_route_scope,
                       grant.full_content_digest AS grant_full_content_digest,
                        installed.artifact_view_id,
                        installed.expected_artifact_view_revision,
                        installed.installation_state,
                        installed.directive_digest,
                        installed.acknowledgement_json
                    FROM canonical_artifact_bindings binding
                    JOIN artifact_read_grant_bindings installed
                      ON installed.source_binding_id=binding.source_binding_id
                    JOIN artifact_read_grants grant ON grant.grant_id=installed.grant_id
                    WHERE binding.canonical_resource_id=?
                      AND grant.canonical_view_id=?
                      AND binding.binding_status='active'
                      AND binding.full_content_digest=?
                      AND grant.state='active'
                      AND installed.installation_state='acknowledged'
                    ORDER BY (binding.endpoint_status='online') DESC,
                      binding.updated_at DESC, binding.source_binding_id""",
                (
                    base_id,
                    str(selected_view["canonical_view_id"]),
                    digest,
                ),
            ).fetchall()
            authorized_offline = False
            for row in rows:
                if (
                    int(row["grant_canonical_revision"]) != current_revision
                    or int(row["grant_canonical_view_revision"])
                    != selected_view_revision
                    or str(row["grant_route_scope"])
                    != str(selected_view["route_scope"])
                    or int(row["expected_artifact_view_revision"]) < 1
                    or str(row["grant_full_content_digest"]) != digest
                ):
                    continue
                operations = set(
                    str(item)
                    for item in json.loads(str(row["operations_json"]))
                )
                try:
                    acknowledgement = json.loads(
                        str(row["acknowledgement_json"])
                    )
                    local_effect = dict(
                        acknowledgement.get("local_effect", {})
                    )
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                expected_exact_ack = {
                    "canonical_resource_id": base_id,
                    "canonical_view_id": str(
                        selected_view["canonical_view_id"]
                    ),
                    "canonical_view_revision": selected_view_revision,
                    "artifact_view_id": str(row["artifact_view_id"]),
                    "artifact_view_revision": int(
                        row["expected_artifact_view_revision"]
                    ),
                    "route_scope": str(selected_view["route_scope"]),
                    "governed_scope_ref": str(
                        selected_view["governed_scope_ref"]
                    ),
                }
                if (
                    str(acknowledgement.get("effect", "")) != "installed"
                    or str(acknowledgement.get("grant_id", ""))
                    != str(row["grant_id"])
                    or int(
                        acknowledgement.get("grant_revision", 0) or 0
                    )
                    != int(row["grant_revision"])
                    or str(
                        acknowledgement.get("source_binding_id", "")
                    )
                    != str(row["source_binding_id"])
                    or str(
                        acknowledgement.get("directive_digest", "")
                    )
                    != str(row["directive_digest"])
                    or any(
                        acknowledgement.get(key) != value
                        for key, value in expected_exact_ack.items()
                    )
                ):
                    continue
                expected_local_proof = {
                    "grant_id": str(row["grant_id"]),
                    "grant_revision": int(row["grant_revision"]),
                    **expected_exact_ack,
                    "source_binding_id": str(row["source_binding_id"]),
                    "source_binding_revision": int(row["binding_revision"]),
                    "local_artifact_id": str(row["local_artifact_id"]),
                    "local_binding_id": str(row["local_binding_id"]),
                    "local_record_revision": int(
                        row["local_record_revision"]
                    ),
                    "full_content_digest": str(row["full_content_digest"]),
                    "scope_ref": str(row["grant_scope_ref"]),
                    "acl_version": int(row["grant_acl_version"]),
                    "scope_lifecycle_epoch": int(
                        row["grant_scope_lifecycle_epoch"]
                    ),
                    "operations": sorted(operations),
                    "directive_digest": str(row["directive_digest"]),
                }
                if (
                    any(
                        local_effect.get(key) != value
                        for key, value in expected_local_proof.items()
                    )
                    or str(local_effect.get("installation_state", ""))
                    not in {"prepared", "active"}
                    or str(
                        local_effect.get("installation_proof_digest", "")
                    )
                    != artifact_read_installation_proof_digest(local_effect)
                ):
                    continue
                allowed_principals = set(
                    str(item)
                    for item in json.loads(str(row["principals_json"]))
                )
                governed_scope_ref = str(
                    selected_view["governed_scope_ref"]
                )
                grant_scope_ref = str(row["grant_scope_ref"])
                if operation not in operations:
                    continue
                grant_acl = str(row["grant_acl_version"])
                if required_acl_version and grant_acl != required_acl_version:
                    continue
                if (
                    principal.user_id not in allowed_principals
                    and grant_scope_ref not in principal.scope_grants
                    and not principal.is_admin
                ):
                    continue
                if not governed_scope_ref or not grant_scope_ref:
                    continue
                current_acl = int(
                    principal.scope_acl_versions.get(grant_scope_ref, 0)
                    or 0
                )
                current_lifecycle = int(
                    principal.scope_lifecycle_epochs.get(
                        grant_scope_ref, 0
                    )
                    or 0
                )
                if not principal.is_admin and (
                    current_acl < 1 or grant_acl != str(current_acl)
                ):
                    continue
                if not principal.is_admin and (
                    current_lifecycle < 1
                    or int(row["grant_scope_lifecycle_epoch"])
                    != current_lifecycle
                ):
                    continue
                if str(row["endpoint_status"]) != "online":
                    authorized_offline = True
                    continue
                return CentralReadDecision(
                    allowed=True,
                    reason="allowed",
                    source_binding_id=str(row["source_binding_id"]),
                    owner_user_id=str(row["owner_user_id"]),
                    owner_endpoint_id=str(row["owner_endpoint_id"]),
                    full_content_digest=str(row["full_content_digest"]),
                    local_artifact_id=str(row["local_artifact_id"]),
                    local_binding_id=str(row["local_binding_id"]),
                    local_record_revision=int(row["local_record_revision"]),
                    source_binding_revision=int(row["binding_revision"]),
                    governed_scope_ref=governed_scope_ref,
                    grant_scope_ref=grant_scope_ref,
                    acl_version=grant_acl,
                    canonical_record_revision=current_revision,
                    scope_lifecycle_epoch=int(
                        row["grant_scope_lifecycle_epoch"]
                    ),
                    grant_id=str(row["grant_id"]),
                    grant_revision=int(row["grant_revision"]),
                    canonical_view_id=str(selected_view["canonical_view_id"]),
                    canonical_view_revision=selected_view_revision,
                    artifact_view_id=str(row["artifact_view_id"]),
                    artifact_view_revision=int(
                        row["expected_artifact_view_revision"]
                    ),
                    route_scope=str(selected_view["route_scope"]),
                    canonical_resource_id=base_id,
                )
            if authorized_offline:
                return CentralReadDecision(False, "artifact_owner_endpoint_offline")
            return CentralReadDecision(False, "artifact_read_through_grant_missing")

    def set_endpoint_status(
        self,
        source_binding_id: str,
        status: str,
        principal: AuthenticatedArtifactPrincipal,
    ) -> None:
        if status not in {"online", "offline"}:
            raise CentralArtifactConflict("artifact_endpoint_status_invalid")
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM canonical_artifact_bindings WHERE source_binding_id=?",
                (source_binding_id,),
            ).fetchone()
            if row is None:
                raise CentralArtifactConflict("artifact_source_binding_not_found")
            if not principal.is_admin and (
                str(row["owner_user_id"]) != principal.user_id or str(row["owner_endpoint_id"]) != principal.endpoint_id
            ):
                raise CentralArtifactPermissionDenied("artifact_source_binding_owner_required")
            db.execute(
                "UPDATE canonical_artifact_bindings SET endpoint_status=?, updated_at=? WHERE source_binding_id=?",
                (status, now_iso(), source_binding_id),
            )

    def list_read_grants(
        self,
        canonical_resource_id: str,
        principal: AuthenticatedArtifactPrincipal,
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            record = db.execute(
                "SELECT * FROM canonical_artifacts WHERE canonical_resource_id=?",
                (canonical_resource_id,),
            ).fetchone()
            if record is None:
                return []
            if not principal.is_admin and str(record["owner_user_id"]) != principal.user_id:
                raise CentralArtifactPermissionDenied("artifact_owner_required")
            rows = db.execute(
                """SELECT * FROM artifact_read_grants
                   WHERE canonical_resource_id=? ORDER BY scope_ref, grant_id""",
                (canonical_resource_id,),
            ).fetchall()
            return [self._read_grant_dict(db, row) for row in rows]

    def pending_read_grant_directives(
        self,
        principal: AuthenticatedArtifactPrincipal,
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT installed.*, grant.scope_ref, grant.acl_version,
                       grant.scope_lifecycle_epoch, grant.operations_json,
                       grant.grant_revision, grant.state, grant.canonical_resource_id,
                       grant.canonical_view_id, grant.canonical_view_revision,
                       grant.route_scope,
                       canonical_view.governed_scope_ref,
                       binding.local_artifact_id, binding.local_binding_id
                    FROM artifact_read_grant_bindings installed
                    JOIN artifact_read_grants grant ON grant.grant_id=installed.grant_id
                    JOIN canonical_artifact_views canonical_view
                      ON canonical_view.canonical_view_id=grant.canonical_view_id
                    JOIN canonical_artifact_bindings binding
                      ON binding.source_binding_id=installed.source_binding_id
                    WHERE installed.owner_endpoint_id=?
                      AND grant.owner_user_id=?
                      AND installed.installation_state IN ('pending','withdraw_pending')
                    ORDER BY grant.grant_id, installed.source_binding_id""",
                (principal.endpoint_id, principal.user_id),
            ).fetchall()
            return [
                {
                    "grant_id": str(row["grant_id"]),
                    "grant_revision": int(row["grant_revision"]),
                    "canonical_resource_id": str(row["canonical_resource_id"]),
                    "canonical_view_id": str(row["canonical_view_id"]),
                    "canonical_view_revision": int(
                        row["canonical_view_revision"]
                    ),
                    "artifact_view_id": str(row["artifact_view_id"]),
                    "expected_artifact_view_revision": int(
                        row["expected_artifact_view_revision"]
                    ),
                    "route_scope": str(row["route_scope"]),
                    "governed_scope_ref": str(
                        row["governed_scope_ref"]
                    ),
                    "source_binding_id": str(row["source_binding_id"]),
                    "local_artifact_id": str(row["local_artifact_id"]),
                    "local_binding_id": str(row["local_binding_id"]),
                    "expected_source_binding_revision": int(
                        row["expected_source_binding_revision"]
                    ),
                    "expected_local_record_revision": int(
                        row["expected_local_record_revision"]
                    ),
                    "expected_full_content_digest": str(
                        row["expected_full_content_digest"]
                    ),
                    "scope_ref": str(row["scope_ref"]),
                    "acl_version": int(row["acl_version"]),
                    "scope_lifecycle_epoch": int(
                        row["scope_lifecycle_epoch"]
                    ),
                    "operations": json.loads(str(row["operations_json"])),
                    "action": (
                        "withdraw"
                        if str(row["installation_state"])
                        == "withdraw_pending"
                        else "install"
                    ),
                    "directive_digest": str(row["directive_digest"]),
                }
                for row in rows
            ]

    def acknowledge_read_grant_directive(
        self,
        principal: AuthenticatedArtifactPrincipal,
        acknowledgement: Mapping[str, Any],
    ) -> dict[str, Any]:
        grant_id = str(acknowledgement.get("grant_id", ""))
        source_binding_id = str(
            acknowledgement.get("source_binding_id", "")
        )
        directive_digest = str(
            acknowledgement.get("directive_digest", "")
        )
        effect = str(acknowledgement.get("effect", ""))
        if effect not in {"installed", "withdrawn"}:
            raise CentralArtifactConflict("artifact_grant_ack_effect_invalid")
        with self._transaction() as db:
            row = db.execute(
                """SELECT installed.*, grant.owner_user_id, grant.grant_revision,
                       grant.state, grant.canonical_resource_id,
                       grant.canonical_view_id, grant.canonical_view_revision,
                       grant.route_scope, grant.scope_ref, grant.acl_version,
                       grant.scope_lifecycle_epoch, grant.operations_json,
                       canonical_view.governed_scope_ref,
                       binding.owner_endpoint_id, binding.local_artifact_id,
                       binding.local_binding_id, binding.local_record_revision,
                       binding.binding_revision, binding.full_content_digest
                    FROM artifact_read_grant_bindings installed
                     JOIN artifact_read_grants grant ON grant.grant_id=installed.grant_id
                     JOIN canonical_artifact_views canonical_view
                       ON canonical_view.canonical_view_id=grant.canonical_view_id
                    JOIN canonical_artifact_bindings binding
                      ON binding.source_binding_id=installed.source_binding_id
                    WHERE installed.grant_id=? AND installed.source_binding_id=?""",
                (grant_id, source_binding_id),
            ).fetchone()
            if row is None:
                raise CentralArtifactConflict("artifact_grant_directive_not_found")
            if (
                str(row["owner_user_id"]) != principal.user_id
                or str(row["owner_endpoint_id"]) != principal.endpoint_id
            ):
                raise CentralArtifactPermissionDenied(
                    "artifact_grant_directive_endpoint_required"
                )
            if str(row["directive_digest"]) != directive_digest:
                raise CentralArtifactConflict(
                    "artifact_grant_directive_digest_mismatch"
                )
            if int(acknowledgement.get("grant_revision", 0) or 0) != int(
                row["grant_revision"]
            ):
                raise CentralArtifactConflict(
                    "artifact_grant_directive_revision_stale"
                )
            exact_ack_fields = {
                "canonical_resource_id": str(row["canonical_resource_id"]),
                "canonical_view_id": str(row["canonical_view_id"]),
                "canonical_view_revision": int(
                    row["canonical_view_revision"]
                ),
                "artifact_view_id": str(row["artifact_view_id"]),
                "artifact_view_revision": int(
                    row["expected_artifact_view_revision"]
                ),
                "route_scope": str(row["route_scope"]),
                "governed_scope_ref": str(row["governed_scope_ref"]),
            }
            if any(
                acknowledgement.get(key) != value
                for key, value in exact_ack_fields.items()
            ):
                raise CentralArtifactConflict(
                    "artifact_grant_ack_exact_view_mismatch"
                )
            local_effect = acknowledgement.get("local_effect", {})
            if not isinstance(local_effect, dict):
                raise CentralArtifactConflict(
                    "artifact_grant_ack_local_proof_required"
                )
            expected_local_proof = {
                "grant_id": grant_id,
                "grant_revision": int(row["grant_revision"]),
                **exact_ack_fields,
                "source_binding_id": source_binding_id,
                "source_binding_revision": int(row["binding_revision"]),
                "local_artifact_id": str(row["local_artifact_id"]),
                "local_binding_id": str(row["local_binding_id"]),
                "local_record_revision": int(row["local_record_revision"]),
                "full_content_digest": str(row["full_content_digest"]),
                "scope_ref": str(row["scope_ref"]),
                "acl_version": int(row["acl_version"]),
                "scope_lifecycle_epoch": int(
                    row["scope_lifecycle_epoch"]
                ),
                "operations": json.loads(str(row["operations_json"])),
                "directive_digest": str(row["directive_digest"]),
            }
            if any(
                local_effect.get(key) != value
                for key, value in expected_local_proof.items()
            ):
                raise CentralArtifactConflict(
                    "artifact_grant_ack_local_proof_mismatch"
                )
            if effect == "installed":
                if (
                    str(local_effect.get("installation_state", ""))
                    != "active"
                    or str(
                        local_effect.get("installation_proof_digest", "")
                    )
                    != artifact_read_installation_proof_digest(local_effect)
                ):
                    raise CentralArtifactConflict(
                        "artifact_grant_ack_installation_proof_invalid"
                    )
            elif str(local_effect.get("installation_state", "")) != "withdrawn":
                raise CentralArtifactConflict(
                    "artifact_grant_ack_withdrawal_proof_invalid"
                )
            expected_state = "pending" if effect == "installed" else "withdraw_pending"
            terminal_state = "acknowledged" if effect == "installed" else "withdrawn"
            current_state = str(row["installation_state"])
            if current_state == terminal_state:
                existing = json.loads(str(row["acknowledgement_json"]) or "{}")
                if existing != dict(acknowledgement):
                    raise CentralArtifactConflict(
                        "artifact_grant_acknowledgement_conflict"
                    )
                return existing
            if current_state != expected_state:
                raise CentralArtifactConflict(
                    "artifact_grant_directive_state_conflict"
                )
            db.execute(
                """UPDATE artifact_read_grant_bindings
                   SET installation_state=?, acknowledgement_json=?, updated_at=?
                   WHERE grant_id=? AND source_binding_id=?""",
                (
                    terminal_state,
                    _canonical_json(dict(acknowledgement)),
                    now_iso(),
                    grant_id,
                    source_binding_id,
                ),
            )
            self._refresh_artifact_search_partitions(
                db,
                str(row["canonical_view_id"]),
            )
            if str(row["route_scope"]) == "design_thinking":
                self._refresh_design_parent_search_documents(
                    db,
                    self._design_parent_search_targets(
                        db, str(row["canonical_view_id"])
                    ),
                    updated_at=now_iso(),
                )
            return dict(acknowledgement)

    def _read_grant_dict(
        self,
        db: sqlite3.Connection,
        grant: sqlite3.Row,
    ) -> dict[str, Any]:
        bindings = db.execute(
            """SELECT source_binding_id, artifact_view_id,
               expected_artifact_view_revision, owner_endpoint_id,
               expected_source_binding_revision, expected_local_record_revision,
               expected_full_content_digest, installation_state, directive_digest,
               updated_at FROM artifact_read_grant_bindings
               WHERE grant_id=? ORDER BY source_binding_id""",
            (str(grant["grant_id"]),),
        ).fetchall()
        return {
            **dict(grant),
            "operations": json.loads(str(grant["operations_json"])),
            "principals": json.loads(str(grant["principals_json"])),
            "bindings": [dict(item) for item in bindings],
        }

    def _apply_command(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        principal: AuthenticatedArtifactPrincipal,
        bypass_base: bool,
        approval_principal: AuthenticatedArtifactPrincipal | None = None,
    ) -> dict[str, Any]:
        payload = _json_payload(command)
        operation = str(command["operation"])
        if operation in {"publish_manifest", "observe_version"}:
            return self._apply_publish(db, command, payload, principal, bypass_base)
        if operation == "move_binding":
            return self._apply_move(db, command, payload, principal)
        if operation == "unregister_binding":
            return self._apply_unregister(db, command, payload, principal)
        if operation == "revoke_canonical":
            return self._apply_revoke(db, command, payload, principal, approval_principal)
        if operation == "grant_read_access":
            return self._apply_read_grant(db, command, payload, principal)
        if operation == "withdraw_read_access":
            return self._apply_read_grant_withdrawal(db, command, payload, principal)
        raise CentralArtifactConflict("artifact_command_operation_invalid")

    def _apply_publish(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        payload: dict[str, Any],
        principal: AuthenticatedArtifactPrincipal,
        bypass_base: bool,
    ) -> dict[str, Any]:
        digest = str(payload.get("full_content_digest", ""))
        local_artifact_id = str(payload.get("local_artifact_id", ""))
        local_binding_id = str(payload.get("local_binding_id", ""))
        local_record_revision = int(payload.get("local_record_revision", 0) or 0)
        if not local_artifact_id or not local_binding_id or local_record_revision <= 0:
            return self._terminal_no_commit(db, command, "rejected", "exact_local_artifact_binding_required", principal)
        if not digest.startswith("sha256:") or int(payload.get("bytes_hashed", 0) or 0) != int(payload.get("file_size", 0) or 0):
            return self._terminal_no_commit(db, command, "rejected", "full_stable_digest_required", principal)
        visibility = str(payload.get("visibility", "private"))
        if visibility not in {"private", "project"}:
            return self._terminal_no_commit(db, command, "rejected", "artifact_visibility_invalid", principal)
        scope_ref = str(payload.get("scope_ref", ""))
        if visibility == "private" and scope_ref:
            return self._terminal_no_commit(
                db,
                command,
                "rejected",
                "artifact_private_scope_forbidden",
                principal,
            )
        if visibility == "project":
            if not scope_ref:
                return self._terminal_no_commit(db, command, "rejected", "artifact_project_scope_required", principal)
            if scope_ref not in principal.scope_grants and not principal.is_admin:
                raise CentralArtifactPermissionDenied("artifact_project_scope_grant_required")
        read_scopes = sorted(
            {str(item).strip() for item in payload.get("read_scopes", []) if str(item).strip()}
        )
        if len(read_scopes) != 1:
            return self._terminal_no_commit(
                db,
                command,
                "rejected",
                "artifact_exact_read_scope_required",
                principal,
            )
        read_scope = read_scopes[0]
        route_scope = str(payload.get("route_scope", "")).strip()
        view_scope_ref = str(payload.get("view_scope_ref", "")).strip()
        local_artifact_view_id = str(
            payload.get("artifact_view_id", "")
        ).strip()
        local_artifact_view_revision = int(
            payload.get("artifact_view_revision", 0) or 0
        )
        if (
            not route_scope
            or not view_scope_ref
            or not local_artifact_view_id
            or local_artifact_view_revision < 1
        ):
            return self._terminal_no_commit(
                db,
                command,
                "rejected",
                "artifact_route_view_identity_required",
                principal,
            )
        if view_scope_ref != read_scope:
            return self._terminal_no_commit(
                db,
                command,
                "rejected",
                "artifact_route_view_read_scope_mismatch",
                principal,
            )
        expected_local_artifact_view_id = "aview_" + sha256_text(
            f"{local_artifact_id}:{route_scope}:{view_scope_ref}"
        ).removeprefix("sha256:")[:32]
        if local_artifact_view_id != expected_local_artifact_view_id:
            return self._terminal_no_commit(
                db,
                command,
                "conflict",
                "artifact_route_view_identity_conflict",
                principal,
            )
        if not principal.is_admin and read_scope not in principal.scope_grants:
            raise CentralArtifactPermissionDenied("artifact_read_scope_grant_required")
        if visibility == "project" and read_scope != scope_ref:
            return self._terminal_no_commit(
                db,
                command,
                "rejected",
                "artifact_project_read_scope_mismatch",
                principal,
            )
        try:
            requested_acl_version = int(payload.get("acl_version", 0) or 0)
        except (TypeError, ValueError):
            requested_acl_version = 0
        current_acl_version = int(principal.scope_acl_versions.get(read_scope, 0) or 0)
        if requested_acl_version < 1 or (
            not principal.is_admin and requested_acl_version != current_acl_version
        ):
            raise CentralArtifactPermissionDenied("artifact_read_scope_acl_stale")
        requested_scope_lifecycle_epoch = int(
            payload.get("scope_lifecycle_epoch", 0) or 0
        )
        current_scope_lifecycle_epoch = int(
            principal.scope_lifecycle_epochs.get(read_scope, 0) or 0
        )
        if requested_scope_lifecycle_epoch < 1 or (
            not principal.is_admin
            and requested_scope_lifecycle_epoch != current_scope_lifecycle_epoch
        ):
            raise CentralArtifactPermissionDenied(
                "artifact_read_scope_lifecycle_stale"
            )
        raw_canonical_key = str(payload.get("canonical_key", "")).strip()
        if not raw_canonical_key:
            return self._terminal_no_commit(db, command, "rejected", "canonical_key_required", principal)
        canonical_key = raw_canonical_key
        publish_operations = sorted(
            set(str(item) for item in payload.get("read_operations", []))
            & READ_OPERATIONS
        )
        if not publish_operations:
            return self._terminal_no_commit(
                db,
                command,
                "rejected",
                "artifact_read_grant_operations_required",
                principal,
            )
        publish_principals = sorted(
            set(str(item) for item in payload.get("read_principals", []))
        )
        manifest_payload = payload.get("manifest", {})
        if not isinstance(manifest_payload, dict) or _contains_locator_field(manifest_payload):
            return self._terminal_no_commit(db, command, "rejected", "artifact_manifest_locator_forbidden", principal)
        incoming_manifest = dict(manifest_payload)
        incoming_manifest.update(
            {
                "route_scope": route_scope,
                "governed_scope_ref": view_scope_ref,
                "read_operations": publish_operations,
            }
        )
        requested_id = str(payload.get("canonical_resource_id", ""))
        record = None
        if requested_id:
            record = db.execute("SELECT * FROM canonical_artifacts WHERE canonical_resource_id=?", (requested_id,)).fetchone()
            if record is None:
                return self._terminal_no_commit(db, command, "conflict", "canonical_resource_not_found", principal)
        if record is None:
            record = db.execute("SELECT * FROM canonical_artifacts WHERE canonical_key=?", (canonical_key,)).fetchone()
        now = now_iso()
        creating = record is None
        if creating:
            canonical_id = _random_id("cart")
            current_revision = 0
            current_digest = ""
        else:
            canonical_id = str(record["canonical_resource_id"])
            if str(record["canonical_key"]) != canonical_key:
                return self._terminal_no_commit(db, command, "conflict", "canonical_identity_partition_conflict", principal)
            current_revision = int(record["canonical_record_revision"])
            current_digest = str(record["full_content_digest"])
            base_revision = int(payload.get("base_canonical_record_revision", 0) or 0)
            base_digest = str(payload.get("base_canonical_content_digest", ""))
            if not bypass_base and current_digest != digest and (
                base_revision != current_revision or base_digest != current_digest
            ):
                return self._enter_review(
                    db,
                    command,
                    "canonical_base_conflict",
                )
        canonical_view = None
        if not creating:
            canonical_view = db.execute(
                """SELECT * FROM canonical_artifact_views
                   WHERE canonical_resource_id=? AND route_scope=?
                     AND governed_scope_ref=?""",
                (canonical_id, route_scope, view_scope_ref),
            ).fetchone()
        if canonical_view is not None and (
            str(canonical_view["visibility"]) != visibility
            or (
                visibility == "private"
                and str(canonical_view["owner_user_id"])
                != principal.user_id
            )
        ):
            return self._terminal_no_commit(
                db,
                command,
                "conflict",
                "canonical_view_identity_partition_conflict",
                principal,
            )
        manifest_changed = bool(
            canonical_view is None
            or _manifest_semantic(
                json.loads(str(canonical_view["manifest_json"]))
            )
            != incoming_manifest
        )
        binding_key = sha256_text(
            f"{principal.user_id}:{principal.endpoint_id}:{local_artifact_id}:{local_binding_id}"
        )
        binding = db.execute(
            "SELECT * FROM canonical_artifact_bindings WHERE binding_key=?",
            (binding_key,),
        ).fetchone()
        if binding and local_record_revision < int(binding["local_record_revision"]):
            return self._terminal_no_commit(db, command, "conflict", "local_artifact_revision_regressed", principal)
        if (
            binding
            and local_record_revision == int(binding["local_record_revision"])
            and str(binding["full_content_digest"]) != digest
        ):
            return self._terminal_no_commit(
                db,
                command,
                "conflict",
                "local_artifact_revision_digest_immutable",
                principal,
            )
        if binding and str(binding["canonical_resource_id"]) != canonical_id and not bypass_base:
            return self._enter_review(
                db,
                command,
                "binding_identity_conflict",
            )

        if creating:
            action = "create"
            new_revision = 1
        elif current_digest == digest:
            action = "touch" if binding else "mirror"
            new_revision = current_revision
        else:
            action = "update"
            new_revision = current_revision + 1
        canonical_view_id = (
            str(canonical_view["canonical_view_id"])
            if canonical_view is not None
            else _random_id("cview")
        )
        view_revision = (
            1
            if canonical_view is None
            else int(canonical_view["view_revision"])
            + (1 if manifest_changed else 0)
        )
        commit_id = _random_id("acommit")
        decision = {
            "canonical_resource_id": canonical_id,
            "canonical_record_revision": new_revision,
            "full_content_digest": digest,
            "action": action,
            "local_artifact_id": local_artifact_id,
            "local_binding_id": local_binding_id,
            "local_record_revision": local_record_revision,
            "artifact_view_id": local_artifact_view_id,
            "artifact_view_revision": local_artifact_view_revision,
            "canonical_view_id": canonical_view_id,
            "canonical_view_revision": view_revision,
        }
        db.execute(
            "INSERT INTO artifact_commit_journal(commit_id,command_id,command_payload_hash,commit_state,decision_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (commit_id, str(command["command_id"]), str(command["command_payload_hash"]), "prepared", _canonical_json(decision), now, now),
        )
        manifest = incoming_manifest
        manifest.update(
            {
                "canonical_resource_id": canonical_id,
                "canonical_record_revision": new_revision,
                "canonical_view_id": canonical_view_id,
                "canonical_view_revision": view_revision,
                "full_content_digest": digest,
                "identity_kind": "canonical_artifact",
                "route_scope": route_scope,
                "governed_scope_ref": view_scope_ref,
            }
        )
        base_manifest = {
            "schema_version": "canonical_artifact_base.v1",
            "identity_kind": "canonical_artifact",
            "canonical_resource_id": canonical_id,
        }
        if creating:
            db.execute(
                """INSERT INTO canonical_artifacts(
                    canonical_resource_id, canonical_key, visibility, scope_ref, owner_user_id,
                    lifecycle_status, canonical_record_revision, full_content_digest, manifest_json,
                    last_change_cursor, created_at, updated_at
                ) VALUES(?,?,?,?,?,'active',?,?,?,0,?,?)""",
                (
                    canonical_id,
                    canonical_key,
                    "base",
                    "",
                    principal.user_id,
                    new_revision,
                    digest,
                    _canonical_json(base_manifest),
                    now,
                    now,
                ),
            )
        elif action == "update":
            db.execute(
                """UPDATE canonical_artifacts SET lifecycle_status='active', canonical_record_revision=?,
                    full_content_digest=?, updated_at=? WHERE canonical_resource_id=?""",
                (new_revision, digest, now, canonical_id),
            )
        else:
            # A touch/mirror may refresh its source binding, but cannot silently mutate
            # canonical Manifest content without advancing the canonical revision.
            db.execute(
                "UPDATE canonical_artifacts SET lifecycle_status='active', updated_at=? WHERE canonical_resource_id=?",
                (now, canonical_id),
            )
        view_created_at = (
            str(canonical_view["created_at"])
            if canonical_view is not None
            else now
        )
        db.execute(
            """INSERT INTO canonical_artifact_views(
                canonical_view_id, canonical_resource_id, route_scope,
                governed_scope_ref, visibility, owner_user_id,
                lifecycle_status, view_revision, manifest_json,
                last_change_cursor, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,'active',?,?,0,?,?)
            ON CONFLICT(canonical_resource_id, route_scope, governed_scope_ref)
            DO UPDATE SET visibility=excluded.visibility,
                lifecycle_status='active', view_revision=excluded.view_revision,
                manifest_json=excluded.manifest_json,
                updated_at=excluded.updated_at""",
            (
                canonical_view_id,
                canonical_id,
                route_scope,
                view_scope_ref,
                visibility,
                principal.user_id,
                view_revision,
                _canonical_json(manifest),
                view_created_at,
                now,
            ),
        )
        if manifest.get("artifact_role") == "design_artifact_member":
            self._delete_artifact_search_document(db, canonical_view_id)
            db.execute(
                "DELETE FROM artifact_steward_jobs "
                "WHERE canonical_view_id=?",
                (canonical_view_id,),
            )
            db.execute(
                "DELETE FROM artifact_steward_projections "
                "WHERE canonical_view_id=?",
                (canonical_view_id,),
            )
        else:
            self._upsert_artifact_search_document(
                db,
                canonical_view_id=canonical_view_id,
                canonical_resource_id=canonical_id,
                # Discovery begins only after an exact read grant is
                # acknowledged.  Grant refresh installs the versioned ACL
                # partition in this same authority database.
                partition_keys=[],
                view_revision=view_revision,
                manifest=manifest,
                updated_at=now,
            )
            self._enqueue_artifact_steward_job(
                db,
                canonical_view_id=canonical_view_id,
                canonical_resource_id=canonical_id,
                source_view_revision=view_revision,
                manifest=manifest,
                updated_at=now,
            )
        source_binding_id = str(binding["source_binding_id"]) if binding else _random_id("sbind")
        binding_revision = (
            int(binding["binding_revision"])
            + (
                1
                if local_record_revision
                > int(binding["local_record_revision"])
                else 0
            )
            if binding
            else 1
        )
        db.execute(
            """INSERT INTO canonical_artifact_bindings(
                source_binding_id, canonical_resource_id, owner_user_id, owner_endpoint_id,
                local_artifact_id, local_binding_id, local_record_revision, binding_key,
                full_content_digest, binding_revision,
                binding_status, endpoint_status, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,'active','online',?,?)
            ON CONFLICT(binding_key) DO UPDATE SET canonical_resource_id=excluded.canonical_resource_id,
                local_record_revision=excluded.local_record_revision,
                full_content_digest=excluded.full_content_digest, binding_revision=excluded.binding_revision,
                binding_status='active', endpoint_status='online',
                updated_at=excluded.updated_at""",
            (
                source_binding_id,
                canonical_id,
                principal.user_id,
                principal.endpoint_id,
                local_artifact_id,
                local_binding_id,
                local_record_revision,
                binding_key,
                digest,
                binding_revision,
                now,
                now,
            ),
        )
        existing_publish_grant = db.execute(
            """SELECT grant_id, grant_revision FROM artifact_read_grants
               WHERE owner_user_id=? AND canonical_resource_id=?
                 AND canonical_view_id=? AND scope_ref=?""",
            (
                principal.user_id,
                canonical_id,
                canonical_view_id,
                read_scope,
            ),
        ).fetchone()
        publish_grant = self._upsert_read_grant(
            db,
            command=command,
            principal=principal,
            canonical_resource_id=canonical_id,
            canonical_view_id=canonical_view_id,
            canonical_view_revision=view_revision,
            route_scope=route_scope,
            governed_scope_ref=view_scope_ref,
            canonical_record_revision=new_revision,
            full_content_digest=digest,
            scope_ref=read_scope,
            acl_version=requested_acl_version,
            scope_lifecycle_epoch=requested_scope_lifecycle_epoch,
            operations=publish_operations,
            principals=publish_principals,
            source_bindings=[
                {
                    "source_binding_id": source_binding_id,
                    "owner_endpoint_id": principal.endpoint_id,
                    "binding_revision": binding_revision,
                    "artifact_view_id": local_artifact_view_id,
                    "artifact_view_revision": local_artifact_view_revision,
                    "local_record_revision": local_record_revision,
                    "full_content_digest": digest,
                    "installation_state": "pending",
                }
            ],
            expected_grant_id=(
                str(existing_publish_grant["grant_id"])
                if existing_publish_grant
                else ""
            ),
            expected_grant_revision=(
                int(existing_publish_grant["grant_revision"])
                if existing_publish_grant
                else 0
            ),
            basis={},
        )
        if route_scope == "design_thinking":
            affected_parents = self._reconcile_design_memberships(
                db,
                view_scope_ref,
                updated_at=now,
            )
            self._refresh_design_parent_search_documents(
                db,
                affected_parents,
                updated_at=now,
            )
        change_cursor = self._append_change(
            db,
            canonical_id,
            principal.user_id,
            view_scope_ref,
            action,
            {
                "canonical_resource_id": canonical_id,
                "canonical_record_revision": new_revision,
                "full_content_digest": digest,
                "source_binding_id": source_binding_id,
                "binding_revision": binding_revision,
                "local_artifact_id": local_artifact_id,
                "local_binding_id": local_binding_id,
                "local_record_revision": local_record_revision,
                "lifecycle_status": "active",
                "read_grant_id": publish_grant["grant_id"],
                "read_grant_revision": publish_grant["grant_revision"],
                "artifact_view_id": local_artifact_view_id,
                "artifact_view_revision": local_artifact_view_revision,
                "canonical_view_id": canonical_view_id,
                "canonical_view_revision": view_revision,
                "route_scope": route_scope,
            },
        )
        db.execute(
            "UPDATE canonical_artifacts SET last_change_cursor=? WHERE canonical_resource_id=?",
            (change_cursor, canonical_id),
        )
        db.execute(
            """UPDATE canonical_artifact_views SET last_change_cursor=?
               WHERE canonical_view_id=?""",
            (change_cursor, canonical_view_id),
        )
        receipt = {
            "command_id": str(command["command_id"]),
            "command_payload_hash": str(command["command_payload_hash"]),
            "terminal_status": "completed",
            "action": action,
            "canonical_resource_id": canonical_id,
            "canonical_view_id": canonical_view_id,
            "accepted_canonical_view_revision": view_revision,
            "artifact_view_id": local_artifact_view_id,
            "accepted_artifact_view_revision": local_artifact_view_revision,
            "route_scope": route_scope,
            "view_scope_ref": view_scope_ref,
            "accepted_canonical_record_revision": new_revision,
            "accepted_full_content_digest": digest,
            "source_binding_id": source_binding_id,
            "binding_revision": binding_revision,
            "read_grant_id": publish_grant["grant_id"],
            "read_grant_revision": publish_grant["grant_revision"],
            "read_grant_scope_ref": read_scope,
            "local_artifact_id": local_artifact_id,
            "local_binding_id": local_binding_id,
            "accepted_local_record_revision": local_record_revision,
            "binding_action": "created" if creating else ("unchanged" if action == "touch" else "bound"),
            "change_cursor": change_cursor,
            "completed_at": now,
        }
        self._commit_receipt(db, command, receipt, change_cursor, commit_id)
        return receipt

    def _apply_read_grant(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        payload: dict[str, Any],
        principal: AuthenticatedArtifactPrincipal,
    ) -> dict[str, Any]:
        canonical_id = str(payload.get("canonical_resource_id", ""))
        canonical_view_id = str(payload.get("canonical_view_id", ""))
        expected_canonical_view_revision = int(
            payload.get("expected_canonical_view_revision", 0) or 0
        )
        route_scope = str(payload.get("route_scope", ""))
        if (
            not canonical_id
            or not canonical_view_id
            or expected_canonical_view_revision < 1
            or not route_scope
        ):
            return self._terminal_no_commit(
                db,
                command,
                "rejected",
                "artifact_exact_canonical_view_required",
                principal,
            )
        record = db.execute(
            "SELECT * FROM canonical_artifacts WHERE canonical_resource_id=?",
            (canonical_id,),
        ).fetchone()
        if record is None or str(record["lifecycle_status"]) != "active":
            return self._terminal_no_commit(
                db, command, "rejected", "artifact_not_active", principal
            )
        expected_revision = int(
            payload.get("expected_canonical_record_revision", 0) or 0
        )
        expected_digest = str(payload.get("expected_full_content_digest", ""))
        if (
            expected_revision != int(record["canonical_record_revision"])
            or expected_digest != str(record["full_content_digest"])
        ):
            return self._terminal_no_commit(
                db,
                command,
                "conflict",
                "artifact_canonical_version_stale",
                principal,
            )
        canonical_view = db.execute(
            """SELECT * FROM canonical_artifact_views
               WHERE canonical_view_id=? AND canonical_resource_id=?
                 AND lifecycle_status='active'""",
            (canonical_view_id, canonical_id),
        ).fetchone()
        if canonical_view is None:
            return self._terminal_no_commit(
                db,
                command,
                "rejected",
                "artifact_canonical_view_not_active",
                principal,
            )
        if (
            int(canonical_view["view_revision"])
            != expected_canonical_view_revision
        ):
            return self._terminal_no_commit(
                db,
                command,
                "conflict",
                "artifact_canonical_view_revision_stale",
                principal,
            )
        if str(canonical_view["route_scope"]) != route_scope:
            return self._terminal_no_commit(
                db,
                command,
                "conflict",
                "artifact_canonical_view_route_scope_mismatch",
                principal,
            )
        if (
            str(canonical_view["owner_user_id"]) != principal.user_id
            and not principal.is_admin
        ):
            raise CentralArtifactPermissionDenied(
                "artifact_canonical_view_owner_required"
            )
        scope_ref = str(payload.get("scope_ref", ""))
        acl_version = int(payload.get("expected_acl_version", 0) or 0)
        lifecycle_epoch = int(
            payload.get("expected_scope_lifecycle_epoch", 0) or 0
        )
        if (
            not scope_ref
            or scope_ref not in principal.scope_grants
            or acl_version < 1
            or lifecycle_epoch < 1
        ):
            raise CentralArtifactPermissionDenied(
                "artifact_read_grant_scope_required"
            )
        governed_scope_ref = str(canonical_view["governed_scope_ref"])
        if not governed_scope_ref:
            raise CentralArtifactConflict(
                "artifact_canonical_view_governed_scope_missing"
            )
        if not principal.is_admin and (
            int(principal.scope_acl_versions.get(scope_ref, 0) or 0)
            != acl_version
        ):
            raise CentralArtifactPermissionDenied(
                "artifact_read_grant_scope_acl_stale"
            )
        if not principal.is_admin and (
            int(principal.scope_lifecycle_epochs.get(scope_ref, 0) or 0)
            != lifecycle_epoch
        ):
            raise CentralArtifactPermissionDenied(
                "artifact_read_grant_scope_lifecycle_stale"
            )
        operations = sorted(
            set(str(item) for item in payload.get("read_operations", []))
            & READ_OPERATIONS
        )
        if not operations:
            return self._terminal_no_commit(
                db,
                command,
                "rejected",
                "artifact_read_grant_operations_required",
                principal,
            )
        declared_operations = {
            str(item)
            for item in json.loads(str(canonical_view["manifest_json"])).get(
                "read_operations", []
            )
        }
        if not set(operations).issubset(declared_operations):
            raise CentralArtifactPermissionDenied(
                "artifact_read_grant_operation_not_declared_by_view"
            )
        bindings = db.execute(
            """SELECT * FROM canonical_artifact_bindings
               WHERE canonical_resource_id=? AND owner_user_id=?
                 AND binding_status='active' AND full_content_digest=?
               ORDER BY source_binding_id""",
            (canonical_id, principal.user_id, expected_digest),
        ).fetchall()
        if not bindings:
            raise CentralArtifactPermissionDenied(
                "artifact_read_grant_owned_binding_required"
            )
        initiating_source_binding_id = str(
            payload.get("initiating_source_binding_id", "")
        )
        installation = payload.get("initiating_endpoint_installation", {})
        if not isinstance(installation, dict):
            installation = {}
        existing_grant = db.execute(
            """SELECT * FROM artifact_read_grants
               WHERE owner_user_id=? AND canonical_resource_id=?
                 AND canonical_view_id=? AND scope_ref=?""",
            (
                principal.user_id,
                canonical_id,
                canonical_view_id,
                scope_ref,
            ),
        ).fetchone()
        expected_grant_id = str(payload.get("expected_grant_id", ""))
        expected_grant_revision = int(
            payload.get("expected_grant_revision", 0) or 0
        )
        if existing_grant is None:
            if expected_grant_id or expected_grant_revision:
                raise CentralArtifactConflict(
                    "artifact_read_grant_expected_existing_missing"
                )
            projected_grant_id = artifact_read_grant_id(
                principal.user_id,
                canonical_id,
                canonical_view_id,
                scope_ref,
            )
            projected_grant_revision = 1
        else:
            if (
                expected_grant_id != str(existing_grant["grant_id"])
                or expected_grant_revision
                != int(existing_grant["grant_revision"])
            ):
                raise CentralArtifactConflict(
                    "artifact_read_grant_exact_cas_required"
                )
            projected_grant_id = str(existing_grant["grant_id"])
            projected_grant_revision = int(
                existing_grant["grant_revision"]
            ) + 1
        known_view_bindings: dict[str, sqlite3.Row] = {}
        if existing_grant is not None:
            known_view_bindings = {
                str(item["source_binding_id"]): item
                for item in db.execute(
                    """SELECT * FROM artifact_read_grant_bindings
                       WHERE grant_id=?""",
                    (str(existing_grant["grant_id"]),),
                ).fetchall()
            }
        source_bindings: list[dict[str, Any]] = []
        initiating_matched = False
        initiating_proof_valid = False
        for binding in bindings:
            source_binding_id = str(binding["source_binding_id"])
            expected_artifact_view_id = "aview_" + sha256_text(
                f"{binding['local_artifact_id']}:{route_scope}:{governed_scope_ref}"
            ).removeprefix("sha256:")[:32]
            known_view_binding = known_view_bindings.get(source_binding_id)
            artifact_view_revision = (
                int(known_view_binding["expected_artifact_view_revision"])
                if known_view_binding is not None
                and str(known_view_binding["artifact_view_id"])
                == expected_artifact_view_id
                else 0
            )
            acknowledged = False
            acknowledgement: dict[str, Any] = {}
            if source_binding_id == initiating_source_binding_id:
                initiating_matched = True
                artifact_view_revision = int(
                    installation.get("artifact_view_revision", 0) or 0
                )
                if artifact_view_revision < 1:
                    continue
                directive_digest = artifact_read_grant_directive_digest(
                    grant_id=projected_grant_id,
                    grant_revision=projected_grant_revision,
                    canonical_resource_id=canonical_id,
                    canonical_view_id=canonical_view_id,
                    canonical_view_revision=expected_canonical_view_revision,
                    artifact_view_id=expected_artifact_view_id,
                    expected_artifact_view_revision=artifact_view_revision,
                    route_scope=route_scope,
                    governed_scope_ref=governed_scope_ref,
                    source_binding_id=source_binding_id,
                    owner_endpoint_id=str(binding["owner_endpoint_id"]),
                    scope_ref=scope_ref,
                    acl_version=acl_version,
                    scope_lifecycle_epoch=lifecycle_epoch,
                    operations=operations,
                    expected_source_binding_revision=int(
                        binding["binding_revision"]
                    ),
                    expected_local_record_revision=int(
                        binding["local_record_revision"]
                    ),
                    expected_full_content_digest=expected_digest,
                )
                acknowledged = (
                    str(binding["owner_endpoint_id"]) == principal.endpoint_id
                    and str(installation.get("grant_id", ""))
                    == projected_grant_id
                    and int(installation.get("grant_revision", 0) or 0)
                    == projected_grant_revision
                    and str(
                        installation.get("canonical_resource_id", "")
                    )
                    == canonical_id
                    and str(installation.get("canonical_view_id", ""))
                    == canonical_view_id
                    and int(
                        installation.get("canonical_view_revision", 0) or 0
                    )
                    == expected_canonical_view_revision
                    and str(installation.get("artifact_view_id", ""))
                    == expected_artifact_view_id
                    and artifact_view_revision > 0
                    and str(installation.get("route_scope", ""))
                    == route_scope
                    and str(
                        installation.get("governed_scope_ref", "")
                    )
                    == governed_scope_ref
                    and str(installation.get("source_binding_id", ""))
                    == source_binding_id
                    and int(installation.get("source_binding_revision", 0) or 0)
                    == int(binding["binding_revision"])
                    and str(installation.get("local_artifact_id", ""))
                    == str(binding["local_artifact_id"])
                    and str(installation.get("local_binding_id", ""))
                    == str(binding["local_binding_id"])
                    and int(installation.get("local_record_revision", 0) or 0)
                    == int(binding["local_record_revision"])
                    and str(installation.get("full_content_digest", ""))
                    == expected_digest
                    and str(installation.get("scope_ref", ""))
                    == scope_ref
                    and int(installation.get("acl_version", 0) or 0)
                    == acl_version
                    and int(
                        installation.get("scope_lifecycle_epoch", 0) or 0
                    )
                    == lifecycle_epoch
                    and sorted(
                        {str(item) for item in installation.get("operations", [])}
                    )
                    == operations
                    and str(installation.get("directive_digest", ""))
                    == directive_digest
                    and str(installation.get("installation_state", ""))
                    == "prepared"
                    and str(
                        installation.get("installation_proof_digest", "")
                    )
                    == artifact_read_installation_proof_digest(installation)
                )
                initiating_proof_valid = acknowledged
                if acknowledged:
                    acknowledgement = {
                        "grant_id": projected_grant_id,
                        "grant_revision": projected_grant_revision,
                        "canonical_resource_id": canonical_id,
                        "canonical_view_id": canonical_view_id,
                        "canonical_view_revision": expected_canonical_view_revision,
                        "artifact_view_id": expected_artifact_view_id,
                        "artifact_view_revision": artifact_view_revision,
                        "route_scope": route_scope,
                        "governed_scope_ref": governed_scope_ref,
                        "source_binding_id": source_binding_id,
                        "directive_digest": directive_digest,
                        "effect": "installed",
                        "local_effect": dict(installation),
                    }
            elif artifact_view_revision < 1:
                continue
            source_bindings.append(
                {
                    "source_binding_id": source_binding_id,
                    "owner_endpoint_id": str(binding["owner_endpoint_id"]),
                    "binding_revision": int(binding["binding_revision"]),
                    "artifact_view_id": expected_artifact_view_id,
                    "artifact_view_revision": artifact_view_revision,
                    "local_record_revision": int(binding["local_record_revision"]),
                    "full_content_digest": str(binding["full_content_digest"]),
                    "installation_state": (
                        "acknowledged" if acknowledged else "pending"
                    ),
                    "acknowledgement": acknowledgement,
                }
            )
        if initiating_source_binding_id and not initiating_matched:
            raise CentralArtifactPermissionDenied(
                "artifact_read_grant_initiating_binding_forbidden"
            )
        if initiating_source_binding_id and not initiating_proof_valid:
            raise CentralArtifactPermissionDenied(
                "artifact_read_grant_installation_proof_invalid"
            )
        if not source_bindings:
            raise CentralArtifactPermissionDenied(
                "artifact_read_grant_exact_view_binding_required"
            )
        grant = self._upsert_read_grant(
            db,
            command=command,
            principal=principal,
            canonical_resource_id=canonical_id,
            canonical_view_id=canonical_view_id,
            canonical_view_revision=expected_canonical_view_revision,
            route_scope=route_scope,
            governed_scope_ref=governed_scope_ref,
            canonical_record_revision=expected_revision,
            full_content_digest=expected_digest,
            scope_ref=scope_ref,
            acl_version=acl_version,
            scope_lifecycle_epoch=lifecycle_epoch,
            operations=operations,
            principals=[],
            source_bindings=source_bindings,
            expected_grant_id=expected_grant_id,
            expected_grant_revision=expected_grant_revision,
            basis={
                "playbook_resource_id": str(
                    payload.get("basis_playbook_resource_id", "")
                ),
                "playbook_revision": int(
                    payload.get("basis_playbook_revision", 0) or 0
                ),
                "playbook_grant_id": str(
                    payload.get("basis_playbook_grant_id", "")
                ),
            },
        )
        cursor = self._append_change(
            db,
            canonical_id,
            principal.user_id,
            scope_ref,
            "grant_read_access",
            {
                "canonical_resource_id": canonical_id,
                "canonical_view_id": canonical_view_id,
                "canonical_view_revision": expected_canonical_view_revision,
                "route_scope": route_scope,
                "governed_scope_ref": governed_scope_ref,
                "grant_id": grant["grant_id"],
                "grant_revision": grant["grant_revision"],
                "scope_ref": scope_ref,
                "state": "active",
                "acknowledged_binding_count": grant[
                    "acknowledged_binding_count"
                ],
            },
        )
        receipt = {
            "command_id": str(command["command_id"]),
            "command_payload_hash": str(command["command_payload_hash"]),
            "terminal_status": "completed",
            "action": "grant_read_access",
            "canonical_resource_id": canonical_id,
            "canonical_view_id": canonical_view_id,
            "accepted_canonical_view_revision": expected_canonical_view_revision,
            "route_scope": route_scope,
            "governed_scope_ref": governed_scope_ref,
            "accepted_canonical_record_revision": expected_revision,
            "accepted_full_content_digest": expected_digest,
            "grant_id": grant["grant_id"],
            "grant_revision": grant["grant_revision"],
            "scope_ref": scope_ref,
            "acl_version": acl_version,
            "scope_lifecycle_epoch": lifecycle_epoch,
            "acknowledged_binding_count": grant[
                "acknowledged_binding_count"
            ],
            "pending_binding_count": grant["pending_binding_count"],
            "change_cursor": cursor,
            "completed_at": now_iso(),
        }
        self._commit_receipt(
            db, command, receipt, cursor, _random_id("acommit")
        )
        return receipt

    def _apply_read_grant_withdrawal(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        payload: dict[str, Any],
        principal: AuthenticatedArtifactPrincipal,
    ) -> dict[str, Any]:
        grant_id = str(payload.get("expected_grant_id", ""))
        expected_revision = int(
            payload.get("expected_grant_revision", 0) or 0
        )
        grant = db.execute(
            "SELECT * FROM artifact_read_grants WHERE grant_id=?",
            (grant_id,),
        ).fetchone()
        if grant is None:
            raise CentralArtifactConflict("artifact_read_grant_not_found")
        if str(grant["owner_user_id"]) != principal.user_id:
            raise CentralArtifactPermissionDenied(
                "artifact_read_grant_owner_required"
            )
        if int(grant["grant_revision"]) != expected_revision:
            raise CentralArtifactConflict("artifact_read_grant_revision_stale")
        canonical_id = str(grant["canonical_resource_id"])
        if str(payload.get("canonical_resource_id", "")) != canonical_id:
            raise CentralArtifactConflict("artifact_read_grant_target_mismatch")
        canonical_view_id = str(grant["canonical_view_id"])
        canonical_view_revision = int(grant["canonical_view_revision"])
        route_scope = str(grant["route_scope"])
        canonical_view = db.execute(
            """SELECT governed_scope_ref FROM canonical_artifact_views
               WHERE canonical_view_id=?""",
            (canonical_view_id,),
        ).fetchone()
        if canonical_view is None:
            raise CentralArtifactConflict(
                "artifact_read_grant_canonical_view_missing"
            )
        governed_scope_ref = str(canonical_view["governed_scope_ref"])
        if (
            str(payload.get("canonical_view_id", ""))
            != canonical_view_id
            or int(
                payload.get("expected_canonical_view_revision", 0) or 0
            )
            != canonical_view_revision
            or str(payload.get("route_scope", "")) != route_scope
        ):
            raise CentralArtifactConflict(
                "artifact_read_grant_exact_view_mismatch"
            )
        scope_ref = str(grant["scope_ref"])
        if str(payload.get("scope_ref", "")) != scope_ref:
            raise CentralArtifactConflict("artifact_read_grant_scope_mismatch")
        if (
            not principal.is_admin
            and scope_ref not in principal.scope_grants
        ):
            raise CentralArtifactPermissionDenied(
                "artifact_read_grant_unshare_scope_required"
            )
        next_revision = expected_revision + 1
        db.execute(
            """UPDATE artifact_read_grants SET state='withdrawn', grant_revision=?,
               command_id=?, command_payload_hash=?, updated_at=? WHERE grant_id=?""",
            (
                next_revision,
                str(command["command_id"]),
                str(command["command_payload_hash"]),
                now_iso(),
                grant_id,
            ),
        )
        installed_rows = db.execute(
            """SELECT * FROM artifact_read_grant_bindings
               WHERE grant_id=? AND installation_state<>'withdrawn'""",
            (grant_id,),
        ).fetchall()
        for installed in installed_rows:
            withdrawal_digest = artifact_read_grant_withdrawal_digest(
                grant_id=grant_id,
                grant_revision=next_revision,
                canonical_resource_id=canonical_id,
                canonical_view_id=canonical_view_id,
                canonical_view_revision=canonical_view_revision,
                artifact_view_id=str(installed["artifact_view_id"]),
                artifact_view_revision=int(
                    installed["expected_artifact_view_revision"]
                ),
                route_scope=route_scope,
                governed_scope_ref=governed_scope_ref,
                scope_ref=scope_ref,
                source_binding_id=str(installed["source_binding_id"]),
                owner_endpoint_id=str(installed["owner_endpoint_id"]),
            )
            db.execute(
                """UPDATE artifact_read_grant_bindings
                   SET installation_state='withdraw_pending', directive_digest=?,
                       acknowledgement_json='', updated_at=?
                   WHERE grant_id=? AND source_binding_id=?""",
                (
                    withdrawal_digest,
                    now_iso(),
                    grant_id,
                    str(installed["source_binding_id"]),
                ),
            )
        self._refresh_artifact_search_partitions(
            db,
            canonical_view_id,
        )
        if route_scope == "design_thinking":
            self._refresh_design_parent_search_documents(
                db,
                self._design_parent_search_targets(
                    db, canonical_view_id
                ),
                updated_at=now_iso(),
            )
        cursor = self._append_change(
            db,
            canonical_id,
            principal.user_id,
            scope_ref,
            "withdraw_read_access",
            {
                "canonical_resource_id": canonical_id,
                "canonical_view_id": canonical_view_id,
                "canonical_view_revision": canonical_view_revision,
                "route_scope": route_scope,
                "governed_scope_ref": governed_scope_ref,
                "grant_id": grant_id,
                "grant_revision": next_revision,
                "scope_ref": scope_ref,
                "state": "withdrawn",
            },
        )
        receipt = {
            "command_id": str(command["command_id"]),
            "command_payload_hash": str(command["command_payload_hash"]),
            "terminal_status": "completed",
            "action": "withdraw_read_access",
            "canonical_resource_id": canonical_id,
            "canonical_view_id": canonical_view_id,
            "accepted_canonical_view_revision": canonical_view_revision,
            "route_scope": route_scope,
            "governed_scope_ref": governed_scope_ref,
            "accepted_canonical_record_revision": int(
                grant["canonical_record_revision"]
            ),
            "accepted_full_content_digest": str(
                grant["full_content_digest"]
            ),
            "grant_id": grant_id,
            "grant_revision": next_revision,
            "scope_ref": scope_ref,
            "change_cursor": cursor,
            "completed_at": now_iso(),
        }
        self._commit_receipt(
            db, command, receipt, cursor, _random_id("acommit")
        )
        return receipt

    def _upsert_read_grant(
        self,
        db: sqlite3.Connection,
        *,
        command: sqlite3.Row,
        principal: AuthenticatedArtifactPrincipal,
        canonical_resource_id: str,
        canonical_view_id: str,
        canonical_view_revision: int,
        route_scope: str,
        governed_scope_ref: str,
        canonical_record_revision: int,
        full_content_digest: str,
        scope_ref: str,
        acl_version: int,
        scope_lifecycle_epoch: int,
        operations: list[str],
        principals: list[str],
        source_bindings: list[dict[str, Any]],
        expected_grant_id: str,
        expected_grant_revision: int,
        basis: dict[str, Any],
    ) -> dict[str, Any]:
        if (
            not canonical_resource_id
            or not canonical_view_id
            or canonical_view_revision < 1
            or not route_scope
            or not governed_scope_ref
            or not scope_ref
        ):
            raise CentralArtifactConflict(
                "artifact_read_grant_exact_view_required"
            )
        existing = db.execute(
            """SELECT * FROM artifact_read_grants
               WHERE owner_user_id=? AND canonical_resource_id=?
                 AND canonical_view_id=? AND scope_ref=?""",
            (
                principal.user_id,
                canonical_resource_id,
                canonical_view_id,
                scope_ref,
            ),
        ).fetchone()
        source_bindings = [dict(item) for item in source_bindings]
        provided_source_ids = {
            str(item["source_binding_id"]) for item in source_bindings
        }
        if existing is not None:
            for row in db.execute(
                """SELECT installed.*, binding.owner_endpoint_id,
                          binding.local_artifact_id,
                          binding.local_record_revision,
                          binding.binding_revision,
                          binding.full_content_digest
                   FROM artifact_read_grant_bindings installed
                   JOIN canonical_artifact_bindings binding
                     ON binding.source_binding_id=installed.source_binding_id
                   WHERE installed.grant_id=?
                     AND binding.canonical_resource_id=?
                     AND binding.binding_status='active'
                     AND binding.full_content_digest=?""",
                (
                    str(existing["grant_id"]),
                    canonical_resource_id,
                    full_content_digest,
                ),
            ).fetchall():
                source_binding_id = str(row["source_binding_id"])
                expected_artifact_view_id = "aview_" + sha256_text(
                    f"{row['local_artifact_id']}:{route_scope}:{governed_scope_ref}"
                ).removeprefix("sha256:")[:32]
                if (
                    source_binding_id in provided_source_ids
                    or str(row["artifact_view_id"])
                    != expected_artifact_view_id
                    or int(row["expected_artifact_view_revision"]) < 1
                ):
                    continue
                source_bindings.append(
                    {
                        "source_binding_id": source_binding_id,
                        "owner_endpoint_id": str(row["owner_endpoint_id"]),
                        "binding_revision": int(row["binding_revision"]),
                        "artifact_view_id": expected_artifact_view_id,
                        "artifact_view_revision": int(
                            row["expected_artifact_view_revision"]
                        ),
                        "local_record_revision": int(
                            row["local_record_revision"]
                        ),
                        "full_content_digest": str(
                            row["full_content_digest"]
                        ),
                        "installation_state": "pending",
                        "acknowledgement": {},
                    }
                )
        if existing:
            if (
                expected_grant_id != str(existing["grant_id"])
                or expected_grant_revision
                != int(existing["grant_revision"])
            ):
                raise CentralArtifactConflict(
                    "artifact_read_grant_exact_cas_required"
                )
            grant_id = str(existing["grant_id"])
            desired = {
                "canonical_view_revision": int(canonical_view_revision),
                "route_scope": route_scope,
                "acl_version": int(acl_version),
                "scope_lifecycle_epoch": int(scope_lifecycle_epoch),
                "operations_json": _canonical_json(operations),
                "principals_json": _canonical_json(principals),
                "canonical_record_revision": int(canonical_record_revision),
                "full_content_digest": full_content_digest,
                "state": "active",
                "basis_playbook_resource_id": str(
                    basis.get("playbook_resource_id", "")
                ),
                "basis_playbook_revision": int(
                    basis.get("playbook_revision", 0) or 0
                ),
                "basis_playbook_grant_id": str(
                    basis.get("playbook_grant_id", "")
                ),
            }
            # Every new, exact-CAS grant command advances the grant revision.
            # Same-command retries are returned from the immutable command
            # receipt before this method is reached.
            grant_revision = int(existing["grant_revision"]) + 1
            db.execute(
                """UPDATE artifact_read_grants SET canonical_view_revision=?,
                   route_scope=?, acl_version=?, scope_lifecycle_epoch=?,
                   operations_json=?, principals_json=?, canonical_record_revision=?,
                   full_content_digest=?, grant_revision=?, state='active',
                   basis_playbook_resource_id=?, basis_playbook_revision=?,
                   basis_playbook_grant_id=?, command_id=?, command_payload_hash=?,
                   updated_at=? WHERE grant_id=?""",
                (
                    desired["canonical_view_revision"],
                    desired["route_scope"],
                    acl_version,
                    scope_lifecycle_epoch,
                    desired["operations_json"],
                    desired["principals_json"],
                    canonical_record_revision,
                    full_content_digest,
                    grant_revision,
                    desired["basis_playbook_resource_id"],
                    desired["basis_playbook_revision"],
                    desired["basis_playbook_grant_id"],
                    str(command["command_id"]),
                    str(command["command_payload_hash"]),
                    now_iso(),
                    grant_id,
                ),
            )
        else:
            if expected_grant_id or expected_grant_revision:
                raise CentralArtifactConflict(
                    "artifact_read_grant_expected_existing_missing"
                )
            grant_id = artifact_read_grant_id(
                principal.user_id,
                canonical_resource_id,
                canonical_view_id,
                scope_ref,
            )
            grant_revision = 1
            now = now_iso()
            db.execute(
                """INSERT INTO artifact_read_grants(
                   grant_id, canonical_resource_id, canonical_view_id,
                   canonical_view_revision, route_scope, owner_user_id, scope_ref,
                   acl_version, scope_lifecycle_epoch, operations_json,
                   principals_json, canonical_record_revision,
                   full_content_digest, grant_revision, state,
                   basis_playbook_resource_id, basis_playbook_revision,
                   basis_playbook_grant_id, command_id,
                   command_payload_hash, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?,?,?,?,?,?,?)""",
                (
                    grant_id,
                    canonical_resource_id,
                    canonical_view_id,
                    canonical_view_revision,
                    route_scope,
                    principal.user_id,
                    scope_ref,
                    acl_version,
                    scope_lifecycle_epoch,
                    _canonical_json(operations),
                    _canonical_json(principals),
                    canonical_record_revision,
                    full_content_digest,
                    grant_revision,
                    str(basis.get("playbook_resource_id", "")),
                    int(basis.get("playbook_revision", 0) or 0),
                    str(basis.get("playbook_grant_id", "")),
                    str(command["command_id"]),
                    str(command["command_payload_hash"]),
                    now,
                    now,
                ),
            )
        for binding in source_bindings:
            if (
                not str(binding.get("artifact_view_id", ""))
                or int(binding.get("artifact_view_revision", 0) or 0) < 1
            ):
                raise CentralArtifactConflict(
                    "artifact_read_grant_exact_local_view_required"
                )
            directive_digest = artifact_read_grant_directive_digest(
                grant_id=grant_id,
                grant_revision=grant_revision,
                canonical_resource_id=canonical_resource_id,
                canonical_view_id=canonical_view_id,
                canonical_view_revision=canonical_view_revision,
                artifact_view_id=str(binding["artifact_view_id"]),
                expected_artifact_view_revision=int(
                    binding["artifact_view_revision"]
                ),
                route_scope=route_scope,
                governed_scope_ref=governed_scope_ref,
                source_binding_id=str(binding["source_binding_id"]),
                owner_endpoint_id=str(binding["owner_endpoint_id"]),
                scope_ref=scope_ref,
                acl_version=int(acl_version),
                scope_lifecycle_epoch=int(scope_lifecycle_epoch),
                operations=operations,
                expected_source_binding_revision=int(
                    binding["binding_revision"]
                ),
                expected_local_record_revision=int(
                    binding["local_record_revision"]
                ),
                expected_full_content_digest=str(
                    binding["full_content_digest"]
                ),
            )
            existing_binding = db.execute(
                """SELECT * FROM artifact_read_grant_bindings
                   WHERE grant_id=? AND source_binding_id=?""",
                (grant_id, str(binding["source_binding_id"])),
            ).fetchone()
            state = str(binding.get("installation_state", "pending"))
            if (
                existing_binding
                and str(existing_binding["installation_state"])
                == "acknowledged"
                and str(existing_binding["directive_digest"])
                == directive_digest
                and str(existing_binding["artifact_view_id"])
                == str(binding["artifact_view_id"])
                and int(
                    existing_binding["expected_artifact_view_revision"]
                )
                == int(binding["artifact_view_revision"])
                and int(existing_binding["expected_source_binding_revision"])
                == int(binding["binding_revision"])
                and int(existing_binding["expected_local_record_revision"])
                == int(binding["local_record_revision"])
                and str(existing_binding["expected_full_content_digest"])
                == str(binding["full_content_digest"])
            ):
                state = "acknowledged"
            db.execute(
                """INSERT INTO artifact_read_grant_bindings(
                   grant_id, source_binding_id, artifact_view_id,
                   expected_artifact_view_revision, owner_endpoint_id,
                   expected_source_binding_revision,
                   expected_local_record_revision,
                   expected_full_content_digest, installation_state,
                   directive_digest, acknowledgement_json, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(grant_id, source_binding_id) DO UPDATE SET
                   artifact_view_id=excluded.artifact_view_id,
                   expected_artifact_view_revision=excluded.expected_artifact_view_revision,
                   owner_endpoint_id=excluded.owner_endpoint_id,
                   expected_source_binding_revision=excluded.expected_source_binding_revision,
                   expected_local_record_revision=excluded.expected_local_record_revision,
                   expected_full_content_digest=excluded.expected_full_content_digest,
                   installation_state=excluded.installation_state,
                   directive_digest=excluded.directive_digest,
                   acknowledgement_json=excluded.acknowledgement_json,
                   updated_at=excluded.updated_at""",
                (
                    grant_id,
                    str(binding["source_binding_id"]),
                    str(binding["artifact_view_id"]),
                    int(binding["artifact_view_revision"]),
                    str(binding["owner_endpoint_id"]),
                    int(binding["binding_revision"]),
                    int(binding["local_record_revision"]),
                    str(binding["full_content_digest"]),
                    state,
                    directive_digest,
                    _canonical_json(
                        dict(binding.get("acknowledgement", {}))
                    )
                    if state == "acknowledged"
                    else "",
                    now_iso(),
                ),
            )
        active_source_ids = {
            str(item["source_binding_id"]) for item in source_bindings
        }
        if active_source_ids:
            placeholders = ",".join("?" for _ in active_source_ids)
            db.execute(
                f"""DELETE FROM artifact_read_grant_bindings
                    WHERE grant_id=?
                      AND source_binding_id NOT IN ({placeholders})""",
                (grant_id, *sorted(active_source_ids)),
            )
        counts = db.execute(
            """SELECT
               SUM(CASE WHEN installation_state='acknowledged' THEN 1 ELSE 0 END) AS acknowledged,
               SUM(CASE WHEN installation_state='pending' THEN 1 ELSE 0 END) AS pending
               FROM artifact_read_grant_bindings WHERE grant_id=?""",
            (grant_id,),
        ).fetchone()
        self._refresh_artifact_search_partitions(
            db,
            canonical_view_id,
        )
        return {
            "grant_id": grant_id,
            "grant_revision": grant_revision,
            "acknowledged_binding_count": int(counts["acknowledged"] or 0),
            "pending_binding_count": int(counts["pending"] or 0),
        }

    def _invalidate_source_binding_backing(
        self,
        db: sqlite3.Connection,
        source_binding_id: str,
    ) -> list[str]:
        """Invalidate exact grants backed by one moved/unregistered source.

        Canonical Artifact and cview history remain intact.  Only the stale
        installation proof is withdrawn; another acknowledged exact mirror
        continues to back the same cview independently.
        """

        rows = db.execute(
            """SELECT installed.grant_id, grant.canonical_view_id
               FROM artifact_read_grant_bindings AS installed
               JOIN artifact_read_grants AS grant
                 ON grant.grant_id=installed.grant_id
               WHERE installed.source_binding_id=?
                 AND installed.installation_state<>'withdrawn'""",
            (source_binding_id,),
        ).fetchall()
        if not rows:
            return []
        now = now_iso()
        db.execute(
            """UPDATE artifact_read_grant_bindings
               SET installation_state='withdrawn', acknowledgement_json='',
                   updated_at=?
               WHERE source_binding_id=?
                 AND installation_state<>'withdrawn'""",
            (now, source_binding_id),
        )
        grant_ids = sorted({str(row["grant_id"]) for row in rows})
        for grant_id in grant_ids:
            exact_backing = db.execute(
                """SELECT 1
                   FROM artifact_read_grants AS grant
                   JOIN canonical_artifact_views AS view
                     ON view.canonical_view_id=grant.canonical_view_id
                   JOIN canonical_artifacts AS artifact
                     ON artifact.canonical_resource_id=
                        view.canonical_resource_id
                   JOIN artifact_read_grant_bindings AS installed
                     ON installed.grant_id=grant.grant_id
                   JOIN canonical_artifact_bindings AS binding
                     ON binding.source_binding_id=
                        installed.source_binding_id
                   WHERE grant.grant_id=?
                     AND grant.state='active'
                     AND view.lifecycle_status='active'
                     AND artifact.lifecycle_status='active'
                     AND grant.canonical_resource_id=
                         view.canonical_resource_id
                     AND grant.route_scope=view.route_scope
                     AND grant.canonical_view_revision=view.view_revision
                     AND grant.canonical_record_revision=
                         artifact.canonical_record_revision
                     AND grant.full_content_digest=
                         artifact.full_content_digest
                     AND installed.installation_state='acknowledged'
                     AND installed.expected_source_binding_revision=
                         binding.binding_revision
                     AND installed.expected_local_record_revision=
                         binding.local_record_revision
                     AND installed.expected_full_content_digest=
                         binding.full_content_digest
                     AND installed.expected_full_content_digest=
                         artifact.full_content_digest
                     AND installed.expected_artifact_view_revision>=1
                     AND installed.acknowledgement_json<>''
                     AND installed.owner_endpoint_id=
                         binding.owner_endpoint_id
                     AND binding.canonical_resource_id=
                         grant.canonical_resource_id
                     AND binding.binding_status='active'
                   LIMIT 1""",
                (grant_id,),
            ).fetchone()
            if exact_backing is None:
                db.execute(
                    """UPDATE artifact_read_grants
                       SET state='withdrawn', updated_at=?
                       WHERE grant_id=?""",
                    (now, grant_id),
                )
        canonical_view_ids = sorted(
            {str(row["canonical_view_id"]) for row in rows}
        )
        for canonical_view_id in canonical_view_ids:
            self._refresh_artifact_search_partitions(
                db,
                canonical_view_id,
            )
        return canonical_view_ids

    def _apply_move(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        payload: dict[str, Any],
        principal: AuthenticatedArtifactPrincipal,
    ) -> dict[str, Any]:
        binding = self._owned_binding(db, payload, principal)
        local_record_revision = self._require_local_binding_progress(binding, payload)
        revision = int(binding["binding_revision"]) + 1
        now = now_iso()
        db.execute(
            """UPDATE canonical_artifact_bindings
                SET binding_status='active', binding_revision=?,
                    local_record_revision=?, updated_at=?
                WHERE source_binding_id=?""",
            (revision, local_record_revision, now, str(binding["source_binding_id"])),
        )
        self._invalidate_source_binding_backing(
            db,
            str(binding["source_binding_id"]),
        )
        return self._terminal_binding_change(
            db,
            command,
            binding,
            principal,
            "move",
            revision,
            local_record_revision,
        )

    def _apply_unregister(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        payload: dict[str, Any],
        principal: AuthenticatedArtifactPrincipal,
    ) -> dict[str, Any]:
        binding = self._owned_binding(db, payload, principal)
        local_record_revision = self._require_local_binding_progress(binding, payload)
        revision = int(binding["binding_revision"]) + 1
        db.execute(
            """UPDATE canonical_artifact_bindings SET binding_status='unregistered', binding_revision=?,
                local_record_revision=?, updated_at=? WHERE source_binding_id=?""",
            (revision, local_record_revision, now_iso(), str(binding["source_binding_id"])),
        )
        self._invalidate_source_binding_backing(
            db,
            str(binding["source_binding_id"]),
        )
        return self._terminal_binding_change(
            db,
            command,
            binding,
            principal,
            "unregister_binding",
            revision,
            local_record_revision,
        )

    def _apply_revoke(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        payload: dict[str, Any],
        principal: AuthenticatedArtifactPrincipal,
        approval_principal: AuthenticatedArtifactPrincipal | None,
    ) -> dict[str, Any]:
        canonical_id = str(payload.get("canonical_resource_id", ""))
        record = db.execute("SELECT * FROM canonical_artifacts WHERE canonical_resource_id=?", (canonical_id,)).fetchone()
        if record is None:
            return self._terminal_no_commit(db, command, "rejected", "canonical_resource_not_found", principal)
        base_revision = int(payload.get("base_canonical_record_revision", 0) or 0)
        base_digest = str(payload.get("base_canonical_content_digest", ""))
        if base_revision != int(record["canonical_record_revision"]) or base_digest != str(record["full_content_digest"]):
            return self._terminal_no_commit(db, command, "conflict", "canonical_revoke_base_conflict", principal)
        active = db.execute(
            "SELECT * FROM canonical_artifact_bindings WHERE canonical_resource_id=? AND binding_status='active'",
            (canonical_id,),
        ).fetchall()
        views = db.execute(
            """SELECT * FROM canonical_artifact_views
               WHERE canonical_resource_id=? AND lifecycle_status='active'""",
            (canonical_id,),
        ).fetchall()
        design_scopes = {
            str(item["governed_scope_ref"])
            for item in views
            if str(item["route_scope"]) == "design_thinking"
            and str(item["governed_scope_ref"])
        }
        design_parent_targets: set[str] = set()
        for item in views:
            if str(item["route_scope"]) == "design_thinking":
                design_parent_targets.update(
                    self._design_parent_search_targets(
                        db, str(item["canonical_view_id"])
                    )
                )
        project_scope_refs = {
            str(item["governed_scope_ref"])
            for item in views
            if str(item["visibility"]) == "project"
            and str(item["governed_scope_ref"])
        }
        if (
            project_scope_refs
            and not principal.is_admin
            and not project_scope_refs.issubset(principal.scope_grants)
        ):
            raise CentralArtifactPermissionDenied(
                "artifact_canonical_revoke_scope_required"
            )
        private_allowed = (
            bool(views)
            and all(
                str(item["visibility"]) == "private"
                and str(item["owner_user_id"]) == principal.user_id
                for item in views
            )
            and len(active) <= 1
            and all(str(item["owner_user_id"]) == principal.user_id for item in active)
        )
        authorizer = approval_principal or principal
        maintainer_allowed = (
            (
                authorizer.is_admin
                or (
                    bool(views)
                    and all(
                        str(item["governed_scope_ref"])
                        in authorizer.maintainer_scopes
                        for item in views
                    )
                )
            )
            and len(active) == 0
        )
        if not (private_allowed or maintainer_allowed):
            return self._enter_review(
                db,
                command,
                "canonical_revoke_guard",
            )
        now = now_iso()
        accepted_revision = int(record["canonical_record_revision"]) + 1
        db.execute(
            "UPDATE canonical_artifacts SET lifecycle_status='revoked', canonical_record_revision=canonical_record_revision+1, updated_at=? WHERE canonical_resource_id=?",
            (now, canonical_id),
        )
        db.execute(
            "UPDATE canonical_artifact_bindings SET binding_status='unregistered', binding_revision=binding_revision+1, updated_at=? WHERE canonical_resource_id=?",
            (now, canonical_id),
        )
        db.execute(
            """UPDATE canonical_artifact_views
               SET lifecycle_status='revoked', updated_at=?
               WHERE canonical_resource_id=?""",
            (now, canonical_id),
        )
        db.execute(
            "DELETE FROM artifact_search_documents WHERE canonical_resource_id=?",
            (canonical_id,),
        )
        for design_scope in sorted(design_scopes):
            design_parent_targets.update(
                self._reconcile_design_memberships(
                    db,
                    design_scope,
                    updated_at=now,
                )
            )
        self._refresh_design_parent_search_documents(
            db,
            design_parent_targets,
            updated_at=now,
        )
        cursor = self._append_change(
            db,
            canonical_id,
            str(record["owner_user_id"]),
            str(views[0]["governed_scope_ref"]) if views else "",
            "revoke_canonical",
            {"canonical_resource_id": canonical_id, "lifecycle_status": "revoked"},
        )
        db.execute("UPDATE canonical_artifacts SET last_change_cursor=? WHERE canonical_resource_id=?", (cursor, canonical_id))
        receipt = {
            "command_id": str(command["command_id"]),
            "command_payload_hash": str(command["command_payload_hash"]),
            "terminal_status": "completed",
            "action": "revoke_canonical",
            "canonical_resource_id": canonical_id,
            "accepted_canonical_record_revision": accepted_revision,
            "accepted_full_content_digest": str(record["full_content_digest"]),
            "binding_action": "revoked",
            "change_cursor": cursor,
            "completed_at": now,
        }
        self._commit_receipt(db, command, receipt, cursor, _random_id("acommit"))
        return receipt

    def _terminal_binding_change(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        binding: sqlite3.Row,
        principal: AuthenticatedArtifactPrincipal,
        action: str,
        binding_revision: int,
        local_record_revision: int,
    ) -> dict[str, Any]:
        record = db.execute(
            "SELECT * FROM canonical_artifacts WHERE canonical_resource_id=?",
            (str(binding["canonical_resource_id"]),),
        ).fetchone()
        now = now_iso()
        cursor = self._append_change(
            db,
            str(binding["canonical_resource_id"]),
            principal.user_id,
            str(record["scope_ref"]),
            action,
            {
                "canonical_resource_id": str(binding["canonical_resource_id"]),
                "source_binding_id": str(binding["source_binding_id"]),
                "binding_revision": binding_revision,
                "local_artifact_id": str(binding["local_artifact_id"]),
                "local_binding_id": str(binding["local_binding_id"]),
                "local_record_revision": local_record_revision,
            },
        )
        db.execute(
            "UPDATE canonical_artifacts SET last_change_cursor=?, updated_at=? WHERE canonical_resource_id=?",
            (cursor, now, str(binding["canonical_resource_id"])),
        )
        receipt = {
            "command_id": str(command["command_id"]),
            "command_payload_hash": str(command["command_payload_hash"]),
            "terminal_status": "completed",
            "action": action,
            "canonical_resource_id": str(binding["canonical_resource_id"]),
            "accepted_canonical_record_revision": int(record["canonical_record_revision"]),
            "accepted_full_content_digest": str(record["full_content_digest"]),
            "source_binding_id": str(binding["source_binding_id"]),
            "binding_revision": binding_revision,
            "local_artifact_id": str(binding["local_artifact_id"]),
            "local_binding_id": str(binding["local_binding_id"]),
            "accepted_local_record_revision": local_record_revision,
            "binding_action": (
                "bound"
                if action == "move"
                and str(binding["binding_status"]) != "active"
                else "unchanged"
                if action == "move"
                else "unregistered"
            ),
            "change_cursor": cursor,
            "completed_at": now,
        }
        self._commit_receipt(db, command, receipt, cursor, _random_id("acommit"))
        return receipt

    def _terminal_no_commit(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        status: str,
        reason: str,
        principal: AuthenticatedArtifactPrincipal,
        *,
        decided_by: str = "",
    ) -> dict[str, Any]:
        now = now_iso()
        receipt = {
            "command_id": str(command["command_id"]),
            "command_payload_hash": str(command["command_payload_hash"]),
            "terminal_status": status,
            "action": "no_commit",
            "reason": reason,
            "completed_at": now,
            "principal_subject": principal.subject,
            "change_cursor": 0,
        }
        if decided_by:
            receipt["decided_by"] = decided_by
        self._commit_receipt(db, command, receipt, 0, _random_id("acommit"))
        return receipt

    def _commit_receipt(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        receipt: dict[str, Any],
        change_cursor: int,
        commit_id: str,
    ) -> None:
        now = now_iso()
        existing = db.execute(
            "SELECT receipt_json FROM artifact_command_receipts WHERE command_id=?",
            (str(command["command_id"]),),
        ).fetchone()
        receipt_json = _canonical_json(receipt)
        if existing:
            if str(existing["receipt_json"]) != receipt_json:
                raise CentralArtifactConflict("artifact_receipt_conflict")
            return
        journal = db.execute("SELECT commit_id FROM artifact_commit_journal WHERE commit_id=?", (commit_id,)).fetchone()
        if journal is None:
            db.execute(
                "INSERT INTO artifact_commit_journal(commit_id,command_id,command_payload_hash,commit_state,decision_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (commit_id, str(command["command_id"]), str(command["command_payload_hash"]), "prepared", receipt_json, now, now),
            )
        db.execute(
            "INSERT INTO artifact_command_receipts(command_id,command_payload_hash,terminal_status,receipt_json,change_cursor,created_at) VALUES(?,?,?,?,?,?)",
            (
                str(command["command_id"]),
                str(command["command_payload_hash"]),
                str(receipt["terminal_status"]),
                receipt_json,
                change_cursor,
                now,
            ),
        )
        db.execute(
            """UPDATE artifact_commands
               SET status=?, status_reason=?, status_cursor=status_cursor+1,
                   retry_at=0, lease_owner='', lease_expires_at=0,
                   updated_at=?
               WHERE command_id=?""",
            (str(receipt["terminal_status"]), str(receipt.get("reason", "")), now, str(command["command_id"])),
        )
        db.execute(
            "UPDATE artifact_commit_journal SET commit_state='committed', decision_json=?, updated_at=? WHERE commit_id=?",
            (receipt_json, now, commit_id),
        )

    def _lease_command(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        worker_id: str,
        *,
        lease_seconds: int,
        now_epoch: float | None = None,
        expected_status_cursor: int | None = None,
    ) -> sqlite3.Row:
        if not worker_id:
            raise CentralArtifactConflict("artifact_worker_id_required")
        if expected_status_cursor is not None:
            self._require_expected_status_cursor(
                command,
                expected_status_cursor,
            )
        current_status = str(command["status"])
        if current_status not in {"queued", "retryable", "review_required"}:
            raise CentralArtifactConflict("artifact_command_not_leaseable")
        now_value = time.time() if now_epoch is None else float(now_epoch)
        if (
            current_status == "retryable"
            and float(command["retry_at"]) > now_value
        ):
            raise CentralArtifactConflict("artifact_command_retry_not_due")
        db.execute(
            """UPDATE artifact_commands
               SET status='leased', status_reason='',
                   status_cursor=status_cursor+1,
                   attempt_count=attempt_count+1, retry_at=0,
                   lease_owner=?, lease_expires_at=?, updated_at=?
               WHERE command_id=?""",
            (
                worker_id,
                now_value + max(1, int(lease_seconds)),
                now_iso(),
                str(command["command_id"]),
            ),
        )
        return self._command_row(db, str(command["command_id"]))

    def _mark_command_retryable(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        reason: str,
        *,
        now_epoch: float,
    ) -> sqlite3.Row:
        if str(command["status"]) != "leased":
            raise CentralArtifactConflict("artifact_command_lease_required")
        attempt_count = max(1, int(command["attempt_count"]))
        exponent = min(16, attempt_count - 1)
        delay = min(
            ARTIFACT_COMMAND_RETRY_MAX_SECONDS,
            ARTIFACT_COMMAND_RETRY_BASE_SECONDS * (2 ** exponent),
        )
        db.execute(
            """UPDATE artifact_commands
               SET status='retryable', status_reason=?,
                   status_cursor=status_cursor+1, retry_at=?,
                   lease_owner='', lease_expires_at=0, updated_at=?
               WHERE command_id=?""",
            (
                str(reason)[:500] or "artifact_command_retryable",
                float(now_epoch) + float(delay),
                now_iso(),
                str(command["command_id"]),
            ),
        )
        return self._command_row(db, str(command["command_id"]))

    def _enter_review(
        self,
        db: sqlite3.Connection,
        command: sqlite3.Row,
        reason: str,
    ) -> dict[str, Any]:
        if str(command["status"]) != "leased":
            raise CentralArtifactConflict("artifact_command_lease_required")
        review_id = _random_id("areview")
        review_deadline_at = time.time() + ARTIFACT_REVIEW_DEADLINE_SECONDS
        review_reason = str(reason)[:500] or "artifact_review_required"
        db.execute(
            """UPDATE artifact_commands
               SET status='review_required', status_reason=?,
                   status_cursor=status_cursor+1,
                   retry_at=0, lease_owner='', lease_expires_at=0,
                   review_id=?, review_reason=?, review_deadline_at=?,
                   updated_at=?
               WHERE command_id=?""",
            (
                review_reason,
                review_id,
                review_reason,
                review_deadline_at,
                now_iso(),
                str(command["command_id"]),
            ),
        )
        return self._status_dict(
            db,
            self._command_row(db, str(command["command_id"])),
        )

    def _expire_due_reviews(
        self,
        db: sqlite3.Connection,
        now_epoch: float,
    ) -> list[sqlite3.Row]:
        due = db.execute(
            """SELECT * FROM artifact_commands
               WHERE status='review_required'
                 AND review_deadline_at>0 AND review_deadline_at<=?
               ORDER BY submit_sequence""",
            (float(now_epoch),),
        ).fetchall()
        for command in due:
            self._terminal_no_commit(
                db,
                command,
                "rejected",
                "artifact_review_deadline_expired",
                self._command_principal(command),
                decided_by="system:artifact-review-deadline",
            )
        return list(due)

    @staticmethod
    def _require_expected_status_cursor(
        command: sqlite3.Row,
        expected_status_cursor: int,
    ) -> None:
        try:
            expected = int(expected_status_cursor)
        except (TypeError, ValueError) as exc:
            raise CentralArtifactConflict(
                "artifact_command_status_cursor_invalid"
            ) from exc
        if expected <= 0:
            raise CentralArtifactConflict(
                "artifact_command_status_cursor_invalid"
            )
        if int(command["status_cursor"]) != expected:
            raise CentralArtifactConflict(
                "artifact_command_status_cursor_conflict"
            )

    @staticmethod
    def _review_scope_ref(command: sqlite3.Row) -> str:
        payload = _json_payload(command)
        return str(
            payload.get("scope_ref", "")
            or payload.get("view_scope_ref", "")
        ).strip()

    def _review_authorized(
        self,
        command: sqlite3.Row,
        principal: AuthenticatedArtifactPrincipal,
    ) -> bool:
        if principal.is_admin:
            return True
        scope_ref = self._review_scope_ref(command)
        return bool(scope_ref and scope_ref in principal.maintainer_scopes)

    def _owned_binding(
        self,
        db: sqlite3.Connection,
        payload: dict[str, Any],
        principal: AuthenticatedArtifactPrincipal,
    ) -> sqlite3.Row:
        source_binding_id = str(payload.get("source_binding_id", ""))
        if source_binding_id:
            row = db.execute(
                "SELECT * FROM canonical_artifact_bindings WHERE source_binding_id=?",
                (source_binding_id,),
            ).fetchone()
        else:
            key = sha256_text(
                f"{principal.user_id}:{principal.endpoint_id}:"
                f"{payload.get('local_artifact_id','')}:{payload.get('local_binding_id','')}"
            )
            row = db.execute("SELECT * FROM canonical_artifact_bindings WHERE binding_key=?", (key,)).fetchone()
        if row is None:
            raise CentralArtifactConflict("artifact_source_binding_not_found")
        if str(row["owner_user_id"]) != principal.user_id or str(row["owner_endpoint_id"]) != principal.endpoint_id:
            raise CentralArtifactPermissionDenied("artifact_source_binding_owner_required")
        if (
            str(payload.get("local_artifact_id", "")) != str(row["local_artifact_id"])
            or str(payload.get("local_binding_id", "")) != str(row["local_binding_id"])
        ):
            raise CentralArtifactConflict("artifact_source_binding_identity_mismatch")
        return row

    def _require_local_binding_progress(
        self,
        binding: sqlite3.Row,
        payload: dict[str, Any],
    ) -> int:
        local_record_revision = int(payload.get("local_record_revision", 0) or 0)
        if local_record_revision <= int(binding["local_record_revision"]):
            raise CentralArtifactConflict("artifact_local_record_revision_not_advanced")
        if str(payload.get("full_content_digest", "")) != str(binding["full_content_digest"]):
            raise CentralArtifactConflict("artifact_local_binding_digest_mismatch")
        return local_record_revision

    def _append_change(
        self,
        db: sqlite3.Connection,
        canonical_resource_id: str,
        owner_user_id: str,
        scope_ref: str,
        change_type: str,
        payload: dict[str, Any],
    ) -> int:
        cursor = db.execute(
            "INSERT INTO artifact_change_feed(canonical_resource_id,owner_user_id,scope_ref,change_type,payload_json,created_at) VALUES(?,?,?,?,?,?)",
            (canonical_resource_id, owner_user_id, scope_ref, change_type, _canonical_json(payload), now_iso()),
        ).lastrowid
        return int(cursor)

    def _status_dict(self, db: sqlite3.Connection, command: sqlite3.Row) -> dict[str, Any]:
        receipt = db.execute(
            "SELECT receipt_json FROM artifact_command_receipts WHERE command_id=?",
            (str(command["command_id"]),),
        ).fetchone()
        result = {
            "command_id": str(command["command_id"]),
            "command_payload_hash": str(command["command_payload_hash"]),
            "submit_sequence": int(command["submit_sequence"]),
            "operation": str(command["operation"]),
            "status": str(command["status"]),
            "status_cursor": int(command["status_cursor"]),
            "attempt_count": int(command["attempt_count"]),
            "reason": str(command["status_reason"]),
            "updated_at": str(command["updated_at"]),
        }
        if str(command["status"]) == "leased":
            result.update(
                {
                    "lease_owner": str(command["lease_owner"]),
                    "lease_expires_at": float(command["lease_expires_at"]),
                }
            )
        elif str(command["status"]) == "retryable":
            result["retry_at"] = float(command["retry_at"])
        elif str(command["status"]) == "review_required":
            result.update(
                {
                    "review_id": str(command["review_id"]),
                    "review_reason": str(command["review_reason"]),
                    "review_deadline_at": float(command["review_deadline_at"]),
                    "review_scope_ref": self._review_scope_ref(command),
                }
            )
        if receipt:
            result["terminal_receipt"] = json.loads(str(receipt["receipt_json"]))
        return result

    def _command_row(self, db: sqlite3.Connection, command_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM artifact_commands WHERE command_id=?", (command_id,)).fetchone()
        if row is None:
            raise CentralArtifactConflict("artifact_command_not_found")
        return row

    def _require_command_visibility(self, command: sqlite3.Row, principal: AuthenticatedArtifactPrincipal) -> None:
        if principal.is_admin:
            return
        if str(command["principal_user_id"]) != principal.user_id:
            raise CentralArtifactPermissionDenied("artifact_command_not_visible")

    @staticmethod
    def _require_current_command_principal(
        command: sqlite3.Row,
        principal: AuthenticatedArtifactPrincipal,
    ) -> None:
        if (
            str(command["principal_user_id"]) != principal.user_id
            or str(command["principal_endpoint_id"]) != principal.endpoint_id
        ):
            raise CentralArtifactPermissionDenied(
                "artifact_command_current_endpoint_required"
            )

    def _command_principal(self, command: sqlite3.Row) -> AuthenticatedArtifactPrincipal:
        return AuthenticatedArtifactPrincipal(
            str(command["principal_user_id"]),
            str(command["principal_endpoint_id"]),
            frozenset(str(item) for item in json.loads(str(command["auth_scope_grants_json"]))),
            frozenset(str(item) for item in json.loads(str(command["auth_maintainer_scopes_json"]))),
            bool(command["auth_is_admin"]),
            {
                str(key): int(value)
                for key, value in json.loads(
                    str(command["auth_scope_acl_versions_json"])
                ).items()
            },
            {
                str(key): int(value)
                for key, value in json.loads(
                    str(command["auth_scope_lifecycle_epochs_json"])
                ).items()
            },
        )

    def _next_submit_sequence(self, db: sqlite3.Connection) -> int:
        row = db.execute("SELECT value FROM registry_meta WHERE key='submit_sequence'").fetchone()
        value = int(row["value"] if row else 0) + 1
        db.execute(
            "INSERT INTO registry_meta(key,value) VALUES('submit_sequence',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(value),),
        )
        return value

    def _view_visible(
        self,
        db: sqlite3.Connection,
        view: sqlite3.Row,
        principal: AuthenticatedArtifactPrincipal,
    ) -> bool:
        if principal.is_admin:
            return True
        if (
            str(view["visibility"]) == "private"
            and str(view["owner_user_id"]) == principal.user_id
        ):
            return True
        grants = db.execute(
            """SELECT DISTINCT grant.*,
                      artifact.canonical_record_revision AS current_record_revision,
                      artifact.full_content_digest AS current_content_digest
               FROM artifact_read_grants AS grant
               JOIN canonical_artifacts AS artifact
                 ON artifact.canonical_resource_id=grant.canonical_resource_id
               JOIN artifact_read_grant_bindings AS installed
                 ON installed.grant_id=grant.grant_id
               JOIN canonical_artifact_bindings AS binding
                 ON binding.source_binding_id=installed.source_binding_id
               WHERE grant.canonical_view_id=? AND grant.state='active'
                 AND artifact.lifecycle_status='active'
                 AND installed.installation_state='acknowledged'
                 AND installed.expected_source_binding_revision=
                     binding.binding_revision
                 AND installed.expected_local_record_revision=
                     binding.local_record_revision
                 AND installed.expected_full_content_digest=
                     binding.full_content_digest
                 AND installed.expected_artifact_view_revision>=1
                 AND installed.acknowledgement_json<>''
                 AND installed.owner_endpoint_id=binding.owner_endpoint_id
                 AND binding.canonical_resource_id=
                     grant.canonical_resource_id
                 AND binding.binding_status='active'
                 AND binding.full_content_digest=grant.full_content_digest""",
            (str(view["canonical_view_id"]),),
        ).fetchall()
        for grant in grants:
            scope_ref = str(grant["scope_ref"])
            principals = {
                str(item)
                for item in json.loads(str(grant["principals_json"]))
            }
            if (
                principal.user_id not in principals
                and scope_ref not in principal.scope_grants
            ):
                continue
            if (
                int(grant["canonical_view_revision"])
                != int(view["view_revision"])
                or int(grant["canonical_record_revision"])
                != int(grant["current_record_revision"])
                or str(grant["full_content_digest"])
                != str(grant["current_content_digest"])
            ):
                continue
            if (
                int(principal.scope_acl_versions.get(scope_ref, 0) or 0)
                != int(grant["acl_version"])
                or int(
                    principal.scope_lifecycle_epochs.get(scope_ref, 0)
                    or 0
                )
                != int(grant["scope_lifecycle_epoch"])
            ):
                continue
            return True
        return False

    def _batch_visible_view_ids(
        self,
        db: sqlite3.Connection,
        views: Sequence[sqlite3.Row],
        principal: AuthenticatedArtifactPrincipal,
    ) -> set[str]:
        """Batch equivalent of `_view_visible` avoiding N+1 grant table scans."""
        visible: set[str] = set()
        if not views:
            return visible
        if principal.is_admin:
            return {str(v["canonical_view_id"]) for v in views}

        views_needing_grant: dict[str, sqlite3.Row] = {}
        for view in views:
            vid = str(view["canonical_view_id"])
            if (
                str(view["visibility"]) == "private"
                and str(view["owner_user_id"]) == principal.user_id
            ):
                visible.add(vid)
            else:
                views_needing_grant[vid] = view

        if not views_needing_grant:
            return visible

        pending_vids = list(views_needing_grant.keys())
        for chunk_start in range(0, len(pending_vids), 400):
            chunk = pending_vids[chunk_start : chunk_start + 400]
            marks = ",".join("?" for _ in chunk)
            grants = db.execute(
                f"""SELECT DISTINCT grant.canonical_view_id,
                          grant.scope_ref,
                          grant.principals_json,
                          grant.canonical_view_revision,
                          grant.canonical_record_revision,
                          grant.full_content_digest,
                          grant.acl_version,
                          grant.scope_lifecycle_epoch,
                          artifact.canonical_record_revision AS current_record_revision,
                          artifact.full_content_digest AS current_content_digest
                   FROM artifact_read_grants AS grant
                   JOIN canonical_artifacts AS artifact
                     ON artifact.canonical_resource_id=grant.canonical_resource_id
                   JOIN artifact_read_grant_bindings AS installed
                     ON installed.grant_id=grant.grant_id
                   JOIN canonical_artifact_bindings AS binding
                     ON binding.source_binding_id=installed.source_binding_id
                   WHERE grant.canonical_view_id IN ({marks}) AND grant.state='active'
                     AND artifact.lifecycle_status='active'
                     AND installed.installation_state='acknowledged'
                     AND installed.expected_source_binding_revision=
                         binding.binding_revision
                     AND installed.expected_local_record_revision=
                         binding.local_record_revision
                     AND installed.expected_full_content_digest=
                         binding.full_content_digest
                     AND installed.expected_artifact_view_revision>=1
                     AND installed.acknowledgement_json<>''
                     AND installed.owner_endpoint_id=binding.owner_endpoint_id
                     AND binding.canonical_resource_id=
                         grant.canonical_resource_id
                     AND binding.binding_status='active'
                     AND binding.full_content_digest=grant.full_content_digest""",
                chunk,
            ).fetchall()
            for grant in grants:
                vid = str(grant["canonical_view_id"])
                if vid in visible:
                    continue
                view = views_needing_grant.get(vid)
                if view is None:
                    continue
                scope_ref = str(grant["scope_ref"])
                principals = {
                    str(item)
                    for item in json.loads(str(grant["principals_json"]))
                }
                if (
                    principal.user_id not in principals
                    and scope_ref not in principal.scope_grants
                ):
                    continue
                if (
                    int(grant["canonical_view_revision"])
                    != int(view["view_revision"])
                    or int(grant["canonical_record_revision"])
                    != int(grant["current_record_revision"])
                    or str(grant["full_content_digest"])
                    != str(grant["current_content_digest"])
                ):
                    continue
                if (
                    int(principal.scope_acl_versions.get(scope_ref, 0) or 0)
                    != int(grant["acl_version"])
                    or int(
                        principal.scope_lifecycle_epochs.get(scope_ref, 0)
                        or 0
                    )
                    != int(grant["scope_lifecycle_epoch"])
                ):
                    continue
                visible.add(vid)
        return visible

    def _visible_views(
        self,
        db: sqlite3.Connection,
        canonical_resource_id: str,
        principal: AuthenticatedArtifactPrincipal,
        *,
        include_inactive: bool = False,
    ) -> list[sqlite3.Row]:
        status_clause = "" if include_inactive else " AND lifecycle_status='active'"
        rows = db.execute(
            """SELECT * FROM canonical_artifact_views
               WHERE canonical_resource_id=?"""
            + status_clause
            + " ORDER BY route_scope, governed_scope_ref, canonical_view_id",
            (canonical_resource_id,),
        ).fetchall()
        return [
            item for item in rows if self._view_visible(db, item, principal)
        ]

    def _canonical_record(
        self,
        db: sqlite3.Connection,
        record: sqlite3.Row,
        principal: AuthenticatedArtifactPrincipal,
    ) -> dict[str, Any]:
        bindings = db.execute(
            """SELECT source_binding_id, owner_user_id, owner_endpoint_id, full_content_digest,
                binding_revision, binding_status, endpoint_status, updated_at
                FROM canonical_artifact_bindings WHERE canonical_resource_id=? ORDER BY source_binding_id""",
            (str(record["canonical_resource_id"]),),
        ).fetchall()
        # A visible canonical view does not grant discovery of every machine
        # and contributor that backs the same canonical Artifact.  Catalog is
        # a caller projection: only the caller's own source bindings (or the
        # explicit central admin view) may leave this boundary.
        visible_bindings = [
            item
            for item in bindings
            if principal.is_admin
            or str(item["owner_user_id"]) == principal.user_id
        ]
        views = self._visible_views(
            db,
            str(record["canonical_resource_id"]),
            principal,
            include_inactive=(
                str(record["lifecycle_status"]) != "active"
            ),
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "canonical_resource_id": str(record["canonical_resource_id"]),
            "canonical_record_revision": int(record["canonical_record_revision"]),
            "full_content_digest": str(record["full_content_digest"]),
            "owner_user_id": str(record["owner_user_id"]),
            "lifecycle_status": str(record["lifecycle_status"]),
            "views": [
                {
                    "canonical_view_id": str(item["canonical_view_id"]),
                    "route_scope": str(item["route_scope"]),
                    "governed_scope_ref": str(
                        item["governed_scope_ref"]
                    ),
                    "visibility": str(item["visibility"]),
                    "owner_user_id": str(item["owner_user_id"]),
                    "lifecycle_status": str(item["lifecycle_status"]),
                    "view_revision": int(item["view_revision"]),
                    "manifest": json.loads(str(item["manifest_json"])),
                    "last_change_cursor": int(
                        item["last_change_cursor"]
                    ),
                }
                for item in views
            ],
            "source_bindings": [dict(item) for item in visible_bindings],
            "visible_source_binding_count": len(visible_bindings),
            "source_binding_projection": (
                "central_admin" if principal.is_admin else "caller_owned"
            ),
            "last_change_cursor": int(record["last_change_cursor"]),
            "updated_at": str(record["updated_at"]),
        }

    def _resource_projection(
        self,
        db: sqlite3.Connection,
        record: sqlite3.Row,
        principal: AuthenticatedArtifactPrincipal,
        view: sqlite3.Row,
    ) -> dict[str, Any]:
        manifest = json.loads(str(view["manifest_json"]))
        steward_row = db.execute(
            """SELECT projection_json FROM artifact_steward_projections
               WHERE canonical_view_id=? AND source_view_revision=?""",
            (
                str(view["canonical_view_id"]),
                int(view["view_revision"]),
            ),
        ).fetchone()
        steward = (
            json.loads(str(steward_row["projection_json"]))
            if steward_row is not None
            else {}
        )
        search_document = db.execute(
            "SELECT updated_at FROM artifact_search_documents "
            "WHERE canonical_view_id=?",
            (str(view["canonical_view_id"]),),
        ).fetchone()
        raw_index = manifest.get("content_index", {})
        content_index = dict(raw_index) if isinstance(raw_index, dict) else {}
        summary = str(
            steward.get("summary")
            or content_index.get("summary")
            or manifest.get("description")
            or manifest.get("summary")
            or ""
        )
        if str(view["route_scope"]) == "user_distillation":
            strategy = str(manifest["content_strategy"])
        elif str(view["route_scope"]) in {
            "project_context_assets",
            "design_thinking",
        }:
            # These Route contracts publish canonical Artifact metadata while
            # serving authorized content through owner read-through.  Unlike
            # User components, this is a fixed Route contract, not a missing
            # manifest field fallback.
            strategy = "owner_read_through"
        else:
            raise CentralArtifactConflict(
                "artifact_projection_route_scope_invalid"
            )
        remote_mode = "owner_read_through" if strategy == "owner_read_through" else "reference_only"
        caller = f"user:{principal.user_id}"
        project_visible = str(view["visibility"]) == "project"
        result = {
            "resource_id": str(view["canonical_view_id"]),
            "resource_type": str(manifest.get("resource_type", "artifact")),
            "title": str(manifest.get("title") or "Artifact"),
            "description": str(
                steward.get("summary")
                or manifest.get("description")
                or manifest.get("summary")
                or summary
            ),
            "owner_user_id": str(record["owner_user_id"]),
            "space": "workspace" if project_visible else "personal",
            "workspace_id": str(manifest.get("workspace_id", "")),
            "visibility": "workspace" if project_visible else "private",
            "source": {
                "source_type": "canonical_artifact",
                "locator": "",
                "path_display": (
                    safe_design_member_binding_display(
                        manifest.get("binding_display", "")
                    )
                    if str(view["route_scope"]) == "design_thinking"
                    else str(manifest.get("binding_display", ""))
                ),
                "repo_fingerprint": str(manifest.get("repo_fingerprint", "")),
                "relative_path": "",
                "owner_endpoint_id": "",
                "last_known_hash": str(record["full_content_digest"]),
                "metadata": {
                    "identity_kind": "canonical_artifact",
                    "canonical_resource_id": str(record["canonical_resource_id"]),
                    "canonical_record_revision": int(record["canonical_record_revision"]),
                    "full_content_digest": str(record["full_content_digest"]),
                    "canonical_view_id": str(view["canonical_view_id"]),
                    "canonical_view_revision": int(view["view_revision"]),
                    "governed_scope_ref": str(
                        view["governed_scope_ref"]
                    ),
                    "route_scope": str(view["route_scope"]),
                    "content_strategy": strategy,
                    "artifact_role": str(manifest.get("artifact_role", "")),
                    "project_context_role": str(manifest.get("project_context_role", "")),
                    "design_domain": str(manifest.get("design_domain", "")),
                    "object_kind": str(manifest.get("object_kind", "")),
                    "object_level": str(
                        manifest.get("object_level", "")
                    ),
                    "standalone_value": str(
                        manifest.get("standalone_value", "")
                    ),
                    "parent_object_key": str(
                        manifest.get("parent_object_key", "")
                    ),
                    "design_object_key": str(
                        manifest.get("design_object_key", "")
                    ),
                    "canonical_name": str(
                        manifest.get("canonical_name", "")
                    ),
                    "object_aliases": [
                        str(item)
                        for item in manifest.get("object_aliases", [])
                    ],
                    "covered_object_keys": [
                        str(item)
                        for item in manifest.get(
                            "covered_object_keys", []
                        )
                    ],
                    "module_terms": [
                        str(item) for item in manifest.get("module_terms", [])
                    ],
                    "document_role": str(
                        manifest.get("document_role", "")
                    ),
                    "lifecycle_state": str(
                        manifest.get("lifecycle_state", "")
                    ),
                    "central_directory_class": str(
                        steward.get("directory_class", "")
                    ),
                    "central_recommend_reason": str(
                        steward.get("recommend_reason", "")
                    ),
                    "central_applicability": list(
                        steward.get("applicability", [])
                    ),
                    "central_anti_applicability": list(
                        steward.get("anti_applicability", [])
                    ),
                    "central_risk_flags": list(
                        steward.get("risk_flags", [])
                    ),
                    "does_not_expose_locator": True,
                },
            },
            "content_strategy": {
                "mode": remote_mode,
                "snapshot_policy": "summary_only",
                "max_bytes": int(manifest.get("content_max_bytes", 32768) or 32768),
                "allowed_load_modes": ["summary", "search", "line_range", "full_text"],
            },
            "access": {
                "discover": [caller],
                "read": [caller],
                "publish_state": "shared" if project_visible else "private",
                "permission_hint": "canonical_artifact_current_grant_required",
            },
            "content_index": {
                "summary": summary,
                "tags": [
                    str(item)
                    for item in (
                        steward.get("tags")
                        or content_index.get("tags", [])
                    )
                ],
                "intents": [
                    str(item)
                    for item in (
                        steward.get("intents")
                        or content_index.get("intents", [])
                    )
                ],
                "examples": [
                    str(item)
                    for item in (
                        steward.get("examples")
                        or content_index.get("examples", [])
                    )
                ],
            },
            "quality": {
                "confidence": float(steward.get("confidence", 1.0)),
                "review_state": (
                    "central_steward_llm_applied"
                    if steward
                    else "central_steward_pending"
                ),
            },
            "status": "shared" if project_visible else "private",
            "updated_at": str(view["updated_at"]),
            "central_indexed_at": str(
                search_document["updated_at"]
                if search_document is not None
                else view["updated_at"]
            ),
            "source_observed_at": str(
                manifest.get("source_observed_at", "")
            ),
        }
        if (
            str(view["route_scope"]) == "design_thinking"
            and manifest.get("artifact_role") == "design_artifact"
        ):
            members = self._design_artifact_members(
                db,
                str(view["canonical_view_id"]),
                principal=principal,
            )
            member_count = self._visible_design_artifact_member_count(
                db,
                str(view["canonical_view_id"]),
                principal,
            )
            result["design_artifact_members"] = members
            result["design_artifact_member_count"] = member_count
            result["design_artifact_members_truncated"] = (
                member_count > len(members)
            )
            result["design_object_bundle"] = {
                "design_object_key": str(
                    manifest.get("design_object_key", "")
                ),
                "current_spec_resource_id": str(
                    view["canonical_view_id"]
                ),
                "member_count": member_count,
                "design_evolution_state": "search_separately",
            }
        return result

    def migrate_user(self, old_user_id: str, new_user_id: str) -> dict[str, int]:
        old_id = str(old_user_id or "").strip()
        new_id = str(new_user_id or "").strip()
        if not old_id or not new_id or old_id == new_id:
            return {"artifacts": 0, "views": 0, "grants": 0}
        out = {"artifacts": 0, "views": 0, "grants": 0}
        with self._transaction() as db:
            out["artifacts"] = int(
                db.execute(
                    "UPDATE canonical_artifacts SET owner_user_id=? WHERE owner_user_id=?",
                    (new_id, old_id),
                ).rowcount
                or 0
            )
            db.execute(
                "UPDATE canonical_artifact_bindings SET owner_user_id=? WHERE owner_user_id=?",
                (new_id, old_id),
            )
            out["views"] = int(
                db.execute(
                    "UPDATE canonical_artifact_views SET owner_user_id=? WHERE owner_user_id=?",
                    (new_id, old_id),
                ).rowcount
                or 0
            )
            out["grants"] = int(
                db.execute(
                    "UPDATE artifact_read_grants SET owner_user_id=? WHERE owner_user_id=?",
                    (new_id, old_id),
                ).rowcount
                or 0
            )
            db.execute(
                "UPDATE artifact_commands SET principal_user_id=? WHERE principal_user_id=?",
                (new_id, old_id),
            )
            db.execute(
                "UPDATE artifact_change_feed SET owner_user_id=? WHERE owner_user_id=?",
                (new_id, old_id),
            )
            # Update private owner search partitions (owner:<old_id> -> owner:<new_id>)
            old_part = f"owner:{old_id}"
            new_part = f"owner:{new_id}"
            part_rows = db.execute(
                "SELECT canonical_view_id FROM artifact_search_partitions WHERE partition_key=?",
                (old_part,),
            ).fetchall()
            for r in part_rows:
                db.execute(
                    "INSERT OR IGNORE INTO artifact_search_partitions(partition_key, canonical_view_id) VALUES (?, ?)",
                    (new_part, r["canonical_view_id"]),
                )
            if part_rows:
                db.execute(
                    "DELETE FROM artifact_search_partitions WHERE partition_key=?",
                    (old_part,),
                )
        return out


def _artifact_search_query_terms(query: Any) -> list[str]:
    try:
        return bounded_search_query_terms(
            query,
            reason_prefix="artifact_search_query",
        )
    except ValueError as exc:
        raise CentralArtifactConflict(str(exc)) from exc


def _artifact_search_principal_partitions(
    principal: AuthenticatedArtifactPrincipal,
) -> list[str]:
    return [
        f"owner:{principal.user_id}",
        *(
            _artifact_scope_partition(
                scope_ref,
                int(principal.scope_acl_versions.get(scope_ref, 0) or 0),
                int(
                    principal.scope_lifecycle_epochs.get(scope_ref, 0)
                    or 0
                ),
            )
            for scope_ref in sorted(principal.scope_grants)
            if scope_ref
            and int(
                principal.scope_acl_versions.get(scope_ref, 0) or 0
            )
            > 0
            and int(
                principal.scope_lifecycle_epochs.get(scope_ref, 0) or 0
            )
            > 0
        ),
    ]


def _artifact_scope_partition(
    scope_ref: str,
    acl_version: int,
    lifecycle_epoch: int,
) -> str:
    if not scope_ref or int(acl_version) < 1 or int(lifecycle_epoch) < 1:
        raise ValueError("artifact_search_scope_partition_invalid")
    return (
        f"scope:{scope_ref}:acl:{int(acl_version)}:"
        f"lifecycle:{int(lifecycle_epoch)}"
    )


def _artifact_search_projection(
    manifest: Mapping[str, Any],
    steward_projection: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    steward = dict(steward_projection or {})
    raw_index = manifest.get("content_index", {})
    content_index = dict(raw_index) if isinstance(raw_index, Mapping) else {}
    summary = str(
        steward.get("summary")
        or content_index.get("summary")
        or manifest.get("description")
        or manifest.get("summary")
        or ""
    )
    return {
        "resource_type": str(manifest.get("resource_type", "artifact")),
        "title": str(manifest.get("title") or "Artifact"),
        "description": str(
            steward.get("summary")
            or manifest.get("description")
            or manifest.get("summary")
            or summary
        ),
        "content_index": {
            "summary": summary,
            "tags": [
                str(item)
                for item in (
                    steward.get("tags") or content_index.get("tags", [])
                )
            ],
            "intents": [
                str(item)
                for item in (
                    steward.get("intents")
                    or content_index.get("intents", [])
                )
            ],
            "examples": [
                str(item)
                for item in (
                    steward.get("examples")
                    or content_index.get("examples", [])
                )
            ],
        },
        "central_directory_class": str(
            steward.get("directory_class", "")
        ),
        "central_recommend_reason": str(
            steward.get("recommend_reason", "")
        ),
        "central_applicability": list(
            steward.get("applicability", [])
        ),
        "central_anti_applicability": list(
            steward.get("anti_applicability", [])
        ),
        "central_risk_flags": list(steward.get("risk_flags", [])),
    }


def _artifact_searchable_text(
    projection: Mapping[str, Any],
    manifest: Mapping[str, Any],
) -> str:
    raw_index = projection.get("content_index", {})
    content_index = (
        dict(raw_index) if isinstance(raw_index, Mapping) else {}
    )
    raw_source_index = manifest.get("content_index", {})
    source_index = (
        dict(raw_source_index)
        if isinstance(raw_source_index, Mapping)
        else {}
    )
    raw_source = projection.get("source", {})
    source = dict(raw_source) if isinstance(raw_source, Mapping) else {}
    raw_metadata = source.get("metadata", {})
    source_metadata = (
        dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
    )

    def governance_signal(key: str, default: Any) -> Any:
        if key in projection:
            return projection[key]
        return source_metadata.get(key, default)

    member_signals = _design_artifact_member_search_signals(projection)
    signal_fields = (
        "route_scope",
        "project_context_role",
        "artifact_role",
        "design_domain",
        "object_kind",
        "object_level",
        "standalone_value",
        "design_object_key",
        "parent_object_key",
        "canonical_name",
        "object_aliases",
        "covered_object_keys",
        "document_role",
        "content_strategy",
        "binding_display",
        "repo_fingerprint",
        "module_terms",
        "route_claims",
    )
    parts = [
        _bounded_artifact_search_text(projection.get("title", ""), 512),
        _bounded_artifact_search_text(
            projection.get("resource_type", ""), 128
        ),
        _bounded_artifact_search_text(content_index.get("tags", []), 2048),
        _bounded_artifact_search_text(
            content_index.get("intents", []), 2048
        ),
        _bounded_artifact_search_text(
            content_index.get("examples", []), 2048
        ),
        _bounded_artifact_search_text(
            content_index.get("summary", ""), 4096
        ),
        # Central Steward enriches the searchable projection, but it must not
        # erase the bounded producer evidence that made the Artifact
        # discoverable before governance completed.
        _bounded_artifact_search_text(
            source_index.get("summary", ""), 4096
        ),
        _bounded_artifact_search_text(
            source_index.get("tags", []), 2048
        ),
        _bounded_artifact_search_text(
            source_index.get("intents", []), 2048
        ),
        _bounded_artifact_search_text(
            source_index.get("examples", []), 2048
        ),
        *(
            _bounded_artifact_search_text(manifest.get(field, ""), 2048)
            for field in signal_fields
        ),
        _bounded_artifact_search_text(
            projection.get("description", ""), 4096
        ),
        _bounded_artifact_search_text(
            governance_signal("central_directory_class", ""), 128
        ),
        _bounded_artifact_search_text(
            governance_signal("central_recommend_reason", ""), 1024
        ),
        _bounded_artifact_search_text(
            governance_signal("central_applicability", []), 2048
        ),
        _bounded_artifact_search_text(
            governance_signal("central_anti_applicability", []), 2048
        ),
        _bounded_artifact_search_text(
            governance_signal("central_risk_flags", []), 1024
        ),
        _bounded_artifact_search_text(member_signals, 4096),
    ]
    return "\n".join(part for part in parts if part).casefold()[
        :ARTIFACT_SEARCH_MAX_TEXT_CHARS
    ]


def _artifact_search_recall_fields(
    projection: Mapping[str, Any],
    manifest: Mapping[str, Any],
) -> list[Any]:
    raw_index = projection.get("content_index", {})
    content_index = (
        dict(raw_index) if isinstance(raw_index, Mapping) else {}
    )
    raw_source_index = manifest.get("content_index", {})
    source_index = (
        dict(raw_source_index)
        if isinstance(raw_source_index, Mapping)
        else {}
    )
    member_signals = _design_artifact_member_search_signals(projection)
    return [
        [
            projection.get("title", ""),
            manifest.get("canonical_name", ""),
            manifest.get("binding_display", ""),
        ],
        [
            projection.get("resource_type", ""),
            manifest.get("route_scope", ""),
            manifest.get("project_context_role", ""),
            manifest.get("artifact_role", ""),
            manifest.get("document_role", ""),
            manifest.get("design_domain", ""),
            manifest.get("object_kind", ""),
            manifest.get("object_level", ""),
        ],
        [content_index.get("tags", [])],
        [source_index.get("tags", [])],
        [content_index.get("intents", [])],
        [source_index.get("intents", [])],
        [content_index.get("examples", [])],
        [source_index.get("examples", [])],
        [content_index.get("summary", "")],
        [source_index.get("summary", "")],
        [
            manifest.get("module_terms", []),
            manifest.get("design_object_key", ""),
            manifest.get("parent_object_key", ""),
            manifest.get("object_aliases", []),
            manifest.get("covered_object_keys", []),
            manifest.get("route_claims", []),
            member_signals,
        ],
        [
            projection.get("central_directory_class", ""),
        ],
        [projection.get("central_recommend_reason", "")],
        [projection.get("central_applicability", [])],
        [projection.get("central_anti_applicability", [])],
        [projection.get("central_risk_flags", [])],
    ]


def _design_artifact_member_search_signals(
    projection: Mapping[str, Any],
) -> list[list[Any]]:
    raw_members = projection.get("design_artifact_members", [])
    if not isinstance(raw_members, list):
        return []
    signals: list[list[Any]] = []
    for raw_member in raw_members[:DESIGN_ARTIFACT_MEMBER_RESULT_LIMIT]:
        if not isinstance(raw_member, Mapping):
            continue
        signals.append(
            [
                raw_member.get("title", ""),
                raw_member.get("document_role", ""),
                raw_member.get("lifecycle_state", ""),
                raw_member.get("binding_display", ""),
                raw_member.get("module_terms", []),
            ]
        )
    return signals


def _bounded_artifact_search_text(value: Any, limit: int) -> str:
    if isinstance(value, Mapping):
        text = _canonical_json(dict(value))
    elif isinstance(value, (list, tuple, set, frozenset)):
        text = " ".join(str(item) for item in value)
    else:
        text = str(value or "")
    return text[: max(0, int(limit))]


def _json_payload(command: sqlite3.Row) -> dict[str, Any]:
    return json.loads(str(command["payload_json"]))


def _command_dict(command: sqlite3.Row) -> dict[str, Any]:
    return {
        "command_id": str(command["command_id"]),
        "submit_sequence": int(command["submit_sequence"]),
        "command_payload_hash": str(command["command_payload_hash"]),
        "operation": str(command["operation"]),
        "principal_user_id": str(command["principal_user_id"]),
        "principal_endpoint_id": str(command["principal_endpoint_id"]),
        "status": str(command["status"]),
        "status_cursor": int(command["status_cursor"]),
        "attempt_count": int(command["attempt_count"]),
        "retry_at": float(command["retry_at"]),
        "payload": _json_payload(command),
        "lease_owner": str(command["lease_owner"]),
        "lease_expires_at": float(command["lease_expires_at"]),
        "review_id": str(command["review_id"]),
        "review_reason": str(command["review_reason"]),
        "review_deadline_at": float(command["review_deadline_at"]),
    }


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _principal_partition(principal: AuthenticatedArtifactPrincipal) -> str:
    return sha256_text(
        _canonical_json(
            {
                "user_id": principal.user_id,
                "endpoint_id": principal.endpoint_id,
                "scope_grants": sorted(principal.scope_grants),
                "scope_acl_versions": {
                    key: int(value)
                    for key, value in sorted(principal.scope_acl_versions.items())
                },
                "scope_lifecycle_epochs": {
                    key: int(value)
                    for key, value in sorted(
                        principal.scope_lifecycle_epochs.items()
                    )
                },
                "maintainer_scopes": sorted(principal.maintainer_scopes),
                "is_admin": principal.is_admin,
            }
        )
    )


def _random_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _validate_artifact_command_ingress(
    payload: Mapping[str, Any],
    operation: str,
) -> None:
    """Validate the one central Artifact wire shape before durable enqueue.

    Local registries are not an authority boundary: callers can reach this
    method through HTTP.  Consequently the central ingress owns a closed
    schema for the envelope and every nested semantic object.  Unknown data is
    rejected instead of being retained in ``artifact_commands.payload_json``.
    """

    if not isinstance(payload, Mapping):
        raise CentralArtifactConflict("artifact_command_payload_object_required")
    allowed = _ARTIFACT_OPERATION_FIELDS.get(operation)
    if allowed is None:
        raise CentralArtifactConflict("artifact_command_operation_invalid")
    _require_artifact_closed_fields(payload, allowed, "command")
    _assert_no_forbidden_artifact_fields(payload)
    try:
        serialized = _canonical_json(payload).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise CentralArtifactConflict("artifact_command_payload_json_invalid") from exc
    if len(serialized) > ARTIFACT_COMMAND_MAX_BYTES:
        raise CentralArtifactConflict("artifact_command_payload_size_exceeded")
    _validate_artifact_value_bounds(payload, "command", depth=0)

    _require_artifact_string(payload, "operation", "command")
    if str(payload["operation"]) != operation:
        raise CentralArtifactConflict("artifact_command_operation_mismatch")
    string_fields = {
        "local_artifact_id",
        "local_binding_id",
        "full_content_digest",
        "canonical_resource_id",
        "base_canonical_content_digest",
        "principal_user_id",
        "principal_endpoint_id",
        "source_binding_id",
        "binding_display",
        "reason",
        "visibility",
        "scope_ref",
        "canonical_key",
        "artifact_view_id",
        "route_scope",
        "view_scope_ref",
        "canonical_view_id",
        "expected_full_content_digest",
        "expected_grant_id",
        "initiating_source_binding_id",
        "basis_playbook_resource_id",
        "basis_playbook_grant_id",
    }
    integer_fields = {
        "local_record_revision",
        "base_canonical_record_revision",
        "bytes_hashed",
        "file_size",
        "artifact_view_revision",
        "acl_version",
        "scope_lifecycle_epoch",
        "expected_canonical_view_revision",
        "expected_canonical_record_revision",
        "expected_acl_version",
        "expected_scope_lifecycle_epoch",
        "expected_grant_revision",
        "basis_playbook_revision",
    }
    for field in string_fields & set(payload):
        _require_artifact_string(payload, field, "command")
    for field in integer_fields & set(payload):
        _require_artifact_integer(payload, field, "command")
    if "does_not_include_raw_text" in payload and payload[
        "does_not_include_raw_text"
    ] is not True:
        raise CentralArtifactConflict(
            "artifact_command_raw_text_attestation_required"
        )
    for field in ("full_content_digest", "base_canonical_content_digest", "expected_full_content_digest"):
        digest = str(payload.get(field, ""))
        if digest and not _SHA256.fullmatch(digest):
            raise CentralArtifactConflict(
                f"artifact_command_digest_invalid:{field}"
            )
    for field in ("read_operations", "read_principals", "read_scopes"):
        if field in payload:
            _require_artifact_string_list(payload[field], f"command.{field}")
    if "read_operations" in payload and any(
        item not in READ_OPERATIONS for item in payload["read_operations"]
    ):
        raise CentralArtifactConflict("artifact_command_read_operation_invalid")
    for field in ("binding_display",):
        display = str(payload.get(field, ""))
        if display and _looks_like_absolute_path(display):
            raise CentralArtifactConflict(
                "artifact_command_absolute_binding_display_forbidden"
            )
        if (
            display
            and str(payload.get("route_scope", "")) == "design_thinking"
            and safe_design_member_binding_display(display) != display
        ):
            raise CentralArtifactConflict(
                "design_artifact_unsafe_binding_display_forbidden"
            )

    if operation in {"publish_manifest", "observe_version"}:
        _validate_artifact_manifest(payload)
    if operation == "grant_read_access" and "initiating_endpoint_installation" in payload:
        proof = payload["initiating_endpoint_installation"]
        if not isinstance(proof, Mapping):
            raise CentralArtifactConflict(
                "artifact_installation_proof_object_required"
            )
        _require_artifact_closed_fields(
            proof,
            _INSTALLATION_PROOF_FIELDS,
            "command.initiating_endpoint_installation",
        )
        _validate_installation_proof_types(proof)


def _validate_artifact_manifest(payload: Mapping[str, Any]) -> None:
    manifest = payload.get("manifest")
    if not isinstance(manifest, Mapping):
        raise CentralArtifactConflict("artifact_manifest_object_required")
    route_scope = str(payload.get("route_scope", ""))
    if route_scope not in ARTIFACT_ROUTE_SCOPES:
        raise CentralArtifactConflict("artifact_manifest_route_scope_invalid")
    if manifest.get("route_scope") != route_scope:
        raise CentralArtifactConflict("artifact_manifest_route_scope_mismatch")
    _require_artifact_closed_fields(
        manifest,
        _ARTIFACT_MANIFEST_FIELDS[route_scope],
        f"command.manifest[{route_scope}]",
    )
    if "schema_version" in manifest and manifest["schema_version"] != "artifact_manifest.v1":
        raise CentralArtifactConflict("artifact_manifest_schema_invalid")
    if route_scope == "user_distillation" and manifest.get(
        "content_strategy"
    ) not in {"owner_read_through", "local_only"}:
        raise CentralArtifactConflict(
            "artifact_manifest_content_strategy_required"
        )
    for field, value in manifest.items():
        if field in {
            "scope_acl_version",
            "scope_lifecycle_epoch",
        }:
            if not isinstance(value, int) or isinstance(value, bool):
                raise CentralArtifactConflict(
                    f"artifact_manifest_integer_required:{field}"
                )
        elif field == "does_not_include_raw_text":
            if value is not True:
                raise CentralArtifactConflict(
                    "artifact_manifest_raw_text_attestation_required"
                )
        elif field not in {
            "content_index",
            "route_claims",
            "module_terms",
            "object_aliases",
            "covered_object_keys",
        }:
            if not isinstance(value, str):
                raise CentralArtifactConflict(
                    f"artifact_manifest_string_required:{field}"
                )
    display = str(manifest.get("binding_display", ""))
    if display and _looks_like_absolute_path(display):
        raise CentralArtifactConflict("artifact_manifest_absolute_path_forbidden")
    if (
        display
        and route_scope == "design_thinking"
        and safe_design_member_binding_display(display) != display
    ):
        raise CentralArtifactConflict(
            "design_artifact_unsafe_binding_display_forbidden"
        )
    for field in (
        "module_terms",
        "object_aliases",
        "covered_object_keys",
    ):
        if field in manifest:
            _require_artifact_string_list(
                manifest[field], f"command.manifest.{field}"
            )
    if "content_index" in manifest:
        index = manifest["content_index"]
        if not isinstance(index, Mapping):
            raise CentralArtifactConflict("artifact_content_index_object_required")
        _require_artifact_closed_fields(
            index,
            frozenset({"summary", "tags", "intents", "examples"}),
            "command.manifest.content_index",
        )
        if "summary" in index and not isinstance(index["summary"], str):
            raise CentralArtifactConflict("artifact_content_index_summary_string_required")
        for field in ("tags", "intents", "examples"):
            if field in index:
                _require_artifact_string_list(
                    index[field], f"command.manifest.content_index.{field}"
                )
    if "route_claims" in manifest:
        claims = manifest["route_claims"]
        if not isinstance(claims, Mapping):
            raise CentralArtifactConflict("artifact_route_claims_object_required")
        unknown_routes = sorted(set(str(key) for key in claims) - ARTIFACT_ROUTE_SCOPES)
        if unknown_routes:
            raise CentralArtifactConflict(
                f"artifact_route_claim_unknown_scope:{unknown_routes[0]}"
            )
        for claim_scope, raw_claim in claims.items():
            if not isinstance(raw_claim, Mapping):
                raise CentralArtifactConflict("artifact_route_claim_object_required")
            _require_artifact_closed_fields(
                raw_claim,
                frozenset({"claim_type"}),
                f"command.manifest.route_claims.{claim_scope}",
            )
            _require_artifact_string(
                raw_claim,
                "claim_type",
                f"command.manifest.route_claims.{claim_scope}",
            )


def _validate_installation_proof_types(proof: Mapping[str, Any]) -> None:
    for field in {
        "grant_id",
        "canonical_resource_id",
        "canonical_view_id",
        "artifact_view_id",
        "route_scope",
        "governed_scope_ref",
        "source_binding_id",
        "local_artifact_id",
        "local_binding_id",
        "full_content_digest",
        "scope_ref",
        "directive_digest",
        "installation_state",
        "installation_proof_digest",
    } & set(proof):
        _require_artifact_string(
            proof, field, "command.initiating_endpoint_installation"
        )
    for field in {
        "grant_revision",
        "canonical_view_revision",
        "artifact_view_revision",
        "source_binding_revision",
        "local_record_revision",
        "acl_version",
        "scope_lifecycle_epoch",
    } & set(proof):
        _require_artifact_integer(
            proof, field, "command.initiating_endpoint_installation"
        )
    if "operations" in proof:
        _require_artifact_string_list(
            proof["operations"],
            "command.initiating_endpoint_installation.operations",
        )
        if any(item not in READ_OPERATIONS for item in proof["operations"]):
            raise CentralArtifactConflict(
                "artifact_installation_proof_operation_invalid"
            )


def _require_artifact_closed_fields(
    value: Mapping[str, Any],
    allowed: frozenset[str] | set[str],
    path: str,
) -> None:
    unknown = sorted(str(key) for key in value if str(key) not in allowed)
    if unknown:
        raise CentralArtifactConflict(
            f"artifact_command_unknown_field:{path}.{unknown[0]}"
        )


def _require_artifact_string(
    value: Mapping[str, Any], field: str, path: str
) -> None:
    if field not in value or not isinstance(value[field], str):
        raise CentralArtifactConflict(
            f"artifact_command_string_required:{path}.{field}"
        )


def _require_artifact_integer(
    value: Mapping[str, Any], field: str, path: str
) -> None:
    if (
        field not in value
        or not isinstance(value[field], int)
        or isinstance(value[field], bool)
    ):
        raise CentralArtifactConflict(
            f"artifact_command_integer_required:{path}.{field}"
        )


def _require_artifact_string_list(value: Any, path: str) -> None:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise CentralArtifactConflict(
            f"artifact_command_string_array_required:{path}"
        )


def _assert_no_forbidden_artifact_fields(
    value: Any, path: tuple[str, ...] = ()
) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = str(key).casefold()
            if normalized in _FORBIDDEN_ARTIFACT_KEYS:
                raise CentralArtifactConflict(
                    "artifact_command_forbidden_field:"
                    + ".".join((*path, str(key)))
                )
            _assert_no_forbidden_artifact_fields(item, (*path, str(key)))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_no_forbidden_artifact_fields(
                item, (*path, str(index))
            )


def _validate_artifact_value_bounds(
    value: Any, path: str, *, depth: int
) -> None:
    if depth > ARTIFACT_COMMAND_MAX_DEPTH:
        raise CentralArtifactConflict("artifact_command_depth_exceeded")
    if isinstance(value, Mapping):
        if len(value) > 64:
            raise CentralArtifactConflict(
                f"artifact_command_object_size_exceeded:{path}"
            )
        for key, item in value.items():
            _validate_artifact_value_bounds(
                item, f"{path}.{key}", depth=depth + 1
            )
        return
    if isinstance(value, list):
        if len(value) > ARTIFACT_COMMAND_MAX_ARRAY_ITEMS:
            raise CentralArtifactConflict(
                f"artifact_command_array_size_exceeded:{path}"
            )
        for index, item in enumerate(value):
            _validate_artifact_value_bounds(
                item, f"{path}[{index}]", depth=depth + 1
            )
        return
    if isinstance(value, str) and len(value.encode("utf-8")) > ARTIFACT_COMMAND_MAX_STRING_BYTES:
        raise CentralArtifactConflict(
            f"artifact_command_string_size_exceeded:{path}"
        )
    if value is not None and not isinstance(value, (str, int, float, bool)):
        raise CentralArtifactConflict(
            f"artifact_command_scalar_type_invalid:{path}"
        )


def _looks_like_absolute_path(value: str) -> bool:
    stripped = value.strip()
    return bool(
        stripped.startswith(("/", "\\"))
        or re.match(r"^[A-Za-z]:[\\/]", stripped)
    )


def command_payload_hash(payload: dict[str, Any]) -> str:
    return sha256_text(_canonical_json(payload))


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


def _manifest_semantic(value: dict[str, Any]) -> dict[str, Any]:
    result = dict(value)
    for key in (
        "canonical_resource_id",
        "canonical_record_revision",
        "canonical_view_id",
        "canonical_view_revision",
        "full_content_digest",
        "identity_kind",
    ):
        result.pop(key, None)
    return result
